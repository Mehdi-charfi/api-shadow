"""Tests for the HTML report (`render_html` and `replay --html`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from api_shadow.cli import app
from api_shadow.diff import Finding
from api_shadow.replay import ERRORED, FAILED, PASSED, SKIPPED, ExchangeResult, ReplayReport
from api_shadow.report import render_html

XSS = ['<script>alert(1)</script>', '"><img src=x onerror=alert(1)>', "</details><script>x</script>"]


def _result(id: str, outcome: str, path: str = "/p", **kw) -> ExchangeResult:
    return ExchangeResult(id=id, method="GET", path=path, route=f"GET {path}", outcome=outcome, **kw)


def _report(*results: ExchangeResult) -> ReplayReport:
    return ReplayReport(session="demo", target="http://127.0.0.1:9000", results=list(results))


def _hostile_report() -> ReplayReport:
    return _report(
        _result(
            "ex-1", FAILED, path="/x" + XSS[0],
            findings=[Finding(path="$." + XSS[1], kind="value_changed", expected=XSS[0], actual=XSS[2], severity="error", hint=XSS[1])],
        ),
        _result("ex-2", ERRORED, reason=XSS[2]),
        _result("ex-3", SKIPPED, reason=XSS[1]),
    )


def test_html_escapes_untrusted_values_and_has_no_script() -> None:
    out = render_html(_hostile_report())
    assert "<script" not in out and "<img" not in out and "onerror=alert(1)>" not in out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out
    assert out.count("</details>") == 3  # the injected </details> did not close a section early
    assert "Content-Security-Policy" in out and "default-src 'none'" in out


def test_html_orders_failures_first_and_opens_them() -> None:
    warn = Finding(path="$.n", kind="extra_key", expected=None, actual=1, severity="warn")
    out = render_html(
        _report(
            _result("skip", SKIPPED, path="/skipped", reason="unsafe method"),
            _result("pass", PASSED, path="/passed"),
            _result("warn", PASSED, path="/warned", findings=[warn]),
            _result("fail", FAILED, path="/failed", findings=[Finding(path="$.a", kind="value_changed", expected=1, actual=2, severity="error")]),
            _result("err", ERRORED, path="/errored", reason="connection refused"),
        )
    )
    order = [out.index(p) for p in ("/failed", "/errored", "/warned", "/passed", "/skipped")]
    assert order == sorted(order)
    assert out.count("<details open>") == 2
    assert "unsafe method" in out and "connection refused" in out


def test_html_redacts_secret_headers() -> None:
    f = [
        Finding(path="header:authorization", kind="header_changed", expected="Bearer s3cret", actual="Bearer other", severity="error"),
        Finding(path="header:set-cookie", kind="header_changed", expected="sid=abc123", actual="sid=def456", severity="error"),
        Finding(path="header:cache-control", kind="header_changed", expected="no-store", actual="max-age=60", severity="error"),
    ]
    out = render_html(_report(_result("ex-1", FAILED, findings=f)))
    for secret in ("s3cret", "other", "abc123", "def456"):
        assert secret not in out
    assert "[REDACTED]" in out and "no-store" in out


def test_replay_cli_writes_html_file(tmp_path: Path, monkeypatch) -> None:
    report = _report(_result("ex-1", FAILED, findings=[Finding(path="$.a", kind="value_changed", expected=1, actual=2, severity="error")]))

    class FakeStore:
        def load(self, session: str):
            return []

        def load_mask(self, session: str):
            return {}

    out_file = tmp_path / "nested" / "dir" / "report.html"
    monkeypatch.setattr("api_shadow.cli.store", FakeStore)
    with patch("api_shadow.cli.replay", return_value=report):
        result = CliRunner().invoke(
            app, ["replay", "--session", "demo", "--candidate", "http://127.0.0.1:9000", "--html", str(out_file)]
        )
    assert result.exit_code == 1, result.output  # --html does not change the exit code
    assert out_file.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
