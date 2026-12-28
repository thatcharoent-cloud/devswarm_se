"""Additional fail-closed scenarios. No live services or non-fixture repositories."""

import json

import pytest

from devswarm.agents.qa_schema import QATestFile
from devswarm.dashboard import run_dashboard
from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.gates import GateConfig, GateRunner
from devswarm.platform.outbound_filter import (
    CloudConfirmationRequiredError,
    CloudGateway,
    OfflineModeActiveError,
    OutboundFilter,
    SecurityPolicyViolationError,
)
from devswarm.platform.sandbox import MockSandbox
from devswarm.providers.base import ChatMessage, ToolCall
from main import async_main, build_parser


def test_wildcard_role_does_not_authorize_code(tmp_path):
    policy = OutboundFilter(swarm_dir=tmp_path)
    policy.record_acknowledgment("openrouter")
    for kind in ("source_code", "diffs", "test_files", "interface_stubs"):
        with pytest.raises(SecurityPolicyViolationError, match="cloud-sees-code"):
            policy.filter_and_validate("backend", "openrouter", "demo", [], [kind])


@pytest.mark.parametrize("value", ["", "{}", "null", '{"confirmed":false}', "broken"])
def test_invalid_cloud_confirmation(tmp_path, value):
    policy = OutboundFilter(swarm_dir=tmp_path)
    (tmp_path / "cloud_ack.json").write_text(value)
    with pytest.raises(CloudConfirmationRequiredError):
        policy.check_cloud_acknowledgment("openai", "test", "pm", ["goal"])


def test_provider_and_model_consent(tmp_path):
    policy = OutboundFilter(swarm_dir=tmp_path)
    policy.record_acknowledgment("openai", "a")
    policy.record_acknowledgment("anthropic")
    assert policy.check_cloud_acknowledgment("openai", "a", "pm", ["goal"])
    for provider, model in [("new", "a"), ("openai", "b")]:
        with pytest.raises(CloudConfirmationRequiredError):
            policy.check_cloud_acknowledgment(provider, model, "pm", ["goal"])


async def test_no_name_based_bypass(tmp_path):
    class NeverCall:
        name = "mock"

        async def chat(self, **kwargs):
            pytest.fail("unexpected provider request")

    gateway = CloudGateway(outbound_filter=OutboundFilter(swarm_dir=tmp_path, offline=True))
    with pytest.raises(OfflineModeActiveError):
        await gateway.chat(provider=NeverCall(), role="backend", messages=[], model="test", content_classes=["goal"])


async def test_live_diagnostics_and_research_require_opt_in(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "dummy-only")
    monkeypatch.delenv("DEVSWARM_ALLOW_RESEARCH", raising=False)
    orch = DevOrchestrator(repo_path=tmp_path, goal="demo", sandbox=MockSandbox())
    assert orch.research_manager is None
    assert await async_main(build_parser().parse_args(["providers", "doctor"])) != 0


def test_nested_redaction(tmp_path, monkeypatch):
    value = "private-fixture-value"
    monkeypatch.setenv("CUSTOM_API_KEY", value)
    policy = OutboundFilter(swarm_dir=tmp_path, log_payloads=True)
    policy.record_acknowledgment("openrouter")
    call = ToolCall("1", "read_file", {"args": [value]})
    messages = [ChatMessage("assistant", "ok", tool_calls=[call])]
    clean = policy.filter_and_validate("backend", "openrouter", "test", messages, ["goal"])
    assert value not in json.dumps(clean[0].to_dict())
    assert value not in (tmp_path / "outbound_audit.jsonl").read_text()
    assert call.arguments["args"] == [value]


@pytest.mark.parametrize("name", ["tests/../feature.py", "tests/.git/config", "/outside/test_x.py"])
def test_qa_path_boundary(name):
    with pytest.raises(ValueError):
        QATestFile(path=name, content="def test_x(): pass")


