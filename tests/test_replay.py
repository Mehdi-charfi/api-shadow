"""M3–M5: replay, report, calibrate, safety and reset — against real in-process FastAPI apps."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import httpx
import pytest

from api_shadow.calibrate import calibrate, merged_mask
from api_shadow.proxy import Recorder, create_proxy_app
from api_shadow.replay import (
    ReplayConfig,
    ReplayError,
    ResetError,
    build_request_headers,
    check_target,
    is_local_url,
    matches_only,
    parse_header_override,
    replay,
    run_reset,
    skip_reason,
)
from api_shadow.report import make_console, render_replay
from api_shadow.store import Store

from .apps import make_shop, write_reset_script
from .conftest import make_exchange, serve


def drive_traffic(base: str, *, unsafe: bool = True) -> None:
    with httpx.Client(base_url=base) as c:
        c.get("/health")
        c.get("/products/A1")
        c.get("/products/ZZ")
        c.get("/customers/7")
        if unsafe:
            c.post("/orders", json={"sku": "A1", "qty": "2"})
            c.get("/orders/1")
            c.post("/orders", json={"sku": "A1", "qty": 3, "note": "gift"})
            c.delete("/orders/2")
        c.get("/products/A1", headers={"authorization": "Bearer old"})


@contextlib.contextmanager
def shop(version: int, tmp_path: Path, name: str, **kw):
    state = tmp_path / f"{name}.json"
    reset_cmd = write_reset_script(state)
    run_reset(reset_cmd)
    with serve(make_shop(version, state, **kw)) as url:
        yield url, reset_cmd


@pytest.fixture
def recorded(tmp_path):
    """Record the standard traffic against v1 through the real proxy."""
    store = Store.at(tmp_path / ".api-shadow")
    recorder = Recorder(store, "shop")
    with shop(1, tmp_path, "v1") as (v1, v1_reset):
        with serve(create_proxy_app(v1, recorder)) as proxy:
            drive_traffic(proxy)
        yield store, v1, v1_reset


def calibrated(store, baseline, reset_cmd, *, allow_unsafe=True):
    cfg = ReplayConfig(allow_unsafe=allow_unsafe, reset_cmd=reset_cmd)
    result = calibrate("shop", store.load("shop"), baseline, cfg)
    store.save_mask("shop", merged_mask(store.load_mask("shop"), result))
    return result


# =========================================================================== M3 replay + exit codes


def test_v1_against_itself_passes_after_calibration(recorded):
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    report = replay("shop", store.load("shop"), v1, ReplayConfig(allow_unsafe=True, reset_cmd=reset), store.load_mask("shop"))
    assert report.ok, [r.to_dict() for r in report.failures()]
    assert report.exit_code == 0
    assert report.passed == len(store.load("shop"))


def test_v2_bugs_are_found_with_precise_paths(recorded, tmp_path):
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    with shop(2, tmp_path, "v2") as (v2, v2_reset):
        report = replay("shop", store.load("shop"), v2, ReplayConfig(allow_unsafe=True, reset_cmd=v2_reset), store.load_mask("shop"))
    assert report.exit_code == 1
    found = {(r.path, f.path, f.kind) for r in report.failures() for f in r.findings if f.is_error}
    assert ("/products/A1", "$.price", "type_changed") in found
    assert ("/products/A1", "$.launched_at", "value_changed") in found
    assert ("/customers/7", "$.nickname", "type_changed") in found
    # Noise is masked: no failure mentions timestamps, uuids or request ids.
    noisy = {f.path for r in report.failures() for f in r.findings}
    assert not noisy & {"$.time", "$.trace", "$.created_at", "header:x-request-id"}
    assert report.failed == 3  # /products/A1 twice + /customers/7
    assert report.summary_line().startswith(f"{report.passed} passed · 3 failed")


def test_uncalibrated_replay_reports_noise_and_warns(recorded):
    store, v1, _ = recorded
    report = replay("shop", store.load("shop"), v1)
    assert not report.calibrated
    assert any("not calibrated" in w for w in report.warnings)
    health = next(r for r in report.results if r.path == "/health")
    assert {f.path for f in health.findings} >= {"$.time", "$.trace"}


def test_safe_methods_only_by_default(recorded):
    store, v1, reset = recorded
    result = calibrated(store, v1, reset, allow_unsafe=False)
    report = replay("shop", store.load("shop"), v1, ReplayConfig(reset_cmd=reset), store.load_mask("shop"))
    skipped = [r for r in report.results if r.outcome == "skipped"]
    assert {r.method for r in skipped} == {"POST", "DELETE"}
    assert all(r.reason == "unsafe method; use --allow-unsafe with --reset-cmd" for r in skipped)
    assert "3 skipped" in report.summary_line()
    # GET /orders/1 depended on a skipped POST: it fails honestly instead of passing silently,
    # and calibration already flagged it as unstable.
    (failure,) = report.failures()
    assert (failure.path, failure.expected_status, failure.actual_status) == ("/orders/1", 200, 404)
    assert list(result.unstable) == [failure.id]
    others = [r for r in report.results if r.outcome == "passed"]
    assert len(others) == len(store.load("shop")) - 4


def test_unsafe_without_reset_warns_loudly(recorded):
    store, v1, _ = recorded
    report = replay("shop", store.load("shop"), v1, ReplayConfig(allow_unsafe=True))
    assert any("WILL be modified" in w for w in report.warnings)


def test_unsafe_warning_ignores_excluded_exchanges(recorded):
    store, v1, _ = recorded
    exclude = ["POST *", "PUT *", "PATCH *", "DELETE *"]
    report = replay("shop", store.load("shop"), v1, ReplayConfig(allow_unsafe=True, exclude=exclude))
    assert not any("WILL be modified" in w for w in report.warnings)


def test_reset_cmd_makes_stateful_flow_reproducible(recorded, tmp_path):
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    cfg = ReplayConfig(allow_unsafe=True, reset_cmd=reset)
    first = replay("shop", store.load("shop"), v1, cfg, store.load_mask("shop"))
    second = replay("shop", store.load("shop"), v1, cfg, store.load_mask("shop"))
    assert first.ok and second.ok
    # Without the reset the ids keep growing and the order lookups break.
    third = replay("shop", store.load("shop"), v1, ReplayConfig(allow_unsafe=True), store.load_mask("shop"))
    assert not third.ok
    assert any(f.path == "status" or f.path == "$.id" for r in third.failures() for f in r.findings)


def test_reset_each_runs_before_every_exchange(tmp_path):
    counter = tmp_path / "count.txt"
    script = tmp_path / "inc.py"
    script.write_text(
        "import pathlib, sys\np = pathlib.Path(sys.argv[1])\n"
        "p.write_text(str(int(p.read_text() or 0) + 1) if p.exists() else '1')\n"
    )
    import sys

    cmd = f'"{sys.executable}" "{script}" "{counter}"'
    with shop(1, tmp_path, "s") as (url, _):
        exchanges = [make_exchange(i, "GET", "/customers/1", 200, {"id": 1, "name": "Wile", "nickname": None}) for i in range(1, 4)]
        replay("s", exchanges, url, ReplayConfig(reset_cmd=cmd, reset_each=True))
        assert counter.read_text() == "3"
        replay("s", exchanges, url, ReplayConfig(reset_cmd=cmd))
        assert counter.read_text() == "4"


def test_failing_reset_cmd_aborts():
    with pytest.raises(ResetError, match="exit code 3"):
        run_reset('python -c "import sys; sys.exit(3)"')


def test_fail_fast_stops(recorded, tmp_path):
    store, _, _ = recorded
    with shop(2, tmp_path, "v2") as (v2, _):
        report = replay("shop", store.load("shop"), v2, ReplayConfig(fail_fast=True))
    assert report.stopped_early
    assert len(report.failures()) == 1
    assert "not run" in report.summary_line()
    assert report.exit_code == 1


def test_only_filter(recorded, tmp_path):
    store, _, _ = recorded
    with shop(2, tmp_path, "v2") as (v2, _):
        report = replay("shop", store.load("shop"), v2, ReplayConfig(only=["/customers/*"]))
    assert {r.path for r in report.results} == {"/customers/7"}


def test_only_with_method():
    ex = make_exchange(1, "POST", "/orders")
    assert matches_only(ex, ["POST /orders*"])
    assert not matches_only(ex, ["GET /orders*"])
    assert matches_only(ex, ["/ord*"])


def test_exclude_skips_matching_routes_after_only(recorded, tmp_path):
    store, _, _ = recorded
    cfg = ReplayConfig(only=["/products/*", "/health"], exclude=["/health"])
    with shop(2, tmp_path, "v2") as (v2, _):
        report = replay("shop", store.load("shop"), v2, cfg)
    assert {r.path for r in report.results} == {"/health", "/products/A1", "/products/ZZ"}
    (health,) = [r for r in report.results if r.path == "/health"]
    assert health.outcome == "skipped"
    assert health.reason == "excluded by --exclude '/health'"
    assert all(r.outcome != "skipped" for r in report.results if r.path != "/health")
    assert report.to_dict()["skipped_by_reason"] == {"excluded by --exclude '/health'": 1}
    assert not any("--exclude" in w for w in report.warnings)


def test_exclude_with_method_and_reason_wins_over_unsafe():
    post = make_exchange(1, "POST", "/admin/users")
    get = make_exchange(2, "GET", "/admin/users")
    cfg = ReplayConfig(exclude=["POST /admin/*"])
    assert skip_reason(post, cfg) == "excluded by --exclude 'POST /admin/*'"
    assert skip_reason(get, cfg) is None
    assert skip_reason(post, ReplayConfig()) == "unsafe method; use --allow-unsafe with --reset-cmd"


def test_excluding_everything_does_not_pass(recorded, tmp_path):
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    cfg = ReplayConfig(only=["/customers/*"], exclude=["/customers/*"])
    report = replay("shop", store.load("shop"), v1, cfg, store.load_mask("shop"))
    assert report.skipped == 1 and report.compared == 0
    assert not report.ok and report.exit_code == 1


def test_exclude_that_matches_nothing_warns(recorded, tmp_path):
    store, _, _ = recorded
    with shop(1, tmp_path, "v1b") as (v1, _):
        report = replay("shop", store.load("shop"), v1, ReplayConfig(exclude=["/helth", "/health"]))
    assert "--exclude ['/helth'] matched no exchanges" in report.warnings


def test_header_override_replaces_recorded_auth(tmp_path):
    seen = {}
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def who(request):
        seen["auth"] = request.headers.get("authorization")
        seen["cookie"] = request.headers.get("cookie")
        return JSONResponse({"ok": True})

    ex = make_exchange(1, "GET", "/who", 200, {"ok": True})
    ex["request"]["headers"] = {"authorization": "Bearer expired", "cookie": "sid=1"}
    with serve(Starlette(routes=[Route("/who", who)])) as url:
        report = replay("s", [ex], url, ReplayConfig(header_overrides={"authorization": "Bearer NEW", "cookie": None}))
    assert report.ok
    assert seen == {"auth": "Bearer NEW", "cookie": None}


def test_parse_header_override():
    assert parse_header_override("Authorization: Bearer X") == ("authorization", "Bearer X")
    assert parse_header_override("x-remove:") == ("x-remove", None)
    with pytest.raises(ReplayError):
        parse_header_override("nocolon")


def test_build_request_headers_drops_hop_and_unsupported_encodings():
    pairs = build_request_headers(
        {"host": "old:8000", "content-length": "3", "accept-encoding": "compress, br, zstd, gzip", "x-a": "1"}, {}
    )
    assert pairs == [("accept-encoding", "br, zstd, gzip"), ("x-a", "1")]


# =========================================================================== M5 localhost guard


@pytest.mark.parametrize(
    "url,local",
    [
        ("http://localhost:8000", True),
        ("http://127.0.0.1:1", True),
        ("http://127.5.5.5", True),
        ("http://[::1]:80", True),
        ("http://api.localhost", True),
        ("https://example.com", False),
        ("http://10.0.0.1", False),
        ("http://localhost.evil.com", False),
    ],
)
def test_is_local_url(url, local):
    assert is_local_url(url) is local


def test_check_target_refuses_remote_unless_opted_in():
    with pytest.raises(ReplayError, match="i-know-this-is-not-local"):
        check_target("https://prod.example.com", allow_remote=False)
    assert check_target("https://prod.example.com/", allow_remote=True) == "https://prod.example.com"
    with pytest.raises(ReplayError):
        check_target("ftp://localhost", allow_remote=True)


def test_connection_refused_is_a_replay_error():
    with pytest.raises(ReplayError, match="cannot connect"):
        replay("s", [make_exchange(1)], "http://127.0.0.1:1")


# =========================================================================== M4 calibrate


def test_calibration_learns_timestamps_uuids_and_request_ids(recorded):
    store, v1, reset = recorded
    result = calibrated(store, v1, reset)
    learned = {(e["scope"], e["path"]) for e in result.mask_entries()}
    assert ("GET /health", "$.time") in learned
    assert ("GET /health", "$.trace") in learned
    assert ("GET /health", "header:x-request-id") in learned
    assert ("POST /orders", "$.created_at") in learned
    assert not any(p == "header:date" for _, p in learned)  # never compared, so never noise
    # Stable data is not masked.
    assert not any(p in ("$.price", "$.launched_at", "$.nickname", "$.id") for _, p in learned)
    assert result.calibrated == len(store.load("shop"))
    assert not result.unstable


def test_noise_is_scoped_to_its_route(recorded, tmp_path):
    """$.created_at is noisy on POST /orders; it must not mask it on other routes."""
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    mask = store.load_mask("shop")
    scopes = {e["scope"] for e in mask["paths"] if e["path"] == "$.created_at"}
    assert "*" not in scopes and "POST /orders" in scopes


def test_calibration_reports_unstable_status_instead_of_masking(tmp_path):
    with shop(1, tmp_path, "s") as (url, _):
        ex = make_exchange(1, "GET", "/products/A1", 404, {"detail": "Not Found"})
        result = calibrate("s", [ex], url)
    assert "ex_000001" in result.unstable
    assert all(e["path"] != "status" for e in result.mask_entries())
    assert any("Status is never treated as noise" in w for w in result.warnings)


def test_calibration_flags_drift(tmp_path):
    with shop(1, tmp_path, "s") as (url, _):
        ex = make_exchange(1, "GET", "/customers/7", 200, {"id": 7, "name": "Old name", "nickname": None})
        result = calibrate("s", [ex], url)
    (entry,) = [e for e in result.mask_entries() if e["path"] == "$.name"]
    assert "state drift" in entry["note"]
    assert any("state drift" in w for w in result.warnings)


def test_merged_mask_keeps_manual_entries():
    existing = {"paths": [{"path": "$.x", "scope": "*", "source": "manual"}, {"path": "$.old", "scope": "*", "source": "calibrate"}]}

    class R:
        baseline, runs, calibrated = "http://localhost", 2, 1

        def mask_entries(self):
            return [{"path": "$.new", "scope": "GET /", "source": "calibrate"}]

    merged = merged_mask(existing, R())
    assert [e["path"] for e in merged["paths"]] == ["$.x", "$.new"]
    assert merged["calibrated_at"]


def test_calibrate_requires_two_runs():
    with pytest.raises(ValueError):
        calibrate("s", [], "http://localhost:1", runs=1)


# =========================================================================== report


def test_terminal_report_renders_spec_style(recorded, tmp_path):
    store, v1, reset = recorded
    calibrated(store, v1, reset)
    with shop(2, tmp_path, "v2") as (v2, v2_reset):
        report = replay("shop", store.load("shop"), v2, ReplayConfig(allow_unsafe=True, reset_cmd=v2_reset), store.load_mask("shop"))
    console = make_console()
    with console.capture() as cap:
        render_replay(console, report)
    out = cap.get()
    assert "GET /products/A1  (ex_000002)" in out
    assert "$.price" in out and "type_changed" in out
    assert '12.5 (float)' in out and '"12.50" (str)' in out
    assert "3 failed" in out


def test_json_report_shape(recorded, tmp_path):
    store, _, _ = recorded
    with shop(2, tmp_path, "v2") as (v2, _):
        report = replay("shop", store.load("shop"), v2)
    data = json.loads(json.dumps(report.to_dict()))
    assert set(data["summary"]) >= {"passed", "failed", "skipped", "errors", "warnings", "total"}
    assert data["exit_code"] == 1 and data["ok"] is False
    first = data["failures"][0]
    assert {"id", "method", "path", "outcome", "findings", "status"} <= set(first)
    assert {"path", "kind", "severity", "expected_type", "actual_type"} <= set(first["findings"][0])
