"""M6: MCP tools, called directly and through the SDK server."""

from __future__ import annotations

import asyncio
import json

import pytest

from api_shadow.mcp_server import (
    RULES,
    ToolContext,
    build_server,
    tool_get_exchange_diff,
    tool_list_sessions,
    tool_run_replay,
)
from api_shadow.replay import ReplayConfig

from .apps import make_shop
from .conftest import make_exchange, serve

PRODUCT_V1 = {"sku": "A1", "name": "Anvil", "price": 12.5, "launched_at": "2026-01-01T09:00:00+00:00", "tags": ["iron", "heavy"]}


@pytest.fixture
def ctx(store):
    store.append("shop", make_exchange(1, "GET", "/products/A1", 200, PRODUCT_V1))
    store.append("shop", make_exchange(2, "GET", "/customers/7", 200, {"id": 7, "name": "Wile", "nickname": None}))
    store.append("shop", make_exchange(3, "POST", "/orders", 201, {"id": 1}, req_body={"sku": "A1"}))
    store.save_mask("shop", {"version": 1, "calibrated_at": "2026-12-11T10:00:00Z", "paths": []})
    return ToolContext(str(store.root))


def test_list_sessions(ctx):
    data = tool_list_sessions(ctx)
    assert data["sessions"] == [{"name": "shop", "exchanges": 3, "calibrated": True, "noise_paths": 0}]


def test_run_replay_against_buggy_candidate(ctx, tmp_path):
    with serve(make_shop(2, tmp_path / "state.json")) as url:
        data = tool_run_replay(ctx, "shop", url)
    assert data["ok"] is False
    assert data["summary"]["failed"] == 2 and data["summary"]["skipped"] == 1
    paths = {f["path"] for fail in data["failures"] for f in fail["findings"]}
    assert {"$.price", "$.launched_at", "$.nickname"} <= paths
    assert "Fix the candidate" in data["next_step"]
    json.dumps(data)  # must be serializable


def test_run_replay_passes_on_good_candidate(ctx, tmp_path):
    with serve(make_shop(1, tmp_path / "state.json")) as url:
        data = tool_run_replay(ctx, "shop", url, only="/products/*, /customers/*")
    assert data["ok"] is True and data["summary"]["passed"] == 2
    assert "verified" in data["next_step"]


def test_run_replay_with_skips_does_not_claim_verified(ctx, tmp_path):
    with serve(make_shop(1, tmp_path / "state.json")) as url:
        data = tool_run_replay(ctx, "shop", url, only="/products/*, /customers/*", exclude="/customers/*")
    assert data["ok"] is True and data["summary"]["skipped"] == 1
    assert "not verified" in data["next_step"] and "migration is verified" not in data["next_step"]


def test_run_replay_exclude_reports_skipped(ctx, tmp_path):
    with serve(make_shop(2, tmp_path / "state.json")) as url:
        data = tool_run_replay(ctx, "shop", url, only="/products/*, /customers/*", exclude="/customers/*")
    assert data["summary"]["failed"] == 1 and data["summary"]["skipped"] == 1
    assert data["summary"]["passed"] == 0
    assert data["skipped_by_reason"] == {"excluded by --exclude '/customers/*'": 1}


def test_run_replay_limits_failures_to_20(store, tmp_path):
    for i in range(1, 31):
        store.append("many", make_exchange(i, "GET", "/customers/7", 200, {"id": 7, "name": "X", "nickname": None}))
    ctx = ToolContext(str(store.root))
    with serve(make_shop(1, tmp_path / "s.json")) as url:
        data = tool_run_replay(ctx, "many", url)
    assert len(data["failures"]) == 20 and data["failures_truncated"] == 10


def test_run_replay_errors_are_data(ctx):
    assert "not found" in tool_run_replay(ctx, "nope", "http://localhost:1")["error"]
    assert "non-local" in tool_run_replay(ctx, "shop", "https://example.com")["error"]


def test_get_exchange_diff_uses_last_replay(ctx, tmp_path):
    with serve(make_shop(2, tmp_path / "state.json")) as url:
        tool_run_replay(ctx, "shop", url)
    data = tool_get_exchange_diff(ctx, "shop", "ex_000001")
    assert data["request"]["path"] == "/products/A1"
    assert data["recorded_response"]["body"]["data"]["price"] == 12.5
    assert data["actual_response"]["body"]["data"]["price"] == "12.50"
    assert any(f["path"] == "$.price" and f["kind"] == "type_changed" for f in data["findings"])
    assert data["reproduce"].startswith("curl -i -X GET '$CANDIDATE/products/A1'")


def test_get_exchange_diff_live(ctx, tmp_path):
    with serve(make_shop(2, tmp_path / "state.json")) as url:
        data = tool_get_exchange_diff(ctx, "shop", "ex_000002", url)
    assert data["outcome"] == "failed"
    assert data["findings"][0]["path"] == "$.nickname"


def test_get_exchange_diff_without_any_replay(ctx):
    data = tool_get_exchange_diff(ctx, "shop", "ex_000001")
    assert "call run_replay first" in data["note"]
    assert "error" in tool_get_exchange_diff(ctx, "shop", "ex_999999")


def test_unsafe_respects_server_config(ctx, tmp_path):
    with serve(make_shop(1, tmp_path / "state.json")) as url:
        assert tool_get_exchange_diff(ctx, "shop", "ex_000003", url)["skipped"]
        ctx.config = ReplayConfig(allow_unsafe=True)
        assert tool_get_exchange_diff(ctx, "shop", "ex_000003", url)["outcome"] == "passed"


def test_server_registers_tools_with_rules(ctx):
    server = build_server(ctx)
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {"list_sessions", "run_replay", "get_exchange_diff"}
    for tool in tools:
        assert RULES in tool.description
    tool = by_name["run_replay"]
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    assert set(schema["required"]) == {"session", "candidate_url"}
    assert "exclude" in schema["properties"]


def test_server_call_tool_roundtrip(ctx):
    server = build_server(ctx)
    result = asyncio.run(server.call_tool("list_sessions", {}))
    text = json.dumps(result.model_dump() if hasattr(result, "model_dump") else result, default=str)
    assert "shop" in text


def test_mcp_replay_uses_configured_float_tolerance(store, tmp_path):
    expected = {**PRODUCT_V1, "price": 12.50000001}
    store.append("float", make_exchange(1, "GET", "/products/A1", 200, expected))
    ctx = ToolContext(str(store.root), ReplayConfig(float_tolerance=1e-6))
    with serve(make_shop(1, tmp_path / "state.json")) as url:
        result = tool_run_replay(ctx, "float", url)
    assert result["ok"] is True
    assert result["summary"]["failed"] == 0
