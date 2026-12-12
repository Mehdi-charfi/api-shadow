"""Tests for JUnit XML output (`render_junit_xml` and `replay --junit`)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from api_shadow.cli import app
from api_shadow.diff import Finding
from api_shadow.replay import ERRORED, FAILED, PASSED, SKIPPED, ExchangeResult, ReplayReport
from api_shadow.report import render_junit_xml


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
                duration_ms=12.5,
            ),
            ExchangeResult(
                id="ex-2",
                method="GET",
                path="/orders/42",
                route="GET /orders/{id}",
                outcome=FAILED,
                expected_status=200,
                actual_status=200,
                duration_ms=45.0,
                findings=[
                    Finding(
                        path="body.total",
                        kind="value_changed",
                        expected=10,
                        actual=20,
                        severity="error",
                    )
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


def test_render_junit_xml_structure_and_outcomes() -> None:
    xml_text = render_junit_xml(_sample_report())
    root = ET.fromstring(xml_text)
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["tests"] == "4"
    assert suite.attrib["failures"] == "1"
    assert suite.attrib["errors"] == "1"
    assert suite.attrib["skipped"] == "1"

    cases = {tc.attrib["name"]: tc for tc in suite.findall("testcase")}
    assert cases["ex-1"].attrib["classname"] == "GET /users/{id}"
    assert list(cases["ex-1"]) == []

    fail_el = cases["ex-2"].find("failure")
    assert fail_el is not None
    assert "body.total" in (fail_el.text or "")
    assert "value_changed" in (fail_el.text or "")

    skip_el = cases["ex-3"].find("skipped")
    assert skip_el is not None
    assert skip_el.attrib["message"] == "unsafe method; use --allow-unsafe"

    err_el = cases["ex-4"].find("error")
    assert err_el is not None
    assert "connection refused" in (err_el.text or "")


def test_replay_cli_writes_junit_file(tmp_path: Path, monkeypatch) -> None:
    report = ReplayReport(
        session="demo",
        target="http://127.0.0.1:9000",
        results=[
            ExchangeResult(
                id="ex-1",
                method="GET",
                path="/ping",
                route="GET /ping",
                outcome=PASSED,
                duration_ms=5.0,
            )
        ],
    )
    out_file = tmp_path / "reports" / "junit.xml"

    class FakeStore:
        def load(self, session: str):
            return []

        def load_mask(self, session: str):
            return {}

    monkeypatch.setattr("api_shadow.cli.store", lambda: FakeStore())
    with patch("api_shadow.cli.replay", return_value=report):
        result = CliRunner().invoke(
            app,
            ["replay", "--session", "demo", "--candidate", "http://127.0.0.1:9000", "--junit", str(out_file)],
        )

    assert result.exit_code == 0, result.output
    assert out_file.exists()
    root = ET.fromstring(out_file.read_text(encoding="utf-8"))
    tc = root.find(".//testcase")
    assert tc is not None
    assert tc.attrib["classname"] == "GET /ping"
    assert tc.attrib["name"] == "ex-1"
