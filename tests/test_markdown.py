"""Tests for the Markdown summary (`render_markdown` and `replay --markdown`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from api_shadow.cli import app
from api_shadow.diff import Finding
from api_shadow.replay import ERRORED, FAILED, PASSED, SKIPPED, ExchangeResult, ReplayReport
from api_shadow.report import render_markdown


def _sample_report() -> ReplayReport:
    return ReplayReport(
        session="demo",
        target="http://127.0.0.1:9000",
        results=[
            ExchangeResult(
                id="ex-1",
                method="GET",
                path="/users/1",
                route="GET /users/{id}",
                outcome=PASSED,
            ),
            ExchangeResult(
                id="ex-2",
                method="GET",
                path="/orders/42",
                route="GET /orders/{id}",
                outcome=FAILED,
                expected_status=200,
                actual_status=200,
                findings=[
                    Finding(path="$.total", kind="value_changed", expected=10, actual=20, severity="error"),
                    Finding(path="header:content-type", kind="header_changed", expected="a", actual="b", severity="error"),
                    Finding(path="$.note", kind="extra_key", expected=None, actual="new", severity="warn"),
                ],
            ),
            ExchangeResult(
                id="ex-3",
                method="POST",
                path="/orders",
                route="POST /orders",
                outcome=SKIPPED,
                reason="unsafe method; use --allow-unsafe",
            ),
            ExchangeResult(
                id="ex-4",
                method="GET",
                path="/health",
                route="GET /health",
                outcome=ERRORED,
                reason="connection refused",
            ),
        ],
    )


def test_render_markdown_summary_table_and_details() -> None:
    md = render_markdown(_sample_report(), max_diffs=2)
    assert "1 passed" in md and "1 failed" in md and "1 skipped" in md
    assert "| Method | Path | What changed |" in md
    assert "| GET | /orders/42 | body, headers |" in md
    assert "| GET | /health | error |" in md
    assert "<details>" in md and "</details>" in md
    assert "$.total: 10 → 20" in md
    assert 'header:content-type: "a" → "b"' in md
    assert "... and 1 more" in md


def test_render_markdown_never_prints_secret_header_values() -> None:
    report = ReplayReport(
        session="demo",
        target="http://127.0.0.1:9000",
        results=[
            ExchangeResult(
                id="ex-1",
                method="GET",
                path="/me",
                route="GET /me",
                outcome=FAILED,
                findings=[
                    Finding(path="header:authorization", kind="header_changed", expected="Bearer s3cret", actual="Bearer other", severity="error"),
                    Finding(path="header:set-cookie", kind="header_changed", expected="sid=abc123", actual="sid=def456", severity="error"),
                    Finding(path="header:x-api-key", kind="header_missing", expected="k-999", severity="error"),
                    Finding(path="header:cache-control", kind="header_changed", expected="no-store", actual="max-age=60", severity="error"),
                ],
            )
        ],
    )
    md = render_markdown(report)
    for secret in ("s3cret", "other", "abc123", "def456", "k-999"):
        assert secret not in md
    assert "[REDACTED]" in md
    assert "no-store" in md and "max-age=60" in md


def test_render_markdown_ok_run() -> None:
    report = ReplayReport(
        session="demo",
        target="http://127.0.0.1:9000",
        results=[ExchangeResult(id="ex-1", method="GET", path="/ping", route="GET /ping", outcome=PASSED)],
    )
    md = render_markdown(report)
    assert "✓ 1 passed · 0 failed · 0 skipped" in md
    assert "<details>" not in md


def _fake_store():
    class FakeStore:
        def load(self, session: str):
            return []

        def load_mask(self, session: str):
            return {}

    return FakeStore()


def test_replay_cli_appends_markdown_file(tmp_path: Path, monkeypatch) -> None:
    report = ReplayReport(
        session="demo",
        target="http://127.0.0.1:9000",
        results=[
            ExchangeResult(
                id="ex-1",
                method="GET",
                path="/orders/42",
                route="GET /orders/{id}",
                outcome=FAILED,
                findings=[Finding(path="$.price", kind="type_changed", expected=12.5, actual="12.50", severity="error")],
            )
        ],
    )
    out_file = tmp_path / "summary.md"
    out_file.write_text("## Previous step\n\nkeep me\n", encoding="utf-8")

    monkeypatch.setattr("api_shadow.cli.store", _fake_store)
    with patch("api_shadow.cli.replay", return_value=report):
        result = CliRunner().invoke(
            app,
            ["replay", "--session", "demo", "--candidate", "http://127.0.0.1:9000", "--markdown", str(out_file)],
        )

    assert result.exit_code == 1, result.output
    text = out_file.read_text(encoding="utf-8")
    assert text.startswith("## Previous step\n\nkeep me\n")
    assert "## api-shadow replay: demo" in text
    assert "$.price: 12.5 (float) → \"12.50\" (str)" in text

    with patch("api_shadow.cli.replay", return_value=report):
        CliRunner().invoke(
            app,
            ["replay", "--session", "demo", "--candidate", "http://127.0.0.1:9000", "--markdown", str(out_file)],
        )
    assert out_file.read_text(encoding="utf-8").count("## api-shadow replay: demo") == 2
