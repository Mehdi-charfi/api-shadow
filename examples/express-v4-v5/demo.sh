#!/usr/bin/env bash
# api-shadow demo: Express 4 -> Express 5 migration comparison.
#
# Demonstrates:
# - Path matching differences
# - req.query parsing differences
# - Async error handling differences
#
# Run from repository root:
#   bash examples/express-v4-v5/demo.sh
#
# Without Python, using the npm package (or any api-shadow command):
#   API_SHADOW_BIN="npx -y api-shadow-cli" bash examples/express-v4-v5/demo.sh

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$HERE"

V4_PORT=${V4_PORT:-4000}
V5_PORT=${V5_PORT:-4001}
PROXY_PORT=${PROXY_PORT:-8100}
SESSION=${SESSION:-express-migration}

export API_SHADOW_ROOT="$HERE/.api-shadow"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
step() { printf '\n\033[1;36m$ %s\033[0m\n' "$*"; }

# ---------------------------------------------------------------- api-shadow command

if [ -n "${API_SHADOW_BIN:-}" ] && [ -f "$API_SHADOW_BIN" ]; then
    SHADOW_CMD=("$API_SHADOW_BIN")  # a path to the program, spaces allowed
elif [ -n "${API_SHADOW_BIN:-}" ]; then
    read -r -a SHADOW_CMD <<< "$API_SHADOW_BIN"  # a command line, e.g. "npx -y api-shadow-cli"
else
    if [ -n "${API_SHADOW_PYTHON:-}" ]; then
        SHADOW_PYTHON="$API_SHADOW_PYTHON"
    elif [ -x "$ROOT/.venv/Scripts/python.exe" ]; then
        SHADOW_PYTHON="$ROOT/.venv/Scripts/python.exe"
    elif [ -x "$ROOT/.venv/bin/python" ]; then
        SHADOW_PYTHON="$ROOT/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        SHADOW_PYTHON="$(command -v python3)"
    elif command -v python >/dev/null 2>&1; then
        SHADOW_PYTHON="$(command -v python)"
    else
        echo "api-shadow not found. Set API_SHADOW_BIN=\"npx -y api-shadow-cli\" or install the Python package."
        exit 1
    fi
    SHADOW_CMD=("$SHADOW_PYTHON" -m api_shadow)
fi

shadow() {
    "${SHADOW_CMD[@]}" "$@"
}

# ---------------------------------------------------------------- Process helpers

PIDS=()

check_port() {
    local port=$1

    if netstat -ano 2>/dev/null | grep -E "[:.]${port}[[:space:]]" | grep -q LISTENING; then
        echo "Port $port is already in use."
        return 1
    fi
}

start_process() {
    local name=$1
    shift

    "$@" > "$HERE/$name.log" 2>&1 &
    LAST_PID=$!
    PIDS+=("$LAST_PID")
}

stop_process() {
    local pid=$1

    [ -z "$pid" ] && return 0

    kill -INT "$pid" 2>/dev/null || true

    for _ in $(seq 50); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
    done

    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
}

cleanup() {
    for pid in "${PIDS[@]:-}"; do
        kill -INT "$pid" 2>/dev/null || true
    done

    for pid in "${PIDS[@]:-}"; do
        wait "$pid" 2>/dev/null || true
    done
}

trap cleanup EXIT

wait_for_server() {
    # A TCP connect only (no HTTP request), so waiting on the proxy records nothing.
    node -e '
        const net = require("net"), port = Number(process.argv[1]), deadline = Date.now() + 30000;
        (function attempt() {
            const s = net.connect(port, "127.0.0.1", () => { s.end(); process.exit(0); });
            s.on("error", () => Date.now() > deadline
                ? (console.error("timed out waiting for port " + port), process.exit(1))
                : setTimeout(attempt, 100));
        })();
    ' "$1"
}

# ---------------------------------------------------------------- Initial setup

if ! command -v node >/dev/null 2>&1; then
    echo "Node.js is required."
    exit 1
fi

if [ ! -d "$HERE/v4/node_modules" ] || [ ! -d "$HERE/v5/node_modules" ]; then
    echo "Dependencies missing. Run npm ci inside both v4 and v5 folders."
    exit 1
fi

check_port "$V4_PORT"
check_port "$V5_PORT"
check_port "$PROXY_PORT"

rm -rf "$API_SHADOW_ROOT"

SECONDS=0

# ---------------------------------------------------------------- 1. Record Express 4 traffic

bold "1. Start Express 4 and record traffic"

step "Starting Express 4 on port $V4_PORT"

start_process v4 env NODE_ENV=production node "$HERE/v4/app.js"
V4_PID=$LAST_PID

wait_for_server "$V4_PORT"

step "Starting api-shadow proxy on port $PROXY_PORT"

start_process proxy "${SHADOW_CMD[@]}" record \
    --target "http://127.0.0.1:$V4_PORT" \
    --port "$PROXY_PORT" \
    --session "$SESSION"

PROXY_PID=$LAST_PID

wait_for_server "$PROXY_PORT"

step "Sending requests through the proxy"

node "$HERE/traffic.js" "http://127.0.0.1:$PROXY_PORT"

stop_process "$PROXY_PID"
PROXY_PID=""

step "Showing recorded session"

shadow show --session "$SESSION"

# ---------------------------------------------------------------- 2. Calibrate Express 4

bold "2. Calibrate baseline against Express 4"

step "Running calibration"

shadow calibrate \
    --baseline "http://127.0.0.1:$V4_PORT" \
    --session "$SESSION"

# ---------------------------------------------------------------- 3. Replay against Express 5

bold "3. Replay recorded traffic against Express 5"

stop_process "$V4_PID"
V4_PID=""

step "Starting Express 5 on port $V5_PORT"

start_process v5 env NODE_ENV=production node "$HERE/v5/app.js"
V5_PID=$LAST_PID

wait_for_server "$V5_PORT"

step "Running api-shadow replay"

set +e
shadow replay \
    --candidate "http://127.0.0.1:$V5_PORT" \
    --session "$SESSION"
REPLAY_CODE=$?
set -e

echo
echo "Replay exit code: $REPLAY_CODE"

if [ "$REPLAY_CODE" -eq 1 ]; then
    bold "Migration differences detected as expected."
elif [ "$REPLAY_CODE" -eq 0 ]; then
    echo "Expected migration differences, but replay passed."
    exit 1
else
    echo "Replay failed with an unexpected exit code: $REPLAY_CODE"
    exit "$REPLAY_CODE"
fi

# ---------------------------------------------------------------- Finish

stop_process "$V5_PID"
V5_PID=""

bold "Express 4 vs Express 5 demo completed (${SECONDS}s)"

echo "Logs: $HERE/*.log"
echo "Session: $SESSION"
