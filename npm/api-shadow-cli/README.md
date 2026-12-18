# api-shadow (npm)

**Catch every API change before your users do.** api-shadow records the real traffic your API receives, replays it against the new version and reports every difference as a path:

```
✗ GET /files/images/photo.png
  $.path  type_changed  "images/photo.png" (str) → ["images", "photo.png"] (array)
```

It works with **Express, Fastify, NestJS, Koa** or any HTTP server, in any language. This package ships a prebuilt program for your platform, so **no Python is needed**.

## Use it

```bash
# 1. record: put the proxy in front of the OLD version and use your app (or run your tests through it)
npx api-shadow-cli record --target http://localhost:3000 --port 8100 --session main

# 2. calibrate: replay against the OLD version twice to learn what is noise (timestamps, ids)
npx api-shadow-cli calibrate --baseline http://localhost:3000 --session main

# 3. replay against the NEW version: exits 1 on any real difference, so it works as a CI gate
npx api-shadow-cli replay --candidate http://localhost:3001 --session main
```

Add `--html report.html` to get a self-contained report to attach to a PR or keep as a CI artifact.

Or install it once in your project with `npm install --save-dev api-shadow-cli`, then run `npx api-shadow ...`.

## Use it from your AI agent (MCP)

```bash
npx api-shadow-cli setup
```

This registers the api-shadow MCP server with Claude Code, Cursor and Antigravity for the current project. Your agent can then replay the recorded traffic itself and can't call a migration done while anything differs.

## Supported platforms

Linux x64 and arm64 (glibc and musl/Alpine), macOS Intel and Apple Silicon, Windows x64. npm installs only the one that matches your machine (from the `@api-shadow/cli-<os>-<arch>` packages). Anywhere else, install the Python package: `pipx install api-shadow`.

The full documentation, including the Express 4 → 5 and Fastify 4 → 5 examples, is on [GitHub](https://github.com/Mehdi-charfi/api-shadow).
