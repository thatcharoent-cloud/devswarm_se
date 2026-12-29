"""
devswarm.platform.readiness — Exact-revision readiness evaluation and local approval records.

Implements explicit run readiness states:
  - pending: Run initialized or tasks still in flight.
  - blocked: Failed/blocked tasks, rejected run, failed required gates, unresolved traceability,
             REQUEST_CHANGES review, missing/stale spec or design approvals, or SHA/policy drift.
  - verified: Deterministic gates and acceptance criteria passed for candidate_sha, awaiting
              explicit human sign-off (e.g. NEEDS_HUMAN / high-risk paths).
  - merge-ready: All verification gates, review approval, traceability, and artifact/revision
                 checks pass and match live candidate_sha, base_sha, and policy_version.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

READINESS_FILENAME = "READINESS.json"


def default_operator_actor() -> str:
    """Resolve current operator identity from environment or OS login."""
    for env_key in ("DEVSWARM_ACTOR", "DEVSWARM_OPERATOR", "GIT_AUTHOR_NAME", "USER"):
        val = os.getenv(env_key, "").strip()
        if val:
            return val
    try:
        return getpass.getuser() or "unknown-operator"
    except Exception:
        return "unknown-operator"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    return sha256_bytes(path.read_bytes())


def compute_policy_version(
    policy_path: Path | str = "config/policy.yaml",
    gates_path: Path | str = "config/gates.yaml",
) -> str:
    """Compute a deterministic digest of active policy and gate configuration files."""
    from devswarm.platform.config_loader import resolve_config_path

    h = hashlib.sha256()
    for p_raw in (policy_path, gates_path):
        p = resolve_config_path(p_raw)
        h.update(str(Path(p_raw).as_posix()).encode("utf-8"))
        if p.is_file():
            h.update(p.read_bytes())
        else:
            h.update(b"<missing>")
    return h.hexdigest()[:16]


def compute_spec_hashes(artifacts_dir: Path) -> dict[str, str]:
    """Hash current PM specification artifacts."""
    hashes: dict[str, str] = {}
    for name in ("spec.md", "spec.json", "product_sources.json", "comparison.md"):
        digest = sha256_file(artifacts_dir / name)
        if digest:
            hashes[f"artifacts/{name}"] = digest
    return hashes


def compute_design_hashes(artifacts_dir: Path) -> dict[str, str]:
    """Hash current Architecture design artifacts and upstream spec."""
    hashes = compute_spec_hashes(artifacts_dir)
    for name in ("architecture.md", "architecture.json"):
        digest = sha256_file(artifacts_dir / name)
        if digest:
            hashes[f"artifacts/{name}"] = digest
    return hashes


def compute_run_artifact_hashes(run_dir: Path) -> dict[str, str]:
    """Hash key governance and verification artifacts for a run (excluding mutable readiness)."""
    artifacts_dir = run_dir / "artifacts"
    hashes = compute_design_hashes(artifacts_dir)
    for rel in ("artifacts/qa_tests.json", "artifacts/qa_suite.json", "artifacts/product-review.json",
                "artifacts/viewport-390.png", "artifacts/viewport-1440.png"):
        digest = sha256_file(run_dir / rel)
        if digest:
            hashes[rel] = digest
    return hashes


def resolve_git_sha(repo_path: Path | str, ref: str) -> str:
    """Resolve exact 40-char git commit SHA for ref, or '' if unavailable."""
    try:
        res = subprocess.run(
            ["git", "-C", str(Path(repo_path).resolve()), "rev-parse", "--verify", ref],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_tasks_states(tasks_db: Path) -> list[dict[str, str]]:
    if not tasks_db.is_file():
        return []
    try:
        with sqlite3.connect(str(tasks_db), timeout=10.0) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT id, state, risk_level FROM tasks").fetchall()
            return [{"id": r["id"], "state": r["state"], "risk_level": r["risk_level"]} for r in rows]
    except Exception:
        return []


def determine_risk_tier(
    high_risk_files: list[str] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    waived_acs: list[str] | None = None,
) -> str:
    """Classify run risk tier as low, medium, or high."""
    if high_risk_files:
        return "high"
    for t in tasks or []:
        rl = str(t.get("risk_level", "low")).lower()
        if rl == "high":
            return "high"
    if waived_acs:
        return "medium"
    for t in tasks or []:
        if str(t.get("risk_level", "low")).lower() == "medium":
            return "medium"
    return "low"


def check_approval_marker(
    marker_path: Path,
    expected_hashes: dict[str, str],
    expected_base_sha: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """Validate a gate approval marker against current artifact hashes and base SHA."""
    if not marker_path.is_file():
        return False, "Approval marker is missing.", {}

    data = _read_json(marker_path)
    if not data:
        return False, "Approval marker is unreadable or empty.", {}

    if "artifact_hashes" not in data or not isinstance(data.get("artifact_hashes"), dict):
        return False, "Approval marker lacks artifact hashes and must be renewed.", data

    if not expected_hashes or not data.get("actor") or data.get("actor") == "auto-approve-policy":
        return False, "Explicit human approval with reviewed artifacts required.", data
    if data.get("policy_version") != compute_policy_version():
        return False, "Approval policy changed. Renew approval.", data
    recorded_hashes = data["artifact_hashes"]
    if recorded_hashes != expected_hashes:
        return False, "Approved specification/design changed since approval; renewal required.", data

    recorded_base = str(data.get("base_sha", "") or "")
    if expected_base_sha and recorded_base != expected_base_sha:
        return False, f"Base SHA changed since approval ({recorded_base[:8]} -> {expected_base_sha[:8]}).", data

    return True, "", data


@dataclass
class ReadinessRecord:
    """Persistent, exact-revision readiness and approval record for a run."""

    run_id: str
    state: str = "pending"  # pending | blocked | verified | merge-ready
    risk_tier: str = "low"
    risk_decision: str = "pending"  # pending | not_required | accepted | rejected
    policy_version: str = ""
    base_sha: str = ""
    candidate_sha: str = ""
    default_branch: str = "main"
    integration_branch: str = ""
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    gates_passed: bool = False
    gate_summary: str = ""
    high_risk_files: list[str] = field(default_factory=list)
    review_verdict: str = ""
    reviewer_confidence: float = 0.0
    traceability_ready: bool = True
    acceptance_summary: dict[str, int] = field(default_factory=dict)
    unresolved_issues: list[str] = field(default_factory=list)
    waived_acs: list[str] = field(default_factory=list)
    spec_approved: bool = False
    design_approved: bool = False
    blockers: list[str] = field(default_factory=list)
    actor: str = ""
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "state": self.state,
            "risk_tier": self.risk_tier,
            "risk_decision": self.risk_decision,
            "policy_version": self.policy_version,
            "base_sha": self.base_sha,
            "candidate_sha": self.candidate_sha,
            "default_branch": self.default_branch,
            "integration_branch": self.integration_branch,
            "artifact_hashes": self.artifact_hashes,
            "gates_passed": self.gates_passed,
            "gate_summary": self.gate_summary,
            "high_risk_files": self.high_risk_files,
            "review_verdict": self.review_verdict,
            "reviewer_confidence": self.reviewer_confidence,
            "traceability_ready": self.traceability_ready,
            "acceptance_summary": self.acceptance_summary,
            "unresolved_issues": self.unresolved_issues,
            "waived_acs": self.waived_acs,
            "spec_approved": self.spec_approved,
            "design_approved": self.design_approved,
            "blockers": self.blockers,
            "actor": self.actor,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReadinessRecord:
        return cls(
            run_id=str(data.get("run_id", "")),
            state=str(data.get("state", "pending")),
            risk_tier=str(data.get("risk_tier", "low")),
            risk_decision=str(data.get("risk_decision", "pending")),
            policy_version=str(data.get("policy_version", "")),
            base_sha=str(data.get("base_sha", "")),
            candidate_sha=str(data.get("candidate_sha", "")),
            default_branch=str(data.get("default_branch", "main")),
            integration_branch=str(data.get("integration_branch", "")),
            artifact_hashes=dict(data.get("artifact_hashes") or {}),
            gates_passed=data.get("gates_passed") is True,
            gate_summary=str(data.get("gate_summary", "")),
            high_risk_files=list(data.get("high_risk_files") or []),
            review_verdict=str(data.get("review_verdict", "")),
            reviewer_confidence=float(data.get("reviewer_confidence", 0.0)),
            traceability_ready=data.get("traceability_ready") is True,
            acceptance_summary=dict(data.get("acceptance_summary") or {}),
            unresolved_issues=list(data.get("unresolved_issues") or []),
            waived_acs=list(data.get("waived_acs") or []),
            spec_approved=bool(data.get("spec_approved", False)),
            design_approved=bool(data.get("design_approved", False)),
            blockers=list(data.get("blockers") or []),
            actor=str(data.get("actor", "")),
            updated_at=str(data.get("updated_at") or datetime.now(timezone.utc).isoformat()),
        )

    def save(self, run_dir: Path | str) -> Path:
        p = Path(run_dir) / READINESS_FILENAME
        p.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = datetime.now(timezone.utc).isoformat()
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return p

    @classmethod
    def load(cls, run_dir: Path | str) -> ReadinessRecord | None:
        p = Path(run_dir) / READINESS_FILENAME
        data = _read_json(p)
        if not data:
            return None
        return cls.from_dict(data)


def evaluate_run_readiness(
    *,
    run_id: str,
    run_dir: Path | str,
    repo_path: Path | str,
    base_sha: str,
    candidate_sha: str,
    integration_branch: str,
    default_branch: str = "main",
    gates_passed: bool,
    gate_summary: str,
    high_risk_files: list[str] | None,
    review_verdict: str,
    reviewer_confidence: float,
    traceability_ready: bool,
    acceptance_summary: dict[str, int] | None = None,
    unresolved_issues: list[str] | None = None,
    waived_acs: list[str] | None = None,
    expected_policy_version: str = "",
    expected_artifact_hashes: dict[str, str] | None = None,
    risk_decision: str = "",
    actor: str = "",
) -> ReadinessRecord:
    """Compute exact-revision readiness status across tasks, gates, approvals, and Git state."""
    run_path = Path(run_dir).resolve()
    repo_dir = Path(repo_path).resolve()
    artifacts_dir = run_path / "artifacts"

    tasks = _read_tasks_states(run_path / "tasks.db")
    hr_files = list(high_risk_files or [])
    waivers = list(waived_acs or [])
    unresolved = list(unresolved_issues or [])

    live_policy = compute_policy_version()
    policy_ver = expected_policy_version or live_policy
    live_artifacts = compute_run_artifact_hashes(run_path)
    recorded_artifacts = expected_artifact_hashes if expected_artifact_hashes is not None else live_artifacts
    risk_tier = determine_risk_tier(hr_files, tasks, waivers)

    blockers: list[str] = []
    human_review_needed = False

    # 1. Rejection check
    if (run_path / "CHANGES_REQUESTED").exists():
        blockers.append("Owner requested changes. Start a new review cycle.")
    if (run_path / "REJECTED").is_file():
        rej = _read_json(run_path / "REJECTED")
        reason = rej.get("reason", "Run was rejected")
        blockers.append(f"Run rejected: {reason}")

    # 2. Task states
    if not tasks:
        blockers.append("Task evidence is missing, empty or unreadable.")
    in_flight = [t["id"] for t in tasks if t["state"] in ("pending", "ready", "running", "gates", "review")]
    failed_or_blocked = [t["id"] for t in tasks if t["state"] not in ("done", "pending", "ready", "running", "gates", "review")]
    if failed_or_blocked:
        blockers.append(f"Incomplete/failed tasks: {', '.join(failed_or_blocked)}")
    if in_flight:
        blockers.append(f"Tasks still in progress: {', '.join(in_flight)}")
    # 3. Git candidate & base revision integrity
    live_candidate_sha = resolve_git_sha(repo_dir, integration_branch) if integration_branch else ""
    live_base_sha = resolve_git_sha(repo_dir, default_branch)
    if not candidate_sha:
        blockers.append("Missing candidate revision SHA for verification.")
    elif live_candidate_sha and live_candidate_sha != candidate_sha:
        blockers.append(
            f"Candidate revision stale: verified {candidate_sha[:8]} but {integration_branch} is at {live_candidate_sha[:8]}."
        )
    elif not live_candidate_sha:
        blockers.append(f"Integration branch '{integration_branch}' no longer resolves in repository.")

    if not live_base_sha:
        blockers.append("Target branch no longer resolves.")
    if not base_sha:
        blockers.append("Missing base revision SHA for verification.")
    elif live_base_sha and live_base_sha != base_sha:
        blockers.append(
            f"Target branch '{default_branch}' moved from verified base {base_sha[:8]} to {live_base_sha[:8]}."
        )

    # 4. Policy and artifact drift
    if expected_policy_version and live_policy != expected_policy_version:
        blockers.append(
            f"Policy/gate configuration changed ({expected_policy_version} -> {live_policy}); re-verification required."
        )
    if expected_artifact_hashes is not None and live_artifacts != expected_artifact_hashes:
        blockers.append("Spec/design/QA artifacts changed since verification; re-verification required.")

    # 5. Gate 1 & Gate 2 artifact-bound approvals (if spec/architecture artifacts exist)
    spec_hashes = compute_spec_hashes(artifacts_dir)
    snapshot = _read_json(run_path / "manifest.json").get("config_snapshot") or {}
    if snapshot.get("product_review") or (artifacts_dir / "product_sources.json").exists():
        report = _read_json(artifacts_dir / "product-review.json")
        required = ("comparison.md", "product_sources.json", "viewport-390.png", "viewport-1440.png")
        if (not candidate_sha or report.get("candidate") != candidate_sha
                or not all(live_artifacts.get("artifacts/" + name) for name in required)):
            blockers.append("Product research or exact-revision browser evidence missing.")
    roles = snapshot.get("enabled_roles") or []
    if "pm" in roles and not spec_hashes:
        blockers.append("Required specification is missing.")
    spec_ok = bool(spec_hashes)
    if spec_hashes:
        spec_ok, spec_err, _ = check_approval_marker(
            run_path / "SPEC_APPROVED", spec_hashes, expected_base_sha=base_sha
        )
        if not spec_ok:
            blockers.append(f"Gate 1 (SPEC_APPROVED): {spec_err}")

    design_hashes = compute_design_hashes(artifacts_dir)
    design_ok = False
    has_arch = bool(sha256_file(artifacts_dir / "architecture.md") or sha256_file(artifacts_dir / "architecture.json"))
    if "architect" in roles and not has_arch:
        blockers.append("Required architecture is missing.")
    if has_arch:
        design_ok, design_err, _ = check_approval_marker(
            run_path / "DESIGN_APPROVED", design_hashes, expected_base_sha=base_sha
        )
        if not design_ok:
            blockers.append(f"Gate 2 (DESIGN_APPROVED): {design_err}")

    # 6. Deterministic quality gates and traceability
    if not gates_passed:
        blockers.append(f"Deterministic quality gates failed: {gate_summary or 'unknown gate failure'}")
    if not traceability_ready:
        details = "; ".join(unresolved[:3]) if unresolved else "unverified acceptance criteria"
        blockers.append(f"Acceptance traceability incomplete: {details}")

    # 7. Peer review verdict & high-risk disposition
    verdict_norm = (review_verdict or "").strip().upper()
    if verdict_norm == "REQUEST_CHANGES":
        blockers.append("Reviewer verdict is REQUEST_CHANGES.")
    elif verdict_norm == "NEEDS_HUMAN":
        human_review_needed = True
        if risk_decision != "accepted":
            blockers.append("Reviewer verdict is NEEDS_HUMAN; explicit human risk acceptance required.")
    elif verdict_norm != "APPROVE":
        blockers.append(f"Reviewer has not approved candidate (verdict: '{verdict_norm or 'NONE'}').")

    if waivers or risk_tier == "high":
        human_review_needed = True
        if risk_decision != "accepted":
            blockers.append("Explicit human risk acceptance required for waivers or high-risk tasks.")

    if hr_files:
        human_review_needed = True
        if risk_decision != "accepted":
            blockers.append(f"High-risk files modified ({', '.join(hr_files)}); explicit human risk acceptance required.")

    if not risk_decision:
        effective_risk_decision = "pending" if (human_review_needed or risk_tier == "high") else "not_required"
    else:
        effective_risk_decision = risk_decision

    # Compute state
    hard_blockers = [
        b for b in blockers
        if not b.startswith("Reviewer verdict is NEEDS_HUMAN")
        and not b.startswith("Explicit human risk acceptance")
        and not b.startswith("High-risk files modified")
    ]
    if in_flight and not hard_blockers and not failed_or_blocked:
        state = "pending"
    elif hard_blockers:
        state = "blocked"
    elif human_review_needed and effective_risk_decision != "accepted":
        state = "verified"
    elif not blockers:
        state = "merge-ready"
    else:
        state = "blocked"

    return ReadinessRecord(
        run_id=run_id,
        state=state,
        risk_tier=risk_tier,
        risk_decision=effective_risk_decision,
        policy_version=policy_ver,
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        default_branch=default_branch,
        integration_branch=integration_branch,
        artifact_hashes=recorded_artifacts,
        gates_passed=gates_passed,
        gate_summary=gate_summary,
        high_risk_files=hr_files,
        review_verdict=verdict_norm,
        reviewer_confidence=reviewer_confidence,
        traceability_ready=traceability_ready,
        acceptance_summary=dict(acceptance_summary or {}),
        unresolved_issues=unresolved,
        waived_acs=waivers,
        spec_approved=spec_ok,
        design_approved=design_ok,
        blockers=blockers,
        actor=actor or default_operator_actor(),
    )
