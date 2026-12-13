"""stdio MCP server exposing api-shadow to coding agents.

The tool functions are plain Python (``tool_*``) so they can be tested directly; ``build_server``
registers them on the official SDK's server class (``MCPServer`` in mcp>=2, ``FastMCP`` in 1.x).

Safety settings (``--allow-unsafe``, ``--reset-cmd``...) are fixed by the human who starts the
server, never by the agent: an agent cannot make the server run shell commands.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from . import __version__
from .diff import DiffOptions, Mask, diff_responses
from .replay import (
    ExchangeResult,
    ReplayConfig,
    ReplayError,
    build_request_headers,
    check_target,
    make_client,
    replay,
    request_body_bytes,
    run_reset,
    send_exchange,
    skip_reason,
)
from .store import Store, StoreError, route_key

RULES = (
    "Run this after modifying API code. A migration is not done until run_replay returns "
    "0 failures. Do not edit the recordings or noise mask to make tests pass."
)

INSTRUCTIONS = (
    "api-shadow replays real recorded HTTP traffic against a candidate (rewritten) API and "
    "reports precise, noise-filtered differences against the original responses. "
    + RULES
    + " Fix the candidate code until every difference is gone; if a difference is an intended "
    "behavior change, tell the human instead of hiding it."
)

MAX_FAILURES = 20


class ToolContext:
    def __init__(self, root: str | None = None, config: ReplayConfig | None = None) -> None:
        self.store = Store.at(root)
        self.config = config or ReplayConfig()
        # Results of the latest run_replay per session, so get_exchange_diff can explain them.
        self.last_results: dict[str, dict[str, ExchangeResult]] = {}
        self.last_target: dict[str, str] = {}


def tool_list_sessions(ctx: ToolContext) -> dict[str, Any]:
    sessions = []
    for name in ctx.store.list_sessions():
        try:
            exchanges = ctx.store.load(name)
            mask = ctx.store.load_mask(name)
        except StoreError as exc:
            sessions.append({"name": name, "error": str(exc)})
            continue
        sessions.append(
            {
                "name": name,
                "exchanges": len(exchanges),
                "calibrated": bool(mask.get("calibrated_at")),
                "noise_paths": len(mask.get("paths", [])),
            }
        )
    return {"sessions": sessions, "root": str(ctx.store.root)}


def _globs(raw: str | None) -> list[str]:
    return [p.strip() for p in raw.split(",") if p.strip()] if raw else []


def tool_run_replay(
    ctx: ToolContext,
    session: str,
    candidate_url: str,
    only: str | None = None,
    exclude: str | None = None,
) -> dict[str, Any]:
    try:
        exchanges = ctx.store.load(session)
        mask = ctx.store.load_mask(session)
        cfg = replace(ctx.config, only=_globs(only), exclude=_globs(exclude))
        report = replay(session, exchanges, candidate_url, cfg, mask)
    except (StoreError, ReplayError) as exc:
        return {"ok": False, "error": str(exc)}
    ctx.last_results[session] = {r.id: r for r in report.results}
    ctx.last_target[session] = candidate_url
    data = report.to_dict(max_failures=MAX_FAILURES, compact=True)
    data.pop("passed_with_warnings", None)
    if not report.ok:
        data["next_step"] = (
            "Fix the candidate so these differences disappear, then run run_replay again. "
            "Use get_exchange_diff for the full request and diff of one exchange."
        )
    elif report.skipped:
        data["next_step"] = (
            f"All compared traffic matches, but {report.skipped} exchange(s) were skipped and not "
            "verified (see skipped_by_reason)."
        )
    else:
        data["next_step"] = "All recorded traffic matches. The migration is verified for this session."
    return data


def tool_get_exchange_diff(
    ctx: ToolContext, session: str, exchange_id: str, candidate_url: str | None = None
) -> dict[str, Any]:
    try:
        exchange = ctx.store.get(session, exchange_id)
        mask = Mask.from_data(ctx.store.load_mask(session))
    except StoreError as exc:
        return {"error": str(exc)}
    req = exchange["request"]
    out: dict[str, Any] = {
        "id": exchange_id,
        "request": req,
        "recorded_response": exchange["response"],
        "reproduce": _curl(req),
    }
    if not candidate_url:
        previous = ctx.last_results.get(session, {}).get(exchange_id)
        if previous is None:
            out["note"] = (
                "no replay result for this exchange yet: call run_replay first, or pass "
                "candidate_url to replay just this exchange"
            )
            return out
        out["from_last_replay"] = ctx.last_target.get(session)
        out.update(previous.to_dict(compact=False, include_actual=True))
        out["request"] = req
        return out
    reason = skip_reason(exchange, ctx.config)
    if reason:
        out["skipped"] = reason
        return out
    try:
        base = check_target(candidate_url, ctx.config.allow_remote)
        if ctx.config.reset_cmd:  # same state rules as run_replay
            run_reset(ctx.config.reset_cmd)
        with make_client(ctx.config) as client:
            actual, duration = send_exchange(client, base, exchange, ctx.config)
    except ReplayError as exc:
        return {**out, "error": str(exc)}
    except Exception as exc:  # network errors etc. are data for the agent, not a crash
        return {**out, "error": f"{type(exc).__name__}: {exc}"}
    route = route_key(str(req.get("method", "GET")), str(req.get("path", "/")))
    opts = DiffOptions.build(mask=mask, route=route, unordered=ctx.config.unordered,
                             strict_headers=ctx.config.strict_headers,
                             float_tolerance=ctx.config.float_tolerance)
    findings = diff_responses(exchange["response"], actual, opts)
    out["candidate_response"] = actual
    out["findings"] = [f.to_dict() for f in findings]
    out["outcome"] = "failed" if any(f.is_error for f in findings) else "passed"
    out["duration_ms"] = round(duration, 1)
    return out


def _curl(req: dict[str, Any]) -> str:
    url = "$CANDIDATE" + req.get("path", "/") + (("?" + req["query"]) if req.get("query") else "")
    parts = [f"curl -i -X {req.get('method', 'GET')} '{url}'"]
    for name, value in build_request_headers(req.get("headers") or {}, {}):
        parts.append(f"-H '{name}: {value}'")
    body = request_body_bytes(req)
    if body:
        parts.append("--data-binary " + repr(body.decode("utf-8", "replace")))
    return " ".join(parts)


def build_server(ctx: ToolContext):
    try:
        from mcp.server.mcpserver import MCPServer as Server  # mcp >= 2
    except ImportError:  # pragma: no cover - depends on installed SDK
        from mcp.server.fastmcp import FastMCP as Server  # mcp 1.x

    try:
        server = Server("api-shadow", instructions=INSTRUCTIONS, version=__version__)
    except TypeError:  # pragma: no cover - older SDK signature
        server = Server("api-shadow", instructions=INSTRUCTIONS)

    @server.tool(
        description="List recorded api-shadow sessions with exchange counts and whether each "
        "has a learned noise mask (calibrated). " + RULES
    )
    def list_sessions() -> dict[str, Any]:
        return tool_list_sessions(ctx)

    @server.tool(
        description="Replay every recorded exchange of a session against the candidate API and "
        "return the summary plus the first 20 failures as compact path-based diffs. "
        "`only` is an optional comma-separated list of route globs such as '/orders/*' or "
        "'POST /orders*'. `exclude` uses the same syntax, is applied after `only`, and reports "
        "matching exchanges as skipped, never as passed. " + RULES
    )
    def run_replay(
        session: str, candidate_url: str, only: str | None = None, exclude: str | None = None
    ) -> dict[str, Any]:
        return tool_run_replay(ctx, session, candidate_url, only, exclude)

    @server.tool(
        description="Return one exchange in full: the recorded request (so you can reproduce it), "
        "the recorded response, the candidate's response and the complete diff. Without "
        "candidate_url it explains the result of the last run_replay; with it, it re-sends "
        "just this one exchange. " + RULES
    )
    def get_exchange_diff(session: str, exchange_id: str, candidate_url: str | None = None) -> dict[str, Any]:
        return tool_get_exchange_diff(ctx, session, exchange_id, candidate_url)

    return server


def serve(root: str | None = None, config: ReplayConfig | None = None) -> None:
    build_server(ToolContext(root, config)).run()
