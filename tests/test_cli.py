"""CLI behaviour: exit codes, --json output, ignore/show commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from api_shadow.cli import app, display_path

from .apps import make_shop, write_reset_script
from .conftest import make_exchange, serve

runner = CliRunner()

PRODUCT_V1 = {"sku": "A1", "name": "Anvil", "price": 12.5, "launched_at": "2026-01-01T09:00:00+00:00", "tags": ["iron", "heavy"]}


@pytest.fixture
def root(store):
    store.append("shop", make_exchange(1, "GET", "/products/A1", 200, PRODUCT_V1))
    store.append("shop", make_exchange(2, "GET", "/customers/7", 200, {"id": 7, "name": "Wile", "nickname": None}))
    store.append("shop", make_exchange(3, "POST", "/orders", 201, {"id": 1}, req_body={"sku": "A1", "qty": "2"}))
    return str(store.root)


def run(root, *args):
    return runner.invoke(app, ["--root", root, *args])


def test_replay_exit_1_and_json(root, tmp_path):
    with serve(make_shop(2, tmp_path / "s.json")) as url:
        result = run(root, "replay", "--candidate", url, "--session", "shop", "--json")
    assert result.exit_code == 1, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["failed"] == 2 and data["summary"]["skipped"] == 1
    assert data["exit_code"] == 1


def test_replay_exit_0_on_match(root, tmp_path):
    with serve(make_shop(1, tmp_path / "s.json")) as url:
        result = run(root, "replay", "-c", url, "-s", "shop")
    assert result.exit_code == 0, result.output
    assert "2 passed · 0 failed · 1 skipped" in result.stdout
    assert "SKIPPED 1: unsafe method; use --allow-unsafe with --reset-cmd" in result.stdout


def test_replay_exclude_counts_as_skipped(root, tmp_path):
    with serve(make_shop(2, tmp_path / "s.json")) as url:
        result = run(root, "replay", "-c", url, "-s", "shop", "--json", "--exclude", "/customers/*")
    assert result.exit_code == 1, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["failed"] == 1 and data["summary"]["skipped"] == 2
    assert data["skipped_by_reason"]["excluded by --exclude '/customers/*'"] == 1


def test_replay_exclude_repeatable_and_combined_with_only(root, tmp_path):
    with serve(make_shop(2, tmp_path / "s.json")) as url:
        result = run(root, "replay", "-c", url, "-s", "shop", "--only", "/products/*",
                     "--only", "/customers/*", "--exclude", "/products/*", "--exclude", "GET /customers/*")
    assert result.exit_code == 1, result.output  # nothing compared is not a pass
    assert "0 passed · 0 failed · 2 skipped" in result.stdout
    assert "SKIPPED 1: excluded by --exclude '/products/*'" in result.stdout
    assert "SKIPPED 1: excluded by --exclude 'GET /customers/*'" in result.stdout


def test_replay_text_output_lists_findings(root, tmp_path):
    with serve(make_shop(2, tmp_path / "s.json")) as url:
        result = run(root, "replay", "-c", url, "-s", "shop")
    out = result.stdout
    assert "GET /products/A1  (ex_000001)" in out
    assert "$.price" in out and "type_changed" in out
    assert "$.nickname" in out


def test_replay_refuses_remote(root):
    result = run(root, "replay", "-c", "https://example.com", "-s", "shop", "--json")
    assert result.exit_code == 2
    assert "non-local" in json.loads(result.stdout)["error"]


def test_replay_missing_session_is_exit_2(root):
    result = run(root, "replay", "-c", "http://localhost:1", "-s", "ghost")
    assert result.exit_code == 2
    assert "not found" in result.output


def test_replay_unreachable_candidate_is_exit_2(root):
    result = run(root, "replay", "-c", "http://127.0.0.1:1", "-s", "shop")
    assert result.exit_code == 2
    assert "cannot connect" in result.output


def test_strict_turns_warnings_into_failures(store, tmp_path):
    store.append("w", make_exchange(1, "GET", "/customers/7", 200, {"id": 7, "name": "Wile"}))
    with serve(make_shop(1, tmp_path / "s.json")) as url:
        lax = run(str(store.root), "replay", "-c", url, "-s", "w")
        strict = run(str(store.root), "replay", "-c", url, "-s", "w", "--strict")
    assert lax.exit_code == 0 and "1 warnings" in lax.stdout
    assert strict.exit_code == 1


def test_calibrate_command_writes_mask(root, tmp_path):
    state = tmp_path / "s.json"
    reset = write_reset_script(state)
    with serve(make_shop(1, state)) as url:
        result = run(root, "calibrate", "-b", url, "-s", "shop", "--reset-cmd", reset, "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["calibrated_exchanges"] == 2
    assert any(e["path"] == "header:x-request-id" for e in data["noisy_paths"])
    assert run(root, "show", "--json").exit_code == 0
    sessions = json.loads(run(root, "show", "--json").stdout)["sessions"]
    assert sessions[0]["calibrated"] is True


def test_ignore_add_scope_and_remove(root):
    result = run(root, "ignore", "-s", "shop", "--path", "$.items[3].updated_at", "--path", "Header:ETag", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["paths"] == ["$.items[*].updated_at", "header:etag"]
    scoped = run(root, "ignore", "-s", "shop", "--path", "$.id", "--route", "post /orders", "--json")
    assert json.loads(scoped.stdout)["scope"] == "POST /orders"
    again = run(root, "ignore", "-s", "shop", "--path", "header:etag", "--json")
    assert json.loads(again.stdout)["paths"] == []  # idempotent
    removed = run(root, "ignore", "-s", "shop", "--path", "header:etag", "--remove", "--json")
    assert json.loads(removed.stdout)["paths"] == ["header:etag"]


def test_ignore_makes_replay_pass(root, tmp_path):
    run(root, "ignore", "-s", "shop", "--path", "$.price", "--path", "$.launched_at", "--path", "$.nickname")
    with serve(make_shop(2, tmp_path / "s.json")) as url:
        result = run(root, "replay", "-c", url, "-s", "shop")
    assert result.exit_code == 0, result.stdout


def test_ignore_rejects_status_and_bad_paths(root):
    assert run(root, "ignore", "-s", "shop", "--path", "status").exit_code == 2
    assert run(root, "ignore", "-s", "shop", "--path", "items.x").exit_code == 2
    assert run(root, "ignore", "-s", "ghost", "--path", "$.x").exit_code == 2


def test_show_list_and_exchange(root):
    listing = run(root, "show", "-s", "shop", "--json")
    data = json.loads(listing.stdout)
    assert [e["id"] for e in data["exchanges"]] == ["ex_000001", "ex_000002", "ex_000003"]
    one = json.loads(run(root, "show", "-s", "shop", "-e", "ex_000003", "--json").stdout)
    assert one["request"]["body"]["data"] == {"sku": "A1", "qty": "2"}
    assert run(root, "show", "-s", "shop", "-e", "ex_9").exit_code == 2
    text = run(root, "show", "-s", "shop")
    assert "/customers/7" in text.stdout


def test_show_without_sessions(tmp_path):
    result = run(str(tmp_path / "empty"), "show")
    assert result.exit_code == 0 and "No sessions yet" in result.stdout


def test_show_exchange_redacts_secrets_by_default_and_respects_no_redact(store):
    ex = make_exchange(
        1,
        "POST",
        "/login",
        200,
        {"ok": True},
        headers={
            "content-type": "application/json",
            "x-response-id": "resp-42",
            "set-cookie": ["sid=resp-cookie-secret; Path=/; HttpOnly", "csrf=csrf-secret"],
            "x-api-key": "resp-api-secret",
        },
    )
    ex["request"]["headers"] = {
        "content-type": "application/json",
        "x-trace-id": "trace-99",
        "authorization": "Bearer req-auth-secret",
        "proxy-authorization": "Basic proxy-secret",
        "cookie": "sid=req-cookie-secret; theme=dark",
        "x-api-key": "req-api-secret",
    }
    store.append("secrets", ex)
    session_file = store.session_path("secrets")
    original_disk = session_file.read_text(encoding="utf-8")

    secrets = (
        "req-auth-secret",
        "proxy-secret",
        "req-cookie-secret",
        "req-api-secret",
        "resp-cookie-secret",
        "csrf-secret",
        "resp-api-secret",
    )

    # 1. Default terminal output is redacted
    term_default = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001")
    assert term_default.exit_code == 0, term_default.output
    for s in secrets:
        assert s not in term_default.stdout
    assert "[REDACTED]" in term_default.stdout
    assert "sid=[REDACTED]; theme=[REDACTED]" in term_default.stdout
    assert "sid=[REDACTED]; Path=/; HttpOnly" in term_default.stdout
    assert "trace-99" in term_default.stdout
    assert "resp-42" in term_default.stdout

    # 2. Default JSON output is redacted
    json_default = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001", "--json")
    assert json_default.exit_code == 0, json_default.output
    data_default = json.loads(json_default.stdout)
    assert data_default["request"]["headers"] == {
        "content-type": "application/json",
        "x-trace-id": "trace-99",
        "authorization": "[REDACTED]",
        "proxy-authorization": "[REDACTED]",
        "cookie": "sid=[REDACTED]; theme=[REDACTED]",
        "x-api-key": "[REDACTED]",
    }
    assert data_default["response"]["headers"] == {
        "content-type": "application/json",
        "x-response-id": "resp-42",
        "set-cookie": ["sid=[REDACTED]; Path=/; HttpOnly", "csrf=[REDACTED]"],
        "x-api-key": "[REDACTED]",
    }

    # 3. Explicit --redact matches default behaviour for both formats
    term_explicit = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001", "--redact")
    assert term_explicit.exit_code == 0, term_explicit.output
    for s in secrets:
        assert s not in term_explicit.stdout
    assert "sid=[REDACTED]; Path=/; HttpOnly" in term_explicit.stdout

    json_explicit = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001", "--json", "--redact")
    assert json_explicit.exit_code == 0, json_explicit.output
    assert json.loads(json_explicit.stdout) == data_default

    # 4. --no-redact reveals original values for both terminal and JSON output
    term_raw = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001", "--no-redact")
    assert term_raw.exit_code == 0, term_raw.output
    for s in secrets:
        assert s in term_raw.stdout

    json_raw = run(str(store.root), "show", "-s", "secrets", "-e", "ex_000001", "--json", "--no-redact")
    assert json_raw.exit_code == 0, json_raw.output
    data_raw = json.loads(json_raw.stdout)
    assert data_raw["request"]["headers"]["authorization"] == "Bearer req-auth-secret"
    assert data_raw["request"]["headers"]["proxy-authorization"] == "Basic proxy-secret"
    assert data_raw["request"]["headers"]["cookie"] == "sid=req-cookie-secret; theme=dark"
    assert data_raw["request"]["headers"]["x-api-key"] == "req-api-secret"
    assert data_raw["response"]["headers"]["set-cookie"] == [
        "sid=resp-cookie-secret; Path=/; HttpOnly",
        "csrf=csrf-secret",
    ]
    assert data_raw["response"]["headers"]["x-api-key"] == "resp-api-secret"

    # 5. Stored recording on disk remains untouched
    assert session_file.read_text(encoding="utf-8") == original_disk


def test_bad_header_override(root):
    result = run(root, "replay", "-c", "http://localhost:1", "-s", "shop", "--header", "oops")
    assert result.exit_code == 2


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0 and "api-shadow" in result.stdout


def test_display_path_relative_inside_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / ".api-shadow" / "sessions" / "demo.jsonl"
    assert display_path(target) == ".api-shadow/sessions/demo.jsonl"
    assert display_path(Path(".api-shadow/sessions/demo.jsonl")) == ".api-shadow/sessions/demo.jsonl"


def test_display_path_absolute_outside_cwd(tmp_path):
    inside = tmp_path / "project"
    inside.mkdir()
    outside = tmp_path / "elsewhere" / "demo.jsonl"
    assert display_path(outside, cwd=inside) == str(outside.resolve())


def test_record_banner_shows_relative_session_path(tmp_path, monkeypatch):
    """The banner is printed before the proxy binds; a port already in use stops it right after."""
    import socket

    monkeypatch.chdir(tmp_path)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        result = runner.invoke(app, ["record", "--target", "http://127.0.0.1:9", "--session", "demo", "--port", str(port)])
    assert "recording demo" in result.output
    assert ".api-shadow/sessions/demo.jsonl" in result.output
    assert str(tmp_path) not in result.output


def test_calibrate_cli_saves_unordered_arrays(tmp_path):
    """--unordered-arrays on calibrate is stored in the mask, so a later replay inherits it."""
    import json as _json

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from api_shadow.store import Store

    from .conftest import make_exchange, serve

    st = Store.at(tmp_path / ".api-shadow")
    st.ensure()
    st.append("s", make_exchange(1, "GET", "/tags", 200, {"tags": ["a", "b"]}))
    flip = {"n": 0}

    async def tags(_request):
        flip["n"] += 1
        return JSONResponse({"tags": ["a", "b"] if flip["n"] % 2 else ["b", "a"]})

    with serve(Starlette(routes=[Route("/tags", tags)])) as url:
        r = CliRunner().invoke(app, ["--root", str(st.root), "calibrate", "-b", url, "-s", "s", "--unordered-arrays", "$.tags", "--json"])
        assert r.exit_code == 0, r.output
        assert st.load_mask("s")["unordered_arrays"] == ["$.tags"]
        assert not any(p["path"] == "$.tags[*]" for p in st.load_mask("s")["paths"])
        rep = CliRunner().invoke(app, ["--root", str(st.root), "replay", "-c", url, "-s", "s", "--json"])
    assert rep.exit_code == 0, rep.output
    assert _json.loads(rep.stdout)["summary"]["passed"] == 1


@pytest.mark.parametrize("strict,exit_code", [(False, 0), (True, 1)])
def test_replay_float_tolerance_reaches_diff_engine(store, tmp_path, strict, exit_code):
    expected = {**PRODUCT_V1, "price": 12.50000001}
    store.append("float", make_exchange(1, "GET", "/products/A1", 200, expected))
    with serve(make_shop(1, tmp_path / "state.json")) as url:
        args = ["replay", "-s", "float", "-c", url, "--float-tolerance", "1e-6", "--json"]
        result = run(str(store.root), *args, *(["--strict"] if strict else []))
    assert result.exit_code == exit_code, result.output
    report = json.loads(result.stdout)
    assert report["summary"]["failed"] == int(strict)


@pytest.mark.parametrize("command", ["replay", "mcp"])
@pytest.mark.parametrize("tolerance", ["nan", "inf", "-1"])
def test_invalid_tolerance_is_a_usage_error(root, command, tolerance):
    args = ["-s", "shop", "-c", "http://localhost:1"] if command == "replay" else []
    result = run(root, command, *args, "--float-tolerance", tolerance)
    assert result.exit_code == 2
    assert "finite non-negative" in result.output
