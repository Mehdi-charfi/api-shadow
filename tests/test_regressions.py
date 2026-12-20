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

from api_shadow.calibrate import NoisyPath, _learn_format, calibrate, merged_mask
from api_shadow.cli import app as cli_app
from api_shadow.diff import (
    WARN,
    DiffOptions,
    Mask,
    diff_body,
    diff_headers,
    diff_json,
    parse_path,
    render_path,
    string_format,
)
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


# --------------------------------------------------------------------------- 12. noise keeps its type


def _noisy_request_id_app(value):
    """GET /orders/1 with a fresh request_id per call; ``value`` overrides it (the new API)."""
    counter = itertools.count()

    async def order(request):
        rid = f"6f1c2a9e-1b2c-4d5e-8f90-{next(counter):012d}" if value == "uuid" else value
        body = {"id": 1, "total": 10}
        if value != "omit":
            body["request_id"] = rid
        return JSONResponse(body)

    return Starlette(routes=[Route("/orders/{oid}", order)])


def _calibrated_request_id_mask():
    recorded = [make_exchange(1, "GET", "/orders/1", 200,
                              {"id": 1, "total": 10, "request_id": "6f1c2a9e-1b2c-4d5e-8f90-aaaaaaaaaaaa"})]
    with serve(_noisy_request_id_app("uuid")) as url:
        result = calibrate("s", recorded, url)
    return recorded, merged_mask({"paths": []}, result)


def test_calibrated_noise_records_types():
    _, mask = _calibrated_request_id_mask()
    (entry,) = [e for e in mask["paths"] if e["path"] == "$.request_id"]
    assert entry["types"] == ["str"]
    assert entry["format"] == "uuid-lower"


@pytest.mark.parametrize(
    ("new_value", "kind"),
    [(None, "type_changed"), (42, "type_changed"), ({"v": 1}, "type_changed"), ("omit", "missing_key")],
)
def test_noisy_field_changing_type_fails_replay(new_value, kind):
    """request_id is noise (a new UUID every call), but UUID -> null is a contract change."""
    recorded, mask = _calibrated_request_id_mask()
    with serve(_noisy_request_id_app("uuid")) as url:
        assert replay("s", recorded, url, None, mask).ok  # still a UUID: noise, passes
    with serve(_noisy_request_id_app(new_value)) as url:
        report = replay("s", recorded, url, None, mask)
    assert report.failed == 1 and report.exit_code == 1
    findings = [f for r in report.results for f in r.findings]
    assert [(f.path, f.kind) for f in findings] == [("$.request_id", kind)]


def test_noise_learned_as_nullable_may_be_null():
    mask = Mask.from_data({"paths": [{"path": "$.rid", "source": "calibrate", "types": ["null", "str"]}]})
    assert diff_json({"rid": "a"}, {"rid": None}, DiffOptions(mask=mask)) == []
    (f,) = diff_json({"rid": "a"}, {"rid": 7}, DiffOptions(mask=mask))
    assert (f.path, f.kind) == ("$.rid", "type_changed")


def test_old_calibrated_mask_without_types_checks_recorded_type():
    mask = Mask.from_data({"paths": [{"path": "$.rid", "source": "calibrate"}]})
    assert diff_json({"rid": "a"}, {"rid": "b"}, DiffOptions(mask=mask)) == []
    assert [f.kind for f in diff_json({"rid": "a"}, {"rid": None}, DiffOptions(mask=mask))] == ["type_changed"]


def test_types_any_and_manual_ignore_accept_type_changes():
    for entry in ({"path": "$.rid", "source": "calibrate", "types": "any"}, {"path": "$.rid", "source": "manual"}):
        mask = Mask.from_data({"paths": [entry]})
        assert diff_json({"rid": "a"}, {"rid": None}, DiffOptions(mask=mask)) == []


def test_noise_int_and_float_are_one_type():
    mask = Mask.from_data({"paths": [{"path": "$.n", "source": "calibrate", "types": ["number"]}]})
    assert diff_json({"n": 1}, {"n": 2.5}, DiffOptions(mask=mask)) == []


