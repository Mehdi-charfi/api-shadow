<!-- mcp-name: io.github.Mehdi-charfi/api-shadow -->

<p align="center">
  <a href="https://github.com/Mehdi-charfi/api-shadow">
    <img src="https://raw.githubusercontent.com/Mehdi-charfi/api-shadow/main/docs/assets/logo.svg" width="128" height="128" alt="api-shadow logo">
  </a>
</p>

<h1 align="center">api-shadow</h1>

<p align="center"><b>Prove your rewritten API behaves exactly like the old one. Record real traffic, replay it, diff every field. Local, deterministic, no account.</b></p>

<p align="center">
  <a href="https://github.com/Mehdi-charfi/api-shadow/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Mehdi-charfi/api-shadow/ci.yml?branch=main&style=flat&colorA=111111&colorB=3a6df0&label=CI" alt="CI status"></a>
  <a href="https://github.com/Mehdi-charfi/api-shadow/stargazers"><img src="https://img.shields.io/github/stars/Mehdi-charfi/api-shadow?style=flat&colorA=111111&colorB=3a6df0" alt="GitHub stars"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3a6df0?style=flat&labelColor=111111" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/node-18%2B-3a6df0?style=flat&labelColor=111111" alt="Node.js 18+">
  <img src="https://img.shields.io/badge/MCP-server-3a6df0?style=flat&labelColor=111111" alt="MCP server">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3a6df0?style=flat&labelColor=111111" alt="MIT license"></a>
  <a href="https://pypi.org/project/api-shadow/"><img src="https://img.shields.io/pypi/v/api-shadow?style=flat&colorA=111111&colorB=3a6df0" alt="PyPI version"></a>
  <a href="https://www.npmjs.com/package/api-shadow-cli"><img src="https://img.shields.io/npm/v/api-shadow-cli?style=flat&colorA=111111&colorB=3a6df0&label=npm" alt="npm version"></a>
</p>

> A reverse proxy records what your API really receives and returns. api-shadow replays those requests against the old version twice to learn what is noise (timestamps, UUIDs, request ids), then against the new version, and reports every real difference as a path: `$.price  type_changed  12.5 (float) → "12.50" (str)`. It exits `1` on any difference, so it works as a CI gate. It also ships an MCP server, so your AI agent can't call a migration "done" while anything differs.

<p align="center">
  <img src="https://raw.githubusercontent.com/Mehdi-charfi/api-shadow/main/docs/demo.gif" width="880" alt="Terminal demo: record traffic against a Pydantic v1 app, learn noise, replay against the Pydantic v2 migration, see 8 contract changes, fix them and replay to 15 passed">
</p>

