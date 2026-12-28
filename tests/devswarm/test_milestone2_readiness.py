"""
Regression and integration tests for Milestone 2 (F2, F3, F4, F8):
- F2: Genuine acceptance evidence (TraceabilityMatrix, GateRunner exit code 5, RedCheck infra errors)
- F3: Repo content protection (no pre-Gate-2 mutation, preserve web-client/, pytest.ini, existing tests)
- F4: CloudGateway enforcement, total_bytes_sent, env scrubbing, git write-scope inspection
- F8: Citation claim verification and UNVERIFIED PR badge accuracy
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from devswarm.agents.architect_schema import ArchitectureDesign, InterfaceContract
from devswarm.agents.pm_schema import AcceptanceCriterion, PMSpecification
from devswarm.agents.qa_schema import (
    QARedCheckError,
    QATestFile,
    QATestSuite,
    RedCheckValidator,
)
from devswarm.gates import GateRunner, GateSuiteResult
from devswarm.pipeline import GatePausedException, PipelineController
from devswarm.platform.budget import CloudBudgetExceededError, CloudBudgetTracker
from devswarm.platform.events import EventLog
from devswarm.platform.outbound_filter import (
    CloudConfirmationRequiredError,
    CloudGateway,
    OfflineModeActiveError,
    OutboundFilter,
    SecurityPolicyViolationError,
)
from devswarm.platform.sandbox import CommandResult, DockerSandbox, MockSandbox
from devswarm.platform.worktrees import GitWorktreeError, WorktreeManager
from devswarm.pr import PRGenerator
from devswarm.providers.base import BaseProvider, ChatMessage, ProviderResponse, TokenUsage
from devswarm.research.docs_index import DocsIndex
from devswarm.research.verifier import SourceVerifier
from devswarm.reviewer import ReviewReport
from devswarm.traceability import TraceabilityMatrix


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def test_f2_traceability_rejects_skipped_and_missing_tests():
    spec = PMSpecification(
        problem_statement="Math ops",
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", description="Add two numbers accurately", verification_method="pytest", observable_result="5"),
            AcceptanceCriterion(id="AC-2", description="Subtract two numbers accurately", verification_method="pytest", observable_result="1"),
            AcceptanceCriterion(id="AC-3", description="Multiply two numbers accurately", verification_method="pytest", observable_result="6"),
        ],
    )
    matrix = TraceabilityMatrix.create_from_spec(
        spec,
        planned_tasks=[{"id": "t1", "title": "AC-1 AC-2 AC-3", "description": "all"}],
        qa_mapping={
            "AC-1": ["tests/test_ops.py::test_add"],
            "AC-2": ["tests/test_ops.py::test_sub"],
            "AC-3": ["tests/test_ops.py::test_mul"],
        },
    )
    matrix.update_test_results(
        "tests/test_ops.py::test_add PASSED\ntests/test_ops.py::test_sub SKIPPED\n",
        exit_code=0,
    )
    assert matrix.records["AC-1"].status == "PASS"
    assert matrix.records["AC-2"].status == "FAIL"
    assert matrix.records["AC-3"].status == "FAIL"
    ready, unresolved = matrix.is_review_ready()
    assert ready is False
    assert len(unresolved) == 2

    # Unrelated test sharing the same short function name MUST NOT satisfy another file's node ID
    matrix_dup = TraceabilityMatrix.create_from_spec(
        spec,
        planned_tasks=[{"id": "t1", "title": "AC-1 AC-2 AC-3", "description": "all"}],
        qa_mapping={
            "AC-1": ["tests/test_auth.py::test_create"],
            "AC-2": ["tests/test_ops.py::test_sub"],
            "AC-3": ["tests/test_ops.py::test_mul"],
        },
    )
    matrix_dup.update_test_results(
        "tests/test_notes.py::test_create PASSED\n"
        "other/tests/test_auth.py::test_create PASSED\n"
        "tests/test_ops.py::test_sub PASSED\n"
        "tests/test_ops.py::test_mul PASSED\n",
        exit_code=0,
    )
    assert matrix_dup.records["AC-1"].status == "FAIL"
    ready_dup, unresolved_dup = matrix_dup.is_review_ready()
    assert ready_dup is False
    assert any("AC-1" in item for item in unresolved_dup)


@pytest.mark.asyncio
async def test_f2_gate_runner_fails_exit_code_5_on_cumulative_or_scoped(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")

    class PytestExit5Sandbox:
        def run_command(self, command: str, worktree_dir: Any = ".", timeout: float = 10.0) -> CommandResult:
            if "pytest" in command:
                return CommandResult(command=command, exit_code=5, stdout="no tests ran", stderr="", duration_s=0.05)
            return CommandResult(command=command, exit_code=0, stdout="ok", stderr="", duration_s=0.01)

    runner = GateRunner(sandbox=PytestExit5Sandbox())

    # Cumulative final run (modified_files=[]) must FAIL on pytest exit code 5
    res_final = await runner.run_suite(worktree_dir=repo, modified_files=[])
    assert res_final.passed is False
    assert res_final.results["test"].passed is False

    # Scoped test run must also FAIL on pytest exit code 5
    res_scoped = await runner.run_suite(
        worktree_dir=repo,
        modified_files=["app.py"],
        test_scope=["tests/test_app.py"],
    )
    assert res_scoped.passed is False
    assert res_scoped.results["test"].passed is False


@pytest.mark.asyncio
async def test_f2_red_check_rejects_timeout_and_infra_errors(tmp_path: Path):
    suite = QATestSuite(
        test_files=[QATestFile(path="tests/test_x.py", content="def test_x():\n    assert False\n")],
        ac_mapping={"AC-1": ["tests/test_x.py::test_x"]},
    )

    class InfraSandbox:
        def __init__(self, run_result: CommandResult) -> None:
            self.run_result = run_result

        def run_command(self, command: str, worktree_dir: Any = ".", timeout: float = 10.0) -> CommandResult:
            if "--collect-only" in command:
                return CommandResult(command=command, exit_code=0, stdout="1 test collected", stderr="", duration_s=0.01)
            return self.run_result

    # Timed-out pytest command must fail RED check
    with pytest.raises(QARedCheckError, match="timeout/denial"):
        await RedCheckValidator.validate_red_check(
            suite,
            InfraSandbox(CommandResult(command="pytest -q", exit_code=124, stdout="", stderr="timed out", duration_s=1.0, timed_out=True)),
            worktree_dir=str(tmp_path),
        )

    # Pytest usage error (exit code 4) must fail RED check
    with pytest.raises(QARedCheckError, match="exit code 4"):
        await RedCheckValidator.validate_red_check(
            suite,
            InfraSandbox(CommandResult(command="pytest -q", exit_code=4, stdout="", stderr="ERROR: unrecognized arguments", duration_s=0.1)),
            worktree_dir=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_f3_preserves_directories_pytest_ini_existing_tests_and_pre_gate2_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "web-client").mkdir()
    (repo / "web-client" / "package.json").write_text('{"name":"ui"}\n', encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\nmarkers =\n    slow: slow test\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_user_existing.py").write_text("def test_existing():\n    assert True\n", encoding="utf-8")

    run_dir = tmp_path / ".swarm" / "runs" / "r_f3"
    ctrl = PipelineController(
        run_id="r_f3",
        repo_path=repo,
        artifacts_dir=run_dir / "artifacts",
        event_log=EventLog(run_dir=run_dir, run_id="r_f3"),
        sandbox=MockSandbox(),
    )

    class FakeArchProvider(BaseProvider):
        name = "anthropic"

        async def chat(self, model, messages, **kwargs):
            design = ArchitectureDesign(
                stack_decision="stdlib",
                stack_justification="zero deps",
                folder_structure=["web-client/", "auth/"],
                components=["auth/service.py"],
                contracts=[
                    InterfaceContract(
                        path="auth/service.py",
                        description="Auth service",
                        content="def login():\n    raise NotImplementedError()\n",
                    )
                ],
            )
            return ProviderResponse(content=design.model_dump_json(), model=model)

        async def list_models(self):
            return []

        async def health_check(self):
            return True

    await ctrl.run_architect_stage(
        FakeArchProvider(name="anthropic"),
        "claude-3-5-sonnet",
        "Add auth",
        "",
        defer_repo_writes=True,
    )
    # Before Gate 2 approval, deferred contract stub MUST NOT exist in repo_path
    assert not (repo / "auth" / "service.py").exists()
    assert (run_dir / "artifacts" / "architecture.md").exists()

    # High-risk gate pauses cleanly without mutating repo
    with pytest.raises(GatePausedException):
        ctrl.check_gate_2_design_approval(risk_tier="high")
    assert not (repo / "auth" / "service.py").exists()

    # Approve Gate 2 -> materialize -> repository contents intact
    ctrl.approve_design("Architect", risk_decision="accepted")
    assert ctrl.check_gate_2_design_approval(risk_tier="high") is True
    ctrl.materialize_contracts()
    assert (repo / "auth" / "service.py").exists()
    assert (repo / "web-client" / "package.json").exists()
    assert "slow: slow test" in (repo / "pytest.ini").read_text(encoding="utf-8")

    # Pre-existing user test file cannot be silently overwritten
    conflict_suite = QATestSuite(
        test_files=[QATestFile(path="tests/test_user_existing.py", content="def test_clobbered():\n    assert False\n")],
        ac_mapping={"AC-1": ["tests/test_user_existing.py::test_clobbered"]},
    )
    with pytest.raises(QARedCheckError, match="Refusing to overwrite"):
        await RedCheckValidator.validate_red_check(conflict_suite, MockSandbox(), worktree_dir=str(repo))
    assert "test_existing" in (repo / "tests" / "test_user_existing.py").read_text(encoding="utf-8")
    assert (repo / "web-client" / "package.json").exists()


@pytest.mark.asyncio
async def test_f4_cloud_gateway_enforces_offline_ack_redaction_bytes_and_budget(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx_secret_token_998877")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sf_secret_token_112233")

    class FakeCloudProvider(BaseProvider):
        name = "anthropic"

        def __init__(self) -> None:
            super().__init__(name="anthropic")
            self.seen_prompts: list[str] = []

        async def chat(self, model, messages, **kwargs):
            self.seen_prompts.append("\n".join(m.content for m in messages))
            return ProviderResponse(
                content='{"ok": true}',
                model=model,
                usage=TokenUsage(input_tokens=100, output_tokens=50),
            )

        async def list_models(self):
            return []

        async def health_check(self):
            return True

    prov = FakeCloudProvider()
    swarm_dir = tmp_path / ".swarm"

    # 1. Offline mode blocks cloud calls
    gw_offline = CloudGateway(
        outbound_filter=OutboundFilter(swarm_dir=swarm_dir, offline=True),
        budget_tracker=CloudBudgetTracker(max_cloud_usd_run=5.0),
        run_id="r_off",
    )
    with pytest.raises(OfflineModeActiveError):
        await gw_offline.chat(
            provider=prov,
            model="claude-3-5-sonnet",
            messages=[ChatMessage(role="user", content="hello")],
            role="orchestrator",
            content_classes=["goal"],
        )

    # 2. Missing acknowledgment blocks cloud calls
    filt = OutboundFilter(swarm_dir=swarm_dir, offline=False, cloud_sees_code=False)
    gw = CloudGateway(
        outbound_filter=filt,
        budget_tracker=CloudBudgetTracker(max_cloud_usd_run=5.0),
        run_id="r_on",
    )
    with pytest.raises(CloudConfirmationRequiredError):
        await gw.chat(
            provider=prov,
            model="claude-3-5-sonnet",
            messages=[ChatMessage(role="user", content="hello")],
            role="orchestrator",
            content_classes=["goal"],
        )

    # 3. Ack granted -> blocks source_code without --cloud-sees-code; succeeds on allowed classes & redacts new env keys
    filt.record_acknowledgment("anthropic", "claude-3-5-sonnet")
    with pytest.raises(SecurityPolicyViolationError):
        await gw.chat(
            provider=prov,
            model="claude-3-5-sonnet",
            messages=[ChatMessage(role="user", content="code")],
            role="frontend",
            content_classes=["source_code"],
        )

    await gw.chat(
        provider=prov,
        model="claude-3-5-sonnet",
        messages=[ChatMessage(role="user", content="Keys: pplx_secret_token_998877 sf_secret_token_112233")],
        role="orchestrator",
        content_classes=["goal"],
    )
    assert "pplx_secret_token_998877" not in prov.seen_prompts[-1]
    assert "sf_secret_token_112233" not in prov.seen_prompts[-1]
    assert filt.total_bytes_sent > 0

    # 4. Budget exhaustion blocks dispatch BEFORE provider.chat() executes
    calls_before = len(prov.seen_prompts)
    gw_tiny_budget = CloudGateway(
        outbound_filter=filt,
        budget_tracker=CloudBudgetTracker(max_cloud_usd_run=0.0001),
        run_id="r_budget",
    )
    with pytest.raises(CloudBudgetExceededError):
        await gw_tiny_budget.chat(
            provider=prov,
            model="claude-3-5-sonnet",
            messages=[ChatMessage(role="user", content="plan this feature")],
            role="orchestrator",
            content_classes=["goal"],
            max_tokens=4096,
        )
    assert len(prov.seen_prompts) == calls_before


def test_f4_local_sandbox_scrubs_secrets_and_worktree_enforces_scope(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-secret-9999")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-secret-8888")
    monkeypatch.setenv("DEVSWARM_DASHBOARD_TOKEN", "dash-token-7777")

    # Explicitly exercise the local runner even on hosts with the Docker CLI.
    monkeypatch.setenv("DEVSWARM_TEST_MARKER", "local-fixture")
    sb = DockerSandbox(unsafe_local_exec=True)
    sb.docker_available = False
    res = sb.run_command(
        'python -c "import os; print(os.environ[\'DEVSWARM_TEST_MARKER\'], '
        "os.getenv('ANTHROPIC_API_KEY',''), os.getenv('PERPLEXITY_API_KEY',''), "
        "os.getenv('DEVSWARM_DASHBOARD_TOKEN',''))\"",
        worktree_dir=tmp_path,
    )
    assert res.exit_code == 0
    assert res.stdout.strip() == "local-fixture"
    assert "ant-secret-9999" not in res.stdout
    assert "pplx-secret-8888" not in res.stdout
    assert "dash-token-7777" not in res.stdout

    # Worktree enforces write_scope on real git status changes
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    wm = WorktreeManager(repo_path=repo, run_id="r_scope", swarm_dir=tmp_path / ".swarm")
    wm.setup_integration_branch()
    session = wm.create_task_worktree("t_scope")
    (session.worktree_path / "unauthorized.py").write_text("bad = 1\n", encoding="utf-8")

    with pytest.raises(GitWorktreeError, match="outside write_scope"):
        wm.enforce_write_scope("t_scope", write_scope=["app.py"])


def test_f8_pr_badge_and_citation_content_verification(tmp_path: Path):
    # 1. UNVERIFIED status must render as UNVERIFIED badge (never ✅ [VERIFIED])
    pr_path = PRGenerator.generate(
        run_id="r_f8",
        goal="Check citations",
        repo_path=tmp_path,
        base_commit="abc1234",
        integration_branch="swarm/r_f8",
        tasks=[{"id": "t1", "role": "backend", "title": "impl", "state": "done"}],
        gate_result=GateSuiteResult(passed=True, results={}, duration_s=0.1, summary="OK", feedback_prompt=""),
        review_report=ReviewReport(
            verdict="APPROVE",
            summary="ok",
            strengths=["ok"],
            concerns=[],
            security_assessment="ok",
            confidence_score=0.9,
        ),
        budget_summary={"total_calls": 1, "total_tokens": 100, "elapsed_minutes": 0.1},
        output_dir=tmp_path,
        sources_cited=[{"title": "Python Docs", "url": "https://docs.python.org/3/", "status": "UNVERIFIED"}],
    )
    pr_text = pr_path.read_text(encoding="utf-8")
    assert "⚠️ `[UNVERIFIED]`" in pr_text
    assert "✅ `[VERIFIED]`" not in pr_text

    # 2. SourceVerifier verifies both title similarity AND cached body/claim support
    idx = DocsIndex(tmp_path / "docs.db")
    idx.insert_document(
        url="https://docs.python.org/3/library/sqlite3.html",
        title="sqlite3 — DB-API 2.0 interface",
        snippet="sqlite3 provides a lightweight disk-based SQL database with transactions and rollback.",
        content="The sqlite3 module implements transactional persistence and parameterized queries.",
    )
    verifier = SourceVerifier(docs_index=idx)

    # Unsupported claim about Kubernetes on SQLite doc -> UNVERIFIED
    bad = verifier.verify_citation(
        "sqlite3 DB-API 2.0",
        "https://docs.python.org/3/library/sqlite3.html",
        claim_text="Supports distributed kubernetes ingress controller autoscaling",
    )
    assert bad.status == "UNVERIFIED"
    assert bad.verified is False

    # Supported claim -> VERIFIED
    good = verifier.verify_citation(
        "sqlite3 DB-API 2.0",
        "https://docs.python.org/3/library/sqlite3.html",
        claim_text="Supports lightweight disk-based SQL transactions and rollback",
    )
    assert good.status == "VERIFIED"
    assert good.verified is True


def test_traceability_status_ignores_error_and_failed_substrings_in_test_name():
    from devswarm.agents.pm_schema import AcceptanceCriterion, PMSpecification
    from devswarm.traceability import TraceabilityMatrix

    spec = PMSpecification(
        problem_statement="Verify traceability status token boundary",
        user_stories=["As QA I get accurate PASS status on error-handling tests"],
        acceptance_criteria=[
            AcceptanceCriterion(
                id="AC-1",
                description="Error handling test passes without substring collision",
                verification_method="pytest",
                observable_result="PASS",
            )
        ],
        out_of_scope=[],
        assumptions=[],
        open_questions=[],
        milestones=[],
        risks=[],
    )
    output = (
        "tests/test_api.py::test_malformed_json_and_import_errors PASSED [100%]\n"
        "PASSED tests/test_api.py::test_malformed_json_and_import_errors\n"
    )
    matrix = TraceabilityMatrix.create_from_spec(
        spec=spec,
        qa_mapping={"AC-1": ["tests/test_api.py::test_malformed_json_and_import_errors"]},
    )
    matrix.update_test_results(output, exit_code=0)
    assert matrix.records["AC-1"].status == "PASS"