def _calibrated(**paths):
    """A mask of calibrated entries: path -> learned types."""
    return Mask.from_data({"paths": [{"path": p, "source": "calibrate", "types": t} for p, t in paths.items()]})


def test_unordered_array_noise_changing_type_fails():
    mask = _calibrated(**{"$.items[*].rid": ["str"]})
    opts = DiffOptions.build(mask=mask, unordered=["$.items"])
    e = {"items": [{"id": 1, "rid": "a"}, {"id": 2, "rid": "b"}]}
    assert diff_json(e, {"items": [{"id": 2, "rid": "x"}, {"id": 1, "rid": "y"}]}, opts) == []
    (f,) = diff_json(e, {"items": [{"id": 2, "rid": None}, {"id": 1, "rid": "y"}]}, opts)
    assert (f.path, f.kind, f.actual) == ("$.items[*].rid", "type_changed", "null")
    (f,) = diff_json(e, {"items": [{"id": 2}, {"id": 1, "rid": "y"}]}, opts)
    assert (f.path, f.kind) == ("$.items[*].rid", "missing_key")


def test_unordered_array_noise_learned_nullable_and_float_tolerance():
    mask = _calibrated(**{"$.items[*].rid": ["null", "str"]})
    opts = DiffOptions.build(mask=mask, unordered=["$.items"], float_tolerance=0.01)
    e = {"items": [{"p": 1.0, "rid": "a"}]}
    assert diff_json(e, {"items": [{"p": 1.001, "rid": None}]}, opts) != []  # only the tolerance warning
    assert all(f.severity == WARN for f in diff_json(e, {"items": [{"p": 1.001, "rid": None}]}, opts))
    (f,) = diff_json(e, {"items": [{"p": 1.0, "rid": 5}]}, opts)
    assert f.kind == "type_changed"


def test_noisy_header_that_disappears_fails():
    mask = _calibrated(**{"header:x-request-id": ["str"]})
    opts = DiffOptions(mask=mask, strict_headers=True)
    e = {"content-type": "application/json", "x-request-id": "abc"}
    assert diff_headers(e, {"content-type": "application/json", "x-request-id": "xyz"}, opts) == []
    (f,) = diff_headers(e, {"content-type": "application/json"}, opts)
    assert (f.path, f.kind) == ("header:x-request-id", "header_missing")


def test_noisy_header_learned_optional_and_manual_ignore_accept_absence():
    e, a = {"x-request-id": "abc"}, {}
    for mask in (_calibrated(**{"header:x-request-id": ["missing", "str"]}), Mask.of(["header:x-request-id"])):
        assert diff_headers(e, a, DiffOptions(mask=mask, strict_headers=True)) == []


def test_noisy_meaningful_header_and_cookie_presence():
    mask = _calibrated(**{"header:location": ["str"], "cookie:sid": ["str"]})
    opts = DiffOptions(mask=mask)
    e = {"location": "/a/1", "set-cookie": "sid=1; Path=/"}
    assert diff_headers(e, {"location": "/a/2", "set-cookie": "sid=2; Path=/x"}, opts) == []
    findings = diff_headers(e, {}, opts)
    assert sorted((f.path, f.kind) for f in findings) == [("cookie:sid", "cookie_missing"), ("header:location", "header_missing")]


def test_calibration_learns_header_presence_and_replay_flags_a_dropped_header():
    counter = itertools.count()

    def app(send_header):
        async def health(request):
            headers = {"x-request-id": f"r{next(counter)}"} if send_header else {}
            return JSONResponse({"ok": True}, headers=headers)

        return Starlette(routes=[Route("/health", health)])

    recorded = [make_exchange(1, "GET", "/health", 200, {"ok": True},
                              headers={"content-type": "application/json", "x-request-id": "r-old"})]
    with serve(app(True)) as url:
        mask = merged_mask({"paths": []}, calibrate("s", recorded, url))
    (entry,) = [e for e in mask["paths"] if e["path"] == "header:x-request-id"]
    assert entry["types"] == ["str"]
    cfg = ReplayConfig(strict_headers=True)
    with serve(app(True)) as url:
        assert replay("s", recorded, url, cfg, mask).ok
    with serve(app(False)) as url:
        report = replay("s", recorded, url, cfg, mask)
    assert [(f.path, f.kind) for r in report.results for f in r.findings] == [("header:x-request-id", "header_missing")]


