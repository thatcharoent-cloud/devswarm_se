# DevSwarm SE

Turn a small feature brief into an inspectable Git candidate. DevSwarm validates a model-proposed plan, schedules scoped worktrees in dependency order, runs checks and records the review. You decide whether to merge. Start with a disposable Python project.

[Boardwalk case study](docs/BOARDWALK.md) · See the working UI, the first design rejection, the interventions and the final test results.

```mermaid
flowchart LR
  A[Brief] --> B[Optional PM and architecture with human gates]
  B --> Q[Optional QA checks]
  Q --> C[Validated task plan]
  C --> D[Scoped Git worktrees]
  D --> E[Integrated gates and review]
  E -->|bounded repair| D
  E --> F[Evidence and human decision]
```

## First run without credentials

Start in a clean DevSwarm checkout with Python 3.11+ and Git. Dependency installation may need package-index access. The following checks need neither Docker nor API keys. Use a fresh virtual environment.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
devswarm config validate
devswarm providers doctor --mock
python -m devswarm.demo
```

The [calculator walkthrough](examples/mock_quickstart/README.md) uses scripted responses and runs real pytest on reviewed fixture bytes from the candidate. It leaves main unchanged. For an optional human design pause add `--design` to the demo command.

One macOS arm64 run took 1.83 seconds after installation. Its two tasks changed calc.py and test_calc.py (+10/−1). Three real tests passed on candidate `409c771712df`. The coordinator reported `merge-ready` for the example and left final acceptance pending. Times and revisions vary.

Expect five resolved YAML paths and a catalog-only report. This does not validate any live model, key, price or service. A plain `--mock --offline` run uses simulated model responses and simulated command results. It cannot implement an arbitrary brief. `--offline` alone provides no inference. The former Ollama adapter is unsupported.

## Verification scope

| Environment | Evidence |
|---|---|
| macOS arm64, Python 3.13 | Local mock tests and disposable Git worktrees |
| Ubuntu 24.04, Python 3.11 and 3.13 | [Hosted CI](https://github.com/thatcharoent-cloud/devswarm_se/actions/runs/52242187705) verified offline tests, packaging and the installed demo at 953bf99 |
| Windows and other Python versions | Unverified |
| Live providers, Docker, other languages | Require separate validation with the selected tools and project |
| Browser and full-stack pilot | In progress. Browser behavior, accessibility and visual design remain unverified |

### Frontend verification

Include `frontend` and `tester` when planning a web feature. Give each browser acceptance check a user action and a visible result. For example, click Add, type a task name, submit, and verify that the new task appears in the list. Keep keyboard operation, small-screen layout, and error recovery as separate checks when they matter.

Set these in the DevSwarm `.env` or export them before starting and resuming. Replace the example command with your project's existing browser test command.

```dotenv
DEVSWARM_E2E_CMD="python -m pytest -v tests/test_browser.py"
DEVSWARM_E2E_REQUIRED=true
```

The command runs in the sandbox against the integrated candidate before review and after review fixes. Use a test runner that starts and stops the application, drives a browser locally, and returns a failure if required checks fail or no required checks run. Include the browser and its dependencies in the sandbox image. `PR.md` records the end-to-end gate result, including when it did not run. With `DEVSWARM_E2E_REQUIRED=true`, the command must succeed and print evidence of passing tests such as a positive pytest pass count or verbose passing node IDs. An empty or all-skipped report blocks readiness.

For acceptance criteria with a verification method beginning with `Browser E2E`, map the criterion to the full pytest node ID and use verbose pytest output (`-v` or `-rA`). DevSwarm looks for that test's result in the end-to-end gate output. A passing unit or HTTP suite leaves that criterion pending.

## Optional cloud workflow

Live diagnostics and runs can cost money and disclose project data. Review [configuration and privacy](docs/CONFIGURATION.md) first. Use only authorized, clean target repositories with a main branch, a trusted working directory and a prepared Docker image. Run `devswarm prepare-image` only in a clean build directory. It may create a Dockerfile and build with network access. Keep host execution disabled.

For an authorized project, configure each provider, model and budget, then record consent with `devswarm confirm-cloud --provider PROVIDER_NAME`. Use `--repo /path/to/target` with `--goal "your brief"` or `--goal-file brief.md`. Add `--roles pm,architect,qa,reviewer` for planning, approvals, test-first QA and specialist review. Authorize code disclosure separately with `--cloud-sees-code` only when permitted. This live workflow has not been exercised in the offline verification.

### Review and resume

Keep the same trusted working directory, repository, mode and roles. With PM and architecture enabled, inspect `.swarm/runs/RUN_ID/artifacts/spec.md`, then use `devswarm approve-spec RUN_ID` only if accepted. Resume with `devswarm --resume RUN_ID` and the original options. Inspect `artifacts/architecture.md` before `devswarm approve-design RUN_ID` and resume again. Use the original mode on resume. New mock runs refuse a switch to live inference. A pause may exit successfully while awaiting approval.

### Inspect the candidate

```bash
devswarm status RUN_ID
cat .swarm/runs/RUN_ID/PR.md
git -C /path/to/your/project diff main...swarm/RUN_ID
```

You can also open the dashboard with `devswarm ui` at `http://127.0.0.1:8787`. Check the diff and acceptance evidence before merging. If the run is ready and you accept the change, use `devswarm approve RUN_ID`. To send it back, use `devswarm reject RUN_ID --reason "Describe what needs to change"`. Use `devswarm stop` to request a stop.

