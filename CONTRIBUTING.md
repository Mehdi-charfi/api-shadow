# Contributing to api-shadow

Thanks for helping! Contributions of every size are welcome: bug reports, docs, examples and features.

## Where to start

- Browse the [good first issues](https://github.com/Mehdi-charfi/api-shadow/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).
- **Comment on an issue before starting work.** The maintainer will assign it to you, so two people don't build the same thing.
- For a bigger idea, open an issue first so we can agree on the design.

## Development setup

```sh
git clone https://github.com/<you>/api-shadow && cd api-shadow
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Before you open a pull request

```sh
pytest                 # every test must pass
ruff check src tests   # lint must be clean
```

- Add tests for any behavior you change. Bug fixes need a test that fails without the fix.
- Keep the pull request focused on one change.
- Update `README.md` if you add or change a command or option.
- Run `./examples/demo.sh` if you touch record, calibrate or replay.

## Design rules

Changes that break these won't be merged:

1. **Deterministic core.** No LLM calls or network services inside the diff and replay engine.
2. **Honest results.** Never silently pass something that wasn't verified: report it as `SKIPPED` with a reason.
3. **Safe by default.** Unsafe methods, reset commands and non-local targets are opt-in flags set by a human, never by an MCP tool call.
4. **Secrets stay out of output.** Redaction is on by default in `show`; recordings are never modified when displayed.
5. **Small dependency footprint.** Please ask in an issue before adding a dependency.

## Review

The maintainer reviews every pull request, and CI runs on Linux, macOS and Windows. First-time contributors' CI runs start once approved. Merged contributors are credited in the release notes.

By contributing, you agree that your work is released under the [MIT license](LICENSE) and you agree to follow the [code of conduct](CODE_OF_CONDUCT.md).
