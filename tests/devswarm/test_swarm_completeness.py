"""Tests for DevSwarm completeness upgrades (test_scope, parallel pools, role prompts, multi-stack gates, PR telemetry)."""

from __future__ import annotations

from pathlib import Path

import pytest

from devswarm.agents.prompts import build_system_prompt
from devswarm.gates import GateResult, GateRunner, GateSuiteResult
from devswarm.platform.sandbox import MockSandbox
from devswarm.platform.taskqueue import SwarmTask, TaskQueue, TaskState
from devswarm.pr import PRGenerator
from devswarm.reviewer import ReviewReport
from devswarm.scheduler import TwoPoolScheduler


def test_taskqueue_persists_test_scope_and_dynamic_subtasks(tmp_path: Path) -> None:
    db_path = tmp_path / "tasks.db"
    q = TaskQueue(db_path)

    t1 = SwarmTask(
        id="t1",
        title="Core",
        role="backend",
        description="Build core",
        test_scope=["tests/test_core.py"],
    )
    t2 = SwarmTask(
        id="t2",
        title="CLI",
        role="backend",
        description="Build CLI",
        depends_on=["t1"],
    )
    q.add_tasks([t1, t2])

    loaded = q.get_task("t1")
    assert loaded is not None
    assert loaded.test_scope == ["tests/test_core.py"]

    # Dynamically split t1 into t1a and t1b
    q.insert_subtasks(
        "t1",
        [
            SwarmTask(id="t1a", title="Part A", role="backend", description="A"),
            SwarmTask(id="t1b", title="Part B", role="backend", description="B"),
        ],
    )
    t2_after = q.get_task("t2")
    assert t2_after is not None
    assert "t1a" in t2_after.depends_on and "t1b" in t2_after.depends_on
    assert "t1" not in t2_after.depends_on


def test_prompts_cover_all_specialist_roles() -> None:
    fe = build_system_prompt("frontend", "t1", "Build UI", "Create component", ["src/App.tsx"], ["Renders"])
    sec = build_system_prompt("security", "t2", "Audit", "Check auth", ["src/auth.py"], ["No secrets"])
    ops = build_system_prompt("devops", "t3", "CI", "Add workflow", [".github/workflows/ci.yml"], ["Runs pytest"])

    assert "Frontend & UI Specialist" in fe
    assert "Application Security" in sec
    assert "DevOps & CI/CD Specialist" in ops


def test_gates_detect_node_and_go_stacks(tmp_path: Path) -> None:
    node_dir = tmp_path / "node_app"
    node_dir.mkdir()
    (node_dir / "package.json").write_text('{"name": "app"}', encoding="utf-8")
    (node_dir / "tsconfig.json").write_text("{}", encoding="utf-8")

    assert GateRunner._detect_project_stack(node_dir, ["src/index.ts"], []) == "node"
    assert GateRunner._resolve_gate_command("compile", "python -m compileall -q {files}", "node", node_dir, ".", None) == "npx tsc --noEmit"
    assert GateRunner._resolve_gate_command("test", "python -m pytest -q", "node", node_dir, ".", None) == "npm test"

    go_dir = tmp_path / "go_app"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
    assert GateRunner._detect_project_stack(go_dir, ["main.go"], []) == "go"
    assert GateRunner._resolve_gate_command("test", "python -m pytest -q", "go", go_dir, ".", None) == "go test ./..."


def test_two_pool_scheduler_routes_cloud_backend_to_cloud_pool(tmp_path: Path) -> None:
    q = TaskQueue(tmp_path / "tasks.db")
    scheduler = TwoPoolScheduler(task_queue=q, local_concurrency=1, cloud_concurrency=3)
    assert scheduler.determine_pool("backend", "siliconflow") == "cloud"
    assert scheduler.determine_pool("backend", "ollama") == "local"


