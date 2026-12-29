#!/usr/bin/env python3
"""DevSwarm CLI for offline mock runs and authorized cloud workflows."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from devswarm.approval import ApprovalError, ApprovalManager
from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.llm.mock_llm import MockLLM
from devswarm.platform.budget import BudgetExceededError
from devswarm.platform.events import redact_secrets
from devswarm.platform.guards import KillSwitch, KillSwitchTriggered
from devswarm.platform.sandbox import DockerSandbox, MockSandbox

try:
    from dotenv import load_dotenv
    # Override inherited shell/IDE env vars so keys edited in .env take effect.
    load_dotenv(override=True)
except ImportError:
    pass

logger = logging.getLogger(__name__)


def setup_logging(verbose: bool = False) -> None:
    """Configure structured logging output."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the clean DevSwarm argument parser."""
    p = argparse.ArgumentParser(
        prog="devswarm",
        description="DevSwarm: human-reviewed engineering workflows with scripted mocks or authorized cloud models.",
    )

    subparsers = p.add_subparsers(dest="subcommand", help="Available subcommands")

    # Subcommand: prepare-image
    sub_prep = subparsers.add_parser("prepare-image", help="Build the Docker sandbox image with preinstalled tools.")
    sub_prep.add_argument("--sandbox-image", default="devswarm-sandbox:latest", help="Target image tag to build.")

    # Subcommand: status
    sub_stat = subparsers.add_parser("status", help="Show status table of recent or specified swarm run.")
    sub_stat.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID (defaults to latest).")

    # Subcommand: stop
    sub_stop = subparsers.add_parser("stop", help="Activate kill switch to halt all running tasks cleanly.")
    sub_stop.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID.")

    # Subcommand: approve
    sub_app = subparsers.add_parser("approve", help="Approve pull request and merge integration branch into main.")
    sub_app.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID to approve.")
    sub_app.add_argument("--run-id", dest="run_id", default=None, help="Alternative flag for run ID.")
    sub_app.add_argument("--repo", default=None, help="Path to repository (default: auto-detected from run manifest).")
    sub_app.add_argument("--force", "-f", action="store_true", default=False, help="Force merge by auto-stashing uncommitted repository changes.")
    sub_app.add_argument("--actor", default="", help="Approving operator identity (recorded in audit log and APPROVED record).")
    sub_app.add_argument("--accept-risk", action="store_true", default=False, help="Explicitly record human risk acceptance for verified NEEDS_HUMAN or high-risk changes.")

    # Subcommand: approve-spec (GATE 1)
    sub_app_spec = subparsers.add_parser("approve-spec", help="Approve PM feature specification (Human Gate 1).")
    sub_app_spec.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID to approve spec for.")
    sub_app_spec.add_argument("--run-id", dest="run_id", default=None, help="Alternative flag for run ID.")
    sub_app_spec.add_argument("--notes", default="Human approved specification", help="Approval notes or feedback.")
    sub_app_spec.add_argument("--actor", default="", help="Approving operator identity.")

    # Subcommand: approve-design (GATE 2)
    sub_app_des = subparsers.add_parser("approve-design", help="Approve Software Architecture design and contract stubs (Human Gate 2).")
    sub_app_des.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID to approve design for.")
    sub_app_des.add_argument("--run-id", dest="run_id", default=None, help="Alternative flag for run ID.")
    sub_app_des.add_argument("--notes", default="Human approved architecture design", help="Approval notes or feedback.")
    sub_app_des.add_argument("--actor", default="", help="Approving operator identity.")

    # Subcommand: approve-task (NEEDS_HUMAN task approval & unblocking)
    sub_app_task = subparsers.add_parser("approve-task", help="Approve a paused NEEDS_HUMAN task and merge its verified branch.")
    sub_app_task.add_argument("task_id_arg", nargs="?", default=None, help="Target task ID to approve.")
    sub_app_task.add_argument("--run-id", dest="run_id", default=None, help="Target run ID (defaults to latest).")
    sub_app_task.add_argument("--task-id", dest="task_id", default=None, help="Target task ID.")
    sub_app_task.add_argument("--repo", default=None, help="Repository path override.")
    sub_app_task.add_argument("--notes", default="Approved high-risk task", help="Approval notes.")
    sub_app_task.add_argument("--actor", default="", help="Approving operator identity.")

    # Subcommand: retry-task (reset failed task + blocked downstream dependents for --resume)
    sub_retry = subparsers.add_parser("retry-task", help="Reset a failed/blocked task to READY and re-enable blocked dependents.")
    sub_retry.add_argument("task_id_arg", nargs="?", default=None, help="Target task ID to retry.")
    sub_retry.add_argument("--run-id", dest="run_id", default=None, help="Target run ID (defaults to latest).")
    sub_retry.add_argument("--task-id", dest="task_id", default=None, help="Target task ID.")

    # Subcommand: config (config validate)
    sub_cfg = subparsers.add_parser("config", help="Inspect and validate DevSwarm YAML configurations.")
    sub_cfg.add_argument("action", nargs="?", default="validate", choices=["validate"], help="Config action (default: validate).")
    sub_cfg.add_argument("--repo", default=".", help="Optional repository path containing overrides.")

    # Subcommand: confirm-cloud (sanctioned explicit acknowledgment)
    sub_ack = subparsers.add_parser("confirm-cloud", help="Explicitly confirm outbound cloud provider usage for this repository.")
    sub_ack.add_argument("--provider", default=os.getenv("ORCHESTRATOR_PROVIDER", "openrouter"), help="Provider name.")
    sub_ack.add_argument("--model", default="", help="Model identifier.")
    sub_ack.add_argument("--swarm-dir", default=".swarm", help="Swarm state directory.")

    # Subcommand: release (provenance, stage-and-rollback, promote)
    sub_rel = subparsers.add_parser("release", help="Generate SBOM/provenance, exercise staging rollback drills, and gate promotion.")
    sub_rel.add_argument("action", choices=["provenance", "stage-and-rollback", "promote"], help="Release pipeline step.")
    sub_rel.add_argument("--artifact", default="", help="Path to built release artifact (.whl).")
    sub_rel.add_argument("--repo", default=".", help="Repository path for provenance binding.")
    sub_rel.add_argument("--provenance", default=".swarm/release/provenance.json", help="Path to provenance.json.")
    sub_rel.add_argument("--staging", default=".swarm/release/staging_record.json", help="Path to staging_record.json.")
    sub_rel.add_argument("--rollback", default=".swarm/release/rollback_drill.json", help="Path to rollback_drill.json.")
    sub_rel.add_argument("--output-dir", default=".swarm/release", help="Directory to write release evidence files.")
    sub_rel.add_argument("--rto-seconds", type=float, default=10.0, help="Rollback recovery time objective in seconds.")
    sub_rel.add_argument("--owner", default="", help="Responsible on-call / release owner for promotion.")
    sub_rel.add_argument("--incident-ref", default="docs/OPERATIONS_RUNBOOK.md#incident-to-backlog-workflow", help="Incident workflow link.")
    sub_rel.add_argument("--live-prod-authorized", action="store_true", default=False, help="Mark explicit production authorization after manual verification.")

    final = subparsers.add_parser("finalize", help="Inspect or decide on a candidate without merging.")
    final.add_argument("target")
    final.add_argument("decision", nargs="?", choices=["inspect", "accept", "request-changes"], default="inspect")
    final.add_argument("--candidate", default="")
    final.add_argument("--reason", default="")
    final.add_argument("--accept-risk", action="store_true")

    # Subcommand: reject
    sub_rej = subparsers.add_parser("reject", help="Reject pull request and record reason.")
    sub_rej.add_argument("run_id_arg", nargs="?", default=None, help="Target run ID to reject.")
    sub_rej.add_argument("--run-id", dest="run_id", default=None, help="Alternative flag for run ID.")
    sub_rej.add_argument("--reason", default="Operator rejected pull request", help="Reason for rejection.")
    sub_rej.add_argument("--repo", default=None, help="Path to repository (default: auto-detected from run manifest).")
    sub_rej.add_argument("--actor", default="", help="Rejecting operator identity.")

    # Subcommand: providers (supports "providers doctor")
    sub_prov = subparsers.add_parser("providers", help="Diagnose and check configured LLM providers.")
    sub_prov.add_argument("action", nargs="?", default="doctor", choices=["doctor"], help="Provider action (default: doctor).")
    sub_prov.add_argument("--mock", action="store_true", default=argparse.SUPPRESS, help="Run provider doctor in mock/dry-run mode without live calls.")

    sub_prov.add_argument("--live", action="store_true", help="Explicitly authorize billable diagnostics on confirmed providers.")

    # Subcommand: cost-estimate
    sub_cost = subparsers.add_parser("cost-estimate", help="Estimate cloud dollar costs for configured models before run.")
    sub_cost.add_argument("--goal", default="Software engineering feature", help="Goal to estimate for.")
    sub_cost.add_argument("goal_pos", nargs="?", default=None, help="Positional goal string.")

    # Subcommand: ui (Web Dashboard)
    sub_ui = subparsers.add_parser("ui", help="Launch local Web UI dashboard for runs, tasks, and PR approvals.")
    sub_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    sub_ui.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787).")

    # Core Execution Arguments (when no subcommand is invoked)
    p.add_argument("goal_pos", nargs="?", default=None, help="Software engineering goal (positional alternative to --goal).")
    p.add_argument("--repo", default=".", help="Target repository directory path (default: current directory).")
    p.add_argument("--goal", help="High-level software engineering goal.")
    p.add_argument("--goal-file", help="Path to a markdown or text file containing requirements/goal.")
    p.add_argument("--interactive", action="store_true", default=False, help="Clarify requirements interactively before planning.")
    p.add_argument("--resume", help="Resume a paused or interrupted run by run_id.")
    p.add_argument("--roles", help="Comma-separated roles to enable (adds to enabled YAML roles).")
    p.add_argument(
        "--sandbox-image", default=os.getenv("SANDBOX_IMAGE", "devswarm-sandbox:latest"),
        help="Docker image tag used for command execution (default: devswarm-sandbox:latest).",
    )
    p.add_argument(
        "--unsafe-local-exec", action="store_true",
        default=os.getenv("UNSAFE_LOCAL_EXEC", "false").lower() in ("true", "1", "yes"),
        help="Run commands directly on host without Docker container isolation (for local dev/testing only).",
    )
    p.add_argument("--offline", action="store_true", default=False, help="Block outbound cloud calls (use with --mock for dry runs).")
    p.add_argument("--cloud-sees-code", action="store_true", default=False, help="Allow sending code diffs/source to cloud roles.")
    p.add_argument("--log-payloads", action="store_true", default=False, help="Log full text payloads in outbound audit log.")
    p.add_argument("--auto-approve-design", action="store_true", default=False, help="Retired flag. Human design approval is required.")
    p.add_argument("--waive-ac", action="append", default=[], help="Acceptance Criterion ID to waive (e.g. --waive-ac AC-3).")
    p.add_argument(
        "--escalate-to-cloud", action="store_true", default=False,
        help="Consult cloud debugger after max local fix attempts.",
    )
    p.add_argument("--mock", action="store_true", help="Run with MockLLM and MockSandbox (no real API calls).")
    p.add_argument("--verbose", "-v", action="store_true", help="Enable verbose debug logging.")

    return p


