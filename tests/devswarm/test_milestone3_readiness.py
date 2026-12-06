"""
Regression and integration tests for Milestone 3 (F5, F6, F7, F9-packaging):
- F5: Resume preserves manifest snapshot, crash recovery, safe dirty-tree check, NEEDS_HUMAN task approval & unblocking
- F6: Nested cumulative security scan, mixed-stack gates (Python + Node), config validation
- F7: Unified qa_suite.json handoff, planner contract ownership check, repo-scoped ProjectMemory
- F9 (Packaging): MIT LICENSE, bundled wheel default_config matches config/, CLI works outside checkout
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from devswarm.agents.plan_schema import EngineeringPlan, PlanValidationError, TaskPlanItem, validate_engineering_plan
from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.gates import GateRunner
from devswarm.llm.mock_llm import MockLLM
from devswarm.platform.config_loader import resolve_config_path, validate_all_configs
from devswarm.platform.manifest import build_manifest
from devswarm.platform.memory import ProjectMemory
from devswarm.platform.sandbox import CommandResult, MockSandbox
from devswarm.platform.taskqueue import SwarmTask, TaskQueue, TaskState
from devswarm.platform.worktrees import GitWorktreeError, WorktreeManager


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True)
    return res.stdout.strip()


def test_f5_resume_restores_manifest_snapshot_and_recovers_crash(tmp_path: Path):
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    swarm_dir = tmp_path / ".swarm"
    run_id = "run_resume_01"
    run_dir = swarm_dir / "runs" / run_id

    # Seed original run manifest with custom roles & max_files_per_task
    manifest = build_manifest(
        run_id=run_id,
        goal="Build feature X",
        repo_path=repo,
        model="custom-local-model",
        num_ctx=16384,
        config_snapshot={
            "max_files_per_task": 4,
            "unload_every_n_tasks": 5,
            "enabled_roles": ["pm", "architect", "backend", "tester"],
        },
    )
    manifest.target_commit = base_sha
    manifest.save(run_dir)

    # Seed TaskQueue with one DONE task and one crashed RUNNING task
    tq = TaskQueue(db_path=run_dir / "tasks.db")
    t1 = SwarmTask(id="t1", title="Done task", role="backend", description="done", state=TaskState.READY)
    t2 = SwarmTask(id="t2", title="Crashed task", role="tester", description="test", depends_on=["t1"], state=TaskState.PENDING)
    tq.add_tasks([t1, t2])
    tq.set_state("t1", TaskState.DONE, result_summary="Merged cleanly")
    tq.record_checkpoint("t1", commit_sha="1111aaaa", merge_sha="2222bbbb")
    tq.set_state("t2", TaskState.RUNNING)

    resumed_orch = DevOrchestrator(
        repo_path=repo,
        goal="",
        swarm_dir=swarm_dir,
        resume_run_id=run_id,
        sandbox=MockSandbox(),
        mock_mode=True,
    )
    assert resumed_orch.goal == "Build feature X"
    assert resumed_orch.enabled_roles == {"pm", "architect", "backend", "tester"}
    assert resumed_orch.max_files_per_task == 4
    assert resumed_orch.unload_every_n_tasks == 5
    assert resumed_orch._initial_base_commit == base_sha

    recovered = resumed_orch.task_queue.recover_after_crash()
    assert recovered == 1
    assert resumed_orch.task_queue.get_task("t1").state == TaskState.DONE
    assert resumed_orch.task_queue.get_task("t1").commit_sha == "1111aaaa"
    assert resumed_orch.task_queue.get_task("t2").state == TaskState.READY


def test_f5_worktree_refuses_dirty_main_on_resume_and_never_commits_env(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    swarm_dir = tmp_path / ".swarm"

    # Dirty file + secret .env while still on main
    (repo / "app.py").write_text("dirty = True\n", encoding="utf-8")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-1234567890abcdef1234567890\n", encoding="utf-8")

    wm = WorktreeManager(repo_path=repo, run_id="r_dirty", swarm_dir=swarm_dir)
    # Even with allow_dirty_on_resume=True, uncommitted changes on main MUST fail
    with pytest.raises(GitWorktreeError, match="non-integration branch"):
        wm.ensure_clean_repo(allow_dirty_on_resume=True)

    # Clean app.py and check out integration branch cleanly
    subprocess.run(["git", "checkout", "--", "app.py"], cwd=str(repo), check=True, capture_output=True)
    # Remove untracked .env first so setup succeeds cleanly
    (repo / ".env").unlink()
    wm.setup_integration_branch()

    # Now re-add .env plus a real modified file on integration branch
    (repo / ".env").write_text("SECRET=abc12345\n", encoding="utf-8")
    (repo / "feature.py").write_text("x = 42\n", encoding="utf-8")
    wm.ensure_clean_repo(allow_dirty_on_resume=True)

    # feature.py is committed, .env is NOT tracked/committed
    tracked = subprocess.run(["git", "ls-files"], cwd=str(repo), check=True, capture_output=True, text=True).stdout
    assert "feature.py" in tracked
    assert ".env" not in tracked


def test_f5_approve_high_risk_task_merges_and_unblocks_dependents(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    swarm_dir = tmp_path / ".swarm"
    run_id = "r_task_app"
    orch = DevOrchestrator(
        repo_path=repo,
        goal="Update auth policy",
        swarm_dir=swarm_dir,
        mock_mode=True,
        sandbox=MockSandbox(),
    )
    orch.run_id = run_id
    orch.run_dir = swarm_dir / "runs" / run_id
    orch.run_dir.mkdir(parents=True, exist_ok=True)
    orch.task_queue = TaskQueue(db_path=orch.run_dir / "tasks.db")
    orch.worktrees = WorktreeManager(repo_path=repo, run_id=run_id, swarm_dir=swarm_dir)
    orch.worktrees.setup_integration_branch()

    t_auth = SwarmTask(id="t_auth", title="Edit auth", role="backend", description="auth rules", write_scope=["auth_rules.py"])
    t_test = SwarmTask(id="t_test", title="Verify auth", role="tester", description="test auth", depends_on=["t_auth"], write_scope=["tests/test_auth.py"])
    orch.task_queue.add_tasks([t_auth, t_test])

    # Simulate high-risk task work committed to task branch while paused in NEEDS_HUMAN
    sess = orch.worktrees.create_task_worktree("t_auth")
    (sess.worktree_path / "auth_rules.py").write_text("ROLE = 'admin'\n", encoding="utf-8")
    c_sha = orch.worktrees.commit_changes("t_auth", "High-risk checkpoint", write_scope=["auth_rules.py"])
    orch.worktrees.remove_worktree("t_auth")
    orch.task_queue.record_checkpoint("t_auth", commit_sha=c_sha or "")
    orch.task_queue.set_state("t_auth", TaskState.NEEDS_HUMAN, result_summary="High-risk file auth_rules.py")

    # Downstream dependent transitions to BLOCKED while t_auth is NEEDS_HUMAN
    assert orch.task_queue.get_task("t_test").state == TaskState.BLOCKED

    # Operator approves t_auth -> merges branch & unblocks t_test back to READY
    m_sha = orch.approve_task("t_auth", actor="alice@corp", notes="Reviewed auth rules")
    assert len(m_sha) >= 7
    assert (repo / "auth_rules.py").exists()
    assert orch.task_queue.get_task("t_auth").state == TaskState.DONE
    assert orch.task_queue.get_task("t_auth").merge_sha == m_sha
    assert orch.task_queue.get_task("t_test").state == TaskState.READY


@pytest.mark.asyncio
async def test_f6_nested_security_scan_and_mixed_stack_gates(tmp_path: Path):
    repo = tmp_path / "mixed"
    (repo / "src" / "nested").mkdir(parents=True)
    (repo / "src" / "nested" / "bad.py").write_text("eval('1+1')\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name":"mixed-ui"}\n', encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_api.py").write_text("def test_api():\n    assert True\n", encoding="utf-8")

    seen_cmds: list[str] = []

    class RecordingSandbox:
        def run_command(self, command: str, worktree_dir: Any = ".", timeout: float = 10.0) -> CommandResult:
            seen_cmds.append(command)
            return CommandResult(command=command, exit_code=0, stdout="ok", stderr="", duration_s=0.01)

    runner = GateRunner(sandbox=RecordingSandbox())
    res = await runner.run_suite(worktree_dir=repo, modified_files=[])

    # Nested security AST eval() must be flagged even when modified_files=[]
    assert res.passed is False
    assert res.results["security"].passed is False
    assert "Disallowed function 'eval()'" in res.results["security"].stderr

    # Mixed stack: BOTH pytest (python) AND npm test (node) executed without Python being masked!
    assert any("pytest" in c for c in seen_cmds)
    assert any("npm test" in c for c in seen_cmds)


def test_f7_planner_contract_ownership_and_repo_scoped_memory(tmp_path: Path):
    # 1. Planner must own every non-test Architect contract stub
    plan_missing = EngineeringPlan(
        goal="Implement feature",
        tasks=[
            TaskPlanItem(
                id="t1",
                title="Only modify a.py",
                role="backend",
                description="Do a",
                acceptance_criteria=["works"],
                write_scope=["src/a.py"],
            )
        ],
    )
    with pytest.raises(PlanValidationError, match="src/b.py"):
        validate_engineering_plan(
            plan_missing,
            enabled_roles={"backend"},
            contract_paths=["src/a.py", "src/b.py"],
        )

    # 2. Repo-scoped ProjectMemory never bleeds facts across distinct repos
    mem_file = tmp_path / "shared_memory.jsonl"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    mem_a = ProjectMemory(memory_file=mem_file, repo_path=repo_a)
    mem_b = ProjectMemory(memory_file=mem_file, repo_path=repo_b)
    mem_a.record("architecture", "db_engine", "RepoA uses SQLite", source_task="arch")
    mem_b.record("architecture", "db_engine", "RepoB uses Postgres", source_task="arch")

    sum_a = mem_a.get_summary()
    sum_b = mem_b.get_summary()
    assert "RepoA uses SQLite" in sum_a
    assert "RepoB uses Postgres" not in sum_a
    assert "RepoB uses Postgres" in sum_b
    assert "RepoA uses SQLite" not in sum_b


def test_f6_f9_config_validation_packaged_defaults_and_outside_cwd_cli(tmp_path: Path, monkeypatch):
    # 1. Root LICENSE file exists
    assert Path("LICENSE").is_file()

    # 2. All bundled default_config YAMLs match root config/ YAMLs
    for fname in ("roles.yaml", "models.yaml", "policy.yaml", "gates.yaml", "providers.yaml"):
        root_cfg = Path("config") / fname
        pkg_cfg = Path("devswarm/default_config") / fname
        assert pkg_cfg.is_file(), f"Missing bundled {pkg_cfg}"
        assert pkg_cfg.read_text(encoding="utf-8") == root_cfg.read_text(encoding="utf-8")

    # 3. Validate all configs cleanly even when running from empty tmp_path without config/ dir
    empty_cwd = tmp_path / "outside_checkout"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    resolved_policy = resolve_config_path("config/policy.yaml")
    assert resolved_policy.is_file()
    ok, errs, _ = validate_all_configs()
    assert ok is True, errs

    # 4. Run CLI `main.py config validate` from outside repo via PYTHONPATH
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root)
    cli_res = subprocess.run(
        [sys.executable, str(repo_root / "main.py"), "config", "validate"],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_res.returncode == 0, cli_res.stderr
    assert "validated successfully" in cli_res.stdout
