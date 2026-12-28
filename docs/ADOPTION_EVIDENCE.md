# Adoption evidence

## 2026-12-28 UTC

The public repository and the unpublished candidate are different snapshots. Maintainer-side testing establishes local reproducibility only.

| Measure | Observation | Source and boundary |
|---|---|---|
| Public repository | Public, 0 stars, 0 forks | [GitHub metadata](https://api.github.com/repos/thatcharoent-cloud/devswarm_se). Awareness only. |
| Visible issues and PRs | 0 returned across all states | [Issues including PRs](https://api.github.com/repos/thatcharoent-cloud/devswarm_se/issues?state=all). No triage time available. |
| Public releases | 0 releases, 0 tags | [Releases](https://api.github.com/repos/thatcharoent-cloud/devswarm_se/releases) and [tags](https://api.github.com/repos/thatcharoent-cloud/devswarm_se/tags). Local 0.3.0rc1 is unpublished. |
| Package downloads | Unknown | [PyPI metadata](https://pypi.org/pypi/devswarm-se/json) returned 404. No download inference. |
| Reproducibility | Local source and installed-wheel checks passed | See [verification ledger](IMPLEMENTATION_STATUS.md). Independent walkthrough pending. |
| External feedback, contributors and actual usage | Unknown | No independent usage or feedback verified in this review. |

## Monthly review

Append a dated snapshot when the maintainer reviews public evidence. Include exact sources, revision and limits. Distinguish unique external contributors from maintainer work. Treat clones, bots and downloads as noisy indicators. Do not track individuals or add telemetry. Use consented summaries without personal identifiers.

The [pilot](PILOT.md) relies on voluntary participation by interested developers. No direct outreach or targets. Record whether a participant finished independently, where they stopped and any missing integration. Lack of demand is a reason to reconsider the workflow.

For each real report, link the public issue or a private non-identifying reference, affected SHA, impact, reproduction, decision, fix commit, regression result and release. Prioritize safety issues and blocked onboarding. Route undisclosed vulnerabilities privately. Only add a case after a report exists.
