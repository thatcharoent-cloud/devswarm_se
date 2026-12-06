# DevSwarm

DevSwarm is the software engineering swarm in `agent-swarm-se`. Its goal is to turn a product brief or feature request into working, high-quality software. For a full-stack request, that means delivering the requested feature, a usable and accessible interface, correct backend behavior, and a working flow from the browser through the API and data storage where applicable.

DevSwarm coordinates specialized agents through the software development lifecycle.

1. **Product Manager**: Clarifies the goal and writes a spec with numbered acceptance criteria (`AC-1..n`).
2. **Architect**: Researches technical approaches via Perplexity Search (`SEARCH_BACKEND=perplexity`), designs the system, and writes interface contract stubs.
3. **QA Engineer**: Writes failing tests *first* (RED-check TDD) before implementation starts.
4. **Parallel Coders (`backend` / `frontend` / `tester`)**: Execute independent tasks concurrently inside isolated Git worktrees, sharing conventions via `.swarm/memory.jsonl`.
5. **Quality Gates**: Runs deterministic checks (`python`, `node`, `go`, `rust`, optional `e2e`), AST security scans, and secret detection.
6. **Multi-Agent Peer Review**: Runs parallel bug finders + an independent skeptic verifier (filtering noise via `REVIEW.md`), executes a bounded remediation loop on `REQUEST_CHANGES`, and generates `PR.md` with full AC traceability.

The project works with both **Cloud LLMs** (SiliconFlow, DeepSeek, OpenAI, Anthropic) and **Local LLMs** (Ollama on macOS, Linux, or Windows WSL2).

## What counts as a quality result

Define observable acceptance criteria before implementation. Verify each required criterion against the exact generated revision using independent tests or documented review. Apply the checks that fit the requested feature.

| Area | Evidence required |
| --- | --- |
| Features and functionality | The requested behavior works through the product's normal entry points. Tests cover the main flow, important edge cases, and regressions. |
| UX and UI | A browser check and visual review confirm that users can complete the task. Check layout, responsive behavior, keyboard navigation, and applicable loading, empty, success, and error states. |
| Backend | API and integration tests verify contracts, business rules, validation, error handling, and persistence where applicable. |
| Full-stack integration | End-to-end tests exercise the real user flow across the UI, API, and data store where applicable, including a failure and recovery path. |

The implementation and source review also cover maintainability and any reliability, security, compatibility, or performance requirements defined for the feature. The quality milestone is measured on software DevSwarm generates for representative tasks. Release and operations are outside that milestone.

---

## How It Works

```
                        You (Goal Prompt)
                               │
                               ▼
                        [Product Manager]
                               │  spec.md with Acceptance Criteria
                               ▼
                       [Software Architect]
                               │  Perplexity web research + contracts
                               ▼
                          [QA Engineer]
                               │  Failing test suite (RED-check verified)
                               ▼
                   [Parallel Coding Specialists]
                               │  Disjoint write scopes in Git worktrees
                               ▼
                   [Deterministic Quality Gates]
                   compile ➔ lint ➔ test ➔ AST security (➔ e2e)
                               │
                ┌──────────────┴──────────────┐
                ▼                             ▼
          Passed Gates                   Gates Failed
                │                             │
                ▼                             ▼
        Git Merge Commit         Self-Healing / Auto-Replan
                │
                ▼
       [Multi-Agent Peer Review]
       Parallel Finders ➔ Skeptic Verifier ➔ Remediation Loop
                │
                ▼
         Final Pull Request (PR.md)
                │
                ▼
          Approved & Merged (CLI or Web UI)
```

---

## Why DevSwarm?

- **Multi-Agent Peer Review & Convergence**: Parallel bug finders + an independent skeptic verifier filter out false positives and style nits (respecting repo `REVIEW.md`), and run bounded fix rounds until tests and review pass.
- **Real Quality Gates, Not Hallucinations**: An agent isn't done just because it outputs text. Tasks must compile, pass lint/security checks, and pass actual test runs across Python, Node/TS, Go, or Rust.
- **Isolated Git Worktrees & Parallelism**: Independent tasks with non-overlapping `write_scope` execute concurrently in isolated checkouts (`.swarm/worktrees/<task>`), so broken code never pollutes `main`.
- **Self-Healing & Auto-Replanning**: Gate failures feed deterministic diagnostics back into repair turns; exhausted tasks can automatically split into smaller sequential subtasks.
- **Perplexity Web Research**: Architect and search-enabled roles ground decisions using Perplexity Search (`PERPLEXITY_API_KEY`) with citation verification (`SourceVerifier`).
- **Zero-Trust Security**: Secret redaction, hard deny lists, outbound class policy, and SSRF protection guard every cloud and web call.

---

## Quick Start

### 1. Prerequisites
- Python 3.11+
- Git
- An API key for your chosen provider (e.g. SiliconFlow, DeepSeek, OpenAI, Anthropic) or local Ollama.

### 2. Installation

