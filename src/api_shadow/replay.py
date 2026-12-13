"""Replay recorded exchanges against a live server, with explicit state and safety rules."""

from __future__ import annotations

import fnmatch
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import httpx

from .diff import DiffOptions, Finding, Mask, diff_responses, has_errors
from .store import (
    encode_body,
    filter_accept_encoding,
    header_first,
    iter_header_pairs,
    normalize_headers,
    route_key,
)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Never sent on replay: recomputed by the HTTP client or meaningless for a new connection.
_REQUEST_DROP = frozenset({"host", "content-length", "transfer-encoding", "connection", "expect"})

# Response headers dropped from stored/compared responses: bodies are stored decoded.
RESPONSE_DROP = ("content-length", "content-encoding")

UNSAFE_SKIP_REASON = "unsafe method; use --allow-unsafe with --reset-cmd"


class ReplayError(Exception):
    """A configuration or environment problem that stops the whole replay (exit code 2)."""


class ResetError(ReplayError):
    pass


# =========================================================================== config


@dataclass
class ReplayConfig:
    allow_unsafe: bool = False
    reset_cmd: str | None = None
    reset_each: bool = False
    header_overrides: dict[str, str | None] = field(default_factory=dict)
    only: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    fail_fast: bool = False
    allow_remote: bool = False
    timeout: float = 30.0
    unordered: list[str] = field(default_factory=list)
    strict_headers: bool = False
    warnings_fail: bool = False
    float_tolerance: float = 0.0


def parse_header_override(raw: str) -> tuple[str, str | None]:
    """``"authorization: Bearer X"`` -> ``("authorization", "Bearer X")``; ``"x-foo:"`` removes."""
    name, sep, value = raw.partition(":")
    name = name.strip().lower()
    if not sep or not name:
        raise ReplayError(f"invalid --header {raw!r}: expected 'name: value'")
    value = value.strip()
    return name, (value or None)


# =========================================================================== safety


