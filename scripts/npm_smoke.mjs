// Smoke test for a packaged api-shadow: `--version`, then an MCP handshake over stdio.
//
//   node scripts/npm_smoke.mjs <command> [args...]
//   node scripts/npm_smoke.mjs node node_modules/api-shadow-cli/bin/api-shadow.js
//
// Exits 1 unless the MCP server answers `initialize` and lists its tools.
import { spawn, spawnSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const [command, ...prefix] = process.argv.slice(2);
if (!command) {
  console.error("usage: node scripts/npm_smoke.mjs <command> [args...]");
  process.exit(2);
}

const version = spawnSync(command, [...prefix, "--version"], { encoding: "utf8" });
if (version.status !== 0 || !/^api-shadow \d+\.\d+\.\d+/.test(version.stdout)) {
  console.error("--version failed:", version.status, version.stdout, version.stderr);
  process.exit(1);
}
console.log(version.stdout.trim());

const root = mkdtempSync(join(tmpdir(), "api-shadow-smoke-"));
const child = spawn(command, [...prefix, "--root", root, "mcp"], { stdio: ["pipe", "pipe", "inherit"] });
const send = (msg) => child.stdin.write(JSON.stringify({ jsonrpc: "2.0", ...msg }) + "\n");

const timer = setTimeout(() => {
  console.error("MCP server did not answer within 60s");
  child.kill();
  process.exit(1);
}, 60_000);

let buffer = "";
child.stdout.on("data", (chunk) => {
  buffer += chunk;
  let newline;
  while ((newline = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, newline).trim();
    buffer = buffer.slice(newline + 1);
    if (!line) continue;
    const msg = JSON.parse(line);
    if (msg.id === 1) {
      send({ method: "notifications/initialized" });
      send({ id: 2, method: "tools/list" });
    } else if (msg.id === 2) {
      const tools = (msg.result?.tools ?? []).map((t) => t.name);
      clearTimeout(timer);
      child.stdin.end();
      if (!tools.includes("run_replay")) {
        console.error("unexpected tools/list answer:", line);
        process.exit(1);
      }
      console.log(`MCP ok: ${tools.length} tools (${tools.join(", ")})`);
      child.kill();
      process.exit(0);
    }
  }
});
child.on("exit", (code) => {
  console.error(`MCP server exited early with code ${code}`);
  process.exit(1);
});

send({
  id: 1,
  method: "initialize",
  params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "smoke", version: "0" } },
});
