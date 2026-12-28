# Contributing to DevSwarm SE

Start with the [calculator](examples/mock_quickstart/README.md) or a small item in the [draft backlog](docs/ROADMAP.md). Follow the [code of conduct](CODE_OF_CONDUCT.md). Send vulnerabilities [privately](SECURITY.md).

## Reproduce the offline checks

Use Python 3.11+ and Git in a clean clone. Start a shell without provider credentials or a local .env. On macOS or Linux, run the following from the repository root. Installation can use the package index. Tests use disposable repositories and a local build backend.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e . "setuptools>=77.0.3" wheel build twine ruff==0.17.8
python -m pip check
export PYTHON_DOTENV_DISABLED=1
export GIT_AUTHOR_NAME="DevSwarm Fixture" GIT_AUTHOR_EMAIL=fixture@example.invalid
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=init.defaultBranch GIT_CONFIG_VALUE_0=main
devswarm config validate
devswarm providers doctor --mock
python -m devswarm.demo
python -m compileall -q devswarm main.py scripts
python scripts/check_lint.py
PIP_NO_INDEX=1 python -m pytest -q -rs
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0
```

Use a dedicated temporary shell for those exports. Close it before making your own commits. For distribution changes also run the [build and install checks](docs/OPERATIONS_RUNBOOK.md). Never update the lint baseline to hide new diagnostics.

## From failure to review

1. Check existing issues. Reproduce with a tiny, redistributable fixture. Give the commit or version, Python, OS, mock or cloud mode, sanitized steps, expected behavior, actual result and a focused test. Leave out private source, credentials, run directories and raw logs. Never invent measurements or usage.
2. Work on a topic branch. Keep the diff to one problem. Add a regression that fails before the fix. Preserve deterministic validation, scoped worktrees, required human gates and independent tests. Update both YAML trees when defaults change.
3. Open a PR describing the risk, evidence and any skipped checks. Link a real issue if applicable. The maintainer reviews scope, independent evidence and safety before deciding on merge. Expect requests to revise or reproduce. Do not approve your own change on another person's behalf.
4. Submit only material you can license under [MIT](LICENSE). Retain copyright notices, identify borrowed material, include its license and attribution and check compatibility.

## Provider adapters

Discuss the need and privacy implications first. Follow BaseProvider in devswarm/providers/base.py. Normalize message, tool, usage and error handling. Keep credentials in environment variables. Register only an explicit provider type and validate configuration and packaged defaults together. Route inference through CloudGateway with accurate content classes, pricing and consent. No silent provider fallback.

Use synthetic HTTP responses as in tests/devswarm/test_providers.py. Cover malformed responses, timeouts, rate limits, token accounting, redaction, unknown configuration and refusal before network access. Run `python -m pytest -q tests/devswarm/test_providers.py tests/devswarm/test_outbound_filter.py` plus the full suite. Never require a real key, billable call or private project for CI.
