# Roadmap

The current branch includes a fixed Python demo, isolated Git changes, local verification and a GitHub Actions workflow. See the [ledger](IMPLEMENTATION_STATUS.md) for results and the [changelog](../CHANGELOG.md) for scope. Public release requires a separate owner decision.

**Near term** — Reproduce the offline path independently and check both CI jobs on the intended revision. Resolve onboarding failures before expanding the workflow.

**Next** — Subject to consent and a cost limit, qualify one provider configuration on a disposable public target. Freeze the user flow and independent checks first. Document actual model, limitations, cost and failure modes. Require browser evidence before making frontend claims.

**Later** — Consider requested integrations or a controlled comparison only after user feedback and an owner decision. A useful comparison would include a simple baseline and separate checks for function and review constraints. The motivation comes from [Agentless](https://arxiv.org/abs/2407.01489) and [SWE-Gate](https://arxiv.org/abs/2609.04167). Neither evaluates DevSwarm.

## Draft backlog

These are local proposals. No issue, external request or assignment is implied.

| ID and size | Motivation | Likely files | Acceptance check |
|---|---|---|---|
| B1 · small | Bug reporters cannot ask the CLI for its installed version. | main.py, scripts/smoke_wheel.py | Add --version. Verify output matches wheel metadata outside the checkout with no provider setup. |
| B2 · small | Catalog diagnostics are text only, which makes routing changes hard to compare. | devswarm/providers/doctor.py, main.py | Add opt-in JSON for mock diagnostics. Parse it in tests, show no keys or invented latency and keep the current text default. |
| B3 · small | The demo leaves disposable directories for inspection. New users need a safe cleanup procedure. | examples/mock_quickstart/README.md, tests/devswarm/test_demo.py | Document identifying the exact generated root and confirming evidence is no longer needed. Verify instructions on two fresh demos, preserving the other root. No wildcard deletion. |
| B4 · medium | Local evidence is macOS-specific while hosted jobs target Linux. | .github/workflows/ci.yml, docs/OPERATIONS_RUNBOOK.md | After owner checks free capacity, propose a manual macOS smoke job with read-only permissions. Record actual Python, architecture, install result and skip reasons. |
| B5 · small | The link check verifies file existence but misses broken section anchors. | tests/devswarm/test_configuration.py | Add a local anchor check with fixtures for duplicate headings, fenced examples and an invalid fragment. No network calls. |
| B6 · medium | The rollback drill currently uses one artifact twice. | devswarm/platform/release.py, tests/devswarm/test_milestone4_release.py | Exercise two distinct local wheels in disposable slots. Verify both digests and restored CLI version and block a wrong previous digest. No production promotion. |

Choose one item, confirm scope and follow [Contributing](../CONTRIBUTING.md).
