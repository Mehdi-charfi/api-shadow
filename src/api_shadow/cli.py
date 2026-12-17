"""Command line interface (typer)."""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

import typer

from . import __version__
from . import report as _report
from .calibrate import calibrate as run_calibration
from .calibrate import merged_mask
from .diff import PathError, normalize_mask_path, parse_path
from .redact import Redaction, redact_exchange
from .replay import ReplayConfig, ReplayError, parse_header_override, replay, safety_warnings
from .report import (
    make_console,
    print_json,
    render_calibration,
    render_exchange,
    render_exchange_list,
    render_html,
    render_junit_xml,
    render_markdown,
    render_record_summary,
    render_replay,
    render_result,
    render_sessions,
)
from .store import Store, StoreError, route_key, validate_session_name

app = typer.Typer(
    name="api-shadow",
    help="Record real HTTP traffic, replay it against a rewritten API, diff what changed.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

EXIT_USAGE = 2

console = make_console()
err = make_console(stderr=True)

_state: dict[str, str | None] = {"root": None}


def store() -> Store:
    return Store.at(_state["root"])


def display_path(path: Path, cwd: Path | None = None) -> str:
    """Show ``path`` relative to the working directory, with forward slashes, when it is inside it.

    Falls back to the full resolved path for anything outside the working directory.
    """
    resolved = path.resolve()
    base = (cwd or Path.cwd()).resolve()
    try:
        return resolved.relative_to(base).as_posix()
    except ValueError:
        return str(resolved)


def fail(message: str, as_json: bool = False, code: int = EXIT_USAGE) -> None:
    if as_json:
        print_json({"ok": False, "error": message, "exit_code": code})
    else:
        err.print(f"[red]error:[/red] {message}", markup=True, highlight=False)
    raise typer.Exit(code)


def _version(value: bool) -> None:
    if value:
        console.print(f"api-shadow {__version__}")
        raise typer.Exit()


@app.callback()
def main_callback(
    root: str | None = typer.Option(
        None, "--root", envvar="API_SHADOW_ROOT", help="Storage directory (default: ./.api-shadow)."
    ),
    version: bool = typer.Option(False, "--version", callback=_version, is_eager=True, help="Show version."),
) -> None:
    _state["root"] = root


# --------------------------------------------------------------------------- shared options

SessionOpt = typer.Option(..., "--session", "-s", help="Session name.")
JsonOpt = typer.Option(False, "--json", help="Machine-readable JSON output.")


def _replay_config(
    *,
    only: list[str],
    fail_fast: bool,
    reset_cmd: str | None,
    reset_each: bool,
    allow_unsafe: bool,
    header: list[str],
    not_local: bool,
    timeout: float,
    unordered: list[str],
    strict_headers: bool,
    strict: bool,
    float_tolerance: float = 0.0,
    exclude: list[str] | None = None,
) -> ReplayConfig:
    if not math.isfinite(float_tolerance) or float_tolerance < 0:
        raise ReplayError("--float-tolerance must be a finite non-negative number")
    overrides: dict[str, str | None] = {}
    for raw in header:
        name, value = parse_header_override(raw)
        overrides[name] = value
    for p in unordered:
        if not p.startswith("$"):
            raise ReplayError(f"--unordered-arrays expects a body path like '$.items', got {p!r}")
        try:
            parse_path(p)
        except PathError as exc:
            raise ReplayError(str(exc)) from exc
    return ReplayConfig(
        allow_unsafe=allow_unsafe,
        reset_cmd=reset_cmd,
        reset_each=reset_each,
        header_overrides=overrides,
        only=list(only),
        exclude=list(exclude or []),
        fail_fast=fail_fast,
        allow_remote=not_local,
        timeout=timeout,
        unordered=list(unordered),
        strict_headers=strict_headers,
        warnings_fail=strict,
        float_tolerance=float_tolerance,
    )


# --------------------------------------------------------------------------- record


@app.command()
def record(
    target: str = typer.Option(..., "--target", "-t", help="Upstream server to forward to, e.g. http://localhost:8000."),
    session: str = SessionOpt,
    port: int = typer.Option(8100, "--port", "-p", help="Port the recording proxy listens on."),
    host: str = typer.Option("127.0.0.1", "--host", help="Interface the proxy binds to."),
    timeout: float = typer.Option(30.0, "--timeout", help="Upstream timeout in seconds."),
    redact: bool = typer.Option(False, "--redact", help="Redact sensitive headers (authorization, cookies, API keys) before saving."),
    redact_header: list[str] = typer.Option([], "--redact-header", help="Also redact this header; repeatable."),
    redact_field: list[str] = typer.Option([], "--redact-field", help="Redact a JSON body field, e.g. '$.password' or '$.users[*].email'; repeatable."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Do not print each exchange."),
    as_json: bool = typer.Option(False, "--json", help="Print the final summary as JSON."),
) -> None:
    """Run a recording reverse proxy: every exchange is appended to the session."""
    import uvicorn

    from .proxy import Recorder, create_proxy_app

    try:
        validate_session_name(session)
    except StoreError as exc:
        fail(str(exc), as_json)
    if not target.startswith(("http://", "https://")):
        fail(f"--target must be an http(s) URL, got {target!r}", as_json)

    st = store()
    first_time = st.ensure()
    appending = st.exists(session)

    def on_record(ex: dict) -> None:
        if quiet or as_json:
            return
        req, resp = ex["request"], ex["response"]
        status = resp["status"]
        color = "green" if status < 400 else ("yellow" if status < 500 else "red")
        path = req["path"] + (("?" + req["query"]) if req.get("query") else "")
        console.print(
            f"[dim]{ex['id']}[/dim] {req['method']:<7} {path}  [{color}]{status}[/{color}]  "
            f"[dim]{ex['duration_ms']}ms[/dim]",
            markup=True,
            highlight=False,
        )

    try:
        redaction = Redaction.build(defaults=redact, headers=redact_header, fields=redact_field)
    except PathError as exc:
        fail(f"--redact-field: {exc}", as_json)
    if redaction.fields:
        # Redacted response fields can never match on replay: mask them from the start.
        mask = st.load_mask(session)
        entries = mask.setdefault("paths", [])
        for f in redaction.fields:
            path = normalize_mask_path(f)
            if not any(e.get("path") == path and e.get("scope", "*") == "*" for e in entries if isinstance(e, dict)):
                entries.append({"path": path, "scope": "*", "source": "redact"})
        st.save_mask(session, mask)
    recorder = Recorder(st, session, on_record=on_record, redaction=redaction)
    proxy = create_proxy_app(target, recorder, timeout=timeout)
    out = err if as_json else console
    out.print(f"[bold]api-shadow[/bold] recording [cyan]{session}[/cyan] "
              f"{'(appending) ' if appending else ''}{_report.ARROW} {display_path(st.session_path(session))}")
    out.print(f"  proxy  http://{host}:{port}  {_report.ARROW}  {target}")
    out.print("  Point your client/tests at the proxy. Press Ctrl+C to stop.")
    if redaction.active:
        out.print(f"  redacting headers: {', '.join(sorted(redaction.headers)) or '-'}; fields: {', '.join(redaction.fields) or '-'}")
    if first_time and not redaction.active:
        protected = (st.root / ".gitignore").exists()
        out.print(
            "[yellow]note:[/yellow] recordings may contain secrets (tokens, cookies); use --redact to strip them. "
            + (f"{display_path(st.root)}/ has its own .gitignore." if protected
               else f"{display_path(st.root)}/ is NOT git-ignored: redact before committing it.")
        )

    config = uvicorn.Config(
        proxy, host=host, port=port, log_level="warning", access_log=False, lifespan="on",
        server_header=False, date_header=False,  # upstream's own headers pass through unchanged
    )
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    summary = recorder.summary()
    if as_json:
        print_json(summary)
    else:
        render_record_summary(console, summary)


# --------------------------------------------------------------------------- calibrate


@app.command()
def calibrate(
    baseline: str = typer.Option(..., "--baseline", "-b", help="The OLD server the session was recorded from."),
    session: str = SessionOpt,
    runs: int = typer.Option(2, "--runs", min=2, help="Number of baseline runs (at least 2)."),
    only: list[str] = typer.Option([], "--only", help="Route glob ('/orders/*' or 'POST /orders*'); repeatable."),
    reset_cmd: str | None = typer.Option(None, "--reset-cmd", help="Shell command run before each run."),
    reset_each: bool = typer.Option(False, "--reset-each", help="Run --reset-cmd before every exchange."),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe", help="Also replay POST/PUT/PATCH/DELETE."),
    header: list[str] = typer.Option([], "--header", "-H", help="Override a request header: 'name: value'."),
    not_local: bool = typer.Option(False, "--i-know-this-is-not-local", help="Allow a non-localhost URL."),
    timeout: float = typer.Option(30.0, "--timeout", help="Per-request timeout in seconds."),
    unordered: list[str] = typer.Option([], "--unordered-arrays", help="Compare the array at PATH as a multiset (saved to the mask, so replay uses it too); repeatable."),
    as_json: bool = JsonOpt,
) -> None:
    """Replay against the OLD server twice and learn which paths are noise."""
    st = store()
    try:
        exchanges = st.load(session)
        cfg = _replay_config(
            only=only, fail_fast=False, reset_cmd=reset_cmd, reset_each=reset_each,
            allow_unsafe=allow_unsafe, header=header, not_local=not_local, timeout=timeout,
            unordered=unordered, strict_headers=False, strict=False,
        )
        for w in safety_warnings(cfg, exchanges):
            (err if as_json else console).print(f"[yellow]warning:[/yellow] {w}")
        on_run = None if as_json else (lambda n: console.print(f"[dim]baseline run {n}/{runs}...[/dim]"))
        result = run_calibration(session, exchanges, baseline, cfg, runs=runs, on_run=on_run)
        mask = merged_mask(st.load_mask(session), result)
        path = st.save_mask(session, mask)
    except (StoreError, ReplayError) as exc:
        fail(str(exc), as_json)
    data = result.to_dict()
    data["mask_file"] = str(path)
    if as_json:
        print_json(data)
    else:
        render_calibration(console, data, str(path))
    if result.calibrated == 0:
        raise typer.Exit(1)


# --------------------------------------------------------------------------- replay


@app.command("replay")
def replay_cmd(
    candidate: str = typer.Option(..., "--candidate", "-c", help="The NEW server to verify."),
    session: str = SessionOpt,
    as_json: bool = JsonOpt,
    only: list[str] = typer.Option([], "--only", help="Route glob ('/orders/*' or 'POST /orders*'); repeatable."),
    exclude: list[str] = typer.Option([], "--exclude", help="Skip routes matching this glob (same syntax as --only, applied after it); repeatable."),
    fail_fast: bool = typer.Option(False, "--fail-fast", help="Stop at the first failure."),
    reset_cmd: str | None = typer.Option(None, "--reset-cmd", help="Shell command run before the replay."),
    reset_each: bool = typer.Option(False, "--reset-each", help="Run --reset-cmd before every exchange."),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe", help="Also replay POST/PUT/PATCH/DELETE."),
    header: list[str] = typer.Option([], "--header", "-H", help="Override a request header: 'name: value' ('name:' removes it)."),
    unordered: list[str] = typer.Option([], "--unordered-arrays", help="Compare the array at PATH as a multiset; repeatable."),
    float_tolerance: float = typer.Option(0.0, "--float-tolerance", help="Absolute tolerance for JSON numbers; differences within EPS are warnings."),
    strict_headers: bool = typer.Option(False, "--strict-headers", help="Compare every response header."),
    strict: bool = typer.Option(False, "--strict", help="Treat warnings as failures."),
    not_local: bool = typer.Option(False, "--i-know-this-is-not-local", help="Allow a non-localhost URL."),
    timeout: float = typer.Option(30.0, "--timeout", help="Per-request timeout in seconds."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Also list passed exchanges that have warnings."),
    junit: Path | None = typer.Option(None, "--junit", help="Write JUnit XML report to FILE."),
    markdown: Path | None = typer.Option(
        None, "--markdown", help="Append a Markdown summary to FILE (e.g. \"$GITHUB_STEP_SUMMARY\")."
    ),
    html_out: Path | None = typer.Option(None, "--html", help="Write a self-contained HTML report to FILE."),
) -> None:
    """Replay the session against the NEW server. Exit 0 if everything matches, 1 otherwise."""
    st = store()
    try:
        exchanges = st.load(session)
        mask = st.load_mask(session)
        cfg = _replay_config(
            only=only, exclude=exclude, fail_fast=fail_fast, reset_cmd=reset_cmd,
            reset_each=reset_each, allow_unsafe=allow_unsafe, header=header, not_local=not_local,
            timeout=timeout, unordered=unordered, strict_headers=strict_headers, strict=strict,
            float_tolerance=float_tolerance,
        )
        if not as_json:
            console.print(f"Replaying [cyan]{session}[/cyan] against {candidate}", highlight=False)
        report = replay(session, exchanges, candidate, cfg, mask)
    except (StoreError, ReplayError) as exc:
        fail(str(exc), as_json)
    if junit is not None:
        junit.parent.mkdir(parents=True, exist_ok=True)
        junit.write_text(render_junit_xml(report), encoding="utf-8")
    if markdown is not None:
        markdown.parent.mkdir(parents=True, exist_ok=True)
        with markdown.open("a", encoding="utf-8") as fh:
            fh.write(render_markdown(report))
    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_html(report), encoding="utf-8")
    if as_json:
        print_json(report.to_dict())
    else:
        render_replay(console, report, verbose=verbose)
    raise typer.Exit(report.exit_code)


# --------------------------------------------------------------------------- show


@app.command()
def show(
    session: str | None = typer.Option(None, "--session", "-s", help="Session name (omit to list sessions)."),
    exchange: str | None = typer.Option(None, "--exchange", "-e", help="Print one exchange in full."),
    redact: bool = typer.Option(
        True,
        "--redact/--no-redact",
        help="Redact sensitive headers (authorization, cookies, API keys) from output.",
    ),
    as_json: bool = JsonOpt,
) -> None:
    """List sessions, a session's exchanges, or one exchange in full."""
    st = store()
    try:
        if session is None:
            from .mcp_server import ToolContext, tool_list_sessions

            sessions = tool_list_sessions(ToolContext(_state["root"]))["sessions"]
            if as_json:
                print_json({"sessions": sessions})
            else:
                render_sessions(console, sessions)
            return
        if exchange:
            ex = st.get(session, exchange)
            if as_json:
                print_json(redact_exchange(ex) if redact else ex)
            else:
                render_exchange(console, ex, redact=redact)
            return
        exchanges = st.load(session)
    except StoreError as exc:
        fail(str(exc), as_json)
    if as_json:
        print_json(
            {
                "session": session,
                "exchanges": [
                    {
                        "id": ex.get("id"),
                        "method": ex["request"].get("method"),
                        "path": ex["request"].get("path"),
                        "query": ex["request"].get("query"),
                        "status": ex["response"].get("status"),
                        "duration_ms": ex.get("duration_ms"),
                    }
                    for ex in exchanges
                ],
            }
        )
    else:
        render_exchange_list(console, exchanges)


# --------------------------------------------------------------------------- ignore


@app.command()
def ignore(
    session: str = SessionOpt,
    path: list[str] = typer.Option(..., "--path", help="Path to mask: '$.items[*].updated_at', 'header:etag', 'cookie:sid'."),
    route: str | None = typer.Option(None, "--route", help="Only on this route, e.g. 'GET /orders/{id}' (default: all routes)."),
    remove: bool = typer.Option(False, "--remove", help="Remove the path(s) instead of adding."),
    as_json: bool = JsonOpt,
) -> None:
    """Manually add (or remove) paths in the session's noise mask."""
    st = store()
    try:
        exchanges = st.load(session)  # must exist
        mask = st.load_mask(session)
        normalized = [normalize_mask_path(p) for p in path]
    except (StoreError, PathError) as exc:
        fail(str(exc), as_json)
    scope = route.strip() if route else "*"
    if scope != "*":
        method, _, rest = scope.partition(" ")
        if not rest.startswith("/"):
            fail("--route must look like 'METHOD /path', e.g. 'GET /orders/{id}'", as_json)
        # Scopes are matched against route templates: /orders/17 and /orders/{order_id}
        # both mean GET /orders/{id}.
        scope = route_key(method, re.sub(r"\{[^/{}]*\}", "{id}", rest.strip()))
        known = {route_key(str(e["request"].get("method", "GET")), str(e["request"].get("path", "/"))) for e in exchanges}
        if scope not in known and not remove:
            warning = f"no recorded exchange has route {scope!r} (known: {', '.join(sorted(known))})"
            (err if as_json else console).print(f"[yellow]warning:[/yellow] {warning}", highlight=False)
    entries = mask.setdefault("paths", [])
    changed = []
    for p in normalized:
        existing = [e for e in entries if isinstance(e, dict) and e.get("path") == p and (e.get("scope") or "*") == scope]
        if remove:
            for e in existing:
                entries.remove(e)
            if existing:
                changed.append(p)
        elif not existing:
            entries.append({"path": p, "scope": scope, "source": "manual"})
            changed.append(p)
    saved = st.save_mask(session, mask)
    if as_json:
        print_json({"ok": True, "action": "removed" if remove else "added", "paths": changed, "scope": scope, "mask_file": str(saved)})
        return
    verb = "Removed" if remove else "Added"
    if changed:
        for p in changed:
            console.print(f"{verb} [bold]{p}[/bold] (scope: {scope})", highlight=False)
    else:
        console.print("Nothing changed (already present)" if not remove else "Nothing to remove")
    console.print(f"[dim]{saved}[/dim]")


# --------------------------------------------------------------------------- setup


@app.command()
def setup(
    client: list[str] = typer.Option([], "--client", help="claude, cursor or antigravity; repeatable (default: all three)."),
    project: Path = typer.Option(Path("."), "--project", help="Project directory to write the config files into."),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe", help="Let run_replay send POST/PUT/PATCH/DELETE."),
    reset_cmd: str | None = typer.Option(None, "--reset-cmd", help="Reset command run_replay uses (fixed by you, not the agent)."),
    reset_each: bool = typer.Option(False, "--reset-each", help="Run --reset-cmd before every exchange."),
    header: list[str] = typer.Option([], "--header", "-H", help="Header override for every replayed request."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change without writing."),
    as_json: bool = JsonOpt,
) -> None:
    """Register the api-shadow MCP server with Claude Code, Cursor and Antigravity (project config)."""
    from .setup_mcp import CLIENTS, SetupError, apply

    root = Path(_state["root"]) if _state["root"] else project / ".api-shadow"
    try:
        for raw in header:
            parse_header_override(raw)
        changes = apply(
            project, [c.lower() for c in client] or list(CLIENTS), root=root, allow_unsafe=allow_unsafe,
            reset_cmd=reset_cmd, reset_each=reset_each, headers=header, dry_run=dry_run,
        )
    except (SetupError, ReplayError) as exc:
        fail(str(exc), as_json)
    if as_json:
        print_json({"ok": True, "dry_run": dry_run, "changes": [c.to_dict() for c in changes]})
        return
    for c in changes:
        verb = {"created": "created", "updated": "updated", "unchanged": "already set up"}[c.status]
        if dry_run and c.status != "unchanged":
            verb = f"would be {verb}"
        console.print(f"  {c.client:<12} {display_path(c.path)}  [dim]{verb}[/dim]", highlight=False)
    console.print(
        "Restart your agent (or reload MCP servers) to pick it up. In Claude Code, approve the "
        "project server when prompted." if not dry_run else "Dry run: nothing was written."
    )


# --------------------------------------------------------------------------- mcp


@app.command()
def mcp(
    reset_cmd: str | None = typer.Option(None, "--reset-cmd", help="Reset command used by run_replay (fixed by you, not the agent)."),
    reset_each: bool = typer.Option(False, "--reset-each", help="Run --reset-cmd before every exchange."),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe", help="Let run_replay send POST/PUT/PATCH/DELETE."),
    header: list[str] = typer.Option([], "--header", "-H", help="Header override for every replayed request."),
    unordered: list[str] = typer.Option([], "--unordered-arrays", help="Compare the array at PATH as a multiset."),
    float_tolerance: float = typer.Option(0.0, "--float-tolerance", help="Absolute tolerance for JSON numbers; differences within EPS are warnings."),
    not_local: bool = typer.Option(False, "--i-know-this-is-not-local", help="Allow non-localhost candidate URLs."),
    timeout: float = typer.Option(30.0, "--timeout", help="Per-request timeout in seconds."),
) -> None:
    """Run the stdio MCP server (tools: list_sessions, run_replay, get_exchange_diff)."""
    from .mcp_server import serve

    try:
        cfg = _replay_config(
            only=[], fail_fast=False, reset_cmd=reset_cmd, reset_each=reset_each,
            allow_unsafe=allow_unsafe, header=header, not_local=not_local, timeout=timeout,
            unordered=unordered, strict_headers=False, strict=False,
            float_tolerance=float_tolerance,
        )
    except ReplayError as exc:
        fail(str(exc))
    root = str(Path(_state["root"]).resolve()) if _state["root"] else str(Path(".api-shadow").resolve())
    serve(root, cfg)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
            else:  # pipes and CI logs: UTF-8, so values like "日本" are not turned into "??"
                stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass
    _report.refresh_glyphs()
    app()


__all__ = ["app", "main", "render_result"]
