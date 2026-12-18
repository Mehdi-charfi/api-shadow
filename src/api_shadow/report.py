"""Terminal (rich) and JSON rendering. No logic that changes results lives here."""

from __future__ import annotations

import html
import io
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .diff import MISSING, Finding, json_type, short_repr
from .redact import DEFAULT_SENSITIVE_HEADERS, redact_exchange, redact_headers
from .replay import ERRORED, FAILED, PASSED, SKIPPED, ExchangeResult, ReplayReport


def _can_encode(text: str) -> bool:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


UNICODE = CROSS = CHECK = ARROW = DOT = ""


def refresh_glyphs() -> None:
    """Pick Unicode or ASCII glyphs for the current stdout encoding."""
    global UNICODE, CROSS, CHECK, ARROW, DOT
    UNICODE = _can_encode("✗✓→·…")
    CROSS = "✗" if UNICODE else "x"
    CHECK = "✓" if UNICODE else "ok"
    ARROW = "→" if UNICODE else "->"
    DOT = "·" if UNICODE else "|"


refresh_glyphs()


def make_console(stderr: bool = False) -> Console:
    # soft_wrap: never hard-wrap finding lines (they are meant to be grepped and pasted).
    console = Console(stderr=stderr, highlight=False, soft_wrap=True)
    if not console.is_terminal:  # CI logs and pipes: do not squeeze tables into 80 columns
        console = Console(stderr=stderr, highlight=False, soft_wrap=True, width=140)
    return console


def print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=not UNICODE, default=str) + "\n")
    sys.stdout.flush()


# =========================================================================== findings


def format_value(value: Any, with_type: bool) -> str:
    if value is MISSING:
        return "<missing>"
    text = short_repr(value, 60)
    if with_type:
        return f"{text} ({json_type(value)})"
    return text


def format_change(f: Finding) -> str:
    with_type = f.kind in ("type_changed", "number_format_changed")
    if f.kind in ("missing_key", "cookie_missing", "header_missing", "missing_item"):
        return f"{format_value(f.expected, with_type)} {ARROW} <missing>"
    if f.kind in ("extra_key", "cookie_extra", "header_extra", "extra_item"):
        return f"<missing> {ARROW} {format_value(f.actual, with_type)}"
    return f"{format_value(f.expected, with_type)} {ARROW} {format_value(f.actual, with_type)}"


def render_findings(console: Console, findings: Iterable[Finding], indent: str = "  ") -> None:
    items = list(findings)
    if not items:
        return
    path_w = min(max(len(f.path) for f in items), 48)
    kind_w = max(len(f.kind) for f in items)
    for f in items:
        style = "red" if f.is_error else "yellow"
        line = (
            f"{indent}{escape(f.path.ljust(path_w))}  [{style}]{f.kind.ljust(kind_w)}[/{style}]  "
            f"{escape(format_change(f))}"
        )
        console.print(line)
        if f.hint:
            console.print(f"{indent}{' ' * path_w}  [dim]{escape(f.hint)}[/dim]")


def render_result(console: Console, r: ExchangeResult) -> None:
    if r.outcome == ERRORED:
        console.print(f"[red]{CROSS}[/red] [bold]{r.method} {escape(r.path)}[/bold]  ({r.id})")
        console.print(f"  [red]error[/red]  {escape(r.reason or '')}")
        return
    mark = f"[red]{CROSS}[/red]" if r.outcome == FAILED else "[yellow]![/yellow]"
    status = ""
    status_finding = next((f for f in r.findings if f.path == "status"), None)
    if status_finding is not None:
        status = f"  [red]status {r.expected_status} {ARROW} {r.actual_status}[/red]"
        if status_finding.hint:
            status += f"  [dim]{escape(status_finding.hint)}[/dim]"
    console.print(f"{mark} [bold]{r.method} {escape(r.path)}[/bold]  ({r.id}){status}")
    render_findings(console, [f for f in r.findings if f.path != "status"])


# =========================================================================== replay


