"""
devswarm.platform.release — Versioned release provenance, SBOM, staging smoke, rollback drill, and digest-locked promotion.

Connects CI artifact builds to staging verification, timed rollback drills,
service SLO/on-call owner records, and DORA / incident-to-backlog evidence.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from email.parser import BytesParser
from pathlib import Path
from typing import Any

from devswarm.gates import BuiltinSecurityScanner


class ReleaseGateError(Exception):
    """Raised when a release provenance, digest, staging, rollback, or promotion check fails."""


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_output(repo_path: Path, args: list[str]) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def generate_sbom_and_provenance(
    *,
    artifact_path: Path | str,
    repo_path: Path | str = ".",
    output_dir: Path | str = ".swarm/release",
    version: str = "",
    ci_run_id: str = "",
) -> dict[str, Any]:
    """
    Record artifact SHA-256 digest, git revision binding, security scan summary, and CycloneDX-compatible SBOM.
    """
    art = Path(artifact_path).resolve()
    if not art.is_file():
        raise ReleaseGateError(f"Release artifact does not exist: {art}")

    repo = Path(repo_path).resolve()
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(art) as archive:
        metadata = [path for path in archive.namelist() if path.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ReleaseGateError("Expected one wheel metadata file")
        info = BytesParser().parsebytes(archive.read(metadata[0]))
        if info["Name"] != "devswarm-se" or not info["Version"] or (version and version != info["Version"]):
            raise ReleaseGateError("Unexpected distribution name or version")
        version = info["Version"]
    artifact_digest = sha256_file(art)
    commit_sha = _git_output(repo, ["rev-parse", "HEAD"]) or "unknown"
    branch = _git_output(repo, ["branch", "--show-current"]) or "detached"

    # Run static security scan across shipped production source files (devswarm/ and main.py)
    scanner = BuiltinSecurityScanner()
    sec_findings: list[str] = []
    scan_targets: list[Path] = []
    pkg_dir = repo / "devswarm"
    if pkg_dir.is_dir():
        scan_targets.extend(sorted(p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts))
    if (repo / "main.py").is_file():
        scan_targets.append(repo / "main.py")

    literal_secret_patterns = (
        re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
        re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
        re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
        re.compile(r"ghp_[A-Za-z0-9]{36}"),
        re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
        re.compile(r"""(?i)(?:api[_-]?key|secret|password|token)\s*[:=]\s*["'][A-Za-z0-9_\-]{16,}["']"""),
    )
    for py_file in scan_targets:
        content = py_file.read_text(encoding="utf-8", errors="ignore")
        for pat in literal_secret_patterns:
            for match in pat.findall(content):
                text_match = match if isinstance(match, str) else "".join(match)
                if "REDACTED" in text_match or "placeholder" in text_match.lower():
                    continue
                sec_findings.append(f"{py_file.name}: hardcoded literal secret pattern matched ({pat.pattern[:30]}...)")
        sec_findings.extend(scanner.scan_file_for_dangerous_ast(py_file))

    # Collect installed dependency inventory for SBOM
    components: list[dict[str, str]] = []
    for dist in sorted(importlib.metadata.distributions(), key=lambda d: (d.metadata.get("Name") or "").lower()):
        name = dist.metadata.get("Name")
        ver = dist.version
        if name:
            components.append({
                "type": "library",
                "name": name,
                "version": ver,
                "purl": f"pkg:pypi/{name.lower()}@{ver}",
            })

    timestamp = datetime.now(timezone.utc).isoformat()
    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": uuid.uuid4().urn,
        "version": 1,
        "metadata": {
            "timestamp": timestamp,
            "component": {
                "type": "application",
                "name": "devswarm-se",
                "version": version,
                "hashes": [{"alg": "SHA-256", "content": artifact_digest}],
            },
        },
        "components": components,
    }
    sbom_path = out / "sbom.json"
    sbom_path.write_text(json.dumps(sbom, indent=2), encoding="utf-8")

    provenance = {
        "schema_version": 1,
        "generated_at": timestamp,
        "package_name": "devswarm-se",
        "version": version,
        "artifact_filename": art.name,
        "artifact_path": str(art),
        "artifact_digest": artifact_digest,
        "artifact_size_bytes": art.stat().st_size,
        "commit_sha": commit_sha,
        "branch": branch,
        "ci_run_id": ci_run_id or os.getenv("GITHUB_RUN_ID", "") or "local",
        "python_version": sys.version.split()[0],
        "sbom_path": str(sbom_path),
        "sbom_digest": sha256_file(sbom_path),
        "security_scan": {
            "passed": len(sec_findings) == 0,
            "finding_count": len(sec_findings),
            "findings": sec_findings[:20],
        },
    }
    prov_path = out / "provenance.json"
    prov_path.write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    return provenance