def test_pr_generator_reports_cloud_inference_mode(tmp_path: Path) -> None:
    gate_res = GateSuiteResult(
        passed=True,
        results={"test": GateResult(name="test", stage="test", passed=True, exit_code=0)},
        summary="Quality Gates PASSED in 0.10s",
    )
    review = ReviewReport(
        verdict="APPROVE",
        summary="Looks good",
        security_assessment="Clean",
    )
    pr_path = PRGenerator.generate(
        run_id="run_test",
        goal="Test Goal",
        repo_path=tmp_path,
        base_commit="abc12345",
        integration_branch="swarm/run_test",
        tasks=[],
        gate_result=gate_res,
        review_report=review,
        budget_summary={"elapsed_minutes": 1.0, "total_llm_calls": 2, "total_input_tokens": 100, "total_output_tokens": 50},
        output_dir=tmp_path,
        role_telemetry=[
            {"role": "backend", "provider": "siliconflow", "model": "Qwen3", "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01}
        ],
    )
    content = pr_path.read_text(encoding="utf-8")
    assert "Cloud Inference (siliconflow)" in content
    assert "100% Local Inference via Ollama on Apple Silicon Metal GPU" not in content


@pytest.mark.asyncio
async def test_perplexity_search_backend_parses_citations(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from devswarm.research import PerplexitySearchBackend, create_search_backend

    async def fake_post(self, url, **kwargs):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "FastAPI Documentation",
                        "url": "https://fastapi.tiangolo.com/",
                        "snippet": "Use FastAPI or stdlib http.server for lightweight APIs.",
                    },
                    {
                        "title": "Python http.server",
                        "url": "https://docs.python.org/3/library/http.server.html",
                        "snippet": "Standard library HTTP server module.",
                    },
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    backend = PerplexitySearchBackend(api_key="pplx-test-key")
    results = await backend.search("python lightweight http api", k=2)

    assert len(results) == 2
    assert results[0].url == "https://fastapi.tiangolo.com/"
    assert "FastAPI" in results[0].snippet

    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-test-key")
    created = create_search_backend()
    assert isinstance(created, PerplexitySearchBackend)


def test_worktree_commit_excludes_pycache_and_ds_store(tmp_path: Path) -> None:
    import subprocess
    from devswarm.platform.worktrees import WorktreeManager

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    wm = WorktreeManager(repo_path=repo, run_id="run_clean", swarm_dir=tmp_path / ".swarm")
    wm.setup_integration_branch()
    session = wm.create_task_worktree("t1")

    (session.worktree_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    (session.worktree_path / ".DS_Store").write_text("junk", encoding="utf-8")
    pycache = session.worktree_path / "__pycache__"
    pycache.mkdir()
    (pycache / "app.cpython-313.pyc").write_bytes(b"pycdata")

    commit_hash = wm.commit_changes("t1", "Update app")
    assert commit_hash is not None
    show = subprocess.run(
        ["git", "show", "--name-only", "--pretty=format:", commit_hash],
        cwd=str(session.worktree_path),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "app.py" in show
    assert ".DS_Store" not in show
    assert ".pyc" not in show
    wm.remove_worktree("t1")


@pytest.mark.asyncio
async def test_orchestrator_auto_replan_splits_failed_task(tmp_path: Path) -> None:
    import subprocess
    from devswarm.dev_orchestrator import DevOrchestrator
    from devswarm.llm.mock_llm import MockLLM
    from devswarm.providers.base import BaseProvider, ProviderResponse, TokenUsage

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# Test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    class FakeCloudClient(BaseProvider):
        name = "fake_cloud"

        async def chat(self, model, messages, **kwargs):
            return ProviderResponse(
                content='{"subtasks": [{"title": "Part 1", "description": "Do 1"}, {"title": "Part 2", "description": "Do 2"}]}',
                model=model,
                usage=TokenUsage(input_tokens=10, output_tokens=10),
            )

        async def list_models(self):
            return []

        async def health_check(self):
            return True

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Test replan",
        swarm_dir=tmp_path / ".swarm",
        sandbox=MockSandbox(),
        mock_mode=False,
    )
    orch.client = FakeCloudClient(name="fake_cloud")
    orch.outbound_filter.record_acknowledgment("fake_cloud", orch.model)
    t = SwarmTask(id="t1", title="Big task", role="backend", description="Do everything", write_scope=["app.py"])
    orch.task_queue.add_tasks([t])

    did_replan = await orch._try_auto_replan(t, "Exceeded max turns")
    assert did_replan is True
    assert orch.task_queue.get_task("t1_part1") is not None
    assert orch.task_queue.get_task("t1_part2") is not None
    assert orch.task_queue.get_task("t1_part2").depends_on == ["t1_part1"]


def test_approval_ignores_transient_pycache_and_ds_store(tmp_path: Path) -> None:
    import json
    import subprocess
    from devswarm.approval import ApprovalManager
    from devswarm.platform.worktrees import WorktreeManager

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    swarm_dir = tmp_path / ".swarm"
    run_id = "run_approve_test"
    run_dir = swarm_dir / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"run_id": run_id, "goal": "Test feature", "target_repo": str(repo)}),
        encoding="utf-8",
    )

    wm = WorktreeManager(repo_path=repo, run_id=run_id, swarm_dir=swarm_dir)
    wm.setup_integration_branch()
    session = wm.create_task_worktree("t1")
    (session.worktree_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    wm.commit_changes("t1", "Update x")
    cand_sha = wm.merge_task_branch("t1")
    wm.remove_worktree("t1")

    from devswarm.platform.readiness import evaluate_run_readiness, resolve_git_sha
    from devswarm.platform.taskqueue import SwarmTask, TaskQueue, TaskState

    queue = TaskQueue(db_path=run_dir / "tasks.db")
    queue.add_tasks([SwarmTask(id="t1", title="Calculate", role="backend", description="Update")])
    queue.set_state("t1", TaskState.DONE)

    readiness = evaluate_run_readiness(
        run_id=run_id,
        run_dir=run_dir,
        repo_path=repo,
        base_sha=resolve_git_sha(repo, "main"),
        candidate_sha=cand_sha,
        integration_branch=f"swarm/{run_id}",
        gates_passed=True,
        gate_summary="PASSED",
        high_risk_files=[],
        review_verdict="APPROVE",
        reviewer_confidence=0.95,
        traceability_ready=True,
    )
    readiness.save(run_dir)

    # Simulate transient untracked files created during final quality gates
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"pyc")
    (repo / ".DS_Store").write_text("junk", encoding="utf-8")

    mgr = ApprovalManager(swarm_dir=swarm_dir, repo_path=repo)
    assert mgr.approve_run(run_id=run_id, force=False) is True
    assert "x = 2" in (repo / "app.py").read_text(encoding="utf-8")


