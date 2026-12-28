# DevSwarm Architecture and Agent Roles

DevSwarm takes a feature request from a brief to a tested code change. For a full-stack feature, that means a usable interface, correct backend behavior, and a working flow through the browser, API, and data store. The software quality milestone ends with evidence that a person can review against the candidate revision.

The default roles are backend, frontend and tester. The full workflow below requires additional roles. Mock inference and sandbox results are simulations.

This design uses the roles and Python coordinator already in DevSwarm. It proposes a stricter verification workflow for generated software. The required browser checks and rules for missing acceptance evidence below describe the target design.

## How work moves through the swarm

```mermaid
flowchart TD
    BRIEF["Human owner defines the feature"] --> PM["Product manager writes acceptance criteria"]
    PM --> SPEC{"Human approves the spec?"}
    SPEC -->|Revise| PM
    SPEC -->|Approve| DESIGN["Architect and frontend design contracts and user flow"]
    DESIGN --> DESIGN_OK{"Human approves the design?"}
    DESIGN_OK -->|Revise| DESIGN
    DESIGN_OK -->|Approve| QA["QA prepares acceptance checks"]
    QA --> PLAN["Orchestrator assigns work and dependencies"]
    PLAN --> BACKEND["Backend implements API and data behavior"]
    PLAN --> FRONTEND["Frontend implements the user interface"]
    PLAN -->|Documentation needed| DOCS["Documentation owner writes product guides"]
    BACKEND --> BUILD["Orchestrator integrates the candidate"]
    FRONTEND --> BUILD
    DOCS --> BUILD
    BUILD --> TEST["Tester runs independent checks on the candidate"]
    TEST -->|Checks pass| REVIEW["Reviewer audits source and evidence"]
    TEST -->|Check fails| FIX["Responsible implementer fixes the defect"]
    REVIEW -->|Changes needed| FIX
    FIX --> BUILD
    REVIEW -->|Required checks verified| HUMAN["Human reviews and decides whether to accept"]
```

Frontend and backend may work in parallel once they agree on inputs, outputs, and errors and their write scopes are disjoint. The orchestrator puts work in sequence when one task needs another task's output. A change to the contract goes back through design review before dependent work continues.

## Who owns each job

| Position | Role | Responsibility | Handoff |
| --- | --- | --- | --- |
| Product owner | Human | Defines the problem, resolves product decisions, accepts requirements and design, and makes the final acceptance decision. | Feature brief and approval decisions. |
| Product manager | `pm` | Turns the brief into user stories, numbered acceptance criteria, and open questions. Describes what users should be able to do. | `spec.md` and `spec.json`. |
| Software architect | `architect` | Designs the system boundaries, API and data contracts, and implementation constraints. Works with frontend on the user flow and UI states. | `architecture.md`, structured design, and interface contracts. |
| QA engineer | `qa` | Plans how to prove each acceptance criterion before coding. Adds feature checks and confirms new behavior tests fail for the expected reason on the baseline. | `qa_suite.json`, criterion-to-test mapping, and baseline results. |
| Backend engineer | `backend` | Implements business rules, APIs, input validation, persistence, and error handling within the agreed contract. | Scoped code changes and developer tests. |
| UX and frontend engineer | `frontend` | Owns the user journey, layout, interaction, accessibility, and responsive states. Connects the interface to the actual backend. | Working UI, key states, and any updated UI notes. |
| Test engineer | `tester` | Verifies the combined feature. Adds regression and integration coverage and runs the independent acceptance suite against the exact candidate. | API, browser, and integration results with test IDs and evidence. |
| Source reviewer | `reviewer` | Reviews the code and tests for correctness, maintainability, regressions, and whether the evidence supports the requirements. Requests specific fixes. | Findings with file locations, severity, and affected criteria. |
| Technical writer | `docs` (proposed) | Owns documentation shipped with the generated product. Turns the approved spec and working feature into instructions for users and integrators. | Product README, setup and usage guides, and API examples where applicable. |