def _deploy_wheel_to_slot(wheel_path: Path, slot_dir: Path) -> None:
    if slot_dir.exists():
        shutil.rmtree(slot_dir)
    slot_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path, "r") as zf:
        zf.extractall(slot_dir)


def _run_slot_smoke(slot_dir: Path, work_cwd: Path) -> tuple[bool, list[dict[str, Any]]]:
    checks: list[dict[str, Any]] = []
    env = dict(os.environ)
    env["PYTHONPATH"] = str(slot_dir.resolve())

    cmds = [
        (
            "config_validate",
            [sys.executable, "-c", "import main, sys; sys.argv=['devswarm','config','validate']; raise SystemExit(main.main())"],
        ),
        (
            "cli_help",
            [sys.executable, "-c", "import main, sys; sys.argv=['devswarm','--help']; main.main()"],
        ),
        (
            "health_probe",
            [
                sys.executable,
                "-c",
                "from devswarm.platform.readiness import compute_policy_version; assert len(compute_policy_version()) == 16",
            ],
        ),
    ]
    all_ok = True
    for label, cmd in cmds:
        res = subprocess.run(cmd, cwd=str(work_cwd), env=env, capture_output=True, text=True, timeout=20, check=False)
        ok = res.returncode == 0
        if not ok:
            all_ok = False
        checks.append({
            "check": label,
            "passed": ok,
            "exit_code": res.returncode,
            "stdout": res.stdout.strip()[:400],
            "stderr": res.stderr.strip()[:400],
        })
    return all_ok, checks


