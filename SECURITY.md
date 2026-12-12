# Security policy

## Reporting a vulnerability

**Please do not report security problems in public issues, pull requests or discussions.**

Report them privately through GitHub instead:

1. Go to the [Security tab](https://github.com/Mehdi-charfi/api-shadow/security) of this repository.
2. Click **Report a vulnerability**.
3. Describe the problem, how to reproduce it, and its impact.

Only the maintainer can see the report. You can expect an acknowledgement within 72 hours. We'll work with you on a fix and credit you in the release notes, unless you'd rather stay anonymous.

## Supported versions

Security fixes go into the latest release. Upgrade with `pip install -U api-shadow`.

## What counts

These are especially in scope:
- A recording that leaks secrets despite `--redact`, or `show` printing a secret without `--no-redact`
- A way for replay, `run_replay` or another MCP tool to run commands, reach non-local hosts, or send unsafe methods without the human-set flags (`--reset-cmd`, `--allow-unsafe`, `--i-know-this-is-not-local`)
- The proxy exposing more than it should

Not security issues: wrong diff results or crashes on malformed input. Report those as normal bugs.