# --------------------------------------------------------------------------- 13. noise keeps its format


def test_string_format_classes():
    assert string_format("2026-01-01T10:00:00+00:00") == "datetime-offset"
    assert string_format("2026-01-01T10:00:00.123456Z") == "datetime-z"
    assert string_format("2026-01-01T10:00:00.123") == "datetime-naive"
    assert string_format("6f1c2a9e-1b2c-4d5e-8f90-aaaaaaaaaaaa") == "uuid-lower"
    assert string_format("6F1C2A9E-1B2C-4D5E-8F90-AAAAAAAAAAAA") == "uuid-upper"
    assert string_format("12.50") == "decimal-2"
    assert string_format("12") == "decimal-0"
    assert string_format("hello") is None
    assert string_format(12.5) is None


def _formatted(fmt, types=("str",)):
    entry = {"path": "$.v", "source": "calibrate", "types": list(types), "format": fmt}
    return Mask.from_data({"paths": [entry]})


@pytest.mark.parametrize(
    ("fmt", "recorded", "same_format", "changed_format"),
    [
        ("datetime-offset", "2026-01-01T10:00:00+00:00",
         "2026-01-02T11:00:00+00:00", "2026-01-02T11:00:00Z"),
        ("datetime-offset", "2026-01-01T10:00:00+00:00",
         "2026-01-02T11:00:00.123456+05:00", "2026-01-02T11:00:00Z"),
        ("uuid-lower", "6f1c2a9e-1b2c-4d5e-8f90-aaaaaaaaaaaa",
         "6f1c2a9e-1b2c-4d5e-8f90-bbbbbbbbbbbb", "6F1C2A9E-1B2C-4D5E-8F90-BBBBBBBBBBBB"),
        ("decimal-2", "12.50", "99.99", "99.9"),
        ("decimal-2", "12.50", "0.01", "not-a-number"),
    ],
)
def test_noisy_string_keeps_its_format(fmt, recorded, same_format, changed_format):
    opts = DiffOptions(mask=_formatted(fmt))
    assert diff_json({"v": recorded}, {"v": same_format}, opts) == []
    (f,) = diff_json({"v": recorded}, {"v": changed_format}, opts)
    assert (f.path, f.kind) == ("$.v", "format_changed")


def test_format_check_respects_any_manual_and_old_masks():
    changed = ({"v": "2026-01-01T10:00:00+00:00"}, {"v": "2026-01-01T10:00:00Z"})
    for entry in (
        {"path": "$.v", "source": "calibrate", "types": "any", "format": "datetime-offset"},
        {"path": "$.v", "source": "manual", "format": "datetime-offset"},
        {"path": "$.v", "source": "calibrate", "types": ["str"]},  # old mask: no format
    ):
        mask = Mask.from_data({"paths": [entry]})
        assert diff_json(*changed, DiffOptions(mask=mask)) == []


def test_format_check_still_allows_learned_null():
    opts = DiffOptions(mask=_formatted("uuid-lower", types=("null", "str")))
    recorded = {"v": "6f1c2a9e-1b2c-4d5e-8f90-aaaaaaaaaaaa"}
    assert diff_json(recorded, {"v": None}, opts) == []
    (f,) = diff_json(recorded, {"v": "6F1C2A9E-1B2C-4D5E-8F90-AAAAAAAAAAAA"}, opts)
    assert f.kind == "format_changed"


