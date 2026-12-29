# DevSwarm verification and release runbook

## Local checks and CI

[CI](../.github/workflows/ci.yml) declares push, pull request and manual checks on Ubuntu 24.04 with Python 3.11 and 3.13. Actions are pinned to release commits, checkout credentials are removed and contents are read-only. No provider secrets are needed. Review upstream changes before updating pins. Check the [hosted runs](https://github.com/thatcharoent-cloud/devswarm_se/actions) for the exact commit before making a release decision. Tests cover Docker invocation and failure handling with fixtures. Running a real sandbox image, browser tests and live inference are outside this workflow.

Start from a clean, trusted checkout with an empty dist directory and a fresh virtual environment. Keep personal environment files and target projects out of the build tree. Installation and isolated builds can access the package index. For a cached run, supply PIP_NO_INDEX and PIP_FIND_LINKS with all required wheels.

```bash
python -m pip install -e . "setuptools>=77.0.3" wheel build twine ruff==0.17.8
python -m pip check
devswarm config validate
devswarm providers doctor --mock
python -m compileall -q devswarm main.py scripts
python scripts/check_lint.py
python -m pytest -q -rs
python -m build
python -m twine check --strict dist/*
python scripts/check_dist.py dist
(cd dist && shasum -a 256 -c SHA256SUMS)
python scripts/smoke_wheel.py dist/*.whl
```

The lint check compares full default Ruff diagnostics by path, rule, message and count against [existing findings](../scripts/ruff-baseline.txt). Inspect `python scripts/check_lint.py --print` and remove resolved entries. Never regenerate the baseline to absorb new warnings. Archive verification compares shipped sources with tracked inputs and checks metadata, license and inventory. The smoke script installs into a separate virtual environment, runs the CLI outside the checkout and executes the calculator example. CI stores distributions, checksums, test XML and release evidence for seven days. Inspect before sharing. Do not upload target repositories or private logs.

## Release and promotion

In the same disposable checkout, run the local drill only on a trusted build.

```bash
devswarm release provenance --artifact dist/*.whl --output-dir evidence
devswarm release stage-and-rollback --artifact dist/*.whl --provenance evidence/provenance.json --output-dir evidence
devswarm release promote --provenance evidence/provenance.json --staging evidence/staging_record.json --rollback evidence/rollback_drill.json --owner ci-dry-run --output-dir evidence
```

Provenance binds a local SHA-256, Git HEAD, source scan and run ID. The self-generated SBOM lists the build environment, including development dependencies. Neither document is an external attestation. Staging extracts the same wheel into both test slots and measures a copy and CLI recheck. A different previous release and production recovery remain untested. The dry run records an awaiting-authorization decision. It grants no publication or deployment authority. Never pass live production authorization in CI. Publication requires separate owner review of the exact commit, CI results, artifact digests, notes and destination.

## Service Level Objectives

The maintainer owns release decisions. The illustrative 99% availability and ten-second local rollback goals are unmeasured service targets. For each drill, inspect the policy digest, CLI/config checks, staging result, artifact SHA and measured rollback time.

## Incident-to-Backlog Workflow

Stop promotion on failed checks, mismatched evidence, escaped defects or an incident. Privately record the affected commit, digest, impact, cause, corrective owner and reproduction. Add a regression and repeat verification before resuming. Review actual failures and release lead times weekly when there is activity. The DORA snapshot helper records supplied measurements only.

## Maintainer routine

Aim for a weekly review of genuine reports and pull requests. This is a planning cadence with no response guarantee. Move security concerns to the [private route](../SECURITY.md) and limit exposure of sensitive content. Request a sanitized reproduction. Track affected SHA, severity, owner decision, linked fix, regression and release. Close duplicates with the actual reference. Credit real contributors separately from maintainer work.

Ask another human to review external changes when practical. Check that changes stay in scope and that untrusted PRs receive no secrets or privileged execution. Reproduce safety-sensitive behavior independently in a disposable checkout. Require passing checks on the commit being considered and document significant decisions.

Only the owner can authorize settings changes or publication. Proposed after CI runs on the default branch, require both verify-and-package jobs (Python 3.11 and 3.13) by the names GitHub actually reports. Block force pushes and branch deletion. Prefer PRs and resolved discussions. Avoid making a solo maintainer depend on an unavailable second approver. Confirm the issue forms and security policy link render after the files reach the default branch.

Suggested labels include bug, docs, enhancement, good first issue, help wanted, needs reproduction and blocked. Reserve security for already public hardening work. Suggested description is “A Python CLI for human-reviewed development with scoped Git worktrees, approval gates and an offline demo.” Suggested topics are ai-agents, multi-agent-systems, developer-tools, software-engineering, git-worktree, llm and python. These recommendations make no remote changes.

### Recovering from model and QA failures

- When an outbound request is too large, the gateway removes older tool calls
  and their results together, preserving system and user instructions and the
  newest exchange. The complete filter runs again. If the remaining request
  still exceeds policy, split the task or reduce its input.
- A cloud response marked `finish_reason=length` is discarded before tool
  execution. Below 24,576 requested output tokens, the gateway retries once
  with up to twice the allowance, capped at 24,576. Both calls count towards
  spend. A budget refusal stops the retry. Other invalid outputs follow the
  existing validation and repair paths.
- QA receives Python interface names for approved contract and test paths.
  Generated tests with standard pytest skip or xfail markers are rejected.
  A failed RED check removes unchanged newly created drafts before the repair
  attempt so renamed tests cannot leave stale imports. External edits stop
  cleanup. Frozen suites remain subject to byte checks.
- Cloud reviewers can receive up to 42,000 serialized diff bytes, reduced
  for tighter outbound limits. A shortened diff cannot receive automatic
  approval. Inspect the full diff locally when manual review is required.
  Human specification, architecture and final acceptance decisions still apply.