**Contents:** [Why](#why) · [Install](#install) · [Quick start](#quick-start) · [What it catches](#what-it-catches) · [How it works](#how-it-works) · [AI agents (MCP)](#use-it-with-ai-coding-agents) · [CI](#use-it-in-ci) · [Commands](#commands) · [Security](#security-and-privacy) · [Roadmap](#roadmap) · [Contributors](#contributors)

## Why

Rewrites break APIs in ways type checkers and unit tests don't see: the code is "correct", but the bytes on the wire changed. Clients find out in production.

- **Tested on real traffic.** Your tests check the cases you thought of. api-shadow replays what your users and frontend actually send.
- **Noise is learned.** Replaying the old API twice shows which fields change on every call, so `updated_at` and `request_id` never cause false failures. There's nothing to configure by hand. The idea comes from Twitter's Diffy.
- **Findings you can act on.** Every finding is a JSON path, a kind and a before/after value, and many come with a hint such as *same instant, different datetime format* or *probably renamed `userName` -> `username`*.
- **Honest.** It replays only safe methods unless you give it a reset command. Anything it can't verify is reported as `SKIPPED` with a reason, never silently passed. A run where nothing was compared fails.
- **Easy to share.** `replay --html report.html` writes one self-contained page (failures first, secrets redacted, no scripts) to attach to a PR or keep as a CI artifact.
- **Built for agents.** It has `--json` everywhere, exit codes and a stdio MCP server, so a coding agent can migrate, replay, read the diff and fix it in a loop.

## Install

```sh
pip install api-shadow             # or: uv tool install api-shadow  /  pipx install api-shadow
api-shadow --version
```

**Node.js projects (Express, Fastify, NestJS, Koa):** no Python needed. The [`api-shadow-cli`](https://www.npmjs.com/package/api-shadow-cli) npm package ships a prebuilt program for your platform:

```sh
npx api-shadow-cli --version       # or: npm install --save-dev api-shadow-cli, then npx api-shadow
```

It runs on Linux (Alpine included), macOS and Windows, with Python 3.10+ or Node.js 18+. It needs no service, daemon or account.

## Quick start

```sh
# 1. record: put the proxy in front of the OLD api and send it real traffic
api-shadow record --target http://localhost:8000 --port 8100 --session checkout --redact
#    ...run your tests / frontend / curl against http://localhost:8100, then Ctrl+C

# 2. calibrate: replay against the OLD api twice to learn what is noise
api-shadow calibrate --baseline http://localhost:8000 --session checkout

# 3. replay: run the same traffic against the NEW api
api-shadow replay --candidate http://localhost:8001 --session checkout
echo $?   # 0 = identical, 1 = something changed
```

Stateful flows (POST, PUT, PATCH, DELETE) need a way to reset the database first: `--allow-unsafe --reset-cmd "python scripts/reset_db.py"`. Any command works, e.g. `--reset-cmd "npm run db:reset"`.

**Try the full story in ~30 seconds.** `./examples/demo.sh` records a FastAPI app on Pydantic v1 and replays it against [the same app mechanically migrated to v2](examples/shop-v2/app.py). It finds the contract changes, applies [the fixes](examples/shop-v2/app_fixed.py) and replays to green.

**Not using Python?** Run every command with `npx api-shadow-cli` instead of `api-shadow`; nothing else changes. [`examples/express-v4-v5/`](examples/express-v4-v5/) shows the same flow for an Express 4 → 5 upgrade, and catches two silent Express 5 changes. [`examples/fastify-v4-v5/`](examples/fastify-v4-v5/) does the same for Fastify 4 → 5, where a `;` stops starting the query string.

## What it catches

These come from the Pydantic v1 → v2 demo. None were planted; they come from the migration itself:

| Change on the wire | Finding | Cause | Fix |
| --- | --- | --- | --- |
| `12.5` → `"12.50"` | `$.price type_changed` | v2 serializes `Decimal` as a string | `PlainSerializer` returning a number |
| `…T09:00:00+00:00` → `…T09:00:00Z` | `$.launched_at value_changed` | v2 writes UTC as `Z` | `PlainSerializer(lambda d: d.isoformat())` |
| `201` → `422` on `POST /customers` | `status_changed` | `Optional[str]` with no default is **required** in v2 | `nickname: Optional[str] = None` |

The engine is general. It catches any change in status, headers or body:

| Kind | Severity | Example |
| --- | --- | --- |
| `status_changed` | error | `201 → 422` |
| `type_changed` | error | `2 (int) → "2" (str)`, `null → <missing>` |
| `value_changed` | error | `"value_error.missing" → "missing"` |
| `missing_key` / `extra_key` | error / warn | a field disappeared / a new field appeared |
| `array_length_changed` | error | `3 → 2 items` |
| `number_format_changed` | warn | `1 → 1.0` |
| `format_changed` | error | a noisy timestamp went from `+00:00` to `Z`, or a noisy UUID from lower to upper case |
| `header_changed` / `cookie_changed` | error | `content-type`, `location`, `cache-control`, `allow`, `www-authenticate`, cookie names and attributes |
| `body_changed` | error | text bodies compared exactly, binary bodies by SHA-256 |

**It works with any HTTP API: FastAPI, Django, Flask, Express, NestJS, Next.js, Rails, Spring or Go.** The recorder is a plain reverse proxy and replay is plain HTTP. FastAPI, Pydantic and Express 5 (its new query parser and wildcard route parameters) get extra hints, but nothing in the engine depends on the framework.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Mehdi-charfi/api-shadow/main/docs/assets/how-it-works-dark.svg">
    <img src="https://raw.githubusercontent.com/Mehdi-charfi/api-shadow/main/docs/assets/how-it-works-light.svg" width="880" alt="Record real traffic against the old API, replay it twice to learn a noise mask, then replay it against the new API to get a path-based diff and an exit code">
  </picture>
</p>

**Record.** The proxy forwards every request and passes each response back to the client byte for byte. Sized responses are relayed whole. Chunked responses and server-sent events stream to the client live and are recorded once they complete. Bodies are stored decoded: gzip, deflate, brotli and zstd are all handled. Each exchange becomes one JSON line.

**Calibrate.** The session is replayed against the old API twice. Any path that differs between the recording, run 1 and run 2 goes into the noise mask, which has these rules:
- Noise is **scoped to the route** it was seen on, so a volatile `$.id` on `POST /orders` doesn't hide a real change to `$.id` on `GET /users/{id}`.
- A **status code is never noise**. An exchange whose status the old API can't reproduce is reported as *unstable* and contributes nothing to the mask.
- Noise **keeps its type**. The mask records the JSON types each noisy path was seen with, so replay ignores a new `request_id` value but still fails when the UUID turns into `null`, a number, or disappears. This holds inside unordered arrays too, and a noisy header or cookie must still be sent.
- Noise **keeps its format**. When both calibration runs agree, the mask also records how a noisy string is written: the timestamp's offset style, the UUID's case, or the number of decimals when the API pads them (`"12.50"`). A new value passes; a new format fails. Sessions calibrated before 0.5.2 keep working; run `calibrate` again to learn formats.
- Paths that changed since recording but are stable across runs are flagged as likely **state drift**.

**Replay.** Every exchange is sent to the new API, compared to the recording, and filtered through the mask. The comparison is ordered: status, then meaningful headers, then a deep JSON diff. Object key order is ignored. Arrays are compared by index, or as multisets with `--unordered-arrays`. The JSON parser keeps every number exactly: if a value can't round-trip as a float, the body is compared as exact text, so no precision is lost silently.

<details>
<summary><b>Storage format</b></summary>

`.api-shadow/sessions/NAME.jsonl` holds one exchange per line:

```json
{
  "id": "ex_000042",
  "recorded_at": "2026-12-11T10:00:00.000Z",
  "request": {
    "method": "POST", "path": "/orders", "query": "expand=items",
    "headers": {"content-type": "application/json", "authorization": "[REDACTED]"},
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
- Header names are lowercase and hop-by-hop headers are dropped. A repeated header such as `set-cookie` is stored as a list.
- The noise mask lives next to the session in `NAME.noise.json`. It is plain JSON you can review in a pull request.

</details>

## Use it with AI coding agents

```sh
api-shadow setup        # writes the MCP config for Claude Code, Cursor and Antigravity in this project
npx api-shadow-cli setup   # the same from npm: the config then starts the server with npx
```

This writes or merges `.mcp.json` (Claude Code), `.cursor/mcp.json` (Cursor) and `.agents/mcp_config.json` (Antigravity). Your other servers are kept, and running it again changes nothing. Add `--dry-run` to preview the changes, or `--client claude` to target one tool.

Then ask your agent:

```text
Migrate this FastAPI app to Pydantic v2. Use api-shadow's run_replay against http://localhost:8001 on session "checkout" and keep fixing until it returns 0 failures.
```

| Tool | Args | Returns |
| --- | --- | --- |
| `list_sessions` | none | sessions, exchange counts, whether each is calibrated |
| `run_replay` | `session`, `candidate_url`, `only?`, `exclude?` | summary and the first 20 failures, compact |
| `get_exchange_diff` | `session`, `exchange_id`, `candidate_url?` | the full diff, the recorded request and a `curl` line to reproduce it |

**Try it before installing:** api-shadow is listed on [Glama](https://glama.ai/mcp/servers/Mehdi-charfi/api-shadow), where you can browse its tools, check its quality score and test it online with the [MCP Inspector](https://glama.ai/mcp/inspector).

<a href="https://glama.ai/mcp/servers/Mehdi-charfi/api-shadow"><img width="380" height="200" src="https://glama.ai/mcp/servers/Mehdi-charfi/api-shadow/badge" alt="api-shadow MCP server on Glama" /></a>

Every tool description tells the agent that a migration isn't done until `run_replay` returns 0 failures, and that it must not edit the recordings or the noise mask to make tests pass. Safety options such as `--allow-unsafe` and `--reset-cmd` are set by you in `setup`, never by the agent, so an agent can't make api-shadow run shell commands.

## Use it in CI

Commit a redacted session and its noise mask, then gate pull requests on them:

```sh
api-shadow --root tests/shadow record --target http://localhost:8000 --session main \
  --redact --redact-field '$.email'
api-shadow --root tests/shadow calibrate --baseline http://localhost:8000 --session main
git add tests/shadow
```

```yaml
# .github/workflows/api-shadow.yml (excerpt)
- run: pip install api-shadow
- run: uvicorn app.main:app --port 8001 &          # the PR's version of the API
- run: api-shadow --root tests/shadow replay --candidate http://localhost:8001 --session main
```

The same gate for a Node.js API, with no Python setup:

```yaml
- run: npm ci
- run: PORT=8001 node server.js &                  # the PR's version of the API
- run: npx api-shadow-cli --root tests/shadow replay --candidate http://localhost:8001 --session main
```

Add `--junit report.xml` to show the results in your CI dashboard (GitHub, GitLab, Jenkins), `--markdown "$GITHUB_STEP_SUMMARY"` to append a readable summary to the GitHub Actions job summary, `--html report.html` to write a self-contained HTML report you can attach to a PR or upload as a CI artifact (no scripts, secrets redacted), `--json` to get a machine-readable report, and `--fail-fast` to stop at the first failure. The exit codes are `0` for identical, `1` for a difference, and `2` for a usage or environment error.

## Commands

From npm, run each command as `npx api-shadow-cli ...` (or `npx api-shadow ...` once it is a dev dependency).

| Command | What it does |
| --- | --- |
| `api-shadow record --target URL --session NAME` | Recording reverse proxy (`--port`, `--redact`, `--redact-header`, `--redact-field`) |
| `api-shadow calibrate --baseline URL --session NAME` | Learn the noise mask from the old API (`--runs`, `--unordered-arrays`, `--only`) |
| `api-shadow replay --candidate URL --session NAME` | Replay and diff; exit `0`/`1` (`--json`, `--only GLOB`, `--exclude GLOB`, `--fail-fast`, `--strict`, `--strict-headers`, `--float-tolerance EPS`, `--junit FILE`, `--markdown FILE`, `--html FILE`) |
| `api-shadow show [--session NAME] [--exchange ID]` | List sessions or exchanges, or print one exchange in full |
| `api-shadow ignore --session NAME --path '$.items[*].etag'` | Add or remove (`--remove`) a mask path, optionally for one `--route` |
| `api-shadow setup` | Register the MCP server with Claude Code, Cursor and Antigravity |
| `api-shadow mcp` | Run the stdio MCP server |

Options shared by `calibrate` and `replay`:
- `--allow-unsafe` replays POST, PUT, PATCH and DELETE.
- `--reset-cmd "CMD"` runs before each run.
- `--reset-each` runs the reset before every exchange.
- `--header "authorization: Bearer NEW"` overrides a recorded header.
- `--i-know-this-is-not-local` allows a target other than localhost.

`replay --exclude GLOB` skips routes (for example `--exclude '/health' --exclude 'DELETE /admin/*'`). It uses the same glob syntax as `--only`, is repeatable, and is applied after `--only`. Excluded exchanges are reported as `SKIPPED` with the matching glob as the reason, never as passed.

## Security and privacy

- **Local only.** It makes no telemetry or network calls to anyone but your own servers, and needs no account.
- **Secrets stay out of recordings.** `--redact` strips `authorization`, cookies and API-key headers before anything is written. Cookie names and attributes are kept, so cookie diffs still work. `--redact-field '$.password'` removes JSON fields from requests and responses, and redacted response fields are added to the mask automatically. Replay warns you if it is about to send a redacted header, and `--header` supplies a fresh value.
- **Safe by default.**
  - Only GET, HEAD and OPTIONS are replayed unless you opt in.
  - It refuses non-localhost targets unless you pass `--i-know-this-is-not-local`.
  - It never follows redirects and never keeps a cookie jar between requests.
- **Kept out of git.** `.api-shadow/` writes its own `.gitignore`, so a recording is never committed by accident.

## Roadmap

- Path filter box for the HTML report
- Traffic sampling from staging and production, with PII rules
- WebSocket and gRPC recording
- Framework-aware hints beyond Pydantic and Express (Django REST Framework, Rails)

Ideas and pull requests are welcome. Start with a [good first issue](https://github.com/Mehdi-charfi/api-shadow/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).

## Development

```sh
git clone https://github.com/Mehdi-charfi/api-shadow && cd api-shadow
pip install -e ".[dev]"
pytest              # 200+ tests: diff engine, proxy, streaming, replay and calibration against real FastAPI apps, MCP, CLI
ruff check src tests
```

To build and try the npm package locally (needs Node.js 18+):

```sh
pip install pyinstaller
python scripts/build_binary.py                                     # standalone program in build/binary/api-shadow/
python scripts/npm_stage.py platform linux-x64 build/binary/api-shadow dist-npm   # your platform: linux-x64, linux-arm64, linux-x64-musl, linux-arm64-musl, darwin-x64, darwin-arm64 or win32-x64
python scripts/npm_stage.py main dist-npm
node scripts/npm_smoke.mjs build/binary/api-shadow/api-shadow      # --version and an MCP handshake (api-shadow.exe on Windows)
```

Releases publish to PyPI, npm and the MCP Registry from GitHub Actions; the version comes from `pyproject.toml`.

## Contributors

Thanks to everyone who has contributed to api-shadow. Want to join? Start with a [good first issue](https://github.com/Mehdi-charfi/api-shadow/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).

<a href="https://github.com/Mehdi-charfi/api-shadow/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=Mehdi-charfi/api-shadow" alt="api-shadow contributors">
</a>

## License

[MIT](LICENSE). Contributions are accepted under the same license.