def is_local_url(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def check_target(url: str, allow_remote: bool) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ReplayError(f"invalid URL {url!r}: expected http(s)://host:port")
    if not allow_remote and not is_local_url(url):
        raise ReplayError(
            f"refusing to replay against non-local URL {url!r}. Replays can send writes; "
            "pass --i-know-this-is-not-local if this really is a disposable environment."
        )
    return url.rstrip("/")


def run_reset(cmd: str, timeout: float = 600.0) -> None:
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise ResetError(f"reset command timed out after {timeout:.0f}s: {cmd}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
        detail = ("\n  " + "\n  ".join(tail)) if tail else ""
        raise ResetError(f"reset command failed with exit code {proc.returncode}: {cmd}{detail}")


def skip_reason(exchange: Mapping[str, Any], cfg: ReplayConfig) -> str | None:
    excluded_by = matching_pattern(exchange, cfg.exclude)
    if excluded_by is not None:
        return f"excluded by --exclude {excluded_by!r}"
    method = str(exchange["request"].get("method", "GET")).upper()
    if method not in SAFE_METHODS and not cfg.allow_unsafe:
        return UNSAFE_SKIP_REASON
    return None


def matching_pattern(exchange: Mapping[str, Any], patterns: Sequence[str]) -> str | None:
    """Return the first route glob that matches the exchange, or ``None``.

    Globs match the path (``/orders/*``) or ``METHOD /path`` (``POST /orders*``).
    """
    req = exchange["request"]
    method = str(req.get("method", "GET")).upper()
    path = str(req.get("path", "/"))
    for pattern in patterns:
        pattern = pattern.strip()
        if " " in pattern:
            m, _, p = pattern.partition(" ")
            if fnmatch.fnmatchcase(method, m.strip().upper()) and fnmatch.fnmatchcase(path, p.strip()):
                return pattern
        elif fnmatch.fnmatchcase(path, pattern):
            return pattern
    return None


def matches_only(exchange: Mapping[str, Any], patterns: Sequence[str]) -> bool:
    """``--only`` globs match the path (``/orders/*``) or ``METHOD /path`` (``POST /orders*``)."""
    if not patterns:
        return True
    return matching_pattern(exchange, patterns) is not None


def select(exchanges: Iterable[Mapping[str, Any]], only: Sequence[str]) -> list[dict[str, Any]]:
    return [dict(ex) for ex in exchanges if matches_only(ex, only)]


# =========================================================================== sending


def build_request_headers(
    recorded: Mapping[str, Any], overrides: Mapping[str, str | None]
) -> list[tuple[str, str]]:
    pairs = [
        (name, value)
        for name, value in iter_header_pairs(recorded)
        if name not in _REQUEST_DROP and name not in overrides
    ]
    out = []
    for name, value in pairs:
        if name == "accept-encoding":
            value = filter_accept_encoding(value) or ""
            if not value:
                continue
        out.append((name, value))
    for name, value in overrides.items():
        if value is not None:
            out.append((name, value))
    return out


def request_body_bytes(request: Mapping[str, Any]) -> bytes:
    from .store import decode_body

    return decode_body(request.get("body"), header_first(request.get("headers") or {}, "content-type"))


def build_url(base_url: str, request: Mapping[str, Any]) -> str:
    path = str(request.get("path") or "/")
    if not path.startswith("/"):
        path = "/" + path
    url = base_url.rstrip("/") + path
    query = request.get("query")
    if query:
        url += "?" + str(query)
    return url


def response_to_stored(resp: httpx.Response) -> dict[str, Any]:
    headers = normalize_headers(resp.headers.multi_items(), drop=RESPONSE_DROP)
    return {
        "status": resp.status_code,
        "headers": headers,
        "body": encode_body(resp.content, resp.headers.get("content-type")),
    }


def send_exchange(
    client: httpx.Client, base_url: str, exchange: Mapping[str, Any], cfg: ReplayConfig
) -> tuple[dict[str, Any], float]:
    """Send one recorded request; return the response in stored format and its duration."""
    req = exchange["request"]
    request = client.build_request(
        str(req.get("method", "GET")).upper(),
        httpx.URL(build_url(base_url, req)),
        headers=build_request_headers(req.get("headers") or {}, cfg.header_overrides),
        content=request_body_bytes(req),
    )
    started = time.perf_counter()
    try:
        resp = client.send(request)
    finally:
        client.cookies.clear()  # replay uses recorded cookies only; never accumulate a jar
    duration = (time.perf_counter() - started) * 1000
    return response_to_stored(resp), duration


def make_client(cfg: ReplayConfig) -> httpx.Client:
    return httpx.Client(follow_redirects=False, timeout=cfg.timeout, trust_env=False)


# =========================================================================== results


PASSED, FAILED, SKIPPED, ERRORED = "passed", "failed", "skipped", "error"


@dataclass
class ExchangeResult:
    id: str
    method: str
    path: str
    route: str
    outcome: str
    findings: list[Finding] = field(default_factory=list)
    reason: str | None = None
    expected_status: int | None = None
    actual_status: int | None = None
    duration_ms: float | None = None
    actual: dict[str, Any] | None = None

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if not f.is_error]

    def to_dict(self, *, compact: bool = True, include_actual: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "method": self.method,
            "path": self.path,
            "route": self.route,
            "outcome": self.outcome,
        }
        if self.reason:
            out["reason"] = self.reason
        if self.outcome in (PASSED, FAILED):
            out["status"] = {"expected": self.expected_status, "actual": self.actual_status}
            out["findings"] = [f.to_dict(compact=compact) for f in self.findings]
        if self.duration_ms is not None:
            out["duration_ms"] = round(self.duration_ms, 1)
        if include_actual and self.actual is not None:
            out["actual_response"] = self.actual
        return out


@dataclass
class ReplayReport:
    session: str
    target: str
    results: list[ExchangeResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    calibrated: bool = False
    stopped_early: bool = False
    total_selected: int = 0

    def count(self, outcome: str) -> int:
        return sum(1 for r in self.results if r.outcome == outcome)

    @property
    def passed(self) -> int:
        return self.count(PASSED)

    @property
    def failed(self) -> int:
        return self.count(FAILED)

    @property
    def skipped(self) -> int:
        return self.count(SKIPPED)

    @property
    def errors(self) -> int:
        return self.count(ERRORED)

    @property
    def warning_count(self) -> int:
        return sum(len(r.warnings) for r in self.results if r.outcome == PASSED)

    @property
    def compared(self) -> int:
        return self.passed + self.failed + self.errors

    @property
    def ok(self) -> bool:
        # Nothing verified is not a pass (principle 3: never silently pass).
        return self.failed == 0 and self.errors == 0 and not self.stopped_early and self.compared > 0

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def failures(self) -> list[ExchangeResult]:
        return [r for r in self.results if r.outcome in (FAILED, ERRORED)]

    def summary(self) -> dict[str, Any]:
        return {
            "total": self.total_selected,
            "run": len(self.results),
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "warnings": self.warning_count,
            "not_run": max(self.total_selected - len(self.results), 0),
        }

    def summary_line(self) -> str:
        parts = [f"{self.passed} passed", f"{self.failed} failed", f"{self.skipped} skipped"]
        if self.errors:
            parts.insert(2, f"{self.errors} errors")
        if self.warning_count:
            parts.append(f"{self.warning_count} warnings")
        not_run = self.total_selected - len(self.results)
        if not_run > 0:
            parts.append(f"{not_run} not run (--fail-fast)")
        return " · ".join(parts)

    def to_dict(self, *, max_failures: int | None = None, compact: bool = True) -> dict[str, Any]:
        failures = self.failures()
        shown = failures if max_failures is None else failures[:max_failures]
        skipped: dict[str, int] = {}
        for r in self.results:
            if r.outcome == SKIPPED:
                skipped[r.reason or "skipped"] = skipped.get(r.reason or "skipped", 0) + 1
        out: dict[str, Any] = {
            "session": self.session,
            "target": self.target,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "calibrated": self.calibrated,
            "summary": self.summary(),
            "summary_line": self.summary_line(),
            "failures": [r.to_dict(compact=compact) for r in shown],
            "skipped_by_reason": skipped,
            "warnings": self.warnings,
        }
        if max_failures is not None and len(failures) > max_failures:
            out["failures_truncated"] = len(failures) - max_failures
        with_warnings = [r for r in self.results if r.outcome == PASSED and r.warnings]
        if with_warnings:
            out["passed_with_warnings"] = [r.to_dict(compact=compact) for r in with_warnings]
        return out


# =========================================================================== engine


def _identity(exchange: Mapping[str, Any]) -> tuple[str, str, str, str]:
    req = exchange["request"]
    method = str(req.get("method", "GET")).upper()
    path = str(req.get("path", "/"))
    return str(exchange.get("id", "?")), method, path, route_key(method, path)


def safety_warnings(cfg: ReplayConfig, exchanges: Sequence[Mapping[str, Any]]) -> list[str]:
    warnings = []
    has_unsafe = any(
        str(ex["request"].get("method", "GET")).upper() not in SAFE_METHODS for ex in exchanges
    )
    if cfg.allow_unsafe and has_unsafe and not cfg.reset_cmd:
        warnings.append(
            "--allow-unsafe without --reset-cmd: POST/PUT/PATCH/DELETE will run against whatever "
            "state the server is in now. Results may not be reproducible and data WILL be modified."
        )
    if cfg.reset_each and not cfg.reset_cmd:
        warnings.append("--reset-each has no effect without --reset-cmd")
    return warnings


def capture(
    exchanges: Sequence[Mapping[str, Any]],
    base_url: str,
    cfg: ReplayConfig,
    *,
    client: httpx.Client | None = None,
    on_response: Callable[[Mapping[str, Any], dict[str, Any] | None, str | None, float | None], bool | None]
    | None = None,
) -> None:
    """Send every exchange in order, honoring safety and reset rules.

    ``on_response(exchange, response, skip_or_error_reason, duration_ms)`` is called once per
    exchange; returning ``False`` stops the run.
    """
    base_url = check_target(base_url, cfg.allow_remote)
    if cfg.reset_cmd and not cfg.reset_each:
        run_reset(cfg.reset_cmd)
    own_client = client is None
    client = client or make_client(cfg)
    try:
        for ex in exchanges:
            reason = skip_reason(ex, cfg)
            if reason:
                if on_response and on_response(ex, None, reason, None) is False:
                    break
                continue
            if cfg.reset_cmd and cfg.reset_each:
                run_reset(cfg.reset_cmd)
            try:
                response, duration = send_exchange(client, base_url, ex, cfg)
            except httpx.ConnectError as exc:
                raise ReplayError(f"cannot connect to {base_url}: {exc}. Is the server running?") from exc
            except httpx.HTTPError as exc:
                if on_response and on_response(ex, None, f"request error: {type(exc).__name__}: {exc}", None) is False:
                    break
                continue
            if on_response and on_response(ex, response, None, duration) is False:
                break
    finally:
        if own_client:
            client.close()


def replay(
    session: str,
    exchanges: Sequence[Mapping[str, Any]],
    candidate_url: str,
    cfg: ReplayConfig | None = None,
    mask_data: Mapping[str, Any] | None = None,
    *,
    client: httpx.Client | None = None,
    on_result: Callable[[ExchangeResult], None] | None = None,
) -> ReplayReport:
    cfg = cfg or ReplayConfig()
    selected = select(exchanges, cfg.only)
    mask = Mask.from_data(mask_data)
    report = ReplayReport(
        session=session,
        target=candidate_url,
        calibrated=bool(mask_data and mask_data.get("calibrated_at")),
        total_selected=len(selected),
    )
    # Excluded exchanges are never sent, so they must not trigger warnings about what replay sends.
    to_send = [ex for ex in selected if matching_pattern(ex, cfg.exclude) is None]
    report.warnings += safety_warnings(cfg, to_send)
    if not report.calibrated:
        report.warnings.append(
            "session is not calibrated: timestamps, UUIDs and other per-request values will show up "
            f"as failures. Run `api-shadow calibrate --session {session} --baseline URL` first."
        )
    from .redact import redacted_headers_in

    missing = sorted(redacted_headers_in(to_send) - set(cfg.header_overrides))
    if missing:
        report.warnings.append(
            f"request header(s) {', '.join(missing)} were redacted when recording; replay sends the "
            "placeholder. Supply real values with --header 'name: value'."
        )
    if cfg.only and not selected:
        report.warnings.append(f"--only {cfg.only} matched no exchanges")
    unmatched = [p for p in cfg.exclude if not any(matching_pattern(ex, [p]) for ex in selected)]
    if unmatched:
        report.warnings.append(f"--exclude {unmatched} matched no exchanges")
    unordered = list(dict.fromkeys([*cfg.unordered, *((mask_data or {}).get("unordered_arrays") or [])]))
    base_opts = DiffOptions.build(unordered=unordered, strict_headers=cfg.strict_headers,
                                  float_tolerance=cfg.float_tolerance)

    def handle(ex, response, reason, duration):
        ex_id, method, path, route = _identity(ex)
        expected = ex["response"]
        if response is None:
            outcome = SKIPPED if reason and not reason.startswith("request error") else ERRORED
            result = ExchangeResult(ex_id, method, path, route, outcome, reason=reason,
                                    expected_status=expected.get("status"))
        else:
            opts = DiffOptions(mask=mask, route=route, unordered=base_opts.unordered,
                               strict_headers=cfg.strict_headers,
                               float_tolerance=cfg.float_tolerance)

            findings = diff_responses(expected, response, opts)
            failed = has_errors(findings) or (cfg.warnings_fail and bool(findings))
            result = ExchangeResult(
                ex_id, method, path, route, FAILED if failed else PASSED, findings=findings,
                expected_status=expected.get("status"), actual_status=response.get("status"),
                duration_ms=duration, actual=response,
            )
        report.results.append(result)
        if on_result:
            on_result(result)
        if cfg.fail_fast and result.outcome in (FAILED, ERRORED):
            report.stopped_early = len(report.results) < len(selected)
            return False
        return None

    capture(selected, candidate_url, cfg, client=client, on_response=handle)
    if report.compared == 0:
        report.warnings.append(
            "no exchange was actually compared (all skipped or filtered out): nothing was "
            "verified, so the replay does not pass"
        )
    return report
