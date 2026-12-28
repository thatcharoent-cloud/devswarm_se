# Changelog

## Unreleased

- Review uses the checked Git commit and both sides of renames. Automatic fixes must stay within the original task scopes.
- Reject malformed gate settings, unsafe file arguments, invalid cost reports and incomplete release checks. The dashboard blocks approval when it cannot verify current readiness.

## [0.3.0rc1](docs/RELEASE_NOTES.md) — local candidate

### Added

- Offline calculator walkthrough with disposable Git branches, independent fixture tests and optional human design pause (71ff6c9).
- Tracked CI, Ruff regression baseline and distribution inventory and installation checks (2038cd8).
- Contributor guidance, private reporting policies, issue forms and maintainer workflow (a0aa2b8).

### Changed

- Provider diagnostics separate the offline catalog from explicit live probes. Configuration validates actual role bindings and bundled defaults (0b870a8, 1183bb9).

### Fixed

- Generated review and resume instructions now use the installed CLI. Approval stops if Git cannot check or save local changes.

- Required E2E evidence, frozen QA files and stale task checkpoints now block unsafe completion (1183bb9).

### Security

- Scoped cloud grants, separate research consent, nested redaction, loopback dashboard action checks and stricter approval and release evidence (1183bb9).

## 0.2.0 development baseline

The source at ecedce5 identified itself as 0.2.0. It already included task worktrees, review, readiness, OpenRouter integration and browser evidence checks. This entry records source history only. It makes no claim about prior publication.

See the [verification ledger](docs/IMPLEMENTATION_STATUS.md) for tested scope.