The **orchestrator** is the Python coordinator. It uses a model to propose a task plan, then validates the plan, schedules the work, enforces scope, integrates changes, and routes failures back to the responsible role. A model can serve more than one position. Give reviewers separate instructions and a read-only view of the candidate. Keep required acceptance checks under QA or maintainer control so implementers can fix code without changing the evidence required for a pass.

`security` can join for defensive review when a feature changes sensitive data handling or access controls. `devops` can help prepare a repeatable build or browser test environment. For a backend-only feature, the plan can omit frontend work and use API or CLI acceptance checks. The [role configuration](../config/roles.yaml) defines the roles available today.

## Product documentation

The product manager owns the **specification** in `spec.md`. The architect owns the **technical design** in `architecture.md`. The technical writer owns the **documentation users receive**, which lives in the generated product repository. The product manager reviews whether it explains the feature in the user's terms. Frontend supplies UI steps and screenshots where useful. Backend supplies API examples, required configuration, and error behavior.

For the current pilot, the orchestrator assigns each documentation task to an existing role. Assign a UI guide to `frontend` and an API or CLI guide to `backend`. For shared setup instructions or a product README, name one owner in the task plan and use the other engineers as contributors. A dedicated `docs` role makes sense when documentation regularly spans multiple features or audiences.

Include a documentation check when a feature changes how people install, configure, use, or integrate the product. The tester follows the published steps and runs the applicable examples against the candidate. The reviewer checks that the docs match the shipped behavior. Treat an incorrect required instruction as a defect and route it to the documentation owner.

## Execution and evidence

| Component | Responsibility | Current implementation |
| --- | --- | --- |
| Pipeline and scheduler | Pass approved artifacts between stages and schedule tasks in dependency order. | [Pipeline](../devswarm/pipeline.py), [orchestrator](../devswarm/dev_orchestrator.py), and [scheduler](../devswarm/scheduler.py). |
| Workspace and run state | Give tasks scoped worktrees and keep task state, checkpoints, and run events for recovery and review. | [Worktrees](../devswarm/platform/worktrees.py), [SQLite task queue](../devswarm/platform/taskqueue.py), and [event log](../devswarm/platform/events.py). |
| Model access | Apply outbound policy and budgets while routing model calls. | [Provider registry](../devswarm/providers/registry.py) and [cloud gateway](../devswarm/platform/outbound_filter.py). |
| Verification | Run the configured checks, collect results, and record the evidence that supports readiness. | [Quality gates](../devswarm/gates.py), [traceability](../devswarm/traceability.py), and [readiness record](../devswarm/platform/readiness.py). |

The full-stack pilot remains unverified. For a web feature, the target verification workflow runs the candidate's actual app with isolated test data. The test engineer checks the normal user flow and a relevant failure path in a browser, and records visual and keyboard review evidence. API and storage tests check the outcomes behind the interface. Record the candidate commit, each required criterion, the exact test ID or review result, and the outcome. A missing, skipped, ambiguous, or failed required check leaves the candidate unverified.

Run the checks again and audit the updated diff after each fix. If the repair budget runs out or a product decision is needed, pause with the failing criteria and the evidence so a person can decide how to proceed. Use `PR.md` and `READINESS.json` to surface the candidate and stage results. Track pilot quality as the number of attempted features that meet every required criterion divided by all attempted features.

## Example feature

For **editing a todo's notes**, the product manager specifies when the change is saved and what the user sees if saving fails. The architect defines the update payload and error response. Frontend builds the edit flow, and backend implements validation and persistence. QA prepares the acceptance checks before coding. The tester edits notes through the browser, reloads, confirms the stored value, and checks that a failed save preserves the user's input. The reviewer checks the diff and results, then the human owner decides whether to accept the feature.

## First implementation priority

Use the existing Python scheduler and SQLite queue for the first full-stack pilot. Make the acceptance matrix mandatory for that profile and configure a real browser test as a required check. Keep the same feature brief and independent checks when comparing models or changing how many agents work on the feature.
