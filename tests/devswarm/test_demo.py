"""Exercise the installed-style example, with socket and adapter tripwires."""

import asyncio
import json
import socket
import subprocess
from pathlib import Path

import httpx
import pytest

from devswarm import demo
from devswarm.approval import ApprovalError, ApprovalManager
from devswarm.research import ResearchManager
from main import build_parser


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    attempts = []

    def deny(*args, **kwargs):
        attempts.append("network or research")
        raise AssertionError("Demo attempted outbound access")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(httpx.AsyncClient, "send", deny)
    monkeypatch.setattr(ResearchManager, "search_for_role", deny)
    monkeypatch.setattr(demo.tempfile, "tempdir", str(tmp_path))
    for key in ["OPENROUTER_API_KEY", "PERPLEXITY_API_KEY", "OPENAI_API_KEY"]:
        monkeypatch.setenv(key, "dummy-only")
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    yield tmp_path
    assert not attempts


def get_run(base):
    return next(base.glob("devswarm-demo-*/.swarm/runs/run_*"))


async def test_repeat_demo(isolated, capsys):
    assert Path("examples/mock_quickstart/goal.md").read_text().strip() == demo.GOAL
    for _ in range(2):
        assert await demo.run() == 0
    console = capsys.readouterr().out
    assert "python main.py" not in console
    runs = list(isolated.glob("devswarm-demo-*/.swarm/runs/run_*"))
    assert len(runs) == 2
    for run in runs:
        state = json.loads((run / "READINESS.json").read_text())
        repo = run.parents[2] / "calculator"
        diff = await asyncio.to_thread(subprocess.check_output, ["git", "-C", repo, "diff", "--name-only", "main...HEAD"], text=True)
        assert diff.splitlines() == ["calc.py", "test_calc.py"]
        assert state["state"] == "merge-ready" and not (run / "APPROVED").exists()
        evidence = (run / "acceptance.txt").read_text()
        assert state["candidate_sha"] in evidence and "3 passed" in evidence
        pr = (run / "PR.md").read_text()
        assert "dummy-only" not in pr and "Scripted mock inference" in pr
        assert "Cloud Inference" not in pr
        assert f"devswarm approve {run.name}" in console
        assert "python main.py" not in pr
        for action in ("approve", "reject"):
            assert f"devswarm {action} {run.name}" in pr
            assert build_parser().parse_args([action, run.name]).run_id_arg == run.name


async def test_failed_demo_cannot_merge(isolated, monkeypatch):
    def failed(_sha):
        raise ValueError("deliberate independent gate failure")

    monkeypatch.setattr(demo, "verify", failed)
    assert await demo.run() == 1
    run = get_run(isolated)
    assert json.loads((run / "READINESS.json").read_text())["state"] == "blocked"
    with pytest.raises(ApprovalError):
        ApprovalManager(swarm_dir=run.parents[1]).approve_run(run.name)


@pytest.mark.parametrize("approve", [False, True])
async def test_design_pause_and_resume(isolated, monkeypatch, approve):
    def human_fixture(_prompt):
        run = get_run(isolated)
        assert (run / "artifacts/architecture.md").exists()
        assert not (run / "DESIGN_APPROVED").exists()
        if approve:
            # Explicit test-only fixture decision via the real CLI.
            args = ["approve-design", run.name, "--actor", "fixture-only"]
            build_parser().parse_args(args)
            subprocess.run([demo.sys.executable, "-m", "main", *args], check=True)
        return ""

    monkeypatch.setattr("builtins.input", human_fixture)
    assert await demo.run(design=True) == (0 if approve else 1)
    run = get_run(isolated)
    assert (run / "READINESS.json").exists() is approve
    assert not (run / "APPROVED").exists()