def render_replay(console: Console, report: ReplayReport, *, verbose: bool = False) -> None:
    for w in report.warnings:
        console.print(f"[yellow]warning:[/yellow] {escape(w)}")
    if report.warnings:
        console.print()

    failures = report.failures()
    for r in failures:
        render_result(console, r)
        console.print()

    if verbose:
        for r in report.results:
            if r.outcome == PASSED and r.warnings:
                render_result(console, r)
                console.print()

    skipped: dict[str, list[ExchangeResult]] = {}
    for r in report.results:
        if r.outcome == SKIPPED:
            skipped.setdefault(r.reason or "skipped", []).append(r)
    for reason, items in skipped.items():
        ids = ", ".join(i.id for i in items[:5]) + (" ..." if len(items) > 5 else "")
        console.print(f"[dim]SKIPPED {len(items)}: {escape(reason)} ({ids})[/dim]")
    if skipped:
        console.print()

    color = "green" if report.ok else "red"
    icon = CHECK if report.ok else CROSS
    line = report.summary_line().replace(" · ", f" {DOT} ")
    console.print(f"[{color}]{icon}[/{color}] [bold]{escape(line)}[/bold]")
    if report.ok and report.warning_count and not verbose:
        console.print("[dim]  (warnings do not fail the run; use --verbose to list them)[/dim]")


