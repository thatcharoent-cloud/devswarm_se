"""Run a fixed, offline example in a new temporary repository."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import chdir
from pathlib import Path

from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.llm.mock_llm import MockLLM
from devswarm.platform.sandbox import MockSandbox

GOAL = "Add power(a, b) to the calculator and test positive and zero exponents."
# Include pytest configuration up front so architecture reconciliation
# never needs to create extra files during the optional design walkthrough.
SUPPORT = {"conftest.py": "# Calculator test configuration.\n", "pytest.ini": "[pytest]\npythonpath = .\n"}
BASE = {
    "calc.py": "def add(a, b):\n    return a + b\n",
    "test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
}
EXPECTED = {
    "calc.py": BASE["calc.py"] + "\n\ndef power(a, b):\n    return a ** b\n",
    "test_calc.py": BASE["test_calc.py"].replace("import add", "import add, power")
    + "\n\ndef test_power():\n    assert power(2, 3) == 8\n    assert power(5, 0) == 1\n",
}


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-C", "calculator", *args], text=True, timeout=15)


def script() -> MockLLM:
    client = MockLLM()
    tasks = []
    for role, path in zip(("backend", "tester"), EXPECTED, strict=True):
        tasks.append({
            "id": f"power-{role}", "role": role, "title": f"Update {path}",
            "description": GOAL, "write_scope": [path], "minutes_budget": 2,
            "depends_on": ["power-backend"] if role == "tester" else [],
            "acceptance_criteria": ["power(2, 3) == 8 and power(5, 0) == 1"],
        })
    client.add_response(content=json.dumps({"goal": GOAL, "tasks": tasks, "assumptions": []}))
    for path, content in EXPECTED.items():
        for name, args in [
            ("write_file", {"path": path, "content": content}),
            ("finish_task", {"summary": f"Updated {path}", "files_modified": [path]}),
        ]:
            client.add_response(tool_calls=[{"function": {"name": name, "arguments": args}}])
    client.add_response(content=json.dumps({
        "verdict": "APPROVE", "summary": "Scripted mock review. Inspect the actual diff.",
        "strengths": ["Covers exponent zero"], "concerns": [],
        "security_assessment": "No live review performed.", "confidence_score": 0.9,
    }))
    return client


def verify(sha: str) -> str:
    """Test only byte-for-byte known example code, outside the candidate directory."""
    if git("ls-tree", "-r", "--name-only", sha).splitlines() != sorted(EXPECTED | SUPPORT):
        raise ValueError("Unexpected candidate tree")
    with tempfile.TemporaryDirectory() as tmp:
        for name, expected in (EXPECTED | SUPPORT).items():
            blob = subprocess.check_output(["git", "-C", "calculator", "show", f"{sha}:{name}"], timeout=10)
            if blob != expected.encode():
                raise ValueError(f"Unexpected candidate bytes for {name}")
            (Path(tmp) / name).write_bytes(blob)
        # Independent acceptance check is outside all worker scopes.
        (Path(tmp) / "test_acceptance.py").write_text(
            "from calc import power\n\ndef test_negative_base():\n    assert power(-2, 3) == -8\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-m", "pytest", "-v", "--confcutdir=.", "-c", os.devnull,
             "test_calc.py", "test_acceptance.py"],
            env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PATH": os.defpath},
            cwd=tmp, capture_output=True, text=True, timeout=30, check=True,
        )
        if "3 passed" not in result.stdout:
            raise ValueError("Missing independent test evidence")
        return result.stdout


class FixtureSandbox(MockSandbox):
    """Simulate task commands, but require actual verification at integration."""

    def __init__(self, repo: Path):
        super().__init__()
        self.repo = repo
        self.evidence = ""

    def run_command(self, command, worktree_dir, timeout=30, role_allowlist=None):
        result = super().run_command(command, worktree_dir, timeout, role_allowlist)
        if result.succeeded and Path(worktree_dir).resolve() == self.repo and "pytest" in command.split():
            try:
                sha = git("rev-parse", "HEAD").strip()
                result.stdout = verify(sha)
                self.evidence = f"Candidate {sha}\n{result.stdout}"
            except (ValueError, subprocess.SubprocessError, OSError) as exc:
                result.exit_code = 1
                result.stderr = f"Independent fixture verification failed: {exc}"
                print(result.stderr, file=sys.stderr)
        return result


async def run(design: bool = False) -> int:
    if os.getenv("DEVSWARM_E2E_CMD") or os.getenv("DEVSWARM_E2E_REQUIRED", "").lower() in ("true", "1", "yes"):
        raise ValueError("Use a clean environment. This example cannot run custom E2E gates.")
    if any(os.getenv(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                                       "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")):
        raise ValueError("Unset Git repository overrides before running the demo")
    root = Path(tempfile.mkdtemp(prefix="devswarm-demo-")).resolve()
    print(f"Demo directory: {root}", flush=True)
    print("Scripted mock inference, review and sandbox. Only the separate fixture pytest is real.")
    with chdir(root):
        repo = root / "calculator"
        repo.mkdir()
        git("init", "-q", "-b", "main")
        git("config", "user.name", "DevSwarm Demo")
        git("config", "user.email", "demo@example.invalid")
        git("config", "commit.gpgsign", "false")
        git("config", "core.autocrlf", "false")
        git("config", "core.hooksPath", str(root / "no-hooks"))
        for name, content in (BASE | SUPPORT).items():
            (repo / name).write_bytes(content.encode())
        git("add", "--", *BASE, *SUPPORT)
        git("commit", "-qm", "Calculator baseline")

        sandbox = FixtureSandbox(repo)

        def coordinator(resume=None):
            instance = DevOrchestrator(
                repo_path=repo, goal=GOAL, swarm_dir=root / ".swarm",
                roles="architect,backend,tester" if design else "backend,tester",
                offline=True, mock_mode=True, client=script(), sandbox=sandbox,
                resume_run_id=resume,
            )

            instance.model = "scripted-mock"
            return instance

        orch = coordinator()
        if design:
            architect = orch.provider_registry.get_provider("mock")
            architect.add_response(content=json.dumps({
                "stack_decision": "Python", "stack_justification": "Keep the existing API",
                "folder_structure": ["calc.py", "test_calc.py"], "components": ["calculator"],
                "contracts": [{"path": "calc.py", "content": "def power(a, b):\n    raise NotImplementedError\n"}],
            }))
            rc = await orch.execute_run()
            artifact = orch.run_dir / "artifacts" / "architecture.md"
            if rc or not artifact.is_file():
                return 1
            print(artifact.read_text())
            print(f"In another terminal, cd to {root} and, only if accepted, run:")
            print(f"devswarm approve-design {orch.run_id}")
            input("Press Enter to resume after approval, or Ctrl-C to stop. ")
            orch = coordinator(orch.run_id)
        rc = await orch.execute_run()
        readiness = orch.run_dir / "READINESS.json"
        pr = orch.run_dir / "PR.md"
        if pr.exists():
            pr.write_text("> Scripted mock review and simulated commands except integrated pytest. "
                          "Human acceptance pending.\n\n" + pr.read_text())
        if rc or not readiness.is_file():
            print(f"Not ready. Inspect {orch.run_dir}")
            return 1
        record = json.loads(readiness.read_text())
        sha = record["candidate_sha"]
        print(git("diff", "main..." + sha))
        if (record["state"] != "merge-ready" or git("rev-parse", "HEAD").strip() != sha
                or not sandbox.evidence.startswith(f"Candidate {sha}\n")):
            raise ValueError("Candidate revision or readiness mismatch")
        evidence = orch.run_dir / "acceptance.txt"
        evidence.write_text(sandbox.evidence)
        print(sandbox.evidence)
        print(f"Evidence: {readiness}, {orch.run_dir / 'PR.md'}, {evidence}")
        print(f"Pending human acceptance. From {root} run devswarm status {orch.run_id}")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--design", action="store_true", help="Pause for explicit architecture approval.")
    try:
        return asyncio.run(run(parser.parse_args().design))
    except (OSError, EOFError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Demo stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
