# Fastify 4 to 5 migration demo

Both versions return HTTP 200 for `GET /products/books;sort=price`, but only
Fastify 4 sees a request to sort books by price. This demo uses api-shadow to
catch the change in the JSON response.

## Run the demo

Use Node.js 22 or later, npm, Bash (Git Bash on Windows), and Python 3.10 or
later for the local api-shadow CLI. From the repository root, set up the CLI
if you haven't already:

```bash
python -m venv .venv
source .venv/bin/activate  # Git Bash on Windows: source .venv/Scripts/activate
python -m pip install -e .
```

Install the locked dependencies for both apps and run the comparison:

```bash
npm ci --prefix examples/fastify-v4-v5/v4
npm ci --prefix examples/fastify-v4-v5/v5
bash examples/fastify-v4-v5/demo.sh
```

The script uses the repository's `.venv` by default. To use another CLI
instead, set `API_SHADOW_BIN` to an executable path or a command such as
`npx -y api-shadow-cli` when the npm package is available.

## What happens

1. `traffic.js` sends four GET requests through the recording proxy on port
   8100 to Fastify 4 on port 4000.
2. api-shadow repeats the requests against Fastify 4 to check for values that
   vary between runs.
3. api-shadow replays the recording against Fastify 5 on port 4001 and
   compares the responses. Each run gets its own session under
   `examples/fastify-v4-v5/.api-shadow/`.

You can override the ports with `PROXY_PORT`, `V4_PORT`, and `V5_PORT`.

## What changed

Both apps return the category from the URL path and the parsed query object.
The health check, `/products/books`, and `/products/books?sort=price` all
match. Replace the `?` with a semicolon and the same handler returns different
JSON for `/products/books;sort=price`.

**Fastify 4** treats the semicolon as the start of the query.

```json
{ "category": "books", "query": { "sort": "price" } }
```

**Fastify 5** keeps the semicolon and everything after it in the category.
The route still matches, but the query is empty.

```json
{ "category": "books;sort=price", "query": {} }
```

The replay reports two differences in one response:

```text
GET /products/books;sort=price
  $.category value_changed "books" -> "books;sort=price"
  $.query.sort missing_key "price" -> <missing>
3 passed · 1 failed · 0 skipped
```

The replay exits with code 1 because it found a difference. The demo exits
with code 0 only when it verifies the expected change and the other three
requests pass.

Clients can use `?sort=price` on both versions. If older clients still send
semicolons, Fastify 5 supports
[`routerOptions.useSemicolonDelimiter`](https://fastify.dev/docs/latest/Reference/Server/#usesemicolondelimiter)
to restore the earlier behavior.
