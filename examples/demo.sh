#!/usr/bin/env bash
# api-shadow demo: record -> calibrate -> replay (fails) -> fix -> replay (passes).
#
#   ./examples/demo.sh            # sets up two venvs on first run (uv if available, else pip)
#
# shop-v1 runs FastAPI<0.100 on Pydantic v1. shop-v2 is the same app mechanically migrated to
# Pydantic v2 -- and it silently changed the API contract in three ways. api-shadow finds them.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$HERE"

V1_PORT=${V1_PORT:-8000}
V2_PORT=${V2_PORT:-8001}
PROXY_PORT=${PROXY_PORT:-8100}
SESSION=demo
export API_SHADOW_ROOT="$HERE/.api-shadow"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
step() { printf '\n\033[1;36m$ %s\033[0m\n' "$*"; }

# ---------------------------------------------------------------- environments
bindir() { if [ -d "$1/Scripts" ]; then echo "$1/Scripts"; else echo "$1/bin"; fi; }
make_venv() {  # make_venv DIR REQUIREMENTS...
  local dir=$1; shift
  [ -d "$dir" ] && return 0
  echo "setting up $dir ..."
  if command -v uv >/dev/null 2>&1; then
    uv venv -q --python "${DEMO_PYTHON:-3.11}" "$dir"
    VIRTUAL_ENV="$PWD/$dir" uv pip install -q "$@"
  else
    "${PYTHON:-python3}" -m venv "$dir"
    "$(bindir "$dir")/python" -m pip install -q --upgrade pip
    "$(bindir "$dir")/python" -m pip install -q "$@"
  fi
}
make_venv .venv-v1 -r shop-v1/requirements.txt httpx
make_venv .venv-v2 -r shop-v2/requirements.txt -e "$ROOT"
PY1="$(bindir .venv-v1)/python"
PY2="$(bindir .venv-v2)/python"
shadow() { "$PY2" -m api_shadow "$@"; }

# ---------------------------------------------------------------- process helpers
PIDS=()
start() {  # start NAME CMD...
  local name=$1; shift
  "$@" >"$HERE/data/$name.log" 2>&1 &
  PIDS+=($!)
  eval "PID_$name=$!"
}
stop() {
  local pid; pid=$(eval "echo \${PID_$1:-}")
  [ -z "$pid" ] && return 0
  kill -INT "$pid" 2>/dev/null || true  # Ctrl+C: the recorder prints its summary
  for _ in $(seq 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}
cleanup() { for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

serve() {  # serve NAME PYTHON APPDIR MODULE PORT DB
  "$2" reset_db.py "data/$6"
  start "$1" env SHOP_DB="data/$6" "$2" -m uvicorn --app-dir "$HERE/$3" "$4:app" --port "$5" --log-level warning
  "$PY2" _wait.py "$5"
}

rm -rf "$API_SHADOW_ROOT"
SECONDS=0

# ---------------------------------------------------------------- 1. record
bold "1. Record real traffic against shop-v1 (Pydantic v1)"
serve v1 "$PY1" shop-v1 app "$V1_PORT" v1.json
step "api-shadow record --target http://127.0.0.1:$V1_PORT --port $PROXY_PORT --session $SESSION"
start proxy "$PY2" -m api_shadow record --target "http://127.0.0.1:$V1_PORT" --port "$PROXY_PORT" --session "$SESSION"
"$PY2" _wait.py "$PROXY_PORT"
"$PY2" traffic.py "http://127.0.0.1:$PROXY_PORT"
stop proxy
cat "$HERE/data/proxy.log" | sed -n '/Recorded/,$p'
step "api-shadow show --session $SESSION"
shadow show --session "$SESSION"

# ---------------------------------------------------------------- 2. calibrate
bold "2. Calibrate: replay against v1 twice to learn what is noise"
RESET_V1="\"$PY2\" reset_db.py data/v1.json"  # relative paths: works in sh and cmd.exe
step "api-shadow calibrate --baseline http://127.0.0.1:$V1_PORT --session $SESSION --allow-unsafe --reset-cmd 'python reset_db.py data/v1.json'"
shadow calibrate --baseline "http://127.0.0.1:$V1_PORT" --session "$SESSION" --allow-unsafe --reset-cmd "$RESET_V1"

# ---------------------------------------------------------------- 3. replay v2
bold "3. Replay against shop-v2 (mechanically migrated to Pydantic v2)"
serve v2 "$PY2" shop-v2 app "$V2_PORT" v2.json
RESET_V2="\"$PY2\" reset_db.py data/v2.json"
step "api-shadow replay --candidate http://127.0.0.1:$V2_PORT --session $SESSION --allow-unsafe --reset-cmd 'python reset_db.py data/v2.json'"
set +e
shadow replay --candidate "http://127.0.0.1:$V2_PORT" --session "$SESSION" --allow-unsafe --reset-cmd "$RESET_V2"
code=$?
set -e
echo "exit code: $code"
[ "$code" -eq 1 ] || { echo "expected the buggy v2 to fail"; exit 1; }
stop v2

# ---------------------------------------------------------------- 4. fix + replay
bold "4. Fix the three contract changes (diff shop-v2/app.py shop-v2/app_fixed.py) and replay"
diff -u shop-v2/app.py shop-v2/app_fixed.py | grep -E '^[+-][^+-]' | grep -v '^[+-]"""' || true
serve v2fixed "$PY2" shop-v2 app_fixed "$V2_PORT" v2.json
step "api-shadow replay --candidate http://127.0.0.1:$V2_PORT --session $SESSION --allow-unsafe --reset-cmd 'python reset_db.py data/v2.json'"
shadow replay --candidate "http://127.0.0.1:$V2_PORT" --session "$SESSION" --allow-unsafe --reset-cmd "$RESET_V2"
bold "Migration verified: every recorded request behaves the same on v2. (${SECONDS}s)"
