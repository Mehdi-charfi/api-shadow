
# Express 4 vs Express 5 Migration Demo

This example demonstrates how API behavior can change when migrating
from Express 4 to Express 5.

It uses [api-shadow](https://github.com/Mehdi-charfi/api-shadow)
to record requests against Express 4, calibrate the baseline, and
replay the same requests against Express 5.

## Requirements

- Node.js 18 or later
- npm
- api-shadow: either the npm package (no Python needed) or the Python package
  installed from the repository (Python 3.10 or later)
- Git Bash or another Bash-compatible shell

## Project Structure

```text
express-v4-v5/
├── v4/
│   ├── app.js
│   ├── package.json
│   └── package-lock.json
├── v5/
│   ├── app.js
│   ├── package.json
│   └── package-lock.json
├── traffic.js
├── demo.sh
└── README.md
```

## Installation

Install Express 4 dependencies:

```bash
cd examples/express-v4-v5/v4
npm ci
```

Install Express 5 dependencies:

```bash
cd ../v5
npm ci
```

Return to the repository root before running the demo.

## Run the Demo

From the repository root:

```bash
bash examples/express-v4-v5/demo.sh
```

With the npm package, no Python needed:

```bash
API_SHADOW_BIN="npx -y api-shadow-cli" bash examples/express-v4-v5/demo.sh
```

The script automatically:

1. Starts the Express 4 application.
2. Records traffic through the api-shadow proxy.
3. Calibrates the recorded baseline against Express 4.
4. Starts the Express 5 application.
5. Replays the recorded requests against Express 5.
6. Reports behavioral differences.

## Migration Differences

### 1. Wildcard Route Matching

Express 4:

```js
app.get("/files/*", (req, res) => {
  res.json({ path: req.params[0] });
});
```

Express 5:

```js
app.get("/files/*filepath", (req, res) => {
  res.json({ path: req.params.filepath });
});
```

For `/files/images/photo.png`, Express 4 returns a string,
while Express 5 returns an array of path segments.

### 2. Query Parsing

Request:

```text
/search?filter[name]=saif&filter[active]=true
```

Express 4 uses the `extended` query parser by default.
It parses bracket notation into nested objects.

Express 5 uses the `simple` query parser by default.
It keeps bracket notation as literal query parameter keys.

### 3. Async Error Handling

Express 4 requires rejected promises from async route handlers to be forwarded to error-handling middleware, for example using `try/catch` and `next(error)`.

Express 5 automatically forwards rejected promises from async route handlers to error-handling middleware.

Both applications run in production mode in this demo, so their default error handlers return the same HTTP 500 response without exposing stack traces.

The replay confirms that the migrated async error handler preserves the same behavior across both versions.

## Expected Results

The replay should detect two behavioral differences:

- Wildcard route parameter format: Express 4 returns a string, while Express 5 returns an array.
- Query parsing: Express 4 parses bracket notation into nested objects, while Express 5 keeps bracket notation as literal keys.

The async error handling comparison should pass because both applications return the same production-mode HTTP 500 response.

Expected replay result:

**3 passed · 2 failed · 0 skipped**

A replay exit code of `1` is expected because the two detected differences are intentional migration findings.

## What This Demonstrates

api-shadow helps identify response contract changes during framework
migrations by comparing recorded requests against a candidate version.
