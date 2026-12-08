# DevSwarm

DevSwarm helps turn a product brief into working software. Give it a Git repository and a feature request, and it coordinates agents to write a spec, design the change, build it, and check the result. For a web feature, the goal is a usable interface backed by real application logic and data. A person reviews the candidate before merging it.

## What a finished feature looks like

- **The feature works.** The agreed behavior is available through the product's normal interface. Tests cover the main flow, important edge cases, and regressions.
- **The interface is usable.** Try the feature in a browser at relevant screen sizes. Check that users can complete the task by keyboard and understand loading, empty, and error states where those states apply.
- **The backend behaves correctly.** Verify business rules, input validation, API responses, and persistence where the feature uses storage.
- **The pieces work together.** For a full-stack feature, run the user flow from the browser through the API and data store. Check what the user sees, what the app saves, and how it handles a failure.

Agree on these checks before implementation. Run them against the exact revision under review, and review the source for maintainability and any feature-specific security, reliability, or performance requirements.

The full-stack pilot is still in progress. The sample app has passed tests for its HTTP API and storage. Its browser behavior and visual design still need review. DevSwarm's own tests cover the tool itself.

## How a run works

With the planning and QA roles enabled, DevSwarm writes a spec and design for you to review. QA adds tests before implementation and checks that they fail for the expected reason. The implementation agents work on separate Git worktrees, and independent tasks can run in parallel.

DevSwarm tests each task and checks the combined changes before review. When a check fails or the reviewer finds a defect, it can try a bounded repair and run the checks again. It records the results, review findings, and acceptance evidence in `PR.md` under the run directory. You can inspect the candidate branch in Git or use the local dashboard to follow the run.

Python is the best starting point. The default sandbox image contains Python test tools. For other stacks or browser tests, use an image that includes the runtimes, dependencies, and test tools your project needs.

### Frontend verification

Include `frontend` and `tester` when planning a web feature. Give each browser acceptance check a user action and a visible result. For example, click Add, type a task name, submit, and verify that the new task appears in the list. Keep keyboard operation, small-screen layout, and error recovery as separate checks when they matter.

Set these in the DevSwarm `.env` or export them before starting and resuming. Replace the example command with your project's existing browser test command.

```dotenv
DEVSWARM_E2E_CMD="python -m pytest -v tests/test_browser.py"
DEVSWARM_E2E_REQUIRED=true
```

The command runs in the sandbox against the integrated candidate before review and after review fixes. Use a test runner that starts and stops the application, drives a browser locally, and returns a failure if required checks fail or no required checks run. Include the browser and its dependencies in the sandbox image. `PR.md` records the end-to-end gate result, including when it did not run. With `DEVSWARM_E2E_REQUIRED=true`, a missing command or a failed run blocks readiness.

For acceptance criteria with a verification method beginning with `Browser E2E`, map the criterion to the full pytest node ID and use verbose pytest output (`-v` or `-rA`). DevSwarm looks for that test's result in the end-to-end gate output. A passing unit or HTTP suite leaves that criterion pending.

## Getting started

You'll need Git and Python 3.11 or newer. The example below also uses Docker for command isolation and a running Ollama instance with a local model installed. Run these commands from the DevSwarm checkout.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
devswarm config validate
devswarm prepare-image
```

If you don't have a `.env` file yet, copy `.env.example`. For a local run, set `ORCHESTRATOR_PROVIDER=ollama` and set `ORCHESTRATOR_MODEL` and `DEFAULT_LOCAL_MODEL` to a model tag you have installed in Ollama. You can also configure cloud providers in `config/roles.yaml` and `config/providers.yaml`.

### Start a run

Use a clean target repository. Choose a small feature with observable behavior so you can check the result yourself.

```bash
devswarm --offline \
  --repo /path/to/your/project \
  --goal "Add a priority filter that preserves the current search and shows an empty state when nothing matches" \
  --roles pm,architect,qa,backend,frontend,tester,reviewer
```

Use `--goal-file` if you already have a brief on disk. For cloud runs, configure the provider and its credentials, then use `devswarm confirm-cloud --provider PROVIDER_NAME` before starting. Use `--cloud-sees-code` only for projects whose code you can share with that provider. Perplexity research is optional and uses `SEARCH_BACKEND=perplexity` and `PERPLEXITY_API_KEY`.

### Review and resume

The example pauses for review twice. Read `spec.md`, approve it, and resume. When the run pauses again, read `architecture.md` and approve the design. Replace `RUN_ID` with the ID printed by DevSwarm, and keep the same execution options when you resume.

```bash
cat .swarm/runs/RUN_ID/artifacts/spec.md
devswarm approve-spec RUN_ID
devswarm --resume RUN_ID --offline

cat .swarm/runs/RUN_ID/artifacts/architecture.md
devswarm approve-design RUN_ID
devswarm --resume RUN_ID --offline
```

### Inspect the candidate

```bash
devswarm status RUN_ID
cat .swarm/runs/RUN_ID/PR.md
git -C /path/to/your/project diff main...swarm/RUN_ID
```

You can also open the dashboard with `devswarm ui` at `http://127.0.0.1:8787`. Check the diff and acceptance evidence before merging. If the run is ready and you accept the change, use `devswarm approve RUN_ID`. To send it back, use `devswarm reject RUN_ID --reason "Describe what needs to change"`. Use `devswarm stop` to request a stop.

## Working on DevSwarm

```bash
python -m pytest -q
```

The test suite is in `tests/`. Start with `main.py` for the CLI, `devswarm/dev_orchestrator.py` and `devswarm/pipeline.py` for the run workflow, and `config/` for roles, providers, and quality checks. Packaging and release procedures for DevSwarm are documented in the [operations runbook](docs/OPERATIONS_RUNBOOK.md).

DevSwarm is licensed under the [MIT License](LICENSE).