@pytest.mark.parametrize("output", ["", "collected 0 items", "1 skipped", "0 passed", "not run"])
async def test_empty_required_browser_evidence(tmp_path, output):
    sandbox = MockSandbox()
    sandbox.add_result(stdout=output)
    runner = GateRunner(sandbox)
    runner.gates = {"e2e": GateConfig(name="e2e", command="python -m pytest -v", required=True, enabled=True)}
    assert not (await runner.run_suite(tmp_path)).passed


def test_dashboard_refuses_external_binding():
    with pytest.raises(ValueError, match="loopback"):
        run_dashboard(host="0.0.0.0")


def test_frozen_qa_and_stale_task_branch(tmp_path):
    from devswarm.platform.worktrees import GitWorktreeError, WorktreeManager

    repo = tmp_path / "repo"
    repo.mkdir()
    manager = WorktreeManager(repo, "example", tmp_path / "state")
    manager.ensure_clean_repo()
    manager.setup_integration_branch()
    manager.frozen_tests = {"test_required.py": "def test_required(): pass"}
    task = manager.create_task_worktree("test")
    required = task.worktree_path / "test_required.py"
    required.write_text("def test_required(): pass")
    with pytest.raises(GitWorktreeError, match="frozen"):
        manager.commit_changes("test", "replace acceptance", ["*.py"])
    required.unlink()
    (task.worktree_path / "feature.py").write_text("x = 1")
    manager.commit_changes("test", "unmerged fixture", ["feature.py"])
    manager.remove_worktree("test")
    with pytest.raises(GitWorktreeError, match="Unmerged"):
        manager.create_task_worktree("test", require_clean_base=True)
    with pytest.raises(GitWorktreeError, match="Invalid task"):
        manager.remove_worktree("../unrelated")


def test_invalid_plan_boundaries():
    from devswarm.agents.plan_schema import (
        EngineeringPlan,
        PlanValidationError,
        validate_engineering_plan,
    )

    task = {"id": "a", "role": "backend", "description": "fixture", "title": "fixture",
            "acceptance_criteria": ["tests"], "write_scope": ["file.py"]}
    for tasks in [[task, task], [dict(task, id="../outside")], [dict(task, minutes_budget=-1)],
                  [dict(task, write_scope=["../file.py"])]]:
        with pytest.raises(PlanValidationError):
            validate_engineering_plan(EngineeringPlan(goal="demo", tasks=tasks), {"backend"})


def test_sensitive_environment_values_removed_from_manifest(tmp_path, monkeypatch):
    from devswarm.platform.manifest import build_manifest

    secret = "fixture-private-value"
    monkeypatch.setenv("PROVIDER_API_KEY", secret)
    manifest = build_manifest("run", f"Do not log {secret}", tmp_path, "demo", 100)
    assert secret not in manifest.goal


def test_incomplete_readiness_is_not_positive_evidence():
    from devswarm.platform.readiness import ReadinessRecord

    record = ReadinessRecord.from_dict({"gates_passed": "false"})
    assert not record.gates_passed and not record.traceability_ready


@pytest.mark.parametrize("cap", ["nan", "-1", "inf", "invalid"])
def test_invalid_spending_cap_is_rejected(monkeypatch, cap):
    from devswarm.platform.budget import CloudBudgetTracker

    monkeypatch.setenv("MAX_CLOUD_USD", cap)
    with pytest.raises(ValueError):
        CloudBudgetTracker()


async def test_resume_does_not_drop_guards(tmp_path):
    from devswarm.platform.manifest import build_manifest

    run = tmp_path / "state/runs/test"
    manifest = build_manifest("test", "fixture", tmp_path, "mock",
                              config_snapshot={"offline": True, "mock_mode": True, "enabled_roles": ["pm"]})
    manifest.save(run)
    for roles, mock in [("backend", True), ("pm", False)]:
        orch = DevOrchestrator(repo_path=tmp_path, goal="", swarm_dir=tmp_path / "state",
                               roles=roles, mock_mode=mock, sandbox=MockSandbox(), resume_run_id="test")
        with pytest.raises(ValueError, match="resume|Resume"):
            await orch.execute_run()
    assert not (tmp_path / ".git").exists()


