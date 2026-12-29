"""
tests/devswarm/test_approval.py — Unit tests for human approval and merge management.
"""

from pathlib import Path
import json
import subprocess
import pytest

from devswarm.approval import ApprovalManager, ApprovalError


def init_test_git_repo(repo_dir: Path) -> None:
    def run(args):
        subprocess.run(["git"] + args, cwd=str(repo_dir), check=True, capture_output=True)

    run(["init", "-b", "main"])
    run(["config", "user.name", "Approval Tester"])
    run(["config", "user.email", "approval@example.com"])
    (repo_dir / "calc.py").write_text("def add(a, b): return a + b\n")
    run(["add", "calc.py"])
    run(["commit", "-m", "Initial commit on main"])


def create_integration_branch(repo_dir: Path, branch_name: str) -> None:
    def run(args):
        subprocess.run(["git"] + args, cwd=str(repo_dir), check=True, capture_output=True)

    run(["checkout", "-b", branch_name])
    (repo_dir / "calc.py").write_text("def add(a, b): return a + b\ndef mul(a, b): return a * b\n")
    run(["add", "calc.py"])
    run(["commit", "-m", "Implement mul on integration branch"])
    run(["checkout", "main"])


def test_approval_manager_nonexistent_run(tmp_path: Path) -> None:
    mgr = ApprovalManager(swarm_dir=tmp_path / ".swarm")
    with pytest.raises(ApprovalError):
        mgr.approve_run(run_id="run_non_existent")


def _seed_verified_readiness(
    repo_dir: Path,
    run_dir: Path,
    run_id: str,
    *,
    gates_passed: bool = True,
    review_verdict: str = "APPROVE",
    traceability_ready: bool = True,
    high_risk_files: list[str] | None = None,
    candidate_sha: str | None = None,
    base_sha: str | None = None,
):
    from devswarm.platform.readiness import evaluate_run_readiness, resolve_git_sha
    from devswarm.platform.taskqueue import SwarmTask, TaskQueue, TaskState

    queue = TaskQueue(db_path=run_dir / "tasks.db")
    queue.add_tasks([SwarmTask(id="t1", title="Calculate", role="backend", description="Update")])
    queue.set_state("t1", TaskState.DONE)

    b_sha = base_sha if base_sha is not None else resolve_git_sha(repo_dir, "main")
    c_sha = candidate_sha if candidate_sha is not None else resolve_git_sha(repo_dir, f"swarm/{run_id}")
    rec = evaluate_run_readiness(
        run_id=run_id,
        run_dir=run_dir,
        repo_path=repo_dir,
        base_sha=b_sha,
        candidate_sha=c_sha,
        integration_branch=f"swarm/{run_id}",
        default_branch="main",
        gates_passed=gates_passed,
        gate_summary="Quality Gates PASSED" if gates_passed else "Quality Gates FAILED",
        high_risk_files=high_risk_files or [],
        review_verdict=review_verdict,
        reviewer_confidence=0.95,
        traceability_ready=traceability_ready,
    )
    rec.save(run_dir)
    return rec


