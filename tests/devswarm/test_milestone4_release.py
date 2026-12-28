"""
Regression and integration tests for Milestone 4 (F9: CI, Provenance/SBOM, Staging Smoke, Rollback Drill, Promotion, Operations):
- .github/workflows/ci.yml valid YAML with pinned Python, test suite, wheel build, provenance, staging, rollback
- Real wheel build -> SBOM + provenance digest binding -> isolated staging deploy -> timed rollback drill -> digest-locked promotion
- Negative gates: tampered wheel digest, staging/provenance mismatch, failed RTO, missing owner/SLOs cleanly block promotion
- Operations: DORA snapshot schema & runbook SLO/incident workflow linkage
"""

from __future__ import annotations

import glob
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from devswarm.platform.release import (
    ReleaseGateError,
    generate_sbom_and_provenance,
    promote_release,
    record_dora_snapshot,
    run_staging_smoke_and_rollback,
)


def test_ci_workflow_and_runbook_present():
    ci_path = Path(".github/workflows/ci.yml")
    assert ci_path.is_file()
    ci = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert "jobs" in ci and "verify-and-package" in ci["jobs"]
    steps_text = json.dumps(ci["jobs"]["verify-and-package"]["steps"])
    assert "pytest -q" in steps_text
    assert "devswarm config validate" in steps_text
    assert "release provenance" in steps_text
    assert "release stage-and-rollback" in steps_text
    assert "release promote" in steps_text

    runbook = Path("docs/OPERATIONS_RUNBOOK.md")
    assert runbook.is_file()
    rb_text = runbook.read_text(encoding="utf-8")
    assert "Service Level Objectives" in rb_text
    assert "Incident-to-Backlog" in rb_text