def test_dashboard_data_provider_lists_runs_and_details(tmp_path: Path) -> None:
    import json
    from devswarm.dashboard import DashboardDataProvider

    swarm_dir = tmp_path / ".swarm"
    run_dir = swarm_dir / "runs" / "run_ui_1"
    (run_dir / "artifacts").mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"run_id": "run_ui_1", "goal": "Build UI", "model": "DeepSeek"}),
        encoding="utf-8",
    )
    (run_dir / "PR.md").write_text("# PR", encoding="utf-8")

    q = TaskQueue(run_dir / "tasks.db")
    q.add_tasks([SwarmTask(id="t1", title="Task 1", role="frontend", description="UI")])

    provider = DashboardDataProvider(swarm_dir=swarm_dir)
    runs = provider.list_runs()
    assert len(runs) == 1
    assert runs[0]["run_id"] == "run_ui_1"
    assert runs[0]["has_pr"] is True

    detail = provider.get_run_detail("run_ui_1")
    assert detail is not None
    assert detail["pr_md"] == "# PR"
    assert len(detail["tasks"]) == 1


@pytest.mark.asyncio
async def test_architect_preserves_existing_working_files_and_static_dirs(tmp_path: Path) -> None:
    import json
    from devswarm.pipeline import PipelineController
    from devswarm.platform.events import EventLog
    from devswarm.providers.base import BaseProvider, ProviderResponse, TokenUsage

    repo = tmp_path / "repo"
    (repo / "static").mkdir(parents=True)
    (repo / "api.py").write_text("def existing_endpoint():\n    return {'ok': True}\n", encoding="utf-8")
    (repo / "static" / "index.html").write_text("<html></html>", encoding="utf-8")

    class FakeArchProvider(BaseProvider):
        def __init__(self) -> None:
            super().__init__(name="fake_arch")

        async def chat(self, model, messages, **kwargs):
            payload = {
                "stack_decision": "Python WSGI + HTML",
                "stack_justification": "Zero deps",
                "sources_cited": [],
                "folder_structure": ["api.py", "static/index.html", "helpers.py"],
                "data_models": [],
                "components": [],
                "contracts": [
                    {
                        "path": "api.py",
                        "content": "def existing_endpoint():\n    raise NotImplementedError\n",
                        "description": "Stub that must NOT clobber existing api.py",
                    },
                    {
                        "path": "helpers.py",
                        "content": "def new_helper():\n    raise NotImplementedError\n",
                        "description": "New module stub",
                    },
                ],
                "adrs": [],
                "security_considerations": [],
                "implementer_constraints": [],
            }
            return ProviderResponse(
                content=json.dumps(payload),
                model=model,
                usage=TokenUsage(input_tokens=20, output_tokens=20),
            )

        async def list_models(self):
            return []

        async def health_check(self):
            return True

    run_dir = tmp_path / ".swarm" / "runs" / "r1"
    ctrl = PipelineController(
        run_id="r1",
        repo_path=repo,
        artifacts_dir=run_dir / "artifacts",
        event_log=EventLog(run_dir=run_dir, run_id="r1"),
        sandbox=MockSandbox(),
    )
    await ctrl.run_architect_stage(FakeArchProvider(), "test-model", "Add helpers", "repo_map")

    # Existing working api.py MUST NOT be overwritten; new stub helpers.py IS written; static/ gets no __init__.py
    assert "return {'ok': True}" in (repo / "api.py").read_text(encoding="utf-8")
    assert "NotImplementedError" in (repo / "helpers.py").read_text(encoding="utf-8")
    assert not (repo / "static" / "__init__.py").exists()