```bash
git clone https://github.com/<your-username>/devswarm_se.git
cd devswarm_se

# Set up virtual environment
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies (or editable package for the `devswarm` CLI command)
pip install -e .

# Configure your environment
cp .env.example .env
```

Open `.env` and configure your LLM API key (e.g. `SILICONFLOW_API_KEY=...`, `OPENAI_API_KEY=...`) and `PERPLEXITY_API_KEY=...` for live technical research (`SEARCH_BACKEND=perplexity`).

### 3. Step-by-Step Usage Workflow

#### Step 1: Start a Run on Your Target Repo
Point DevSwarm at any Git repository (clean `main` branch) and give it a goal. You can store target repositories anywhere—or keep them inside `projects/<app_name>` (gitignored by DevSwarm so each project keeps its own separate Git repo):

```bash
python main.py \
  --repo projects/my_app \
  --goal "Add priority filtering and unit tests" \
  --roles pm,architect,qa,reviewer,backend,frontend,tester \
  --auto-approve-design \
  --cloud-sees-code \
  --unsafe-local-exec
```

Useful flags:
- `--interactive`: Lets the PM ask you clarifying questions before generating the spec.
- `--roles ...`: Pick which specialists run (`pm,architect,qa,reviewer,backend,frontend,tester,security,devops`).
- `--auto-approve-design`: Auto-approves Gate 2 (Architecture Design) for low-risk runs.
- `--cloud-sees-code`: Allows cloud reviewers/coders to inspect diffs and source files.
- `--unsafe-local-exec`: Runs quality gates directly on your host shell instead of Docker.

*(Optional)* Add a `REVIEW.md` file in your target repo to give the peer-reviewers repository-specific rules and suppress style nits.

#### Step 2: Approve Gate 1 (Specification) & Resume
When `pm` is enabled, the run pauses after generating `.swarm/runs/<run_id>/artifacts/spec.md`:

```bash
# Review the generated spec
cat .swarm/runs/<run_id>/artifacts/spec.md

# Approve Gate 1 and resume execution
python main.py approve-spec <run_id>
python main.py --resume <run_id> \
  --roles pm,architect,qa,reviewer,backend,frontend,tester \
  --auto-approve-design --cloud-sees-code --unsafe-local-exec
```

*(If you did not pass `--auto-approve-design`, it also pauses at Gate 2 so you can inspect `architecture.md` and run `python main.py approve-design <run_id>` before resuming.)*

#### Step 3: Monitor & Review the Generated PR
Once the Architect (with Perplexity research), QA RED-check, parallel coding tasks, and multi-agent Peer Review finish, DevSwarm creates `.swarm/runs/<run_id>/PR.md` on branch `swarm/<run_id>`.

```bash
# Option A: Open the Web UI dashboard (http://127.0.0.1:8787) to inspect specs, tasks, and PRs
python main.py ui

# Option B: Review in terminal
python main.py status
cat .swarm/runs/<run_id>/PR.md
git -C /path/to/your/project diff main..swarm/<run_id>
```

#### Step 4: Approve & Merge (or Reject)
```bash
# Merge the verified integration branch into main
python main.py approve --run-id <run_id>

# Or reject with recorded feedback
python main.py reject --run-id <run_id> --reason "Add more edge case tests"

# Emergency kill switch (halts running agents cleanly)
python main.py stop
```

---

## Project Structure

```text
├── config/
│   ├── gates.yaml          # Quality gate commands (compileall, ruff, pytest)
│   ├── models.yaml         # Model capabilities, context limits, and token pricing
│   ├── policy.yaml         # Security rules and redaction filters
│   ├── providers.yaml      # Cloud & local LLM endpoint configurations
│   └── roles.yaml          # Agent role definitions, budgets, and tool access
├── devswarm/
│   ├── agents/             # Specialist prompts, context compaction, and loop logic
│   ├── dashboard.py        # Zero-dependency Web UI dashboard (`main.py ui`)
│   ├── dev_orchestrator.py # Parallel DAG runner, convergence loop, and auto-replanner
│   ├── gates.py            # Multi-stack quality gates & AST/secret security scanner
│   ├── platform/           # Worktree isolation, budgets, memory, guards, and sandboxing
│   ├── providers/          # OpenAI, Anthropic, SiliconFlow, and Ollama adapters
│   ├── research/           # Perplexity / SearXNG / Brave backends, SSRF fetcher, verifier
│   └── reviewer.py         # Parallel finders + skeptic verifier peer-review pipeline
├── main.py                 # CLI entry point (`devswarm`)
├── projects/               # Optional gitignored folder for separate target repos
├── pyproject.toml          # Package configuration
└── tests/                  # Automated test suite (177 tests)
```

---

## Running Tests

DevSwarm comes with a comprehensive test suite (177 unit & integration tests) covering adapters, multi-agent peer review, Perplexity research, budget reservation, worktrees, and quality gates:

```bash
pytest
```

---

## License

MIT License. See [LICENSE](LICENSE) for details.
