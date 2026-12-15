#!/usr/bin/env bash
# Run from the repository root: bash examples/fastify-v4-v5/demo.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
ROOT="$(cd ../.. && pwd)"

V4_PORT=${V4_PORT:-4000}
V5_PORT=${V5_PORT:-4001}
PROXY_PORT=${PROXY_PORT:-8100}
# The recorder appends to a session. Keep earlier runs separate.
SESSION="fastify-$(date +%s)-$$"
export API_SHADOW_ROOT=.api-shadow

if [[ -n "${API_SHADOW_BIN:-}" ]]; then
  if [[ -f "$API_SHADOW_BIN" ]]; then
    shadow=("$API_SHADOW_BIN")
  else
    read -r -a shadow <<< "$API_SHADOW_BIN"
  fi
elif [[ -x "$ROOT/.venv/Scripts/python.exe" ]]; then
  shadow=("$ROOT/.venv/Scripts/python.exe" -m api_shadow)
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  shadow=("$ROOT/.venv/bin/python" -m api_shadow)
elif command -v python3 >/dev/null; then
  shadow=(python3 -m api_shadow)
else
  shadow=(python -m api_shadow)
fi

if [[ ! -d v4/node_modules || ! -d v5/node_modules ]]; then
  echo "Run npm ci in both v4/ and v5/ first." >&2
  exit 1
fi

# Give each server its own process group so wrappers such as npx stop too.
set -m
pids=()
cleanup() {
  for pid in "${pids[@]}"; do
    if [[ -f /proc/$pid/winpid ]]; then
      # Git Bash signals do not reliably reach native Windows children.
      MSYS2_ARG_CONV_EXCL='*' taskkill.exe /PID "$(cat /proc/$pid/winpid)" /T /F >/dev/null 2>&1 || true
    else
      kill -- "-$pid" 2>/dev/null || true
    fi
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT

# Probe TCP only: an HTTP readiness check would pollute the recording.
probe() {
  node -e '
    const net = require("node:net");
    const [mode, port] = process.argv.slice(1);
    const deadline = Date.now() + 30000;
    function check() {
      const socket = net.connect(Number(port), "127.0.0.1", () => {
        socket.end();
        if (mode === "free") throw new Error("Port already in use: " + port);
      });
      socket.on("error", (error) => {
        if (error.code !== "ECONNREFUSED") throw error;
        if (mode === "free") return;
        if (Date.now() > deadline) throw new Error("Timed out waiting for port " + port);
        setTimeout(check, 100);
      });
    }
    check();
  ' "$@"
}

start() {
  local port=$1
  shift
  probe free "$port"
  "$@" &
  pids+=("$!")
  probe ready "$port"
}

echo "1. Record requests against Fastify 4 ($SESSION)"
PORT="$V4_PORT" start "$V4_PORT" node v4/app.js
start "$PROXY_PORT" "${shadow[@]}" record --target "http://127.0.0.1:$V4_PORT" \
  --port "$PROXY_PORT" --session "$SESSION" --quiet
node traffic.js "http://127.0.0.1:$PROXY_PORT"

echo "2. Calibrate against Fastify 4"
"${shadow[@]}" calibrate --baseline "http://127.0.0.1:$V4_PORT" --session "$SESSION"

echo "3. Replay against Fastify 5"
PORT="$V5_PORT" start "$V5_PORT" node v5/app.js
report=".api-shadow/$SESSION.json"
code=0
"${shadow[@]}" replay --candidate "http://127.0.0.1:$V5_PORT" \
  --session "$SESSION" --json > "$report" || code=$?

# Exit 1 alone could mean a different request failed.
node -e '
  const assert = require("node:assert/strict");
  const report = require("./" + process.argv[1]);
  for (const failure of report.failures) {
    console.log(failure.method, failure.path);
    for (const { path, kind, expected, actual } of failure.findings || []) {
      console.log(" ", path, kind, JSON.stringify(expected), "->", JSON.stringify(actual) ?? "<missing>");
    }
  }
  console.log(report.summary_line);
  assert.equal(process.argv[2], "1", "Expected replay to detect a migration difference");
  assert.equal(report.summary.total, 4);
  assert.equal(report.summary.passed, 3);
  assert.equal(report.summary.failed, 1);

  const [change] = report.failures;
  assert.equal(change.path, "/products/books;sort=price");
  assert.deepEqual(change.status, { expected: 200, actual: 200 });
  const fields = Object.fromEntries(change.findings.map(f => [f.path, f]));
  assert.equal(change.findings.length, 2);
  assert.equal(fields["$.category"].expected, "books");
  assert.equal(fields["$.category"].actual, "books;sort=price");
  assert.equal(fields["$.query.sort"].expected, "price");
  assert.equal(fields["$.query.sort"].kind, "missing_key");
  console.log("Detected the expected semicolon delimiter change.");
' "$report" "$code"