@pytest.mark.asyncio
async def test_all_roles_have_isolated_role_scoped_research(tmp_path: Path) -> None:
    import asyncio
    from devswarm.agents.roles import RoleRegistry
    from devswarm.research.docs_index import DocsIndex
    from devswarm.research.search_backend import FakeSearchBackend
    from devswarm.research.tools import ResearchManager
    from devswarm.research.web_fetcher import WebFetcher
    from devswarm.tools.registry import ToolRegistry

    # 1. Verify all 9 roles have search_enabled=True and research tools in config/roles.yaml
    reg = RoleRegistry("config/roles.yaml")
    for role_name in ("pm", "architect", "qa", "backend", "frontend", "tester", "security", "devops", "reviewer"):
        spec = reg.get_role(role_name)
        assert spec.search_enabled is True, f"{role_name} must have search_enabled=True"
        assert "web_search" in spec.allowed_tools, f"{role_name} missing web_search"
        assert "search_docs" in spec.allowed_tools, f"{role_name} missing search_docs"

    # 2. Verify concurrent role-scoped searches do not conflict and deduplicate identical queries
    index = DocsIndex(tmp_path / "docs.db")
    backend = FakeSearchBackend()
    mgr = ResearchManager(backend=backend, fetcher=WebFetcher(docs_index=index), docs_index=index, max_searches=30)

    r_be, r_fe, r_dup = await asyncio.gather(
        mgr.search_for_role("backend", "WSGI HTTP server", k=2),
        mgr.search_for_role("frontend", "HTML search filter UI", k=2),
        mgr.search_for_role("backend", "WSGI HTTP server", k=2),
    )
    assert "[backend]" in r_be
    assert "[frontend]" in r_fe
    assert r_dup == r_be
    assert mgr.searches_by_role.get("backend") == 1  # deduplicated
    assert mgr.searches_by_role.get("frontend") == 1

    # 3. Verify ToolRegistry binds role-specific domain description
    tools = ToolRegistry()
    tools.register_research_tools(mgr, role="frontend")
    ws_tool = tools.get_tool("web_search")
    assert ws_tool is not None
    assert "[Role: frontend]" in ws_tool.description
    assert "UI components" in ws_tool.description