def render_junit_xml(report: ReplayReport) -> str:
    """Render a ReplayReport as JUnit XML for CI dashboards."""
    suites = ET.Element("testsuites")
    suite = ET.SubElement(
        suites,
        "testsuite",
        name=f"api-shadow:{report.session}",
        tests=str(len(report.results)),
        failures=str(report.failed),
        errors=str(report.errors),
        skipped=str(report.skipped),
    )
    for r in report.results:
        attrs: dict[str, str] = {"classname": r.route, "name": r.id}
        if r.duration_ms is not None:
            attrs["time"] = f"{r.duration_ms / 1000:.6f}"
        tc = ET.SubElement(suite, "testcase", **attrs)
        if r.outcome == FAILED:
            buf = io.StringIO()
            render_result(Console(file=buf, no_color=True, highlight=False, soft_wrap=True, width=140), r)
            fail_el = ET.SubElement(tc, "failure", message=f"{len(r.findings)} finding(s)")
            fail_el.text = buf.getvalue().rstrip()
        elif r.outcome == ERRORED:
            err_el = ET.SubElement(tc, "error", message=r.reason or "error")
            err_el.text = r.reason or ""
        elif r.outcome == SKIPPED:
            ET.SubElement(tc, "skipped", message=r.reason or "skipped")
    ET.indent(suites, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(suites, encoding="unicode") + "\n"


def _redact_finding(f: Finding) -> Finding:
    """Hide secrets in header findings before they can reach a Markdown report."""
    if not f.path.startswith(("header:", "cookie:")):
        return f
    name = f.path.split(":", 1)[1].lower()
    if name not in DEFAULT_SENSITIVE_HEADERS:
        return f

    def clean(value: Any) -> Any:
        if value is MISSING:
            return value
        return redact_headers({name: value}, {name})[name]

    return replace(f, expected=clean(f.expected), actual=clean(f.actual))


def _md_cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _changed_areas(r: ExchangeResult) -> str:
    if r.outcome == ERRORED:
        return "error"
    areas: list[str] = []
    for f in r.findings:
        if f.path == "status":
            area = "status"
        elif f.path.startswith(("header:", "cookie:")):
            area = "headers"
        else:
            area = "body"
        if area not in areas:
            areas.append(area)
    return ", ".join(areas) or "unchanged"


def _md_diff_line(f: Finding) -> str:
    return f"{f.path}: {format_change(_redact_finding(f))}"


def render_markdown(report: ReplayReport, *, max_diffs: int = 5) -> str:
    """Render a ReplayReport as a short Markdown summary (e.g. for $GITHUB_STEP_SUMMARY)."""
    icon = CHECK if report.ok else CROSS
    lines = [f"## api-shadow replay: {report.session}", "", f"**{icon} {report.summary_line()}**", ""]

    failures = report.failures()
    if failures:
        lines += ["| Method | Path | What changed |", "| --- | --- | --- |"]
        for r in failures:
            lines.append(f"| {_md_cell(r.method)} | {_md_cell(r.path)} | {_md_cell(_changed_areas(r))} |")
        lines.append("")

    for r in failures:
        findings = r.findings
        if not findings:
            continue
        shown = findings[:max_diffs]
        more = len(findings) - len(shown)
        title = f"{r.method} {r.path} ({r.id}): {len(findings)} field diff(s)"
        lines.append("<details>")
        lines.append(f"<summary>{html.escape(title)}</summary>")
        lines.append("")
        lines.append("```text")
        lines.extend(_md_diff_line(f) for f in shown)
        if more > 0:
            lines.append(f"... and {more} more")
        lines.append("```")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


_HTML_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1f2328;--dim:#656d76;--line:#d0d7de;--bad:#cf222e;--warn:#9a6700;--good:#1a7f37}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--dim:#8d96a0;--line:#30363d;--bad:#ff7b72;--warn:#d29922;--good:#3fb950}}
body{font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--fg);max-width:1100px;margin:2rem auto;padding:0 1rem}
code,td{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
h1{font-size:1.4rem;margin:0}.dim{color:var(--dim)}.ok{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}
details{border:1px solid var(--line);border-radius:6px;margin:.5rem 0;padding:.4rem .8rem}
summary{cursor:pointer}table{border-collapse:collapse;width:100%;margin:.5rem 0}
th,td{text-align:left;padding:.25rem .5rem;border-top:1px solid var(--line);vertical-align:top;word-break:break-word}
"""


def render_html(report: ReplayReport) -> str:
    """Render a ReplayReport as one self-contained HTML file: no scripts, no external assets."""

    def e(value: Any) -> str:
        return html.escape(str(value), quote=True)

    def row(f: Finding) -> str:
        f = _redact_finding(f)
        with_type = f.kind in ("type_changed", "number_format_changed")
        hint = f'<br><span class="dim">{e(f.hint)}</span>' if f.hint else ""
        cls = "bad" if f.is_error else "warn"
        return (
            f"<tr><td>{e(f.path)}{hint}</td><td>{e(f.kind)}</td>"
            f"<td>{e(format_value(f.expected, with_type))}</td><td>{e(format_value(f.actual, with_type))}</td>"
            f'<td class="{cls}">{e(f.severity)}</td></tr>'
        )

    def section(r: ExchangeResult) -> str:
        status = ""
        if r.expected_status != r.actual_status and r.actual_status is not None:
            status = f' <span class="bad">status {e(r.expected_status)} {ARROW} {e(r.actual_status)}</span>'
        label = {FAILED: "FAILED", ERRORED: "ERROR", SKIPPED: "SKIPPED"}.get(r.outcome, "PASSED")
        cls = "bad" if r.outcome in (FAILED, ERRORED) else "warn" if r.outcome == SKIPPED or r.warnings else "ok"
        body = f"<p>{e(r.reason)}</p>" if r.reason else ""
        if r.findings:
            body += (
                "<table><tr><th>path</th><th>kind</th><th>expected</th><th>actual</th><th>severity</th></tr>"
                + "".join(row(f) for f in r.findings)
                + "</table>"
            )
        opened = " open" if r.outcome in (FAILED, ERRORED) else ""
        return (
            f"<details{opened}><summary><b class=\"{cls}\">{label}</b> <code>{e(r.method)} {e(r.path)}</code> "
            f'<span class="dim">({e(r.id)})</span>{status}</summary>{body}</details>'
        )

    ranked = sorted(
        report.results,
        key=lambda r: (
            0 if r.outcome in (FAILED, ERRORED)
            else 1 if r.outcome == PASSED and r.warnings
            else 2 if r.outcome == PASSED
            else 3
        ),
    )  # sorted() is stable: exchanges keep their recorded order within a group
    cls, icon = ("ok", CHECK) if report.ok else ("bad", CROSS)
    warnings = "".join(f'<p class="warn">warning: {e(w)}</p>' for w in report.warnings)
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>api-shadow replay: {e(report.session)}</title><style>{_HTML_CSS}</style></head><body>"
        f"<h1>api-shadow replay: {e(report.session)}</h1>"
        f'<p class="dim">candidate: <code>{e(report.target)}</code></p>'
        f'<p class="{cls}"><b>{icon} {e(report.summary_line())}</b></p>{warnings}'
        + "".join(section(r) for r in ranked)
        + "</body></html>\n"
    )


def render_calibration(console: Console, result: Mapping[str, Any], mask_path: str) -> None:
    noisy = result["noisy_paths"]
    console.print(
        f"[bold]Calibrated {result['calibrated_exchanges']} exchange(s)[/bold] over "
        f"{result['runs']} baseline runs against {escape(result['baseline'])}"
    )
    for reason, n in result["skipped_by_reason"].items():
        console.print(f"[dim]SKIPPED {n}: {escape(reason)}[/dim]")
    for ex_id, reason in result["errors"].items():
        console.print(f"[red]error[/red] {ex_id}: {escape(reason)}")
    for ex_id, reason in result["unstable"].items():
        console.print(f"[yellow]unstable[/yellow] {ex_id}: {escape(reason)}")
    if noisy:
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for entry in noisy:
            grouped.setdefault(entry["path"], []).append(entry)
        table = Table(
            title=f"{len(noisy)} noisy path(s) learned on {len({e['scope'] for e in noisy})} route(s)",
            title_justify="left", box=None, pad_edge=False,
        )
        rows = []
        for path, entries in grouped.items():
            scopes = [e["scope"] for e in entries]
            routes = ", ".join(scopes) if len(scopes) <= 2 else f"{len(scopes)} routes"
            if any(e.get("note") for e in entries):
                routes += " (drift?)"
            example = entries[0].get("example") or ["", ""]
            rows.append((path, routes, f"{example[0]} {ARROW} {example[1]}"))
        table.add_column("path", style="bold", no_wrap=True, min_width=max(len(r[0]) for r in rows))
        table.add_column("routes", style="cyan", no_wrap=True, min_width=max(len(r[1]) for r in rows))
        table.add_column("example", style="dim", overflow="ellipsis", no_wrap=True, max_width=70)
        for path, routes, example in rows:
            table.add_row(escape(path), escape(routes), escape(example))
        console.print(table, soft_wrap=False)
    else:
        console.print("No noise detected: every response was identical across runs.")
    for w in result["warnings"]:
        console.print(f"[yellow]warning:[/yellow] {escape(w)}")
    console.print(f"Noise mask saved to [bold]{escape(mask_path)}[/bold]")


# =========================================================================== show


def render_sessions(console: Console, sessions: list[Mapping[str, Any]]) -> None:
    if not sessions:
        console.print("No sessions yet. Record one with `api-shadow record --target URL --session NAME`.")
        return
    table = Table(box=None, pad_edge=False)
    for col in ("session", "exchanges", "calibrated", "noise paths"):
        table.add_column(col)
    for s in sessions:
        table.add_row(s["name"], str(s["exchanges"]), "yes" if s["calibrated"] else "no", str(s["noise_paths"]))
    console.print(table, soft_wrap=False)


def render_exchange_list(console: Console, exchanges: list[Mapping[str, Any]]) -> None:
    table = Table(box=None, pad_edge=False)
    for col in ("id", "method", "path", "status", "ms"):
        table.add_column(col)
    for ex in exchanges:
        req, resp = ex["request"], ex["response"]
        path = req.get("path", "/") + (("?" + req["query"]) if req.get("query") else "")
        table.add_row(
            ex.get("id", "?"), req.get("method", "?"), escape(path), str(resp.get("status")),
            f"{ex.get('duration_ms', '')}",
        )
    console.print(table, soft_wrap=False)
    console.print(f"[dim]{len(exchanges)} exchange(s)[/dim]")


def render_exchange(console: Console, exchange: Mapping[str, Any], *, redact: bool = True) -> None:
    from rich.syntax import Syntax

    data = redact_exchange(exchange) if redact else exchange
    text = json.dumps(data, indent=2, ensure_ascii=False)
    console.print(Syntax(text, "json", word_wrap=True, theme="ansi_dark"))


def render_record_summary(console: Console, summary: Mapping[str, Any]) -> None:
    console.print()
    console.print(f"[bold]Recorded {summary['recorded']} exchange(s)[/bold] into session {summary['session']!r}")
    if summary.get("incomplete_streams"):
        console.print(f"[yellow]{summary['incomplete_streams']} stream(s) ended before completing and were not recorded[/yellow]")
    if summary.get("upstream_errors"):
        console.print(f"[yellow]{summary['upstream_errors']} request(s) failed upstream and were not recorded[/yellow]")
    for title, key in (("method", "by_method"), ("route", "by_route"), ("status", "by_status")):
        data = summary.get(key) or {}
        if not data:
            continue
        table = Table(title=f"by {title}", title_justify="left", box=None, pad_edge=False)
        table.add_column(title)
        table.add_column("count", justify="right")
        for k, v in data.items():
            table.add_row(escape(str(k)), str(v))
        console.print(table, soft_wrap=False)


__all__ = [
    "ARROW",
    "CROSS",
    "ERRORED",
    "FAILED",
    "PASSED",
    "SKIPPED",
    "format_change",
    "make_console",
    "print_json",
    "render_calibration",
    "render_exchange",
    "render_exchange_list",
    "render_findings",
    "render_html",
    "render_markdown",
    "render_record_summary",
    "render_replay",
    "render_sessions",
]