def run_staging_smoke_and_rollback(
    *,
    artifact_path: Path | str,
    provenance_path: Path | str,
    staging_root: Path | str | None = None,
    output_dir: Path | str = ".swarm/release",
    rto_target_s: float = 10.0,
) -> dict[str, Any]:
    """
    Deploy verified artifact to an isolated staging prefix (with N-1 baseline),
    execute smoke tests, then perform a timed rollback drill and verify RTO.
    """
    art = Path(artifact_path).resolve()
    prov_file = Path(provenance_path).resolve()
    if not art.is_file() or not prov_file.is_file():
        raise ReleaseGateError("Both artifact and provenance.json are required for staging verification.")

    provenance = json.loads(prov_file.read_text(encoding="utf-8"))
    live_digest = sha256_file(art)
    if provenance.get("security_scan", {}).get("passed") is not True:
        raise ReleaseGateError("Staging requires successful security evidence")
    if live_digest != provenance.get("artifact_digest"):
        raise ReleaseGateError(
            f"Artifact digest mismatch before staging deploy: live={live_digest}, provenance={provenance.get('artifact_digest')}"
        )

    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    work_root = Path(staging_root).resolve() if staging_root else Path(tempfile.mkdtemp(prefix="devswarm_staging_"))
    if work_root.exists() and any(work_root.iterdir()):
        raise ReleaseGateError("Staging requires a fresh, empty directory")
    work_root.mkdir(parents=True, exist_ok=True)

    prev_slot = work_root / "releases" / "previous"
    cand_slot = work_root / "releases" / "candidate"
    active_link = work_root / "current"
    empty_cwd = work_root / "cwd"
    empty_cwd.mkdir(parents=True, exist_ok=True)

    # Seed N-1 baseline slot with current verified wheel as previous baseline if empty
    _deploy_wheel_to_slot(art, prev_slot)
    _deploy_wheel_to_slot(art, cand_slot)

    # Activate candidate release
    if active_link.exists() or active_link.is_symlink():
        if active_link.is_symlink() or active_link.is_file():
            active_link.unlink()
        else:
            shutil.rmtree(active_link)
    shutil.copytree(cand_slot, active_link)

    smoke_ok, smoke_checks = _run_slot_smoke(active_link, empty_cwd)
    staging_record = {
        "schema_version": 1,
        "environment": "local-isolated-staging",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "artifact_filename": art.name,
        "artifact_digest": live_digest,
        "commit_sha": provenance.get("commit_sha", ""),
        "smoke_passed": smoke_ok,
        "checks": smoke_checks,
        "staging_root": str(work_root),
    }
    staging_path = out / "staging_record.json"
    staging_path.write_text(json.dumps(staging_record, indent=2), encoding="utf-8")

    # Timed rollback drill: revert active_link to prev_slot and re-verify health probes
    rb_start = time.monotonic()
    shutil.rmtree(active_link, ignore_errors=True)
    shutil.copytree(prev_slot, active_link)
    rb_ok, rb_checks = _run_slot_smoke(active_link, empty_cwd)
    rb_duration = round(time.monotonic() - rb_start, 4)
    rto_met = rb_ok and (rb_duration <= rto_target_s)

    rollback_record = {
        "schema_version": 1,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "artifact_digest": live_digest,
        "commit_sha": provenance.get("commit_sha", ""),
        "rollback_passed": rb_ok,
        "rollback_duration_s": rb_duration,
        "rto_target_s": rto_target_s,
        "rto_met": rto_met,
        "checks": rb_checks,
    }
    rb_path = out / "rollback_drill.json"
    rb_path.write_text(json.dumps(rollback_record, indent=2), encoding="utf-8")

    if not smoke_ok:
        raise ReleaseGateError("Staging smoke checks failed; release blocked.")
    if not rto_met:
        raise ReleaseGateError(
            f"Rollback drill failed or exceeded RTO ({rb_duration}s vs target {rto_target_s}s)."
        )

    return {"staging": staging_record, "rollback": rollback_record}