def test_release_provenance_staging_rollback_promotion_and_negative_gates(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]
    dist_dir = tmp_path / "dist"
    rel_dir = tmp_path / "release"
    staging_dir = tmp_path / "staging"
    dist_dir.mkdir()

    # 1. Build real wheel offline using --no-build-isolation
    build_res = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(repo_root), "--no-build-isolation", "--no-deps", "-w", str(dist_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_res.returncode == 0, build_res.stderr
    wheels = glob.glob(str(dist_dir / "devswarm_se-*.whl"))
    assert len(wheels) == 1
    wheel_path = Path(wheels[0])

    # 2. Generate SBOM & provenance bound to exact commit + wheel digest
    prov = generate_sbom_and_provenance(
        artifact_path=wheel_path,
        repo_path=repo_root,
        output_dir=rel_dir,
    )
    assert prov["security_scan"]["passed"] is True
    assert len(prov["artifact_digest"]) == 64
    assert Path(prov["sbom_path"]).is_file()
    sbom_data = json.loads(Path(prov["sbom_path"]).read_text(encoding="utf-8"))
    assert sbom_data["bomFormat"] == "CycloneDX"
    assert sbom_data["metadata"]["component"]["hashes"][0]["content"] == prov["artifact_digest"]

    # 3. Real local isolated staging smoke + timed rollback drill
    drill = run_staging_smoke_and_rollback(
        artifact_path=wheel_path,
        provenance_path=rel_dir / "provenance.json",
        staging_root=staging_dir,
        output_dir=rel_dir,
        rto_target_s=15.0,
    )
    assert drill["staging"]["smoke_passed"] is True
    assert drill["staging"]["artifact_digest"] == prov["artifact_digest"]
    assert drill["rollback"]["rollback_passed"] is True
    assert drill["rollback"]["rto_met"] is True

    # 4. Negative check: missing owner or SLO blocks promotion
    slo = {
        "availability_target": "99.0%",
        "rto_seconds": 15.0,
        "health_signals": ["config_validate_exit_0", "staging_smoke_passed", "rollback_rto_met"],
    }
    with pytest.raises(ReleaseGateError, match="owner"):
        promote_release(
            provenance_path=rel_dir / "provenance.json",
            staging_path=rel_dir / "staging_record.json",
            rollback_path=rel_dir / "rollback_drill.json",
            owner="",
            slo_targets=slo,
            incident_workflow_ref="docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow",
            output_dir=rel_dir,
        )

    with pytest.raises(ReleaseGateError, match="SLO"):
        promote_release(
            provenance_path=rel_dir / "provenance.json",
            staging_path=rel_dir / "staging_record.json",
            rollback_path=rel_dir / "rollback_drill.json",
            owner="alice@corp",
            slo_targets={"availability_target": "99.0%"},
            incident_workflow_ref="docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow",
            output_dir=rel_dir,
        )

    # 5. Negative check: digest mismatch between staging and provenance blocks promotion
    tampered_stg = rel_dir / "staging_tampered.json"
    stg_data = json.loads((rel_dir / "staging_record.json").read_text(encoding="utf-8"))
    stg_data["artifact_digest"] = "0" * 64
    tampered_stg.write_text(json.dumps(stg_data), encoding="utf-8")
    with pytest.raises(ReleaseGateError, match="digest"):
        promote_release(
            provenance_path=rel_dir / "provenance.json",
            staging_path=tampered_stg,
            rollback_path=rel_dir / "rollback_drill.json",
            owner="alice@corp",
            slo_targets=slo,
            incident_workflow_ref="docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow",
            output_dir=rel_dir,
        )

    # 6. Positive check: matching digest -> promotion record created with owner, SLOs, health signals
    promo = promote_release(
        provenance_path=rel_dir / "provenance.json",
        staging_path=rel_dir / "staging_record.json",
        rollback_path=rel_dir / "rollback_drill.json",
        owner="alice@corp",
        slo_targets=slo,
        incident_workflow_ref="docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow",
        output_dir=rel_dir,
    )
    assert promo["artifact_digest"] == prov["artifact_digest"]
    assert promo["release_owner"] == "alice@corp"
    assert promo["promotion_status"] == "staged_verified_awaiting_prod_auth"
    assert promo["live_production_authorized"] is False

    def repeat_promotion():
        return promote_release(
            provenance_path=rel_dir / "provenance.json", staging_path=rel_dir / "staging_record.json",
            rollback_path=rel_dir / "rollback_drill.json", owner="fixture", slo_targets=slo,
            incident_workflow_ref="fixture", output_dir=rel_dir,
        )

    for filename, flag in [
        ("provenance.json", "passed"),
        ("staging_record.json", "smoke_passed"),
        ("rollback_drill.json", "rollback_passed"),
        ("rollback_drill.json", "rto_met"),
    ]:
        evidence = rel_dir / filename
        original_record = evidence.read_bytes()
        record = json.loads(original_record)
        record.get("security_scan", record)[flag] = "false"
        evidence.write_text(json.dumps(record))
        with pytest.raises(ReleaseGateError):
            repeat_promotion()
        evidence.write_bytes(original_record)

    for filename, field, value in [
        ("staging_record.json", "checks", []),
        ("rollback_drill.json", "checks", [{"passed": True}]),
        ("rollback_drill.json", "rollback_duration_s", 99999),
    ]:
        evidence = rel_dir / filename
        original_record = evidence.read_bytes()
        evidence.write_text(json.dumps({**json.loads(original_record), field: value}))
        with pytest.raises(ReleaseGateError):
            repeat_promotion()
        evidence.write_bytes(original_record)

    sbom = Path(prov["sbom_path"])
    original = sbom.read_bytes()
    sbom.write_text("{}")
    with pytest.raises(ReleaseGateError, match="SBOM"):
        repeat_promotion()
    sbom.write_bytes(original)
    backup = wheel_path.rename(tmp_path / "fixture.whl")
    with pytest.raises(ReleaseGateError, match="Missing release artifact"):
        repeat_promotion()
    backup.rename(wheel_path)
    with pytest.raises(ReleaseGateError, match="empty directory"):
        run_staging_smoke_and_rollback(
            artifact_path=wheel_path, provenance_path=rel_dir / "provenance.json",
            staging_root=staging_dir, output_dir=rel_dir,
        )

    # 7. Negative check: modifying artifact invalidates provenance digest
    with open(wheel_path, "ab") as wf:
        wf.write(b"tamper")
    with pytest.raises(ReleaseGateError, match="digest"):
        run_staging_smoke_and_rollback(
            artifact_path=wheel_path,
            provenance_path=rel_dir / "provenance.json",
            staging_root=staging_dir,
            output_dir=rel_dir,
        )


def test_dora_operations_snapshot(tmp_path: Path):
    p = record_dora_snapshot(
        service="devswarm-se",
        window_days=7,
        deployment_count=10,
        lead_time_hours_median=4.5,
        failed_deployments=1,
        recovery_time_minutes_median=6.0,
        rework_deployments=1,
        escaped_defects_30d=0,
        output_dir=tmp_path / "ops",
    )
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["change_fail_rate"] == 0.1
    assert data["deployment_rework_rate"] == 0.1
    assert data["escaped_defects_30d"] == 0


def test_ci_permissions_pins_and_timeouts():
    import re

    raw = Path(".github/workflows/ci.yml").read_text()
    workflow = yaml.load(raw, Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"push", "pull_request", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in raw and "--live-prod-authorized" not in raw
    job = workflow["jobs"]["verify-and-package"]
    assert int(job["timeout-minutes"]) <= 30
    assert "3.11" in job["strategy"]["matrix"]["python"]
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"actions/[a-z-]+@[a-f0-9]{40}", step["uses"])
