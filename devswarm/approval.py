"""
devswarm.approval — Human approval and merge workflow manager.

Implements the Human Product Owner control boundary:
  - `devswarm approve <run_id>`:
    Validates objective gates, merges the integration branch into the default branch (main),
    updates run manifest and event log, and cleans up task worktrees.
  - `devswarm reject <run_id> --reason "<reason>"`:
    Records human rejection with feedback, preserves the integration branch for inspection,
    and logs the audit event.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

from devswarm.platform.events import EventLog
from devswarm.platform.readiness import (
    ReadinessRecord,
    default_operator_actor,
    evaluate_run_readiness,
    resolve_git_sha,
)

logger = logging.getLogger(__name__)

DEFAULT_SWARM_DIR = Path(".swarm")


class ApprovalError(Exception):
    """Raised when approval or merge preconditions are violated."""


class ApprovalManager:
    """Controls the final human approval gate before default branch merge."""

    def __init__(
        self,
        swarm_dir: Path | str = DEFAULT_SWARM_DIR,
        repo_path: Path | str | None = None,
    ) -> None:
        self.swarm_dir = Path(swarm_dir).resolve()
        self.repo_path = Path(repo_path).resolve() if repo_path else None

    def get_latest_run_id(self) -> str | None:
        """Find the most recent run ID in .swarm/runs/."""
        runs_dir = self.swarm_dir / "runs"
        if not runs_dir.exists():
            return None
        dirs = sorted([d.name for d in runs_dir.iterdir() if d.is_dir()])
        return dirs[-1] if dirs else None

    def _resolve_repo_dir(self, manifest: dict[str, Any]) -> Path:
        target_repo_from_manifest = manifest.get("target_repo")
        if self.repo_path and self.repo_path != Path(".").resolve():
            return self.repo_path
        if target_repo_from_manifest and Path(target_repo_from_manifest).exists():
            return Path(target_repo_from_manifest).resolve()
        return self.repo_path or Path(".").resolve()

    def inspect_readiness(
        self,
        run_id: str | None = None,
        default_branch: str = "main",
        risk_decision: str = "",
        actor: str = "",
    ) -> ReadinessRecord:
        """Inspect and dynamically re-verify exact-revision readiness for run_id."""
        target_id = run_id or self.get_latest_run_id()
        if not target_id:
            raise ApprovalError("No swarm runs found.")

        run_dir = self.swarm_dir / "runs" / target_id
        if not run_dir.exists():
            raise ApprovalError(f"Run directory not found: {run_dir}")

        manifest_path = run_dir / "manifest.json"
        if not manifest_path.exists():
            raise ApprovalError(f"Manifest not found for run {target_id}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        repo_dir = self._resolve_repo_dir(manifest)
        recorded = ReadinessRecord.load(run_dir)
        if recorded is None:
            raise ApprovalError(
                f"Run '{target_id}' has no verification record (READINESS.json). "
                "Complete verification and quality gates before approval."
            )

        if (recorded.run_id != target_id or recorded.integration_branch != f"swarm/{target_id}"
                or not recorded.policy_version):
            raise ApprovalError("Missing or inconsistent verification identity")
        effective_risk = risk_decision
        return evaluate_run_readiness(
            run_id=target_id,
            run_dir=run_dir,
            repo_path=repo_dir,
            base_sha=recorded.base_sha,
            candidate_sha=recorded.candidate_sha,
            integration_branch=recorded.integration_branch or f"swarm/{target_id}",
            default_branch=default_branch or recorded.default_branch or "main",
            gates_passed=recorded.gates_passed,
            gate_summary=recorded.gate_summary,
            high_risk_files=recorded.high_risk_files,
            review_verdict=recorded.review_verdict,
            reviewer_confidence=recorded.reviewer_confidence,
            traceability_ready=recorded.traceability_ready,
            unresolved_issues=recorded.unresolved_issues,
            waived_acs=recorded.waived_acs,
            acceptance_summary=recorded.acceptance_summary,
            expected_policy_version=recorded.policy_version,
            expected_artifact_hashes=recorded.artifact_hashes,
            risk_decision=effective_risk,
            actor=actor,
        )

    def finalize(self, run_id: str, decision: str = "inspect", candidate: str = "",
                 reason: str = "", accept_risk: bool = False) -> dict[str, Any]:
        """Inspect or record a local owner decision without checking out or merging."""
        from devswarm.platform.events import redact_secrets

        root = self.swarm_dir / "runs" / run_id
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id) or root.is_symlink():
            raise ApprovalError("Invalid run ID")
        actor = default_operator_actor()
        record = self.inspect_readiness(run_id, actor=actor,
                                        risk_decision="accepted" if accept_risk and decision == "accept" else "")
        manifest = json.loads((root / "manifest.json").read_text())
        output = record.to_dict()
        output["goal"] = manifest.get("goal", "")
        snapshot = manifest.get("config_snapshot") or {}
        output["mock_mode"] = snapshot.get("mock_mode", "unknown")
        output["enabled_roles"] = snapshot.get("enabled_roles", [])
        output["evidence"] = [str(root / name) for name in
                              ("LOCAL_RESEARCH.txt", "artifacts", "PR.md", "acceptance.txt", "READINESS.json")
                              if (root / name).exists()]
        markers = ("APPROVED", "REJECTED", "CHANGES_REQUESTED", "ACCEPTED")
        previous = next((name for name in markers if (root / name).exists()), None)
        output["owner_record"] = previous
        if decision == "inspect":
            return output
        if previous or not candidate or candidate != record.candidate_sha:
            raise ApprovalError("Existing decision or candidate mismatch")
        if decision == "accept":
            if record.state != "merge-ready" or record.blockers:
                raise ApprovalError("Candidate is not ready for acceptance")
            marker = "ACCEPTED"
        elif decision == "request-changes" and reason.strip():
            marker = "CHANGES_REQUESTED"
        else:
            raise ApprovalError("A change request requires feedback")
        output.update(owner_record=marker, reason=redact_secrets(reason.strip()),
                      decided_at=datetime.now(UTC).isoformat(), actor=actor)
        with (root / marker).open("x", encoding="utf-8") as stream:
            json.dump(output, stream, indent=2)
        if marker == "CHANGES_REQUESTED":
            with (root / "REVISION.md").open("x", encoding="utf-8") as stream:
                stream.write(f"{output['goal']}\n\nOwner requested changes to {candidate}\n{output['reason']}\n")
        return output

    def approve_run(
        self,
        run_id: str | None = None,
        default_branch: str = "main",
        force: bool = False,
        actor: str = "",
        risk_decision: str = "",
        source: str = "cli",
    ) -> bool:
        """Verify exact revision readiness, approve run, and merge integration branch into default branch."""
        target_id = run_id or self.get_latest_run_id()
        if not target_id:
            raise ApprovalError("No swarm runs found to approve.")

        run_dir = self.swarm_dir / "runs" / target_id
        if not run_dir.exists():
            raise ApprovalError(f"Run directory not found: {run_dir}")

        manifest_path = run_dir / "manifest.json"
        if not manifest_path.exists():
            raise ApprovalError(f"Manifest not found for run {target_id}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        repo_dir = self._resolve_repo_dir(manifest)
        goal = manifest.get("goal", "Engineering feature")
        integration_branch = f"swarm/{target_id}"
        actor_name = actor.strip() or default_operator_actor()

        # Shared readiness gate check before touching git branches
        readiness = self.inspect_readiness(
            run_id=target_id,
            default_branch=default_branch,
            risk_decision=risk_decision,
            actor=actor_name,
        )
        if readiness.state != "merge-ready":
            reasons = "\n - ".join(readiness.blockers or [f"Run state is '{readiness.state}', not 'merge-ready'."])
            raise ApprovalError(
                f"Cannot approve/merge run '{target_id}' (readiness state: {readiness.state}):\n - {reasons}"
            )

        event_log = EventLog(run_dir=run_dir, run_id=target_id)

        # Helper to execute git command on target repo
        def git_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git"] + args,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )

        # 1. Verify integration branch exists
        branch_check = git_cmd(["rev-parse", "--verify", integration_branch])
        if branch_check.returncode != 0:
            raise ApprovalError(f"Integration branch '{integration_branch}' does not exist in {repo_dir}")

        # 2. Checkout default branch and ensure clean (ignoring transient cache/OS files)
        status_check = git_cmd(["status", "--porcelain"])
        if status_check.returncode != 0:
            raise ApprovalError("Unable to verify target worktree status.")
        if status_check.stdout.strip():
            lines = [ln for ln in status_check.stdout.splitlines() if ln.strip()]
            non_transient: list[str] = []
            for ln in lines:
                code = ln[:2]
                rel = ln[3:].strip()
                is_transient = (
                    code == "??"
                    and (
                        "__pycache__" in rel
                        or rel.endswith(".pyc")
                        or ".pytest_cache" in rel
                        or ".ruff_cache" in rel
                        or rel.endswith(".DS_Store")
                    )
                )
                if not is_transient:
                    non_transient.append(ln)

            if non_transient:
                if not force:
                    changes = "\n".join(non_transient)
                    raise ApprovalError(
                        f"Target repository '{repo_dir}' has uncommitted changes:\n"
                        f"{changes}\n\n"
                        "Review and preserve local work before retrying approval.\n"
                        f"Then run devswarm approve {target_id} from the launcher directory."
                    )
                logger.warning("Forcing approval: auto-stashing uncommitted changes in %s", repo_dir)
                stash = git_cmd(["stash", "save", "-u", f"devswarm-pre-approval-{target_id}"])
                if stash.returncode != 0:
                    raise ApprovalError("Unable to stash local changes. Approval stopped before checkout.")

        checkout_res = git_cmd(["checkout", default_branch])
        if checkout_res.returncode != 0:
            raise ApprovalError(f"Failed to checkout '{default_branch}': {checkout_res.stderr}")

        # 3. Merge integration branch into default branch with merge commit
        merge_msg = f"Merge swarm pull request [{target_id}]: {goal}"
        if (resolve_git_sha(repo_dir, "HEAD") != readiness.base_sha
                or resolve_git_sha(repo_dir, integration_branch) != readiness.candidate_sha):
            raise ApprovalError("Branch moved during approval. Re-verify the candidate.")
        merge_res = git_cmd(["merge", "--no-ff", readiness.candidate_sha, "-m", merge_msg])
        if merge_res.returncode != 0:
            # Abort merge on conflict
            git_cmd(["merge", "--abort"])
            raise ApprovalError(f"Merge conflict while merging '{integration_branch}' into '{default_branch}': {merge_res.stderr}")

        # 4. Record approval audit event, merge commit SHA, and updated readiness
        merge_sha = resolve_git_sha(repo_dir, default_branch)
        event_log.emit(
            "run_approved_and_merged",
            args={
                "actor": actor_name,
                "source": source,
                "risk_decision": readiness.risk_decision,
                "policy_version": readiness.policy_version,
                "base_sha": readiness.base_sha,
                "candidate_sha": readiness.candidate_sha,
                "merge_sha": merge_sha,
                "target_branch": default_branch,
                "integration_branch": integration_branch,
                "commit_message": merge_msg,
            },
        )

        approval_file = run_dir / "APPROVED"
        approval_file.write_text(
            json.dumps({
                "approved_at": datetime.now(timezone.utc).isoformat(),
                "run_id": target_id,
                "actor": actor_name,
                "source": source,
                "risk_tier": readiness.risk_tier,
                "risk_decision": readiness.risk_decision,
                "policy_version": readiness.policy_version,
                "base_sha": readiness.base_sha,
                "candidate_sha": readiness.candidate_sha,
                "merge_sha": merge_sha,
                "artifact_hashes": readiness.artifact_hashes,
                "default_branch": default_branch,
                "integration_branch": integration_branch,
            }, indent=2),
            encoding="utf-8",
        )
        readiness.actor = actor_name
        readiness.save(run_dir)

        print(f"\n🎉 Successfully approved and merged [{integration_branch}] into '{default_branch}'!")
        print(f"   Candidate SHA: {readiness.candidate_sha[:12]} | Base SHA: {readiness.base_sha[:12]} | Actor: {actor_name}")
        print(f"   Commit message: {merge_msg}")
        return True

    def reject_run(
        self,
        run_id: str | None = None,
        reason: str = "Operator rejected pull request",
        actor: str = "",
    ) -> bool:
        """Reject run and document rejection reasons."""
        target_id = run_id or self.get_latest_run_id()
        if not target_id:
            raise ApprovalError("No swarm runs found to reject.")

        run_dir = self.swarm_dir / "runs" / target_id
        if not run_dir.exists():
            raise ApprovalError(f"Run directory not found: {run_dir}")

        actor_name = actor.strip() or default_operator_actor()
        event_log = EventLog(run_dir=run_dir, run_id=target_id)
        event_log.emit("run_rejected", args={"reason": reason, "actor": actor_name})

        rejection_file = run_dir / "REJECTED"
        rejection_file.write_text(
            json.dumps({
                "rejected_at": datetime.now(timezone.utc).isoformat(),
                "reason": reason,
                "actor": actor_name,
                "run_id": target_id,
            }, indent=2),
            encoding="utf-8",
        )
        recorded = ReadinessRecord.load(run_dir)
        if recorded is not None:
            recorded.state = "blocked"
            recorded.risk_decision = "rejected"
            recorded.actor = actor_name
            if f"Run rejected: {reason}" not in recorded.blockers:
                recorded.blockers.insert(0, f"Run rejected: {reason}")
            recorded.save(run_dir)

        print(f"\n🛑 Run [{target_id}] rejected by {actor_name}.")
        print(f"   Reason: {reason}")
        print(f"   Integration branch 'swarm/{target_id}' remains preserved for manual inspection.")
        return True

