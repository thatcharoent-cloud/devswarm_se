# DevSwarm SE 0.3.0rc1

Draft for maintainer review. This candidate lets a developer follow a two-task change from a fixed brief to a Git diff, inspect independent test evidence and stop before merge. Try it without credentials or a Docker daemon.

## Install from local artifacts

Use Python 3.11+ and Git. In a new directory containing the verified wheel, source archive and SHA256SUMS from the same build, compare the manifest with the maintainer's recorded digests first. Dependency installation may use the package index.

```bash
shasum -a 256 -c SHA256SUMS
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./devswarm_se-0.3.0rc1-py3-none-any.whl
python -m pip check
python -c 'import devswarm; print(devswarm.__version__)'
devswarm --help
devswarm config validate
devswarm providers doctor --mock
python -m devswarm.demo
```

Expect version 0.3.0rc1, five configuration paths, a static catalog, a calculator change and three passing tests. Inspect the printed candidate and [verification steps](../examples/mock_quickstart/README.md). Main remains unchanged. For a source checkout follow the [README](../README.md). The example module ships in the wheel. The documentation and maintainer scripts live in the repository.

## Upgrade from the 0.2.0 development tree

Use a fresh environment and launcher directory. Preserve existing branches and private run data before switching versions. Finish or review old work in the original environment. Cross-version resume is unverified. Compare your YAML to current defaults and run validation before attempting a new run.

- Unknown adapters and bad role bindings can now fail at startup. Ollama remains unsupported. Verify model IDs and prices independently.
- Revisit provider and model consent. Live diagnostics require explicit authorization, and research requires separate opt-in. Never share code without permission. See [configuration](CONFIGURATION.md).
- Human approval is required for enabled specification and design gates and for final merge. Automatic design approval is refused. Incomplete tasks, altered evidence and stale checkpoints require investigation. Renew stale approvals after review.
- The dashboard stays on loopback. Clients relying on unguarded actions must follow the new request checks.

## Limits and release decision

The calculator uses scripted inference, review and command responses. The integrated fixture check runs real pytest against approved Git contents. This demonstrates orchestration and evidence handling only. Local runtime scope is macOS arm64 and Python 3.13. Live inference, arbitrary target safety, Docker, browser behavior, full-stack readiness and other platforms remain unverified. Cost estimates cannot guarantee a spending ceiling.

See the [changelog](../CHANGELOG.md), [security policy](../SECURITY.md) and [verification ledger](IMPLEMENTATION_STATUS.md). The [local drill](OPERATIONS_RUNBOOK.md) uses two copies of one wheel. Provenance is self-generated. There is no signed attestation or production rollback result.

### Owner checklist before publication

- [ ] Compare intended source SHA and both package digests with the handoff. Review the diff, private reporting route and linked documentation.
- [ ] Recheck public tags, releases and package availability. Verify publisher rights and never overwrite any version.
- [ ] Authorize a push separately and require both hosted CI jobs on that exact SHA. A merge or rebuild needs new evidence and corresponding digests.
- [ ] Review artifacts and logs for private data. Choose whether to keep this local, distribute from source, or authorize a tag and prerelease with matching artifacts.
- [ ] Decide on package registry publishing separately. Verify any actual public installation and links before announcing availability.