async def async_main(args: argparse.Namespace) -> int:
    """Main asynchronous execution router."""
    for identifier in (args.resume, getattr(args, "run_id_arg", None), getattr(args, "run_id", None)):
        if identifier and (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", identifier)
                           or ".." in identifier or (Path(".swarm/runs") / identifier).is_symlink()):
            print("Invalid run ID", file=sys.stderr)
            return 1
    if args.auto_approve_design:
        print("Automatic design approval is disabled. Use approve-design after review.", file=sys.stderr)
        return 1
    # 1. Handle Subcommands
    if args.subcommand == "prepare-image":
        print(f"📦 Preparing Docker Sandbox Image: {args.sandbox_image}")
        docker_cli = shutil.which("docker")
        if not docker_cli:
            print("❌ Error: Docker CLI not found. Please install Docker Desktop, Colima, or OrbStack.", file=sys.stderr)
            return 1

        dockerfile = Path("Dockerfile")
        if not dockerfile.exists():
            print("ℹ️ No Dockerfile found in current directory. Creating standard devswarm sandbox Dockerfile...")
            dockerfile.write_text(
                "FROM python:3.11-slim\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends git curl make gcc && rm -rf /var/lib/apt/lists/*\n"
                "RUN pip install --no-cache-dir pytest ruff mypy black\n"
                "RUN useradd -m -u 1000 swarmuser\n"
                "USER swarmuser\n"
                "WORKDIR /workspace\n"
            )

        print(f"🔨 Running: docker build -t {args.sandbox_image} .")
        cmd = ["docker", "build", "-t", args.sandbox_image, "."]
        res = subprocess.run(cmd, check=False)
        if res.returncode == 0:
            print(f"✅ Sandbox image '{args.sandbox_image}' built successfully with network access.")
            return 0
        else:
            print(f"❌ Failed building image (exit code {res.returncode})", file=sys.stderr)
            return res.returncode

    if args.subcommand == "ui":
        from devswarm.dashboard import run_dashboard
        run_dashboard(swarm_dir=".swarm", host=args.host, port=args.port)
        return 0

    if args.subcommand == "status":
        swarm_runs = Path(".swarm/runs")
        target_id = args.run_id_arg
        if not target_id and swarm_runs.exists():
            runs = sorted([d.name for d in swarm_runs.iterdir() if d.is_dir()])
            target_id = runs[-1] if runs else None

        if not target_id or not (swarm_runs / target_id).exists():
            print("❌ No swarm runs found to report status for.", file=sys.stderr)
            return 1

        orch = DevOrchestrator(repo_path=".", goal="", resume_run_id=target_id)
        orch.print_status_table()
        return 0

    if args.subcommand == "stop":
        kill = KillSwitch(stop_file=".swarm/STOP")
        kill.trigger(reason=f"Operator requested stop via CLI for run {args.run_id_arg or 'current'}")
        if args.run_id_arg:
            run_stop = Path(f".swarm/runs/{args.run_id_arg}/STOP")
            run_stop.parent.mkdir(parents=True, exist_ok=True)
            run_stop.write_text("Stopped via CLI", encoding="utf-8")
        print("🛑 Swarm kill switch activated (.swarm/STOP). Running tasks will halt cleanly at next step.")
        return 0

    if args.subcommand == "finalize":
        import json
        try:
            result = ApprovalManager().finalize(args.target, args.decision, args.candidate,
                                                args.reason, args.accept_risk)
            print(json.dumps(result, indent=2))
            return 0
        except (ApprovalError, OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Finalization failed: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "approve":
        target_id = args.run_id or args.run_id_arg
        repo_dir = getattr(args, "repo", None)
        force = getattr(args, "force", False)
        actor = getattr(args, "actor", "")
        risk_decision = "accepted" if getattr(args, "accept_risk", False) else ""
        mgr = ApprovalManager(repo_path=repo_dir)
        try:
            mgr.approve_run(run_id=target_id, force=force, actor=actor, risk_decision=risk_decision, source="cli")
            return 0
        except Exception as exc:
            print(f"❌ Approval failed: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "reject":
        target_id = args.run_id or args.run_id_arg
        repo_dir = getattr(args, "repo", None)
        reason = getattr(args, "reason", "Operator rejected pull request")
        actor = getattr(args, "actor", "")
        mgr = ApprovalManager(repo_path=repo_dir)
        try:
            mgr.reject_run(run_id=target_id, reason=reason, actor=actor)
            return 0
        except Exception as exc:
            print(f"❌ Rejection failed: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "providers":
        from devswarm.providers.doctor import ProvidersDoctor
        from devswarm.providers.registry import ProviderRegistry
        is_mock = args.mock
        if args.offline and not is_mock:
            print("Use providers doctor --mock for offline diagnostics.", file=sys.stderr)
            return 1
        if not is_mock and not args.live:
            print("Use providers doctor --mock. Billable diagnostics require --live and provider consent.", file=sys.stderr)
            return 1
        reg = ProviderRegistry(mock_mode=is_mock)
        if not is_mock:
            from devswarm.platform.outbound_filter import (
                CloudConfirmationRequiredError,
                OutboundFilter,
            )

            policy = OutboundFilter()
            try:
                for binding in reg.roles_config.values():
                    policy.check_cloud_acknowledgment(binding["provider"], binding["model"], "doctor", [])
            except CloudConfirmationRequiredError as exc:
                print(exc, file=sys.stderr)
                return 1
        doc = ProvidersDoctor(registry=reg)
        report_md = await doc.run_diagnostics(skip_live_calls=is_mock)
        print(report_md)
        return 0

    if args.subcommand == "cost-estimate":
        from devswarm.providers.cost_estimator import CostEstimator
        goal_text = args.goal_pos or args.goal or "Software engineering feature"
        estimator = CostEstimator()
        estimates = estimator.estimate_run(goal_text)
        print(estimator.format_markdown(goal_text, estimates))
        return 0

    if args.subcommand == "config":
        from devswarm.platform.config_loader import validate_all_configs

        ok, errs, resolved = validate_all_configs(base_dir=getattr(args, "repo", "."))
        if ok:
            print("✅ All DevSwarm YAML configurations validated successfully:")
            for fname, path_str in resolved.items():
                print(f"   - {fname}: {path_str}")
            return 0
        print("❌ Configuration validation failed:", file=sys.stderr)
        for err in errs:
            print(f"   - {err}", file=sys.stderr)
        return 1

    if args.subcommand == "confirm-cloud":
        from devswarm.platform.outbound_filter import OutboundFilter

        filt = OutboundFilter(swarm_dir=args.swarm_dir)
        filt.record_acknowledgment(provider=args.provider, model=args.model)
        print(f"✅ Recorded cloud usage confirmation in {Path(args.swarm_dir) / 'cloud_ack.json'} ({args.provider})")
        return 0

    if args.subcommand == "release":
        from devswarm.platform.release import (
            ReleaseGateError,
            generate_sbom_and_provenance,
            promote_release,
            run_staging_smoke_and_rollback,
        )
        try:
            if args.action == "provenance":
                prov = generate_sbom_and_provenance(
                    artifact_path=args.artifact,
                    repo_path=args.repo,
                    output_dir=args.output_dir,
                )
                print(f"✅ Provenance & SBOM recorded: digest={prov['artifact_digest'][:16]} commit={prov['commit_sha'][:12]}")
                return 0 if prov["security_scan"]["passed"] else 1
            elif args.action == "stage-and-rollback":
                res = run_staging_smoke_and_rollback(
                    artifact_path=args.artifact,
                    provenance_path=args.provenance,
                    output_dir=args.output_dir,
                    rto_target_s=args.rto_seconds,
                )
                print(
                    f"✅ Staging smoke passed & rollback drill met RTO "
                    f"({res['rollback']['rollback_duration_s']}s <= {args.rto_seconds}s)"
                )
                return 0
            elif args.action == "promote":
                rec = promote_release(
                    provenance_path=args.provenance,
                    staging_path=args.staging,
                    rollback_path=args.rollback,
                    owner=args.owner,
                    slo_targets={
                        "availability_target": "99.0%",
                        "rto_seconds": args.rto_seconds,
                        "health_signals": [
                            "config_validate_exit_0",
                            "staging_smoke_passed",
                            "rollback_rto_met",
                        ],
                    },
                    incident_workflow_ref=args.incident_ref,
                    output_dir=args.output_dir,
                    live_prod_authorized=args.live_prod_authorized,
                )
                print(
                    f"✅ Promotion record created ({rec['promotion_status']}): "
                    f"digest={rec['artifact_digest'][:16]} owner={rec['release_owner']}"
                )
                return 0
        except ReleaseGateError as exc:
            print(f"❌ Release gate blocked: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "approve-task":
        swarm_runs = Path(".swarm/runs")
        target_id = getattr(args, "run_id", None)
        if not target_id and swarm_runs.exists():
            runs = sorted([d.name for d in swarm_runs.iterdir() if d.is_dir()])
            target_id = runs[-1] if runs else None
        task_id = getattr(args, "task_id", None) or getattr(args, "task_id_arg", None)
        if not target_id or not task_id:
            print("❌ Both run ID and task ID are required for approve-task.", file=sys.stderr)
            return 1
        repo_dir = getattr(args, "repo", None) or "."
        orch = DevOrchestrator(repo_path=repo_dir, goal="", resume_run_id=target_id, sandbox=MockSandbox())
        try:
            orch.approve_task(task_id=task_id, actor=getattr(args, "actor", ""), notes=getattr(args, "notes", ""))
            return 0
        except Exception as exc:
            print(f"❌ Task approval failed: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "retry-task":
        from devswarm.platform.taskqueue import TaskQueue

        swarm_runs = Path(".swarm/runs")
        target_id = getattr(args, "run_id", None)
        if not target_id and swarm_runs.exists():
            runs = sorted([d.name for d in swarm_runs.iterdir() if d.is_dir()])
            target_id = runs[-1] if runs else None
        task_id = getattr(args, "task_id", None) or getattr(args, "task_id_arg", None)
        if not target_id or not task_id or not (swarm_runs / target_id / "tasks.db").exists():
            print("❌ Valid run ID and task ID are required for retry-task.", file=sys.stderr)
            return 1
        tq = TaskQueue(db_path=swarm_runs / target_id / "tasks.db")
        if tq.retry_task(task_id):
            print(f"✅ Task [{task_id}] reset to READY in run {target_id}. Include devswarm --resume {target_id} with the original repository, roles and mode flags.")
            return 0
        print(f"❌ Could not reset task [{task_id}] in run {target_id}.", file=sys.stderr)
        return 1

    if args.subcommand in ("approve-spec", "approve-design"):
        import json

        from devswarm.pipeline import PipelineController
        from devswarm.platform.events import EventLog
        swarm_runs = Path(".swarm/runs")
        target_id = getattr(args, "run_id", None) or getattr(args, "run_id_arg", None)
        if not target_id and swarm_runs.exists():
            runs = sorted([d.name for d in swarm_runs.iterdir() if d.is_dir()])
            target_id = runs[-1] if runs else None

        if not target_id or not (swarm_runs / target_id).exists():
            print(f"❌ Error: Swarm run '{target_id or ''}' not found.", file=sys.stderr)
            return 1

        run_dir = swarm_runs / target_id
        notes = getattr(args, "notes", "Approved via CLI")
        actor = getattr(args, "actor", "")
        manifest_repo = "."
        manifest_base_sha = ""
        manifest_path = run_dir / "manifest.json"
        if manifest_path.exists():
            try:
                m_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_repo = m_data.get("target_repo", ".") or "."
                manifest_base_sha = m_data.get("target_commit", "") or ""
            except Exception:
                pass

        ctrl = PipelineController(
            run_id=target_id,
            repo_path=manifest_repo,
            artifacts_dir=run_dir / "artifacts",
            event_log=EventLog(run_dir=run_dir, run_id=target_id),
            sandbox=MockSandbox(),
        )
        if args.subcommand == "approve-spec":
            ctrl.approve_spec(notes=notes, actor=actor, base_sha=manifest_base_sha)
        else:
            ctrl.approve_design(notes=notes, actor=actor, base_sha=manifest_base_sha)
        print(f"   For CLI runs, use devswarm --resume {target_id} with the original repository, roles and mode flags.")
        print("   For the calculator demo, return to the waiting demo terminal instead.")
        return 0

    # 2. Main Software Engineering Swarm Execution
    goal = args.goal or args.goal_pos
    if not goal and args.goal_file:
        g_path = Path(args.goal_file)
        if g_path.exists():
            goal = g_path.read_text(encoding="utf-8").strip()

    if args.resume:
        resume_dir = Path(".swarm/runs") / args.resume
        if not resume_dir.exists() or not (resume_dir / "manifest.json").exists():
            print(f"❌ Error: Swarm run '{args.resume}' not found in {resume_dir.parent}.", file=sys.stderr)
            return 1

    if not goal and not args.resume:
        print("❌ Error: A development goal (e.g. --goal \"...\" or file) is required.", file=sys.stderr)
        print("   Usage: devswarm --repo <path> --goal \"<description>\"", file=sys.stderr)
        return 1

    if args.offline and not args.mock:
        print("Offline inference requires --mock --offline.", file=sys.stderr)
        return 1
    from devswarm.platform.config_loader import validate_all_configs

    ok, errors, _ = validate_all_configs()
    if not ok:
        print("Configuration validation failed: " + "; ".join(errors), file=sys.stderr)
        return 1
    print("DevSwarm starting in " + ("mock mode (simulated commands)" if args.mock else "cloud mode"))
    print(f"    Repository: {args.repo}")
    print(f"    Goal      : {redact_secrets(goal) or f'(Resuming run: {args.resume})'}")

    client = MockLLM() if args.mock else None
    sandbox = MockSandbox() if args.mock else DockerSandbox(
        image=args.sandbox_image,
        unsafe_local_exec=args.unsafe_local_exec,
    )

    orch = DevOrchestrator(
        repo_path=args.repo,
        goal=goal or "",
        client=client,
        sandbox=sandbox,
        interactive=args.interactive,
        resume_run_id=args.resume,
        question_prompter=input if args.interactive else None,
        escalate_to_cloud=getattr(args, "escalate_to_cloud", False),
        auto_approve_design=getattr(args, "auto_approve_design", False),
        waive_ac=getattr(args, "waive_ac", []),
        offline=getattr(args, "offline", False),
        cloud_sees_code=getattr(args, "cloud_sees_code", False),
        log_payloads=getattr(args, "log_payloads", False),
        mock_mode=args.mock,
        roles=getattr(args, "roles", None),
    )

    return await orch.execute_run()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    setup_logging(args.verbose)
    try:
        sys.exit(asyncio.run(async_main(args)))
    except ValueError as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        sys.exit(1)
    except (KillSwitchTriggered, BudgetExceededError) as exc:
        print(f"Run stopped: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n🛑 Swarm interrupted by user (Ctrl-C). State preserved.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