def test_approve_run_merges_into_main(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    init_test_git_repo(repo_dir)

    run_id = "run_20261110T080000Z"
    integration_branch = f"swarm/{run_id}"
    create_integration_branch(repo_dir, integration_branch)

    swarm_dir = tmp_path / ".swarm"
    run_dir = swarm_dir / "runs" / run_id
    run_dir.mkdir(parents=True)

    manifest_data = {
        "run_id": run_id,
        "goal": "Add multiplication logic",
        "target_repo": str(repo_dir),
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    rec = _seed_verified_readiness(repo_dir, run_dir, run_id)
    assert rec.state == "merge-ready"

    mgr = ApprovalManager(swarm_dir=swarm_dir)
    success = mgr.approve_run(run_id=run_id, default_branch="main", actor="alice")
    assert success is True

    # Verify main branch now contains the changes from integration branch
    calc_content = (repo_dir / "calc.py").read_text(encoding="utf-8")
    assert "def mul(a, b):" in calc_content

    # Verify APPROVED marker captures exact revision, actor, policy, and risk decision
    approved_data = json.loads((run_dir / "APPROVED").read_text(encoding="utf-8"))
    assert approved_data["actor"] == "alice"
    assert approved_data["candidate_sha"] == rec.candidate_sha
    assert approved_data["base_sha"] == rec.base_sha
    assert approved_data["policy_version"] == rec.policy_version
    assert approved_data["risk_decision"] == "not_required"

    # Verify audit event
    events_file = run_dir / "events.jsonl"
    assert events_file.exists()
    events_text = events_file.read_text(encoding="utf-8")
    assert "run_approved_and_merged" in events_text
    assert rec.candidate_sha in events_text


def test_approve_blocks_invalid_stale_rejected_and_changed_artifacts(tmp_path: Path) -> None:
    """Negative readiness matrix: missing record, failed gates, NEEDS_HUMAN/REQUEST_CHANGES, incomplete traceability, rejected, stale candidate/base SHAs, and edited spec/design."""
    from devswarm.pipeline import PipelineController, GatePausedException
    from devswarm.platform.events import EventLog
    from devswarm.platform.sandbox import MockSandbox

    def setup_case(name: str):
        repo = tmp_path / f"repo_{name}"
        repo.mkdir()
        init_test_git_repo(repo)
        rid = f"run_{name}"
        create_integration_branch(repo, f"swarm/{rid}")
        sw = tmp_path / f"swarm_{name}"
        rdir = sw / "runs" / rid
        (rdir / "artifacts").mkdir(parents=True)
        (rdir / "manifest.json").write_text(
            json.dumps({"run_id": rid, "goal": "Feature", "target_repo": str(repo)}),
            encoding="utf-8",
        )
        return repo, sw, rdir, rid

    # 1. Unverified (no READINESS.json)
    r1, sw1, _, id1 = setup_case("unverified")
    with pytest.raises(ApprovalError, match="no verification record"):
        ApprovalManager(swarm_dir=sw1).approve_run(run_id=id1)

    # 2. Failed quality gates
    r2, sw2, d2, id2 = setup_case("failed_gates")
    rec2 = _seed_verified_readiness(r2, d2, id2, gates_passed=False)
    assert rec2.state == "blocked"
    with pytest.raises(ApprovalError, match="gates failed"):
        ApprovalManager(swarm_dir=sw2).approve_run(run_id=id2)

    # 3. Incomplete traceability
    r3, sw3, d3, id3 = setup_case("trace_incomplete")
    rec3 = _seed_verified_readiness(r3, d3, id3, traceability_ready=False)
    assert rec3.state == "blocked"
    with pytest.raises(ApprovalError, match="traceability incomplete"):
        ApprovalManager(swarm_dir=sw3).approve_run(run_id=id3)

    # 4. NEEDS_HUMAN requires explicit risk_decision="accepted", whereas REQUEST_CHANGES never merges
    r4, sw4, d4, id4 = setup_case("review_gate")
    rec4 = _seed_verified_readiness(r4, d4, id4, review_verdict="REQUEST_CHANGES")
    assert rec4.state == "blocked"
    with pytest.raises(ApprovalError, match="REQUEST_CHANGES"):
        ApprovalManager(swarm_dir=sw4).approve_run(run_id=id4, risk_decision="accepted")

    rec4b = _seed_verified_readiness(r4, d4, id4, review_verdict="NEEDS_HUMAN", high_risk_files=["auth.py"])
    assert rec4b.state == "verified"
    with pytest.raises(ApprovalError, match="human risk acceptance"):
        ApprovalManager(swarm_dir=sw4).approve_run(run_id=id4)
    assert ApprovalManager(swarm_dir=sw4).approve_run(run_id=id4, actor="sec-lead", risk_decision="accepted") is True

    # 5. Rejected run stays blocked even if READINESS was previously verified
    r5, sw5, d5, id5 = setup_case("rejected")
    _seed_verified_readiness(r5, d5, id5)
    mgr5 = ApprovalManager(swarm_dir=sw5)
    mgr5.reject_run(run_id=id5, reason="Unsafe change", actor="bob")
    with pytest.raises(ApprovalError, match="rejected"):
        mgr5.approve_run(run_id=id5)

    # 6. Stale candidate SHA (branch advanced after verification)
    r6, sw6, d6, id6 = setup_case("stale_cand")
    _seed_verified_readiness(r6, d6, id6)
    subprocess.run(["git", "checkout", f"swarm/{id6}"], cwd=str(r6), check=True, capture_output=True)
    (r6 / "extra.py").write_text("z = 1\n")
    subprocess.run(["git", "add", "extra.py"], cwd=str(r6), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Unverified commit"], cwd=str(r6), check=True, capture_output=True)
    subprocess.run(["git", "checkout", "main"], cwd=str(r6), check=True, capture_output=True)
    with pytest.raises(ApprovalError, match="Candidate revision stale"):
        ApprovalManager(swarm_dir=sw6).approve_run(run_id=id6)

    # 7. Stale base SHA (main moved after verification)
    r7, sw7, d7, id7 = setup_case("stale_base")
    _seed_verified_readiness(r7, d7, id7)
    (r7 / "hotfix.py").write_text("h = 1\n")
    subprocess.run(["git", "add", "hotfix.py"], cwd=str(r7), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Main advanced"], cwd=str(r7), check=True, capture_output=True)
    with pytest.raises(ApprovalError, match="moved from verified base"):
        ApprovalManager(swarm_dir=sw7).approve_run(run_id=id7)

    # 8. Changed spec/design artifact invalidates SPEC_APPROVED / DESIGN_APPROVED and blocks merge
    r8, sw8, d8, id8 = setup_case("changed_spec")
    art8 = d8 / "artifacts"
    (art8 / "spec.md").write_text("# Spec v1\n", encoding="utf-8")
    (art8 / "architecture.md").write_text("# Arch v1\n", encoding="utf-8")
    ctrl8 = PipelineController(id8, r8, art8, EventLog(d8, id8), MockSandbox())
    ctrl8.approve_spec("ok", actor="po")
    ctrl8.approve_design("ok", actor="arch")
    _seed_verified_readiness(r8, d8, id8)
    # Modify spec after approval
    (art8 / "spec.md").write_text("# Spec v2 (tampered)\n", encoding="utf-8")
    with pytest.raises(GatePausedException, match="changed since approval"):
        ctrl8.check_gate_1_spec_approval()
    with pytest.raises(ApprovalError, match="Gate 1"):
        ApprovalManager(swarm_dir=sw8).approve_run(run_id=id8)


def test_dashboard_enforces_same_readiness_and_auth_checks(tmp_path: Path) -> None:
    """Dashboard POST /approve enforces readiness checks and operator attribution."""
    import io
    from devswarm.dashboard import create_dashboard_handler

    repo = tmp_path / "repo"
    repo.mkdir()
    init_test_git_repo(repo)
    run_id = "run_dash_01"
    create_integration_branch(repo, f"swarm/{run_id}")
    sw = tmp_path / ".swarm"
    rdir = sw / "runs" / run_id
    rdir.mkdir(parents=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"run_id": run_id, "goal": "Dash feature", "target_repo": str(repo)}),
        encoding="utf-8",
    )
    _seed_verified_readiness(repo, rdir, run_id, gates_passed=False)

    handler_cls = create_dashboard_handler(sw)

    def invoke_post(path: str, payload: dict, headers_extra: dict[str, str] | None = None):
        raw = json.dumps(payload).encode("utf-8")
        hdrs = {"Host": "127.0.0.1:8787", "X-DevSwarm-Action": "1", "Content-Length": str(len(raw)), "Content-Type": "application/json"}
        if headers_extra:
            hdrs.update(headers_extra)

        class DummyHandler(handler_cls):
            def __init__(self):
                self.path = path
                self.headers = hdrs
                self.rfile = io.BytesIO(raw)
                self.wfile = io.BytesIO()
                self.status_code = 0

            def send_response(self, code, message=None):
                self.status_code = code

            def send_header(self, keyword, value):
                pass

            def end_headers(self):
                pass

        h = DummyHandler()
        h.do_POST()
        return h.status_code, json.loads(h.wfile.getvalue().decode("utf-8"))

    for headers, expected in [
        ({"Origin": "https://untrusted.invalid"}, 403),
        ({"Host": "untrusted.invalid"}, 403),
        ({"Content-Length": "65537"}, 400),
        ({"Content-Type": "text/plain"}, 400),
        ({"X-DevSwarm-Action": ""}, 403),
    ]:
        assert invoke_post(f"/api/runs/{run_id}/reject", {}, headers)[0] == expected
    assert not (rdir / "REJECTED").exists()

    # Blocked run must return 400 from dashboard too
    code, resp = invoke_post(f"/api/runs/{run_id}/approve", {"actor": "reviewer1"})
    assert code == 400
    assert resp["ok"] is False
    assert "gates failed" in resp["error"]

    # Verified run with valid token + actor succeeds
    _seed_verified_readiness(repo, rdir, run_id, gates_passed=True)
    import os
    os.environ["DEVSWARM_DASHBOARD_TOKEN"] = "secret-dash-token"
    try:
        code_unauth, _ = invoke_post(f"/api/runs/{run_id}/approve", {"actor": "reviewer1"})
        assert code_unauth == 403

        code_no_actor, _ = invoke_post(
            f"/api/runs/{run_id}/approve", {}, {"Authorization": "Bearer secret-dash-token"}
        )
        assert code_no_actor == 403

        code_ok, resp_ok = invoke_post(
            f"/api/runs/{run_id}/approve",
            {"actor": "release-mgr"},
            {"Authorization": "Bearer secret-dash-token"},
        )
        assert code_ok == 200
        assert resp_ok["actor"] == "release-mgr"
    finally:
        os.environ.pop("DEVSWARM_DASHBOARD_TOKEN", None)


def test_reject_run_preserves_branch(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    init_test_git_repo(repo_dir)

    run_id = "run_rejected_01"
    integration_branch = f"swarm/{run_id}"
    create_integration_branch(repo_dir, integration_branch)

    swarm_dir = tmp_path / ".swarm"
    run_dir = swarm_dir / "runs" / run_id
    run_dir.mkdir(parents=True)

    manifest_data = {
        "run_id": run_id,
        "goal": "Feature with flaws",
        "target_repo": str(repo_dir),
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")

    mgr = ApprovalManager(swarm_dir=swarm_dir)
    success = mgr.reject_run(run_id=run_id, reason="Code does not meet performance requirements.")
    assert success is True

    # Verify REJECTED marker
    rej_file = run_dir / "REJECTED"
    assert rej_file.exists()
    rej_data = json.loads(rej_file.read_text(encoding="utf-8"))
    assert "performance requirements" in rej_data["reason"]

    # Verify branch was NOT merged into main
    calc_content = (repo_dir / "calc.py").read_text(encoding="utf-8")
    assert "def mul(a, b):" not in calc_content


def test_dashboard_html_escapes_goal_tags_and_uses_delegated_clicks() -> None:
    """Dashboard HTML must escape goal/task strings and bind delegated click listeners so <script> in goals cannot swallow buttons."""
    from devswarm.dashboard import DASHBOARD_HTML

    assert "function esc(" in DASHBOARD_HTML
    assert "${esc(r.goal" in DASHBOARD_HTML
    assert "${esc((d.manifest && d.manifest.goal)" in DASHBOARD_HTML
    assert "data-select-run=" in DASHBOARD_HTML
    assert "addEventListener('click'" in DASHBOARD_HTML
    assert 'onclick="selectRun(' not in DASHBOARD_HTML



@pytest.mark.parametrize("case", ["missing", "corrupt", "empty", "unknown", "needs_human"])
def test_risk_acceptance_cannot_replace_completed_tasks(tmp_path, case):
    import sqlite3

    repo = tmp_path / "repo"
    repo.mkdir()
    init_test_git_repo(repo)
    run_id = "run_fixture"
    create_integration_branch(repo, f"swarm/{run_id}")
    state = tmp_path / "state"
    run = state / "runs" / run_id
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"run_id": run_id, "target_repo": str(repo)}))
    rec = _seed_verified_readiness(repo, run, run_id)
    assert rec.state == "merge-ready"
    db = run / "tasks.db"
    if case in ("missing", "corrupt"):
        db.rename(run / "old.db")
        if case == "corrupt":
            db.write_bytes(b"unreadable")
    else:
        with sqlite3.connect(db) as conn:
            if case == "empty":
                conn.execute("DELETE FROM tasks")
            else:
                conn.execute("UPDATE tasks SET state = ?", (case,))
    with pytest.raises(ApprovalError, match="Task evidence|Incomplete/failed"):
        ApprovalManager(swarm_dir=state).approve_run(run_id=run_id, risk_decision="accepted")
    assert "def mul" not in (repo / "calc.py").read_text()


@pytest.mark.parametrize("failed_command", ["status", "stash"])
def test_git_failure_stops_approval_before_checkout(tmp_path, monkeypatch, failed_command):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_test_git_repo(repo)
    run_id = "run_git_failure"
    create_integration_branch(repo, f"swarm/{run_id}")
    state = tmp_path / "state"
    run = state / "runs" / run_id
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"run_id": run_id, "target_repo": str(repo)}))
    _seed_verified_readiness(repo, run, run_id)
    (repo / "local.txt").write_text("keep this work")
    real_run = subprocess.run

    def simulate_failure(args, **kwargs):
        if args[:2] == ["git", failed_command]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="fixture error")
        assert args[:2] not in (["git", "checkout"], ["git", "merge"])
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", simulate_failure)
    with pytest.raises(ApprovalError, match="Unable to"):
        ApprovalManager(swarm_dir=state).approve_run(run_id=run_id, force=True)
    assert (repo / "local.txt").read_text() == "keep this work"
    assert not (run / "APPROVED").exists()