@pytest.mark.parametrize("filename", ["__init__.py", "calc.py"])
def test_package_reconciliation_rejects_dangling_symlink(tmp_path, filename):
    from types import SimpleNamespace

    from devswarm.pipeline import PipelineController
    from devswarm.tools.fs_tools import SecurityPathError

    root = tmp_path / "fixture"
    (root / "example").mkdir(parents=True)
    outside = tmp_path / "outside"
    (root / "example" / filename).symlink_to(outside)
    design = SimpleNamespace(folder_structure=["example/"], contracts=[SimpleNamespace(path="example/calc.py")])
    controller = SimpleNamespace(repo_path=root, artifacts_dir=tmp_path, design=design)
    with pytest.raises(SecurityPathError):
        PipelineController._reconcile_package_structure(controller)
    assert not outside.exists()


async def test_candidate_preserves_risk_without_narrowing_cumulative_gates(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    orch = DevOrchestrator(repo_path=repo, swarm_dir=tmp_path / "state", goal="fixture",
                           mock_mode=True, sandbox=MockSandbox())

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "auth.py").write_text("value = 1")
    (repo / "other.py").write_text("value = 2")
    git("add", ".")
    git("commit", "-m", "base")
    orch.worktrees.setup_integration_branch()
    git("mv", "auth.py", "ordinary.py")
    git("commit", "-m", "rename")
    _, result = await orch._candidate_checks()
    assert result.passed
    assert result.has_high_risk_changes and result.high_risk_files == ["auth.py"]
    assert any("other.py" in call["command"] for call in orch.sandbox.executed_commands)


async def test_gate_paths_are_individual_arguments(tmp_path):
    import shlex

    sandbox = MockSandbox()
    runner = GateRunner(sandbox)
    (tmp_path / "file name.py").write_text("value = 1")
    await runner.run_suite(tmp_path, modified_files=["file name.py"], test_scope=["test fixture.py"])
    commands = [shlex.split(call["command"]) for call in sandbox.executed_commands]
    assert any("file name.py" in command for command in commands)
    assert any("test fixture.py" in command for command in commands)


@pytest.mark.parametrize("entry", ["null", "{enabled: 'false'}", "{timeout_s: .nan}", "{command: 12}",
                                  "{type: builtin_security_scan, command: pytest}"])
def test_malformed_gate_cannot_leave_partial_suite(tmp_path, monkeypatch, entry):
    from devswarm.platform.config_loader import validate_all_configs

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/gates.yaml").write_text(
        "gates:\n  compile: {command: 'python -m compileall .'}\n  test: " + entry + "\n"
    )
    ok, errors, _ = validate_all_configs()
    assert not ok and "gates.yaml" in str(errors)
    with pytest.raises(ValueError, match="gates.yaml"):
        GateRunner(MockSandbox())


def test_dashboard_blocks_unverifiable_readiness_and_skips_aliases(tmp_path, monkeypatch):
    from devswarm.dashboard import ApprovalManager, DashboardDataProvider

    run = tmp_path / "runs" / "candidate"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text("[]")
    (run / "READINESS.json").write_text('{"state": "merge-ready"}')
    (run.parent / "alias").symlink_to(run, target_is_directory=True)

    def unavailable(*args, **kwargs):
        raise ValueError("private details")

    monkeypatch.setattr(ApprovalManager, "inspect_readiness", unavailable)
    provider = DashboardDataProvider(tmp_path)
    summary, = provider.list_runs()
    assert summary["run_id"] == "candidate"
    for item in (summary, provider.get_run_detail("candidate")):
        assert item["readiness"]["state"] == "blocked"
        assert "private details" not in json.dumps(item)