def test_unordered_array_noise_keeps_its_format():
    entry = {"path": "$.items[*].rid", "source": "calibrate", "types": ["str"], "format": "uuid-lower"}
    opts = DiffOptions.build(mask=Mask.from_data({"paths": [entry]}), unordered=["$.items"])
    e = {"items": [{"id": 1, "rid": "6f1c2a9e-1b2c-4d5e-8f90-aaaaaaaaaaaa"}]}
    same = {"items": [{"id": 1, "rid": "6f1c2a9e-1b2c-4d5e-8f90-bbbbbbbbbbbb"}]}
    changed = {"items": [{"id": 1, "rid": "6F1C2A9E-1B2C-4D5E-8F90-BBBBBBBBBBBB"}]}
    assert diff_json(e, same, opts) == []
    (f,) = diff_json(e, changed, opts)
    assert (f.path, f.kind) == ("$.items[*].rid", "format_changed")


def _timestamp_app(style):
    counter = itertools.count()

    async def order(request):
        stamp = f"2026-01-01T10:00:{next(counter):02d}{style}"
        return JSONResponse({"id": 1, "created_at": stamp})

    return Starlette(routes=[Route("/orders/{oid}", order)])


def test_calibration_learns_format_when_runs_agree():
    recorded = [make_exchange(1, "GET", "/orders/1", 200,
                              {"id": 1, "created_at": "2026-01-01T09:00:00+00:00"})]
    with serve(_timestamp_app("+00:00")) as url:
        mask = merged_mask({"paths": []}, calibrate("s", recorded, url))
    (entry,) = [e for e in mask["paths"] if e["path"] == "$.created_at"]
    assert entry["format"] == "datetime-offset"
    with serve(_timestamp_app("+00:00")) as url:
        assert replay("s", recorded, url, None, mask).ok
    with serve(_timestamp_app("Z")) as url:
        report = replay("s", recorded, url, None, mask)
    assert [(f.path, f.kind) for r in report.results for f in r.findings] == [
        ("$.created_at", "format_changed")
    ]


def test_calibration_learns_no_format_when_runs_disagree():
    counter = itertools.count()
    styles = itertools.cycle(["+00:00", "Z"])

    async def order(request):
        stamp = f"2026-01-01T10:00:{next(counter):02d}{next(styles)}"
        return JSONResponse({"id": 1, "created_at": stamp})

    recorded = [make_exchange(1, "GET", "/orders/1", 200,
                              {"id": 1, "created_at": "2026-01-01T09:00:00+00:00"})]
    app = Starlette(routes=[Route("/orders/{oid}", order)])
    with serve(app) as url:
        mask = merged_mask({"paths": []}, calibrate("s", recorded, url))
    (entry,) = [e for e in mask["paths"] if e["path"] == "$.created_at"]
    assert "format" not in entry
    with serve(_timestamp_app("Z")) as url:
        assert replay("s", recorded, url, None, mask).ok


def test_calibration_format_needs_a_string_in_each_run():
    noisy = NoisyPath(path="$.items[*].created_at", scope="*")
    run1 = {"body": {"encoding": "json", "data": {"items": [
        {"created_at": "2026-01-01T10:00:00+00:00"},
        {"created_at": "2026-01-01T10:00:01+00:00"},
    ]}}}
    run2 = {"body": {"encoding": "json", "data": {"items": []}}}
    _learn_format(noisy, [run1, run2])
    assert noisy.learned_format is None
    run2["body"]["data"]["items"] = [{"created_at": "2026-01-01T10:00:02.500+00:00"}]
    _learn_format(noisy, [run1, run2])
    assert noisy.learned_format == "datetime-offset"


def test_calibration_decimal_format_needs_padding_evidence():
    def runs(values):
        return [{"body": {"encoding": "json", "data": {"price": v}}} for v in values]

    noisy = NoisyPath(path="$.price", scope="*")
    _learn_format(noisy, runs(["12.51", "99.99"]))
    assert noisy.learned_format is None

    noisy = NoisyPath(path="$.price", scope="*")
    _learn_format(noisy, runs(["12.50", "99.99"]))
    assert noisy.learned_format == "decimal-2"

    noisy = NoisyPath(path="$.price", scope="*")
    _learn_format(noisy, runs(["12", "99"]))
    assert noisy.learned_format is None

    noisy = NoisyPath(path="$.price", scope="*")
    _learn_format(noisy, runs(["12.0", "99.5"]))  # Python's str(float): not padded
    assert noisy.learned_format is None
