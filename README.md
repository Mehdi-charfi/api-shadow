# api-shadow

<!-- mcp-name: io.github.Mehdi-charfi/api-shadow -->

[![CI](https://github.com/Mehdi-charfi/api-shadow/actions/workflows/ci.yml/badge.svg)](https://github.com/Mehdi-charfi/api-shadow/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**Record real HTTP traffic against your API. Rewrite the API (by hand or with AI). Replay every
recorded request against the new version and get a precise, path-based diff of what changed, with
noise auto-filtered.**

![api-shadow demo: record traffic, learn noise, replay against a Pydantic v2 migration and see exactly what changed](https://raw.githubusercontent.com/Mehdi-charfi/api-shadow/main/docs/demo.gif)

```
✗ POST /customers  (ex_000009)  status 201 → 422  request now fails validation (e.g. a field that became required in Pydantic v2)
  $.nickname  type_changed  null (null) → <missing>
  $.detail    extra_key     <missing> → [{"input": {"name": "Elmer"}, "loc": ["body", "nickname"], ...

✗ GET /products/A1  (ex_000003)
  $.price        type_changed   12.5 (float) → "12.50" (str)
                 same value, now serialized as a string (Decimal/int -> str? check serializers)
  $.launched_at  value_changed  "2026-01-01T09:00:00+00:00" → "2026-01-01T09:00:00Z"
                 same instant, different datetime format (Z vs +00:00, precision?)

✗ 7 passed · 8 failed · 0 skipped
```

The first target is **FastAPI apps migrating from Pydantic v1 to v2**. That migration silently changes
your API's wire format in ways type checkers and unit tests won't catch: `Decimal` becomes a string,
`+00:00` becomes `Z`, and `Optional[X]` without a default becomes *required*. api-shadow catches
them by checking your real traffic.

- **Deterministic.** api-shadow is the judge, not the player: no LLM calls, no randomness.
- **Local only.** No accounts, no telemetry, no network calls except to your own servers.
- **Honest.** Anything it can't verify (e.g. a `POST` without a reset command) is reported as
  `SKIPPED` with a reason, never silently passed.
- **Agent-ready.** Every command has `--json` output. There's a stdio MCP server so a coding agent
  can verify its own migration.
- **CI gate.** `replay` exits `0` when everything matches and `1` when anything differs.

---

## Install

```bash
pip install api-shadow
# latest from GitHub: pip install git+https://github.com/Mehdi-charfi/api-shadow
# or, from a clone:
pip install -e ".[dev]"
```

Python 3.10+. Dependencies: `httpx`, `starlette`, `uvicorn`, `typer`, `rich` and the official `mcp` SDK.

## The 60-second story

```bash
./examples/demo.sh
```

The demo records traffic against [`examples/shop-v1`](examples/shop-v1/app.py) (FastAPI < 0.100,
Pydantic v1). Then it replays that traffic against [`examples/shop-v2`](examples/shop-v2/app.py),
the same app mechanically migrated to Pydantic v2 (`.dict()` → `.model_dump()`, `orm_mode` →
`from_attributes`, `@validator` → `@field_validator`). The replay fails. The demo then applies the
three fixes from [`app_fixed.py`](examples/shop-v2/app_fixed.py) and replays again, which passes.
The first run creates two virtualenvs (uses `uv` when available).

| Contract change found | Why it happened | Fix |
|---|---|---|
| `$.price` `12.5 (float) → "12.50" (str)` | Pydantic v2 serializes `Decimal` as a string | `PlainSerializer` returning a number |
| `$.launched_at` `…+00:00 → …Z` | v2 writes UTC datetimes with `Z` | `PlainSerializer(lambda dt: dt.isoformat())` |
| `POST /customers` `201 → 422` | v2: `Optional[str]` without a default is **required** | `nickname: Optional[str] = None` |

## Usage

### 1. Record

```bash
api-shadow record --target http://localhost:8000 --port 8100 --session checkout
```

This starts a reverse proxy on `:8100` that forwards every request to `--target`. Point your tests,
frontend or `curl` at the proxy. Each exchange is appended to `.api-shadow/sessions/checkout.jsonl`.
Press Ctrl+C to stop, and it prints a summary by method, route and status.

> Recordings can contain secrets (tokens, cookies, PII). api-shadow writes a `.gitignore` inside
> `.api-shadow/`, and you should add `.api-shadow/` to your own `.gitignore` as well.

### 2. Calibrate (learn the noise)

```bash
api-shadow calibrate --baseline http://localhost:8000 --session checkout
```

This replays the session against the **old** server twice. Any path whose value differs between
the recording, run A or run B is noise, such as timestamps, UUIDs, request ids or the `Date` header.
Noise is *learned*, not hand-configured (the idea comes from Twitter's
[Diffy](https://github.com/opendiffy/diffy)). The mask is saved to
`.api-shadow/sessions/checkout.noise.json`.

- Noise is **scoped to the route** it was seen on. A volatile `$.id` on `POST /orders` doesn't
  hide a real change to `$.id` on `GET /users/{id}`.
- The **status code is never noise**. If the baseline can't reproduce a recorded status, the
  exchange is reported as *unstable* (fix your state with `--reset-cmd`).
- Some paths differ from the recording but agree across both runs. These are flagged as probable
  **state drift**, because the data changed since recording, which isn't the same as noise.

### 3. Replay against the candidate

```bash
api-shadow replay --candidate http://localhost:8001 --session checkout
```

Exit code `0` means every replayed exchange matches. `1` means at least one failed. `2` means a
usage or environment error, such as an unknown session, an unreachable server or a failing reset command.

| Flag | Meaning |
|---|---|
| `--json` | machine-readable report |
| `--only GLOB` | only matching routes: `/orders/*` or `POST /orders*` (repeatable) |
| `--fail-fast` | stop at the first failure |
| `--allow-unsafe` | also replay `POST/PUT/PATCH/DELETE` |
| `--reset-cmd "CMD"` | shell command run before the replay (restore a SQLite file, `pg_restore`, a seed script) |
| `--reset-each` | run the reset command before **every** exchange (slow but correct) |
| `--header "authorization: Bearer NEW"` | override a recorded header (`"name:"` removes it) |
| `--unordered-arrays '$.items'` | compare that array as a multiset (wildcards allowed: `$.orders[*].lines`) |
| `--strict-headers` | compare every response header, not just the meaningful ones |
| `--strict` | treat warnings as failures |
| `--i-know-this-is-not-local` | allow a candidate that isn't `localhost`/`127.0.0.1` |

### 4. Inspect and escape hatches

```bash
api-shadow show                                      # list sessions
api-shadow show --session checkout                   # list exchanges
api-shadow show --session checkout --exchange ex_000042
api-shadow ignore --session checkout --path '$.items[*].updated_at'
api-shadow ignore --session checkout --path header:etag --route 'GET /orders/{id}'
api-shadow ignore --session checkout --path '$.debug' --remove
```

## How responses are compared

The diff runs in this order. Every finding has a JSONPath-like path and a severity.

1. **Status code.** Any difference is an `error`.
2. **Headers.** Only meaningful headers are compared, and any difference is an `error`:
   - `content-type`: the media type only. A parameter change such as charset is a `warn`.
   - `location`: local host and port are ignored.
   - `cache-control` and `allow`: order-insensitive.
   - `www-authenticate`
   - `set-cookie`: cookie **names and attributes, never values**.
   Everything else is ignored unless you pass `--strict-headers` (`Date` is never compared).
3. **JSON body.** A deep, path-based diff (`$.items[0].price`). Object key order is ignored and
   arrays are compared by index.

   | kind | severity | example |
   |---|---|---|
   | `type_changed` | error | `2 (int) → "2" (str)`, `null → <missing>` |
   | `missing_key` | error | key present in the recording, absent now |
   | `extra_key` | warn | new key |
   | `value_changed` | error | `"value_error.missing" → "missing"` |
   | `number_format_changed` | warn | `1 → 1.0` |
   | `array_length_changed` | error | `3 → 2 items` |
   | `missing_item` / `extra_item` | error | with `--unordered-arrays` |

   Findings carry deterministic **hints** when the cause is recognizable. Examples: *same instant,
   different datetime format*, *same value, now serialized as a string*, *key is now omitted
   instead of null*.
4. **Non-JSON bodies.** Text must match exactly. Binary bodies are compared by SHA-256.

**Noise masks** store paths with array indices generalized to `[*]`, so a noisy `$.items[3].id`
masks `$.items[*].id`. A masked path also masks everything below it. Use `.*` or `[*]` as
wildcards, `header:<name>` for headers and `cookie:<name>` for cookies.

## State and safety

- By default **only safe methods** (`GET`, `HEAD`, `OPTIONS`) are replayed. Everything else is
  `SKIPPED (unsafe method; use --allow-unsafe with --reset-cmd)`.
- `--reset-cmd` runs before the replay session and before each calibration run. `--reset-each`
  runs it before every exchange.
- `--allow-unsafe` without `--reset-cmd` prints a loud warning.
- Replay uses the recorded headers as they are. **Expiring tokens will cause 401s.** Use
  `--header "authorization: Bearer NEWTOKEN"`.
- api-shadow **refuses** to replay against anything other than `localhost`, `*.localhost` or a
  loopback IP unless you pass `--i-know-this-is-not-local`.
- Replay never follows redirects and never keeps a cookie jar between requests.

## MCP server (for coding agents)

```bash
api-shadow mcp                       # stdio server
```

| Tool | Args | Returns |
|---|---|---|
| `list_sessions` | none | names, exchange counts, whether each is calibrated |
| `run_replay` | `session`, `candidate_url`, `only?` | summary and the first 20 failures, compact |
| `get_exchange_diff` | `session`, `exchange_id`, `candidate_url?` | full diff, the recorded request and a `curl` line to reproduce it |

Every tool description tells the agent: *"Run this after modifying API code. A migration is not done
until run_replay returns 0 failures. Do not edit the recordings or noise mask to make tests pass."*

The human sets safety options when starting the server, never the agent. An agent can't make
api-shadow run shell commands:

```bash
# Claude Code
claude mcp add api-shadow -- api-shadow mcp --allow-unsafe --reset-cmd "python scripts/reset_db.py"
```

```json
{
  "mcpServers": {
    "api-shadow": { "command": "api-shadow", "args": ["mcp", "--root", "/abs/path/to/project/.api-shadow"] }
  }
}
```

## Storage format

`.api-shadow/sessions/NAME.jsonl` holds one exchange per line:

```json
{
  "id": "ex_000042",
  "recorded_at": "2026-12-11T10:00:00.000Z",
  "request": {
    "method": "POST", "path": "/orders", "query": "expand=items",
    "headers": {"content-type": "application/json", "authorization": "Bearer ..."},
    "body": {"encoding": "json", "data": {"sku": "A1", "qty": "2"}}
  },
  "response": {
    "status": 201,
    "headers": {"content-type": "application/json"},
    "body": {"encoding": "json", "data": {"id": 17, "qty": 2}}
  },
  "duration_ms": 12.4
}
```

- `body.encoding` is one of `json`, `text`, `base64` or `empty`.
- Header names are lowercased and hop-by-hop headers are dropped. A repeated header (usually
  `set-cookie`) is stored as a list.
- Bodies are stored **decoded**: gzip and deflate are undone, and `content-encoding` and
  `content-length` are dropped.

## Limitations (v0.1)

- The proxy **buffers** whole responses. Streaming responses (SSE, chunked downloads) reach the
  client all at once, so it's fine for recording but not for latency-sensitive clients.
- The proxy asks upstream only for `gzip`/`deflate`, because it can't decode `br`/`zstd` for storage.
- There's no production traffic capture, PII scrubbing, WebSockets, gRPC, streaming diff, web UI or
  outbound-call recording. Express and Next.js aren't supported yet.
- `api-shadow setup`, which will write MCP config for Claude Code, Cursor and Antigravity, is planned for v0.2.

## Development

```bash
pip install -e ".[dev]"
pytest              # ~180 tests: diff engine, proxy, replay/calibrate against in-process FastAPI apps, MCP, CLI
ruff check src tests
```

The code layout is `src/api_shadow/`:
- `cli.py`
- `proxy.py` (record)
- `store.py` (JSONL I/O and body encoding)
- `replay.py` (sending, safety and reset)
- `diff.py` (pure diff engine and noise mask)
- `calibrate.py`
- `report.py` (rich and JSON output)
- `mcp_server.py`

## License

MIT


### Float tolerance

Use `api-shadow replay --session SESSION --candidate URL --float-tolerance 1e-9`
to accept JSON numeric differences up to that absolute tolerance. Accepted differences
appear as `number_format_changed` warnings. With `--strict`, warnings still fail the replay.
The default tolerance is zero. The option is also available on `api-shadow mcp`.
