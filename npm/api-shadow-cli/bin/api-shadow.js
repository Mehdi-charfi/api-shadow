#!/usr/bin/env node
// Launcher for the api-shadow npm package. It runs the prebuilt api-shadow program from the
// platform package npm installed (@api-shadow/cli-<os>-<arch>), passing arguments, stdio,
// signals and the exit code straight through. No Python is needed.
"use strict";

const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const pkg = require("../package.json");

const PLATFORMS = {
  "linux-x64": "@api-shadow/cli-linux-x64",
  "linux-arm64": "@api-shadow/cli-linux-arm64",
  "linux-x64-musl": "@api-shadow/cli-linux-x64-musl",
  "linux-arm64-musl": "@api-shadow/cli-linux-arm64-musl",
  "darwin-x64": "@api-shadow/cli-darwin-x64",
  "darwin-arm64": "@api-shadow/cli-darwin-arm64",
  "win32-x64": "@api-shadow/cli-win32-x64",
};
const FALLBACK = "Or install the Python package instead: pipx install api-shadow";

function fail(message) {
  process.stderr.write(`api-shadow: ${message}\n`);
  process.exit(1);
}

function isMusl() {
  if (process.platform !== "linux") return false;
  try {
    return !process.report.getReport().header.glibcVersionRuntime;
  } catch {
    return false;
  }
}

function findBinary() {
  const override = process.env.API_SHADOW_BINARY;
  if (override) return override;
  const key = `${process.platform}-${process.arch}${isMusl() ? "-musl" : ""}`;
  const name = PLATFORMS[key];
  if (!name) {
    fail(`there is no prebuilt api-shadow for ${key}. ${FALLBACK}`);
  }
  let dir;
  try {
    dir = path.dirname(require.resolve(`${name}/package.json`));
  } catch {
    fail(
      `the ${name} package is not installed. It is an optional dependency of ${pkg.name}: ` +
        `reinstall without --no-optional / --omit=optional. ${FALLBACK}`
    );
  }
  const exe = path.join(dir, "bin", "api-shadow", process.platform === "win32" ? "api-shadow.exe" : "api-shadow");
  if (!fs.existsSync(exe)) fail(`${exe} is missing; reinstall ${pkg.name}. ${FALLBACK}`);
  if (process.platform !== "win32") {
    try {
      fs.accessSync(exe, fs.constants.X_OK);
    } catch {
      try {
        fs.chmodSync(exe, 0o755); // some package managers drop the executable bit
      } catch {
        /* spawn reports the error below */
      }
    }
  }
  return exe;
}

const exe = findBinary();
const child = spawn(exe, process.argv.slice(2), {
  stdio: "inherit",
  // `api-shadow setup` writes this pinned npx command into MCP client configs.
  env: { ...process.env, API_SHADOW_NPM: `${pkg.name}@${pkg.version}` },
});

// Pass signals on, so Ctrl+C or `kill -INT` stops the proxy cleanly. On Windows the console
// already delivers Ctrl+C to the child: only keep this process alive until it exits.
for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(signal, () => {
    if (process.platform === "win32" && signal === "SIGINT") return;
    try {
      child.kill(signal);
    } catch {
      /* already gone */
    }
  });
}

child.on("error", (err) => fail(`cannot start ${exe}: ${err.message}`));
child.on("exit", (code, signal) => {
  if (signal) {
    process.removeAllListeners(signal);
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code === null ? 1 : code);
});