def test_resolve_task_test_scope_skips_unwritable_missing_tests(tmp_path: Path) -> None:
    """Missing test_scope files not in write_scope fall back to existing matching tests instead of pytest exit code 4."""
    from devswarm.dev_orchestrator import DevOrchestrator
    from devswarm.llm.mock_llm import MockLLM

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "todo.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests" / "test_todo.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Extend model",
        client=MockLLM(),
        sandbox=MockSandbox(),
        swarm_dir=tmp_path / ".swarm",
        mock_mode=True,
    )
    t_impl = SwarmTask(
        id="T2",
        title="Extend model",
        role="backend",
        description="Update todo.py",
        write_scope=["todo.py", "api_helpers.py"],
        test_scope=["tests/test_todo_model.py"],
    )
    t_next = SwarmTask(
        id="T3",
        title="Next task",
        role="backend",
        description="Pending",
        write_scope=["api.py"],
    )
    orch.task_queue.add_tasks([t_impl, t_next])

    # Unwritable missing test_scope file falls back to existing matching tests/test_todo.py
    assert orch._resolve_task_test_scope(t_impl, repo) == ["tests/test_todo.py"]

    # If the new test file IS in write_scope, keep it so gates verify it gets created
    t_with_test = SwarmTask(
        id="T2_part2",
        title="Add tests",
        role="backend",
        description="Create tests/test_todo_model.py",
        write_scope=["todo.py", "tests/test_todo_model.py"],
        test_scope=["tests/test_todo_model.py"],
    )
    assert orch._resolve_task_test_scope(t_with_test, repo) == ["tests/test_todo_model.py"]


@pytest.mark.asyncio
async def test_auto_replan_drops_deferred_missing_test_scope(tmp_path: Path) -> None:
    """When _try_auto_replan defers creating a test file in part1, part1 drops it from write/test scope."""
    import json
    from devswarm.dev_orchestrator import DevOrchestrator
    from devswarm.llm.mock_llm import MockLLM
    from devswarm.providers.base import BaseProvider, ProviderResponse

    class DummyProvider(BaseProvider):
        async def health_check(self) -> bool:
            return True

        async def list_models(self) -> list[str]:
            return ["dummy"]

        async def chat(self, model, messages, tools=None, response_format=None, temperature=0.1, max_tokens=1500):
            payload = {
                "subtasks": [
                    {
                        "title": "Verify existing suite",
                        "description": "Run tests. Do NOT create tests/test_integration.py yet.",
                    },
                    {
                        "title": "Add integration tests",
                        "description": "Create tests/test_integration.py and run it.",
                    },
                ]
            }
            return ProviderResponse(content=json.dumps(payload), model=model)

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_todo.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Integration tests",
        client=DummyProvider(name="dummy"),
        sandbox=MockSandbox(),
        swarm_dir=tmp_path / ".swarm",
        mock_mode=False,
    )
    orch.outbound_filter.record_acknowledgment("dummy", orch.model)
    t7 = SwarmTask(
        id="T7",
        title="Integration test",
        role="tester",
        description="Create tests/test_integration.py",
        write_scope=["tests/test_integration.py"],
        test_scope=["tests/test_integration.py"],
    )
    orch.task_queue.add_tasks([t7])

    ok = await orch._try_auto_replan(t7, "Quality gates failed: exit code 1")
    assert ok is True

    part1 = orch.task_queue.get_task("T7_part1")
    part2 = orch.task_queue.get_task("T7_part2")
    assert part1 is not None and part2 is not None
    assert "tests/test_integration.py" not in part1.test_scope
    assert "tests/test_integration.py" not in part1.write_scope
    assert orch._resolve_task_test_scope(part1, repo) is None
    assert "tests/test_integration.py" in part2.write_scope
    assert "tests/test_integration.py" in part2.test_scope


