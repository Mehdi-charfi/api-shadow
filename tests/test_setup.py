"""api-shadow setup: MCP config for Claude Code, Cursor and Antigravity."""

from __future__ import annotations

import json
import sys

from typer.testing import CliRunner

from api_shadow.cli import app

runner = CliRunner()


def setup(tmp_path, *args):
    return runner.invoke(app, ["setup", "--project", str(tmp_path), "--json", *args])


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_setup_writes_all_three_clients(tmp_path):
    result = setup(tmp_path)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert {c["status"] for c in data["changes"]} == {"created"}
    claude = read(tmp_path / ".mcp.json")["mcpServers"]["api-shadow"]
    cursor = read(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["api-shadow"]
    agy = read(tmp_path / ".agents" / "mcp_config.json")["mcpServers"]["api-shadow"]
    assert claude["type"] == "stdio" and "type" not in cursor and "type" not in agy
    for entry in (claude, cursor, agy):
        args = entry["args"]
        assert args[-1] == "mcp" or "mcp" in args
        assert str((tmp_path / ".api-shadow").resolve()) in args
        assert "--allow-unsafe" not in args and "--reset-cmd" not in args


def test_setup_is_idempotent_and_preserves_other_servers(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    setup(tmp_path, "--client", "claude")
    again = json.loads(setup(tmp_path, "--client", "claude").stdout)
    assert again["changes"][0]["status"] == "unchanged"
    config = read(tmp_path / ".mcp.json")
    assert config["keep"] == 1 and set(config["mcpServers"]) == {"other", "api-shadow"}


def test_setup_safety_options_only_when_asked(tmp_path):
    setup(tmp_path, "--client", "cursor", "--allow-unsafe", "--reset-cmd", "python reset.py", "-H", "authorization: Bearer X")
    args = read(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["api-shadow"]["args"]
    assert args[args.index("--reset-cmd") + 1] == "python reset.py"
    assert "--allow-unsafe" in args and "authorization: Bearer X" in args


def test_setup_dry_run_writes_nothing(tmp_path):
    data = json.loads(setup(tmp_path, "--dry-run").stdout)
    assert data["dry_run"] and len(data["changes"]) == 3
    assert not (tmp_path / ".mcp.json").exists()


def test_setup_refuses_to_clobber_invalid_json(tmp_path):
    (tmp_path / ".mcp.json").write_text("{not json")
    result = setup(tmp_path, "--client", "claude")
    assert result.exit_code == 2
    assert (tmp_path / ".mcp.json").read_text() == "{not json"


def test_setup_unknown_client(tmp_path):
    assert setup(tmp_path, "--client", "notepad").exit_code == 2


def test_generated_command_actually_starts_the_server(tmp_path):
    """The written command line must be runnable: start it and speak MCP to it."""
    import subprocess
    import sys

    setup(tmp_path, "--client", "claude")
    entry = read(tmp_path / ".mcp.json")["mcpServers"]["api-shadow"]
    cmd = [entry["command"], *entry["args"]]
    if cmd[0] == "api-shadow":
        cmd = [sys.executable, "-m", "api_shadow", *cmd[1:]]
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        proc.stdin.write((json.dumps(init) + "\n").encode())
        proc.stdin.flush()
        line = proc.stdout.readline()
    finally:
        proc.kill()
    assert json.loads(line)["result"]["serverInfo"]["name"] == "api-shadow"


def test_setup_from_npm_writes_a_pinned_npx_command(tmp_path, monkeypatch):
    monkeypatch.setenv("API_SHADOW_NPM", "api-shadow-cli@0.5.0")
    assert setup(tmp_path, "--client", "cursor").exit_code == 0
    entry = read(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["api-shadow"]
    if sys.platform == "win32":
        assert entry["command"] == "cmd" and entry["args"][:4] == ["/c", "npx", "-y", "api-shadow-cli@0.5.0"]
    else:
        assert entry["command"] == "npx" and entry["args"][:2] == ["-y", "api-shadow-cli@0.5.0"]
    assert entry["args"][-1] == "mcp"


def test_setup_ignores_a_malformed_npm_spec(tmp_path, monkeypatch):
    monkeypatch.setenv("API_SHADOW_NPM", "api-shadow-cli; rm -rf /")
    assert setup(tmp_path, "--client", "cursor").exit_code == 0
    entry = read(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["api-shadow"]
    assert entry["command"] not in ("npx", "cmd")