If configuration fails, check the printed path, provider type, role bindings and model names. For a blocked run inspect `READINESS.json`, the gate results and Git revision before retrying. Keep the dashboard on loopback.

## Working on DevSwarm

```bash
python -m pip install "setuptools>=77.0.3" wheel
python -m pytest -q
```

The [architecture](docs/ARCHITECTURE.md) distinguishes runtime behavior from proposed checks. See the [verification ledger](docs/IMPLEMENTATION_STATUS.md) for known failures. The test suite is in `tests/`. Start with `main.py` for the CLI, `devswarm/dev_orchestrator.py` and `devswarm/pipeline.py` for the run workflow, and `config/` for roles, providers, and quality checks. Packaging and release procedures for DevSwarm are documented in the [operations runbook](docs/OPERATIONS_RUNBOOK.md).

DevSwarm is licensed under the [MIT License](LICENSE).

See [Contributing](CONTRIBUTING.md) for a clean setup and review process. Read the [code of conduct](CODE_OF_CONDUCT.md), report vulnerabilities [privately](SECURITY.md), and check the [changelog](CHANGELOG.md) and [roadmap](docs/ROADMAP.md) before proposing work.

### Research and final owner review (development checkout)

Set `DEVSWARM_LOCAL_RESEARCH=1` to search committed README.md and docs Markdown at the run's base revision. The launcher saves up to six keyword-ranked excerpts in LOCAL_RESEARCH.txt. Inspect these as untrusted context. Mock or offline planning can use them locally. Cloud planning requires code-sharing consent. This option does not enable web searches. Use the PM, architecture, QA and reviewer roles described above for a full project. Keep both human planning checkpoints.

From the private launcher directory, inspect the report and Git diff before deciding. Replace RUN and SHA with the run ID and full candidate SHA.

```bash
devswarm finalize RUN
git -C /path/to/target diff BASE_SHA SHA
```

Review PR.md, tests, unresolved issues, acceptance evidence and enabled roles. A skipped stage provides no approval. Mock results cannot establish live model quality. The following are alternative owner actions.

- `devswarm finalize RUN accept --candidate SHA` records local acceptance only. High-risk decisions also require explicit `--accept-risk`. No merge, push or release happens. The existing `approve` command separately authorizes a local merge.
- `devswarm finalize RUN request-changes --candidate SHA --reason "Specific feedback"` blocks the current run. Review `.swarm/runs/RUN/REVISION.md` and use it with `--goal-file` on a fresh run from a clean authorized baseline. It carries the goal and feedback, not the candidate's code. Repeat planning approvals.
- `devswarm reject RUN --reason "Reason"` rejects the run.

Keep launcher state private. Local filesystem access is the trust boundary. These records are unsigned.

For a scripted trial from a clean installed checkout, run `python examples/checksum_trial/trial.py /path/to/downloads` with the [v0.3.0rc1 wheel, Python source distribution and SHA256SUMS](https://github.com/thatcharoent-cloud/devswarm_se/releases/tag/v0.3.0rc1) in that folder. The trial creates a temporary Git project. It uses fixed backend and tester responses and simulated review, runs real pytest and seven external CLI checks on known code, and leaves main untouched. It omits PM and architecture stages. Inspect the printed run from its temporary launcher directory.

### Product research and browser review

This feature is in the source checkout and postdates v0.3.0rc1.

For a new Boardwalk-style web project, set `DEVSWARM_PRODUCT_SOURCES` to the
path of a local JSON object mapping 3–8 HTTPS documentation URLs from at least
three hosts to public notes (20–1200 characters each, file ≤16,000 bytes).
Only include information approved for the configured provider. The PM compares
the supplied notes, without fetching URLs, and records tradeoffs, design decisions
and proposed browser checks in `artifacts/comparison.md`. Review the sources and
comparison alongside the spec. Architecture must include a UI blueprint.

This opt-in workflow requires PM, architect, QA and reviewer roles, a required
E2E gate with a real interaction suite, and a Docker image with Selenium and
Chromium. The current probe expects `python app.py` serving port 8080. It runs
the candidate commit without external networking and checks the initial page
at 390 and 1440 pixels for overflow, control labels, target sizes and console
errors. Review the two local `artifacts/viewport-*.png` images before accepting.
The reviewer receives metrics and design decisions, not screenshot pixels.
Passing these checks cannot establish design quality or full accessibility.