def test_all_nine_roles_have_grounding_prompts_and_prototype_brief_propagation(tmp_path: Path) -> None:
    """Every position (all 9 roles) has explicit anti-hallucination rules and UI/API blueprint flows into task briefs."""
    from devswarm.agents.architect_schema import ArchitectureDesign, InterfaceContract, render_architecture_markdown
    from devswarm.platform.events import EventLog
    from devswarm.pipeline import PipelineController

    for role in ("pm", "architect", "qa", "reviewer"):
        p = build_system_prompt(role, "t", "title", "desc", ["a.py"], ["ac"])
        assert "ANTI-HALLUCINATION" in p

    for role in ("backend", "frontend", "tester", "security", "devops"):
        p = build_system_prompt(role, "t", "title", "desc", ["a.py"], ["ac"])
        assert "ZERO GUESSING & KNOWLEDGE GROUNDING" in p
        assert "PRIMARY SOURCES & VERIFICATION RULES" in p

    design = ArchitectureDesign(
        stack_decision="Python HTTP + static HTML",
        stack_justification="Zero dependencies",
        folder_structure=["api.py", "static/index.html"],
        components=["API server", "Web UI"],
        api_endpoints=["POST /todos {title|quick_add} -> 201", "GET /todos?q=&status= -> 200"],
        ui_prototype_spec="Sidebar + single quick-add input + task list rows + modal export/import",
        contracts=[InterfaceContract(path="api.py", content="def main():\n    raise NotImplementedError\n")],
    )
    md = render_architecture_markdown(design, run_id="run_test")
    assert "### API Endpoint Contracts" in md
    assert "### UI / Prototype Blueprint" in md

    ctrl = PipelineController(
        run_id="run_test",
        repo_path=tmp_path,
        artifacts_dir=tmp_path / "artifacts",
        event_log=EventLog(tmp_path, "run_test"),
        sandbox=MockSandbox(),
    )
    ctrl.design = design
    brief = ctrl.generate_task_brief("task-ui", "Build UI", "Wire static/index.html", ["static/index.html"])
    assert "Contracted API Endpoints" in brief
    assert "POST /todos" in brief
    assert "UI / Prototype Blueprint" in brief
    assert "Sidebar + single quick-add input" in brief


def test_infer_task_test_scope_excludes_unfinished_task_tests(tmp_path: Path) -> None:
    """Intermediate task with empty test_scope must not run unimplemented tests owned by pending/failed tasks."""
    from devswarm.dev_orchestrator import DevOrchestrator
    from devswarm.llm.mock_llm import MockLLM

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    for fname in ("test_ac1_core.py", "test_ac3_ui.py", "test_ac7_docs.py"):
        (repo / "tests" / fname).write_text("def test_ok(): pass\n", encoding="utf-8")

    orch = DevOrchestrator(
        repo_path=repo,
        goal="Calculator",
        client=MockLLM(),
        sandbox=MockSandbox(),
        swarm_dir=tmp_path / ".swarm",
    )
    t1 = SwarmTask(id="T1", title="Core", role="backend", description="core", write_scope=["calculator.py"], test_scope=["tests/test_ac1_core.py"])
    t2 = SwarmTask(id="T2", title="Server", role="backend", description="server", write_scope=["server.py"], test_scope=[])
    t3 = SwarmTask(id="T3", title="UI", role="frontend", description="ui", write_scope=["ui_state.py"], test_scope=["tests/test_ac3_ui.py"])
    t5 = SwarmTask(id="T5", title="Docs", role="backend", description="docs", write_scope=["README.md"], test_scope=["tests/test_ac7_docs.py"])
    t6 = SwarmTask(id="T6", title="Full", role="tester", description="all", write_scope=[], test_scope=["tests/test_ac1_core.py", "tests/test_ac3_ui.py", "tests/test_ac7_docs.py"])
    orch.task_queue.add_tasks([t1, t2, t3, t5, t6])
    orch.task_queue.set_state("T1", TaskState.DONE)
    orch.task_queue.set_state("T2", TaskState.RUNNING)
    orch.task_queue.set_state("T3", TaskState.FAILED)
    orch.task_queue.set_state("T5", TaskState.BLOCKED)

    scoped = orch._resolve_task_test_scope(t2, repo)
    assert scoped == ["tests/test_ac1_core.py"]
    assert orch._resolve_task_test_scope(t6, repo) == [
        "tests/test_ac1_core.py",
        "tests/test_ac3_ui.py",
        "tests/test_ac7_docs.py",
    ]
    # Also verify case where all existing tests are deferred to unfinished peer tasks -> returns [] (skip intermediate pytest)
    orch.task_queue.set_state("T1", TaskState.PENDING)
    assert orch._resolve_task_test_scope(t2, repo) == []


