"""Regression tests verifying peer-review remediation subtasks drain cleanly."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.gates import GateSuiteResult
from devswarm.platform.manifest import build_manifest
from devswarm.platform.sandbox import MockSandbox
from devswarm.platform.taskqueue import SwarmTask, TaskState
from devswarm.reviewer import ReviewFinding, ReviewReport
from tests.devswarm.test_milestone3_readiness import _init_git_repo


@pytest.mark.parametrize("target", ["app.py", "outside.py", "app.py/../outside.py", "*"])
def test_remediation_subtasks_from_auto_replan_drain_before_finalize(
    tmp_path: Path, monkeypatch, target
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    swarm_dir = tmp_path / ".swarm"
    run_id = "run_remediation_drain"
    run_dir = swarm_dir / "runs" / run_id

    manifest = build_manifest(
        run_id=run_id,
        goal="Fix remediation task draining",
        repo_path=repo,
        model="mock",
        num_ctx=8192,
    )
    manifest.target_commit = base_sha
    manifest.save(run_dir)

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Fix remediation task draining",
        swarm_dir=swarm_dir,
        resume_run_id=run_id,
        sandbox=MockSandbox(),
        mock_mode=True,
    )
    orch.mock_mode = False
    orch.client = None
    orch.worktrees.setup_integration_branch(base_sha)

    seed_task = SwarmTask(
        id="T1",
        title="Initial implementation",
        role="backend",
        description="Seed task",
        write_scope=["app.py"],
        state=TaskState.READY,
    )
    orch.task_queue.add_tasks([seed_task])
    orch.task_queue.set_state("T1", TaskState.DONE, result_summary="Seed done")

    executed_ids: list[str] = []

    async def fake_execute_single_task(task: SwarmTask):
        executed_ids.append(task.id)
        if task.id == "review_fix_1":
            sub1 = SwarmTask(
                id="review_fix_1_part1",
                title="Part 1",
                role="backend",
                description="Fix part 1",
                write_scope=["app.py"],
                state=TaskState.READY,
            )
            orch.task_queue.insert_subtasks("review_fix_1", [sub1])
            return SimpleNamespace(success=False)

        orch.task_queue.set_state(task.id, TaskState.DONE, result_summary="Fixed")
        return SimpleNamespace(success=True)

    async def fake_run_suite(**_kwargs):
        return GateSuiteResult(passed=True, results={}, duration_s=0.1)

    review_calls = {"count": 0}

    async def fake_review_run(_self, **_kwargs):
        review_calls["count"] += 1
        if review_calls["count"] == 1:
            return ReviewReport(
                verdict="REQUEST_CHANGES",
                summary="Fix app.py bug",
                security_assessment="None",
                confidence_score=0.8,
                findings=[
                    ReviewFinding(
                        severity="important",
                        category="correctness",
                        file=target,
                        line=1,
                        title="Bug",
                        description="Fix return value",
                        suggestion="Return ok",
                        verified=True,
                    )
                ],
                concerns=["Bug in app.py"],
            )
        return ReviewReport(
            verdict="APPROVE",
            summary="Clean after remediation",
            security_assessment="Clean",
            confidence_score=0.95,
            findings=[],
            concerns=[],
        )

    monkeypatch.setattr(orch, "_execute_single_task", fake_execute_single_task)
    monkeypatch.setattr(orch.gate_runner, "run_suite", fake_run_suite)
    monkeypatch.setattr("devswarm.dev_orchestrator.SwarmReviewer.review_run", fake_review_run)

    exit_code = asyncio.run(orch._run_execution_loop())

    if target != "app.py":
        assert exit_code == 1
        assert not executed_ids
        assert review_calls["count"] == 1
        return
    assert exit_code == 0
    assert executed_ids == ["review_fix_1", "review_fix_1_part1"]
    assert review_calls["count"] == 2
    assert orch.task_queue.is_finished()
    assert orch.task_queue.get_task("review_fix_1_part1").state == TaskState.DONE


def test_review_fix_skips_auto_replan_on_gate_failure(tmp_path: Path) -> None:
    """review_fix_* tasks must not split into _part1/_part2 after exhausting quality-gate repairs."""
    from devswarm.providers.mock_provider import MockProvider

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_legacy.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    import subprocess

    subprocess.run(["git", "-C", str(repo), "add", "tests/test_legacy.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Add legacy test"], check=True)

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Fix bug",
        sandbox=MockSandbox(),
        swarm_dir=tmp_path / ".swarm",
        client=MockProvider(name="openai"),
    )
    assert "tests/test_legacy.py" in orch._list_tracked_test_files()

    rem_task = SwarmTask(
        id="review_fix_1",
        title="Address peer review findings",
        role="backend",
        description="Fix failing tests",
        write_scope=["app.py"],
    )
    did_replan = asyncio.run(orch._try_auto_replan(rem_task, "Quality gates failed: exit code 1"))
    assert did_replan is False


def test_execute_run_catches_security_policy_violation(tmp_path: Path, monkeypatch, capsys) -> None:
    """Missing --cloud-sees-code during cloud review returns exit code 1 with a clear hint."""
    from devswarm.platform.outbound_filter import SecurityPolicyViolationError

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = DevOrchestrator(
        repo_path=repo,
        goal="Fix bug",
        sandbox=MockSandbox(),
        swarm_dir=tmp_path / ".swarm",
        mock_mode=True,
    )

    async def fake_inner() -> int:
        raise SecurityPolicyViolationError(
            "Role 'reviewer' attempted to send 'diffs' to cloud without --cloud-sees-code flag."
        )

    monkeypatch.setattr(orch, "_execute_run_inner", fake_inner)
    rc = asyncio.run(orch.execute_run())
    captured = capsys.readouterr()

    assert rc == 1
    assert "--cloud-sees-code" in captured.err
    events_path = orch.run_dir / "events.jsonl"
    assert "run_failed" in events_path.read_text(encoding="utf-8")




def test_stop_blocks_replanning_before_provider_call(tmp_path):
    from devswarm.platform.guards import KillSwitch, KillSwitchTriggered

    switch = KillSwitch(tmp_path / "STOP")
    switch.trigger("pause for review")
    orch = SimpleNamespace(kill_switch=switch, mock_mode=False)
    with pytest.raises(KillSwitchTriggered):
        asyncio.run(DevOrchestrator._try_auto_replan(orch, SimpleNamespace(id="board"), "loop"))
