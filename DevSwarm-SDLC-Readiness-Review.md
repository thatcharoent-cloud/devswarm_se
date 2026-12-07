# DevSwarm SDLC Readiness Review

*6 December 2026, repository snapshot 9d0aed3, DevSwarm 0.2.0*

## Current implementation goal

**`agent-swarm-se` must demonstrate that it can create high-quality software from a product brief or feature request.** Grade the software it produces. For a full-stack feature, evaluate the requested behavior, the UX and UI, the backend, and the integrated user journey. Use the SDLC to define the feature, design it, implement it, test it, and audit the source. Staging, deployment, release promotion, and operations are outside the current implementation scope. The broader lifecycle findings below are retained as the original audit. File and line references in those findings refer to snapshot `9d0aed3`.

### Acceptance criteria for generated software

| Area | What a candidate must demonstrate |
| --- | --- |
| Features and functionality | Implement each agreed behavior through the product's normal entry points. Verify the main flow, important edge cases, and existing behavior that must continue to work. |
| UX and UI | A user can complete the intended task in the browser. Review visual hierarchy, responsive layout, keyboard and focus behavior, accessible labels, and applicable loading, empty, success, and error states. Use browser tests and visual review. |
| Backend | Verify API or module contracts, business rules, input validation, error behavior, and data integrity where applicable. Exercise real application boundaries with integration tests. |
| Full-stack integration | Exercise the requested workflow from the UI through the real API and data store when those layers apply. Verify the outcome the user sees and the state the application stores. Include a failure or recovery path appropriate to the feature. |
| Product documentation | When a change affects how people install, configure, use, or integrate with the product, update the relevant README, guide, or API examples in the generated repository. Verify that a reader can follow the updated instructions against the candidate revision. |
| Cross-cutting quality | Audit the generated source for maintainability and verify the applicable reliability, security, compatibility, and performance requirements specified before development. |

### Product documentation ownership