@pytest.mark.parametrize("decision", ["accept", "request-changes"])
def test_finalize_without_merge(tmp_path, decision):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_test_git_repo(repo)
    create_integration_branch(repo, "swarm/trial")
    root = tmp_path / "runs" / "trial"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({"target_repo": str(repo), "goal": "Multiply"}))
    rec = _seed_verified_readiness(repo, root, "trial")
    manager = ApprovalManager(swarm_dir=tmp_path)
    inspection = manager.finalize("trial")
    assert inspection["owner_record"] is None
    assert not inspection["spec_approved"] and not inspection["design_approved"]
    manifest = root / "manifest.json"
    original = manifest.read_text()
    manifest.write_text(json.dumps({**json.loads(original), "config_snapshot": {"enabled_roles": ["pm", "architect"]}}))
    assert manager.finalize("trial")["state"] == "blocked"
    manifest.write_text(original)
    with pytest.raises(ApprovalError):
        manager.finalize("trial", decision, rec.base_sha, "Add tests")
    manager.finalize("trial", decision, rec.candidate_sha, "Add tests")
    with pytest.raises(ApprovalError):
        manager.finalize("trial", decision, rec.candidate_sha, "Add tests")
    if decision == "request-changes":
        assert "Add tests" in (root / "REVISION.md").read_text()
        with pytest.raises(ApprovalError):
            manager.approve_run("trial", risk_decision="accepted")
    else:
        assert json.loads((root / "ACCEPTED").read_text())["candidate_sha"] == rec.candidate_sha
    assert subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip() == rec.base_sha


def test_local_research_pins_document_revision(tmp_path):
    from devswarm.research.local import research_docs

    init_test_git_repo(tmp_path)
    doc = tmp_path / "README.md"
    doc.write_text("Calculator requirements\nMultiply negative numbers")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "docs"], cwd=tmp_path, check=True, capture_output=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    doc.write_text("Multiply private draft")
    result = research_docs(tmp_path, base, "Multiply numbers")
    assert "README.md:2 | Multiply negative numbers" in result
    assert "private" not in result
