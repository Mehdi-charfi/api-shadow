"""``api-shadow setup``: register the MCP server with coding agents, per project.

Writes (or merges into) the project-level MCP config of each client:

* Claude Code  -> ``.mcp.json``                 (``mcpServers``)
* Cursor       -> ``.cursor/mcp.json``          (``mcpServers``)
* Antigravity  -> ``.agents/mcp_config.json``   (``mcpServers``)

Existing servers and settings in those files are preserved. Running it twice changes nothing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVER_NAME = "api-shadow"


@dataclass(frozen=True)
class Client:
    key: str
    label: str
    relpath: str
    stdio_type: bool  # Claude Code accepts an explicit "type": "stdio"


CLIENTS: dict[str, Client] = {
    "claude": Client("claude", "Claude Code", ".mcp.json", True),
    "cursor": Client("cursor", "Cursor", ".cursor/mcp.json", False),
    "antigravity": Client("antigravity", "Antigravity", ".agents/mcp_config.json", False),
}


class SetupError(Exception):
    pass


@dataclass
class Change:
    client: str
    path: Path
    status: str  # created | updated | unchanged
    entry: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"client": self.client, "path": str(self.path), "status": self.status, "entry": self.entry}


# Set by the npm launcher (npm/api-shadow-cli/bin/api-shadow.js) to "api-shadow-cli@<version>".
NPM_ENV = "API_SHADOW_NPM"
_NPM_SPEC = re.compile(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*@\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")


def server_command() -> tuple[str, list[str]]:
    """The command that starts api-shadow.

    Started from the npm package: ``npx -y api-shadow-cli@<version>``, pinned to the running
    version (the npx cache path it runs from is temporary). Otherwise the console script if
    it is on PATH, else ``python -m api_shadow``.
    """
    spec = os.environ.get(NPM_ENV, "")
    if _NPM_SPEC.match(spec):
        if sys.platform == "win32":  # MCP clients on Windows cannot spawn npx.cmd directly
            return "cmd", ["/c", "npx", "-y", spec]
        return "npx", ["-y", spec]
    exe = shutil.which("api-shadow")
    if exe:
        return "api-shadow", []
    return sys.executable, ["-m", "api_shadow"]


def server_args(root: Path, *, allow_unsafe: bool, reset_cmd: str | None, reset_each: bool,
                headers: Sequence[str]) -> list[str]:
    args = ["--root", str(root), "mcp"]
    if allow_unsafe:
        args.append("--allow-unsafe")
    if reset_cmd:
        args += ["--reset-cmd", reset_cmd]
    if reset_each:
        args.append("--reset-each")
    for h in headers:
        args += ["--header", h]
    return args


def build_entry(client: Client, command: str, args: list[str]) -> dict[str, Any]:
    entry: dict[str, Any] = {"command": command, "args": args}
    if client.stdio_type:
        entry = {"type": "stdio", **entry}
    return entry


def apply(
    project: Path,
    clients: Sequence[str],
    *,
    root: Path,
    allow_unsafe: bool = False,
    reset_cmd: str | None = None,
    reset_each: bool = False,
    headers: Sequence[str] = (),
    dry_run: bool = False,
) -> list[Change]:
    unknown = [c for c in clients if c not in CLIENTS]
    if unknown:
        raise SetupError(f"unknown client(s): {', '.join(unknown)} (choose from {', '.join(CLIENTS)})")
    command, prefix = server_command()
    args = prefix + server_args(root.resolve(), allow_unsafe=allow_unsafe, reset_cmd=reset_cmd,
                                reset_each=reset_each, headers=headers)
    changes = []
    for key in clients:
        client = CLIENTS[key]
        path = project / client.relpath
        entry = build_entry(client, command, args)
        config: dict[str, Any] = {}
        if path.exists():
            try:
                config = json.loads(path.read_text(encoding="utf-8") or "{}")
            except ValueError as exc:
                raise SetupError(f"{path} is not valid JSON ({exc}); fix or remove it first") from exc
            if not isinstance(config, dict):
                raise SetupError(f"{path}: expected a JSON object")
        servers = config.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise SetupError(f"{path}: 'mcpServers' must be an object")
        if servers.get(SERVER_NAME) == entry:
            changes.append(Change(client.label, path, "unchanged", entry))
            continue
        status = "updated" if path.exists() else "created"
        servers[SERVER_NAME] = entry
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        changes.append(Change(client.label, path, status, entry))
    return changes
