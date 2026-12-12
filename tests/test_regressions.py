"""Regression tests for bugs found in adversarial review. One test (or more) per bug."""

from __future__ import annotations

import itertools
import json
import sys

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from typer.testing import CliRunner

from api_shadow.calibrate import calibrate, merged_mask
from api_shadow.cli import app as cli_app
from api_shadow.diff import WARN, DiffOptions, Mask, diff_body, diff_json, parse_path, render_path
from api_shadow.mcp_server import ToolContext, tool_get_exchange_diff
from api_shadow.proxy import Recorder, create_proxy_app
from api_shadow.replay import ReplayConfig, replay
from api_shadow.store import decode_body, encode_body

from .conftest import make_exchange, serve

# --------------------------------------------------------------------------- 1. unstable exchange


def test_unstable_exchange_contributes_no_noise():
    """A 200-vs-404 exchange must not mask the route's body fields for its siblings."""

    async def order(request):
        oid = int(request.path_params["oid"])
        if oid == 1:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return JSONResponse({"id": oid, "price": 10})

    srv = Starlette(routes=[Route("/orders/{oid}", order)])
    recorded = [
        make_exchange(1, "GET", "/orders/1", 200, {"id": 1, "price": 10}),
        make_exchange(2, "GET", "/orders/2", 200, {"id": 2, "price": 10}),
    ]
    with serve(srv) as url:
        result = calibrate("s", recorded, url)
    assert list(result.unstable) == ["ex_000001"]
    assert not [e for e in result.mask_entries() if e["path"].startswith("$")]
    assert result.calibrated == 1

    async def candidate(request):
        return JSONResponse({"id": int(request.path_params["oid"]), "price": "10"})

    mask = merged_mask({"paths": []}, result)
    with serve(Starlette(routes=[Route("/orders/{oid}", candidate)])) as url:
        report = replay("s", recorded[1:], url, None, mask)
    assert report.failed == 1


# --------------------------------------------------------------------------- 2. calibrate --only


def test_calibrate_only_keeps_noise_of_other_routes():
    existing = {
        "paths": [
            {"path": "$.trace", "scope": "GET /health", "source": "calibrate"},
            {"path": "$.old", "scope": "GET /orders/{id}", "source": "calibrate"},
            {"path": "$.x", "scope": "*", "source": "manual"},
        ]
    }

    class Result:
        baseline, runs, calibrated, routes, unordered = "http://localhost", 2, 1, {"GET /orders/{id}"}, []

        def mask_entries(self):
            return [{"path": "$.req", "scope": "GET /orders/{id}", "source": "calibrate"}]

    paths = {(e["scope"], e["path"]) for e in merged_mask(existing, Result())["paths"]}
    assert paths == {("GET /health", "$.trace"), ("*", "$.x"), ("GET /orders/{id}", "$.req")}


# --------------------------------------------------------------------------- 3. unordered calibration


def test_calibrate_respects_unordered_arrays_and_stores_them():
    rotation = itertools.cycle([[{"n": "a"}, {"n": "b"}], [{"n": "b"}, {"n": "a"}]])

    async def tags(_request):
        return JSONResponse({"tags": next(rotation)})

    ex = make_exchange(1, "GET", "/tags", 200, {"tags": [{"n": "a"}, {"n": "b"}]})
    with serve(Starlette(routes=[Route("/tags", tags)])) as url:
        result = calibrate("s", [ex], url, ReplayConfig(unordered=["$.tags"]))
    assert result.mask_entries() == [] or all(not e["path"].startswith("$.tags") for e in result.mask_entries())
    mask = merged_mask({"paths": []}, result)
    assert mask["unordered_arrays"] == ["$.tags"]

    async def bad(_request):
        return JSONResponse({"tags": [{"n": "a"}, {"n": "ZZZ"}]})

    with serve(Starlette(routes=[Route("/tags", bad)])) as url:
        report = replay("s", [ex], url, None, mask)  # unordered comes from the mask file
    assert report.failed == 1


# --------------------------------------------------------------------------- 4/5. proxy header fidelity


def test_proxy_passes_non_ascii_headers_byte_for_byte(store):
    # Starlette encodes header strings as latin-1; build raw UTF-8 bytes directly instead.
    async def raw_app(scope, receive, send):
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"x-name", "café €".encode()), (b"content-type", b"text/plain"), (b"date", b"Mon, 01 Jan 2026 00:00:00 GMT")]})
        await send({"type": "http.response.body", "body": b"ok"})

    recorder = Recorder(store, "h")
    with serve(raw_app) as up, serve(create_proxy_app(up, recorder)) as proxy:
        r = httpx.get(proxy + "/h")
    assert r.status_code == 200
    assert dict(r.headers.raw)[b"x-name"] == "café €".encode()
    assert recorder.count == 1