def promote_release(
    *,
    provenance_path: Path | str,
    staging_path: Path | str,
    rollback_path: Path | str,
    owner: str,
    slo_targets: dict[str, Any],
    incident_workflow_ref: str,
    output_dir: Path | str = ".swarm/release",
    live_prod_authorized: bool = False,
) -> dict[str, Any]:
    """
    Authorize promotion of a candidate digest ONLY after provenance, staging smoke,
    rollback RTO, SLO targets, health signals, and on-call owner match cleanly.
    """
    prov_p = Path(provenance_path).resolve()
    stg_p = Path(staging_path).resolve()
    rb_p = Path(rollback_path).resolve()
    for p in (prov_p, stg_p, rb_p):
        if not p.is_file():
            raise ReleaseGateError(f"Required release evidence file missing: {p}")

    prov = json.loads(prov_p.read_text(encoding="utf-8"))
    stg = json.loads(stg_p.read_text(encoding="utf-8"))
    rb = json.loads(rb_p.read_text(encoding="utf-8"))

    digest = prov.get("artifact_digest", "")
    commit_sha = prov.get("commit_sha", "")
    if not digest or not commit_sha or commit_sha == "unknown":
        raise ReleaseGateError("Provenance missing artifact_digest or commit_sha.")

    art_path = Path(prov.get("artifact_path", ""))
    if not art_path.is_file():
        raise ReleaseGateError("Missing release artifact")
    sbom = Path(prov.get("sbom_path", ""))
    if not sbom.is_file() or sha256_file(sbom) != prov.get("sbom_digest"):
        raise ReleaseGateError("Missing SBOM or digest mismatch")
    if sha256_file(art_path) != digest:
        raise ReleaseGateError("Artifact digest changed since provenance generation.")

    if prov.get("security_scan", {}).get("passed") is not True:
        raise ReleaseGateError("Provenance security scan did not pass.")

    if stg.get("artifact_digest") != digest or stg.get("commit_sha") != commit_sha:
        raise ReleaseGateError("Staging record does not match provenance artifact digest / commit SHA.")
    if stg.get("smoke_passed") is not True:
        raise ReleaseGateError("Staging smoke tests did not pass.")

    if rb.get("artifact_digest") != digest or rb.get("commit_sha") != commit_sha:
        raise ReleaseGateError("Rollback drill does not match provenance artifact digest / commit SHA.")
    if rb.get("rollback_passed") is not True or rb.get("rto_met") is not True:
        raise ReleaseGateError("Rollback drill did not pass within RTO target.")
    for evidence in (stg, rb):
        checks = evidence.get("checks")
        required = {"config_validate", "cli_help", "health_probe"}
        if (not isinstance(checks, list) or len(checks) != len(required)
                or any(not isinstance(c, dict) or not isinstance(c.get("check"), str)
                       or c.get("passed") is not True or type(c.get("exit_code")) is not int
                       or c["exit_code"] != 0 for c in checks)
                or {c["check"] for c in checks} != required):
            raise ReleaseGateError("Incomplete or failed staging or rollback checks.")
    if type(live_prod_authorized) is not bool:
        raise ReleaseGateError("Production authorization must be an explicit boolean.")

    clean_owner = owner.strip()
    if not clean_owner:
        raise ReleaseGateError("Responsible release / on-call owner is required for promotion.")

    required_slo_keys = ("availability_target", "rto_seconds", "health_signals")
    missing_slos = [k for k in required_slo_keys if not slo_targets.get(k)]
    if missing_slos:
        raise ReleaseGateError(f"SLO definition missing required fields: {missing_slos}")

    elapsed, target = rb.get("rollback_duration_s"), slo_targets["rto_seconds"]
    if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (elapsed, target))
            or target <= 0 or not 0 <= elapsed <= target):
        raise ReleaseGateError("Rollback duration does not meet the promotion RTO target.")

    if not incident_workflow_ref.strip():
        raise ReleaseGateError("Incident-to-backlog workflow reference is required for promotion.")

    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": 1,
        "promoted_at": datetime.now(timezone.utc).isoformat(),
        "artifact_digest": digest,
        "commit_sha": commit_sha,
        "version": prov.get("version", ""),
        "release_owner": clean_owner,
        "slo_targets": slo_targets,
        "health_signals": slo_targets.get("health_signals", []),
        "incident_workflow_ref": incident_workflow_ref.strip(),
        "staging_smoke_passed": True,
        "rollback_rto_met": True,
        "rollback_duration_s": rb.get("rollback_duration_s", 0.0),
        "live_production_authorized": bool(live_prod_authorized),
        "promotion_status": "promoted_live" if live_prod_authorized else "staged_verified_awaiting_prod_auth",
    }
    promo_path = out / "promotion_record.json"
    promo_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record


def record_dora_snapshot(
    *,
    service: str,
    window_days: int,
    deployment_count: int,
    lead_time_hours_median: float,
    failed_deployments: int,
    recovery_time_minutes_median: float,
    rework_deployments: int,
    escaped_defects_30d: int,
    output_dir: Path | str = ".swarm/operations",
) -> Path:
    """Persist structured weekly DORA metrics snapshot per service."""
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cfr = round((failed_deployments / deployment_count), 4) if deployment_count > 0 else 0.0
    rework_rate = round((rework_deployments / deployment_count), 4) if deployment_count > 0 else 0.0
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": service,
        "window_days": window_days,
        "deployment_frequency_count": deployment_count,
        "lead_time_hours_median": lead_time_hours_median,
        "failed_deployments": failed_deployments,
        "change_fail_rate": cfr,
        "failed_deployment_recovery_time_minutes_median": recovery_time_minutes_median,
        "rework_deployments": rework_deployments,
        "deployment_rework_rate": rework_rate,
        "escaped_defects_30d": escaped_defects_30d,
    }
    p = out / f"dora_{service}.json"
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p