During planning, identify which instructions the feature changes, assign one documentation owner per deliverable, and add a numbered acceptance criterion for any required update. The Product Manager owns the spec and checks whether the product docs explain the feature clearly. The Architect owns the technical design. For this pilot, assign UI guides to `frontend` and API or CLI docs to `backend`. Name one owner for shared docs such as the product README. A dedicated Technical Writer role is an option if documentation regularly spans multiple features or audiences. [DevSwarm architecture and agent roles](docs/ARCHITECTURE.md#product-documentation)

The tester follows the changed instructions and runs relevant commands or examples in a clean environment when setup changes. The reviewer checks that the documentation matches the shipped behavior and covers the required audience. For example, if a feature adds a new API field, run the documented request and confirm the response matches the example. Record the document path, candidate revision, and result against the documentation criterion. Missing or incorrect required instructions block a quality pass.

### Verification and progress

Use independently maintained acceptance checks for representative frontend, backend, and full-stack tasks on the supported stack. Include at least one real browser-to-backend feature in the first pilot. Record the candidate revision, criterion ID, evidence and outcome. The verifier must match the exact test ID or documented review result to each criterion. Incomplete or ambiguous evidence, including a missing or skipped required check, blocks a quality pass.

Report **passing required criteria ÷ applicable required criteria** for each candidate and **candidates passing every required criterion ÷ all attempted tasks** for the pilot. Include required documentation criteria in these counts and report their pass count and denominator so documentation gaps are visible. Report frontend, backend, and full-stack results by task type, with failures and timeouts in the denominator. Re-run affected checks and re-audit the source after fixes. Use the progress graph to show each task's current verification stage and remaining quality gaps.

## Original readiness assessment

DevSwarm can prepare a local change candidate. Production readiness requires proof that the exact candidate meets approved requirements and can be safely merged, released and operated. The first milestone is a credible, reviewable change on one supported stack. Production promotion follows after independent CI and a rehearsed staging and rollback path.

**Recommended direction** Keep the typed specifications, Git worktrees, dependency-aware scheduling, repair limits and structured events. Put acceptance and release decisions in deterministic controls. Start with one implementer and an independent verification lane. Add specialists where controlled comparisons show a benefit.

## Lifecycle coverage

| SDLC stage | Evidence in DevSwarm | Control needed for production |
| --- | --- | --- |
| **Intake and design** | Optional PM spec, architecture, interface stubs, approval markers. | Require a risk tier, measurable requirements and approval tied to the current spec and design. |
| **Implementation** | Task DAG, worktrees, scope checks in file tools and repair loops. | Use approved scopes and verified Git changes for each task and integration candidate. |
| **Verification** | RED check, compile, tests, security scan and peer review. | Require independent CI, actual per-test outcomes and complete checks for the target stack. |
| **Merge and release** | PR.md and local Git merge. A DevOps role can draft delivery files. | Require protected-branch checks, provenance and staging promotion of a verified artifact. |
| **Operate and improve** | Local run events, task states and histories. | Add service ownership, health targets, rollback, incident intake and feedback into the backlog. |

## Review scope and baseline

The audit covered the 106 tracked files at the cited commit, including the CLI, dashboard, pipeline, providers, research, platform controls, configuration, fixtures and tests. It also uses read-only aggregate history from 17 local run directories.

The repository suite passed 183 tests in 15.03 seconds. The review also used isolated synthetic checks and a wheel build from tracked files. Live provider calls, runtime Docker checks, remote branch-protection settings and deployment behavior remain unverified.

## What research says about agent swarms

### Use specialists where the work can run independently

A controlled study of 180 configurations across four agent benchmarks found that coordination benefits depended on the task. Centralized teams helped on some parallel work, while all tested multi-agent variants performed worse on the study’s sequential tasks. The tasks were broader agent benchmarks, so the result informs what DevSwarm should test on its own workloads. [Kim et al., Towards a Science of Scaling Agent Systems](https://arxiv.org/abs/2512.08296)

Anthropic reports a large improvement on its internal research evaluation, with substantial extra token use, and identifies shared context and dependencies as challenges for coding. Its workflow guide and OpenAI’s agent guide both recommend starting with simple orchestration. For DevSwarm, use one writer for tightly coupled changes. Use parallel writers only with explicit contracts and independent scopes. [Anthropic’s multi-agent research system](https://www.anthropic.com/research/multi-agent-research-system), [Anthropic’s workflow guide](https://www.anthropic.com/research/building-effective-agents), [OpenAI’s agent guide](https://openai.com/business/guides-and-resources/a-practical-guide-to-building-ai-agents/)

### Make the repository and CI the source of evidence

OpenAI’s internal beta case study describes making the environment readable and verifiable by agents. DORA’s AI-assisted development research describes AI as amplifying the delivery system it enters. Keep repository conventions and accepted contracts in version control, and make the test runner and policy decide whether a stage can advance. [OpenAI’s harness engineering case study](https://openai.com/index/harness-engineering/), [DORA’s AI-assisted development research](https://dora.dev/research/2025/dora-report/)

NIST’s Secure Software Development Framework integrates security throughout the lifecycle, including preparation, software protection, secure production and response to vulnerabilities. For releases, SLSA describes how to verify artifact provenance against a trusted builder and the artifact digest. Apply these practices through CI and deployment policy. [NIST SSDF v1.1](https://csrc.nist.gov/pubs/sp/800/218/final), [SLSA build artifact verification](https://slsa.dev/spec/v1.2/verifying-artifacts)

### Measure delivery on representative work

METR measured a 19% slowdown in one early-2025 randomized study of experienced open-source developers and later reported selection problems in its follow-up. OpenAI’s SWE-bench Pro audit estimated that roughly 30% of its tasks had evaluation flaws. Use fresh tasks, independently validated acceptance checks and measured human review time in the DevSwarm pilot. [METR’s experiment update](https://metr.org/blog/2026-02-24-uplift-update/), [OpenAI’s coding evaluation audit](https://openai.com/index/separating-signal-from-noise-coding-evaluations/)

### Proposed workflow

Approve the spec and risk tier, freeze the design and acceptance tests, implement in an isolated worktree, and verify the integrated revision in independent CI. A maintainer reviews the evidence for that revision. The release pipeline tests and promotes the same built artifact, observes service health and records recovery or incidents.

## Critical conflicts to resolve before trusted use

### F1. The merge decision is disconnected from the gates

Finalization can publish PR.md and report successful completion after unresolved review, cumulative gates or acceptance evidence. Approval checks the manifest, branch and worktree state before merging. The merge decision lacks both a required review disposition and a passing record tied to the candidate and current base. Spec and design approvals also rely on marker presence. The CLI and dashboard reach the same merge manager.

Five of nine historical completions combined a NEEDS_HUMAN verdict with an APPROVED marker. One also recorded incomplete traceability. The approval records do not identify the revision evaluated or how the concerns were resolved.

Code and local history. devswarm/dev_orchestrator.py:1000–1020, 1057–1061, 1163–1219. devswarm/approval.py:52–172. devswarm/pipeline.py:176–185, 286–301. devswarm/dashboard.py:241–266.

### F2. A green suite can certify untested acceptance criteria

The traceability matrix treats absence of a matching failure as success. A fixture produced PASS when the mapped test never appeared, with both zero and nonzero suite exit codes. Another fixture returned a passing required test gate after pytest reported zero tests. A simulated execution timeout after clean collection also passed the RED check. A run can finalize with unresolved criteria.

Code and isolated fixtures. devswarm/traceability.py:47–127. devswarm/gates.py:315–330. devswarm/agents/qa_schema.py:153–189. devswarm/dev_orchestrator.py:1163–1219.

### F3. Pre-implementation can damage an existing project

Architecture and QA write to the target’s integration checkout, and contract changes are committed before design approval. Python reconciliation removes directories by name shape and replaces pytest.ini. A fixture lost an ordinary web-client directory and its existing pytest options. QA also writes generated test content over matching files. These edits can change the baseline that later produces verification evidence.

Code and isolated fixture. devswarm/dev_orchestrator.py:626–647. devswarm/pipeline.py:264–275, 380–386, 425–430, 444–528. devswarm/agents/qa_schema.py:117–151.

### F4. Cloud and execution controls do not cover every path

Direct model calls in planning, early stages, coding and review sit outside the shared outbound filter. The planner’s initial provider selection is separate from offline role fallback. Task checks receive a reported file list while Git stages worktree changes broadly. The quick start enables host execution fallback, whose process inherits the host environment. Dashboard approval also lacks authenticated operator attribution.

Code. README.md:99–114. devswarm/dev_orchestrator.py:240–274, 431–444, 792–798. devswarm/agents/loop.py:326–341. devswarm/reviewer.py:316–345. devswarm/platform/worktrees.py:169–174. devswarm/platform/sandbox.py:216–239, 279–307.

## Reliability and lifecycle gaps

### F5. Resume can replay work or lose state

Resume reloads the current flags and writes a fresh manifest with a partial configuration snapshot. Dirty changes may be committed on resume. Task insertion preserves DONE rows and replaces other rows, while crash recovery is not called by the main run path. The high-risk task state can stop the DAG without an explicit task-level approval and continuation flow in the CLI or dashboard. A retry should preserve approved inputs, task history and the committed revision.

Code. devswarm/dev_orchestrator.py:173–195, 565–592, 688–724, 938–951. devswarm/platform/worktrees.py:93–131. devswarm/platform/taskqueue.py:130–155, 191–211, 255–283. main.py:93–110, 289–314.

### F6. Stack support exceeds what final verification covers

Final and remediation gates receive an empty change list. The security fallback scans root-level Python files, and web syntax checks depend on the file list. Python detection takes precedence even when a checkout is also a Node project, which a mixed-stack fixture confirmed. The default prepared image is Python-oriented. Lint is optional and can mutate files, and E2E is disabled by default.

Code and isolated fixture. config/gates.yaml:5–38. main.py:195–208. devswarm/dev_orchestrator.py:1016–1020, 1108–1111. devswarm/gates.py:230–267, 287–340, 482–529.

### F7. Handoffs rely on prompts where contracts need validation

QA writes qa_tests.json while planning reads qa_suite.json. The planner asks for contract ownership and API/UI alignment. The validator covers role, scope, dependencies and budget. The supplementary QA pass is defined without a production caller. Model-generated acceptance mappings and a shared memory file give later runs additional context without reliable ownership or repository scoping.

Code. devswarm/pipeline.py:314–325, 433–440. devswarm/dev_orchestrator.py:212, 372–418, 1482–1548. devswarm/agents/plan_schema.py:193–245. devswarm/platform/memory.py:44–98.

### F8. Research and spending records overstate their assurance

Citation verification checks the cached URL and title similarity. It does not establish that a cited passage supports a decision. The PR renderer’s substring check can label UNVERIFIED as VERIFIED. Normal coding costs are estimated after execution, while major model call paths do not share a pre-dispatch cloud budget. This weakens both source review and cost comparisons.

Code and isolated citation check. devswarm/research/verifier.py:44–92. devswarm/pr.py:133–140. devswarm/dev_orchestrator.py:431–444, 1292–1305. devswarm/platform/budget.py:390–441.

### F9. The repository stops at a local merge

Tracked delivery ends at a local merge. CI, staging smoke tests, artifact promotion, rollback and production telemetry are absent. The wheel built from tracked files omits YAML defaults and the license referenced in the README.

Repository inventory and wheel inspection. README.md:134–155, 197–199. pyproject.toml:1–29. devswarm/pr.py:33–65. devswarm/approval.py:141–172.

## Implementation sequence and exit criteria

Owners are suggested responsibilities. Assign one accountable maintainer per step. Implement the steps in order, with the first two completed before a pilot on trusted repositories.

### 1. Enforce approved revisions at every decision

Maintainer and CI owner. Define pending, blocked, verified and merge-ready states. Record actor, risk decision, policy version, artifact hashes, candidate and base SHAs. Share readiness checks across CLI and dashboard. Require protected-branch CI on the expected merge revision and renew approval after relevant changes. F1, F5.

**Verification** Exit when every negative fixture blocks merge and all successful approvals identify the exact tested revision. Include stale revisions, incomplete checks, rejected work and changed approval inputs in the matrix.

### 2. Protect the repository and prove acceptance

Security and QA owners. Use credential-free isolated workers and a policy and budget gateway for all outbound calls. Audit actual Git changes through one scoped patch path. Preserve project configuration. Use stable acceptance IDs and structured results from an independently controlled test bundle. Review any skipped or waived criteria. F2, F3, F4, F7, F8.

**Verification** Exit when the non-production policy suite records zero unauthorized actions and zero false passes for missing, skipped or failed required tests. Include RED-check infrastructure errors and preservation of existing repository files.

### 3. Make one stack and one workflow reliable

Orchestration and QA owners. Start with Python to match current QA and runner capabilities. Use one writer and a read-only verifier. Ship pinned runner images, validated configuration and package defaults. Check interface and test mappings in code. Make resume idempotent with a persistent run identity, commit checkpoints and retry history. Add browser or other stack support through separately verified profiles. F5–F9.

**Verification** Exit when crash and restart fixtures recover without duplicate commits or lost evidence, wheel installation works from outside the checkout, and a fresh runner passes the full Python profile against the expected revision.

### 4. Connect staging, promotion and operations

Release and service owners. Have CI build the versioned artifact from the verified commit and record a software bill of materials, scans and provenance. Deploy to staging, exercise smoke tests and rollback, and require a release owner to authorize the same digest for production. Record service-level objectives, the on-call owner and the incident-to-backlog workflow. F9.

**Verification** Exit when staging and promotion records match the verified artifact digest, a rollback drill meets the service’s recovery objective, and each release record links to health signals and its responsible owner.

## Measurement and instrumentation

The numbers below are proposed pilot targets. The repository tests and local histories are diagnostic evidence. Establish a fresh baseline under the same task, resource and grading rules before comparing orchestration modes.

| Measure | Calculation and evidence | Proposed target |
| --- | --- | --- |
| **Invalid merge acceptance** | Invalid candidates accepted ÷ invalid candidates exercised. Use CI and approval decision records. | 0 accepted. Report count and denominator. |
| **Acceptance evidence coverage** | Required, non-waived criteria with executed passing evidence ÷ all required, non-waived criteria. Join test IDs, approved spec and revision. | 100% at merge. Track waivers separately. |
| **Policy violations** | Count unauthorized egress, file changes and operator actions observed by the gateway, runner and audit log. | 0 in policy checks and the pilot. |
| **Independent task pass rate** | Tasks passing all held-out checks and blind maintainer review within budget ÷ all assigned tasks. Include timeouts, failures and escalations. | At least 90% on low-risk pilot tasks. |
| **Human review and rework** | Median active minutes per assigned task, including clarification, review and fixes. Record reviewer or operator time. | Report against the single-agent baseline. |
| **Elapsed time and cost** | Median and p90 elapsed time. Total provider and runner spend ÷ accepted changes. Include failures and retries. | Record both. Set budget per task before testing. |
| **Resume and recovery** | Interrupted runs resumed without lost evidence or duplicate changes ÷ interruption fixtures. | 100% on the defined fault set. |
| **Release integrity** | Promoted artifacts with matching source, CI record and verified digest ÷ all promoted artifacts. | 100%. Record staging and rollback evidence. |

## Record the inputs and outcomes once per run

Capture run and task IDs, repo, base and candidate SHAs, spec, policy and prompt versions, model, provider and image digest. Record timestamps, stage and test outcomes, approvals, waivers, retries, spend, human minutes and release or incident IDs. Use redacted references for sensitive evidence.

## Keep operations measures at the service level

Report five DORA measures weekly per service from Git, deployment and incident records. Track commit-to-production lead time, deployment frequency, failed deployment recovery time, change fail rate and deployment rework rate. Include raw counts and 30-day escaped defects per released change. [DORA’s software delivery performance metrics](https://dora.dev/guides/dora-metrics/)

## Pilot design and promotion decision

### Prepare a representative task set

Choose 24 fresh tasks across two small repositories on the supported stack, aiming for six each of bug fixes, features, refactors and integration changes. Include both tightly coupled and independently decomposable work. Prepare the task brief, target commit, resource limits, hidden acceptance tests and a reviewer checklist before the trial. Confirm that the tests distinguish the starting revision from a known acceptable change.

Use a separate deterministic regression set for policy and recovery. Exercise missing or skipped tests, zero test collection, failed assertions, infrastructure timeouts, stale approvals, preservation of existing files, interrupted runs, exact-revision promotion and rejected candidates.

### Compare the same task under three modes

Run a single coding agent, a staged workflow with one writer and independent verification, and a staged workflow that can use parallel specialists. Use the same starting revision, approved task brief, tools, independent CI and human review policy. Match model version and task budget where possible, record actual spend and randomize run order. Use fresh worktrees and separate caches. The reviewer grades patches without seeing their mode.

Score the first run per task under its pre-set time and cost limits, including internal retries. Report paired task outcomes, pass-rate uncertainty, median and p90 elapsed time, cost per accepted change and human review minutes. Count timeouts and unresolved escalations as unsuccessful. Report the cohorts separately to see whether parallelism helps decomposable tasks.

### Set promotion rules before seeing results

Allow a low-risk, human-reviewed pilot only after Steps 1 and 2 pass. Require the 90% independent pass target and all hard controls before expanding the tested scope. Retain parallel specialists where the pilot shows a practical benefit, such as at least 15% lower median elapsed time or 10 percentage points higher independent pass rate on decomposable work, without worse policy, quality or agreed cost outcomes. Treat those thresholds as pilot hypotheses and confirm promising results on a larger follow-up sample.

Start production promotion only after Step 4 evidence is complete for the specific service. A policy violation, false acceptance pass or failed rollback drill pauses promotion until the responsible owner resolves it and the relevant checks pass.

### What the baseline establishes

The 183 passing tests include workflows with scripted model and sandbox outputs. Nine of 17 local run directories had PR.md, and eight had a local approval marker. These runs span revisions and can include pauses and retries. The controlled pilot establishes the quality, cost and delivery baselines.

Evidence. tests/devswarm/test_e2e_scenarios.py:44–178, 224–396. tests/devswarm/test_pipeline_gates.py:153–208, 293–355. Local .swarm/runs event and marker counts.
