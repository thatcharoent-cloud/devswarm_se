# DevSwarm

DevSwarm is an autonomous multi-agent development tool. Give it a task, and instead of having a single AI try to do everything at once, DevSwarm coordinates a pipeline of specialized agents:

1. **Product Manager**: Clarifies the goal and writes a spec with numbered acceptance criteria (`AC-1..n`).
2. **Architect**: Researches technical approaches via Perplexity Search (`SEARCH_BACKEND=perplexity`), designs the system, and writes interface contract stubs.
3. **QA Engineer**: Writes failing tests *first* (RED-check TDD) before implementation starts.
4. **Parallel Coders (`backend` / `frontend` / `tester`)**: Execute independent tasks concurrently inside isolated Git worktrees, sharing conventions via `.swarm/memory.jsonl`.
5. **Quality Gates**: Runs deterministic checks (`python`, `node`, `go`, `rust`, optional `e2e`), AST security scans, and secret detection.
6. **Multi-Agent Peer Review**: Runs parallel bug finders + an independent skeptic verifier (filtering noise via `REVIEW.md`), executes a bounded remediation loop on `REQUEST_CHANGES`, and generates `PR.md` with full AC traceability.

The project works with both **Cloud LLMs** (SiliconFlow, DeepSeek, OpenAI, Anthropic) and **Local LLMs** (Ollama on macOS, Linux, or Windows WSL2).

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

### 3. Run on a Project

Point DevSwarm at any target repository and tell it what you want built:

```bash
python main.py --repo /path/to/your/project --goal "Implement a rate limiter middleware with tests"
```

Useful flags:
- `--interactive`: Lets the PM ask you clarifying questions before generating the spec.
- `--roles pm,architect,qa,reviewer,backend,tester`: Pick which roles to run (add `frontend`, `security`, or `devops` for full-stack/audit/CI projects).
- `--auto-approve-design`: Automatically approve Gate 2 for low-risk runs.
- `--cloud-sees-code`: Allows the reviewer agent to inspect diffs when using cloud models.
- `--unsafe-local-exec`: Runs quality checks directly on your host shell instead of Docker.

---

## Human Approval & Control

DevSwarm gives you full control at every stage:

```bash
# Launch the built-in Web UI dashboard (http://127.0.0.1:8787)
python main.py ui

# Check the status of current runs in terminal
python main.py status

# Inspect the generated PR
cat .swarm/runs/<run_id>/PR.md

# Approve and merge the changes into main
python main.py approve --run-id <run_id>

# Reject with feedback
python main.py reject --run-id <run_id> --reason "Add more edge case tests"

# Emergency kill switch (halts all agent loops immediately)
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
├── pyproject.toml          # Package configuration
└── tests/                  # Automated test suite (175 tests)
```

---

## Running Tests

DevSwarm comes with a comprehensive test suite (175 unit & integration tests) covering adapters, multi-agent peer review, Perplexity research, budget reservation, worktrees, and quality gates:

```bash
pytest
```

---

## License

MIT License. See [LICENSE](LICENSE) for details.