def test_cli_record_disables_uvicorn_date_and_server_headers():
    import inspect

    from api_shadow import cli

    src = inspect.getsource(cli.record)
    assert "server_header=False" in src and "date_header=False" in src


# --------------------------------------------------------------------------- 6. JSON precision


def test_lossy_json_is_kept_as_exact_text():
    raw = b'{"price": 19.999999999999999999, "big": 1e400}'
    body = encode_body(raw, "application/json")
    assert body["encoding"] == "text"
    assert decode_body(body) == raw  # replay sends the original bytes


def test_nan_is_not_stored_as_json():
    assert encode_body(b'{"x": NaN}', "application/json")["encoding"] == "text"


def test_exact_floats_stay_json():
    assert encode_body(b'{"a": 1.10, "b": 0.1, "c": 1e3}', "application/json")["encoding"] == "json"


def test_hidden_precision_change_is_detected():
    recorded = encode_body(b'{"p": 0.1}', "application/json")
    candidate = encode_body(b'{"p": 0.10000000000000000001}', "application/json")
    (f,) = diff_body(recorded, candidate)
    assert f.kind == "body_encoding_changed" and "exactly" in f.hint


# --------------------------------------------------------------------------- 7. ignore --route


@pytest.mark.parametrize("route", ["GET /orders/17", "GET /orders/{order_id}", "get /orders/{id}"])
def test_ignore_route_is_normalized_to_template(store, route):
    store.append("s", make_exchange(1, "GET", "/orders/17", 200, {"id": 17}))
    result = CliRunner().invoke(cli_app, ["--root", str(store.root), "ignore", "-s", "s", "--path", "$.id", "--route", route, "--json"])
    assert json.loads(result.stdout)["scope"] == "GET /orders/{id}"
    assert Mask.from_data(store.load_mask("s")).masks("$.id", "GET /orders/{id}")


def test_ignore_unknown_route_warns(store):
    store.append("s", make_exchange(1, "GET", "/orders/17", 200, {"id": 17}))
    result = CliRunner().invoke(cli_app, ["--root", str(store.root), "ignore", "-s", "s", "--path", "$.id", "--route", "GET /nope"])
    assert "no recorded exchange has route" in result.output


# --------------------------------------------------------------------------- 8. MCP reset


def test_mcp_get_exchange_diff_runs_reset(store, tmp_path):
    counter = tmp_path / "n.txt"
    script = tmp_path / "inc.py"
    script.write_text("import pathlib,sys\np=pathlib.Path(sys.argv[1])\np.write_text(str(int(p.read_text())+1) if p.exists() else '1')\n")
    store.append("s", make_exchange(1, "POST", "/x", 200, {"ok": True}, req_body={"a": 1}))

    async def x(_request):
        return JSONResponse({"ok": True})

    cfg = ReplayConfig(allow_unsafe=True, reset_cmd=f'"{sys.executable}" "{script}" "{counter}"', reset_each=True)
    ctx = ToolContext(str(store.root), cfg)
    with serve(Starlette(routes=[Route("/x", x, methods=["POST"])])) as url:
        data = tool_get_exchange_diff(ctx, "s", "ex_000001", url)
    assert data["outcome"] == "passed"
    assert counter.read_text() == "1"


# --------------------------------------------------------------------------- 10. unordered numbers


def test_unordered_int_vs_float_is_warning_not_error():
    opts = DiffOptions.build(unordered=["$.a"])
    (f,) = diff_json({"a": [1, 2]}, {"a": [1.0, 2]}, opts)
    assert (f.kind, f.severity) == ("number_format_changed", WARN)
    assert diff_json({"a": [2, 1]}, {"a": [1, 2]}, opts) == []


# --------------------------------------------------------------------------- 11. literal "*" key


def test_literal_star_key_is_not_a_wildcard():
    assert render_path(["*"]) == '$["*"]'
    assert parse_path('$["*"]') == ["*"]
    mask = Mask.of([render_path(["*"])])
    findings = diff_json({"*": 1, "price": 1}, {"*": 2, "price": "1"}, DiffOptions(mask=mask))
    assert [f.path for f in findings] == ["$.price"]


# --------------------------------------------------------------------------- concern: nothing verified


def test_replay_with_nothing_compared_does_not_pass():
    report = replay("s", [make_exchange(1, "POST", "/x")], "http://127.0.0.1:1")
    assert report.compared == 0 and not report.ok and report.exit_code == 1
    assert any("nothing was verified" in w for w in report.warnings)