def test_resolve_task_test_scope_defers_explicit_shared_qa_tests(tmp_path: Path) -> None:
    """Explicit test_scope shared with unfinished or unmerged sibling tasks must defer shared QA tests."""
    import subprocess
    from devswarm.dev_orchestrator import DevOrchestrator
    from devswarm.llm.mock_llm import MockLLM

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_shared.py").write_text("def test_shared(): pass\n", encoding="utf-8")
    (repo / "tests" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (repo / "tests" / "test_other.py").write_text("def test_other(): pass\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "base"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    # Create a second commit simulating T1 already merged on main while a parallel worktree stays at base_sha
    (repo / "a.py").write_text("def a(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "t1 merged"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    t1_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    stale_wt = tmp_path / "stale_wt"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(stale_wt), base_sha],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    try:
        orch = DevOrchestrator(
            repo_path=repo,
            goal="Calculator",
            client=MockLLM(),
            sandbox=MockSandbox(),
            swarm_dir=tmp_path / ".swarm",
        )
        t1 = SwarmTask(
            id="T1",
            title="Part 1",
            role="backend",
            description="a",
            write_scope=["a.py"],
            test_scope=["tests/test_a.py", "tests/test_shared.py"],
        )
        t2 = SwarmTask(
            id="T2",
            title="Part 2",
            role="backend",
            description="b",
            write_scope=["b.py"],
            test_scope=["tests/test_shared.py"],
        )
        t3 = SwarmTask(
            id="T3",
            title="UI",
            role="frontend",
            description="ui",
            write_scope=["ui.py"],
            test_scope=["tests/test_other.py"],
        )
        t_tester = SwarmTask(
            id="T4",
            title="Verify all",
            role="tester",
            description="all",
            write_scope=[],
            test_scope=["tests/test_shared.py", "tests/test_other.py"],
        )
        orch.task_queue.add_tasks([t1, t2, t3, t_tester])

        # While T2 is pending and shares test_shared.py, T1 keeps dedicated test_a.py and defers test_shared.py
        orch.task_queue.set_state("T1", TaskState.RUNNING)
        assert orch._resolve_task_test_scope(t1, repo) == ["tests/test_a.py"]

        # With only test_shared.py in test_scope while T2 is pending, T1 defers pytest entirely ([])
        t1_only_shared = SwarmTask(
            id="T1",
            title="Part 1",
            role="backend",
            description="a",
            write_scope=["a.py"],
            test_scope=["tests/test_shared.py"],
        )
        assert orch._resolve_task_test_scope(t1_only_shared, repo) == []

        # Once T1 finishes and merges (t1_sha), T2 runs test_shared.py when worktree includes t1_sha
        orch.task_queue.record_checkpoint("T1", commit_sha=t1_sha, merge_sha=t1_sha)
        orch.task_queue.set_state("T1", TaskState.DONE)
        orch.task_queue.set_state("T2", TaskState.RUNNING)
        assert orch._resolve_task_test_scope(t2, repo) == ["tests/test_shared.py"]

        # In a parallel worktree created before T1 merged, test_shared.py is still deferred safely
        assert orch._resolve_task_test_scope(t2, stale_wt) == []
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(stale_wt)], cwd=str(repo), capture_output=True)