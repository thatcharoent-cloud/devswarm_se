"""
devswarm.dev_orchestrator — Chief Engineering Orchestrator for local software development.

Responsibilities:
  - Clarifies user requirements (interactively if --interactive, otherwise records explicit assumptions).
  - Decomposes goal into a validated task DAG via structured output (Pydantic schema).
  - Deterministically validates plan: enabled roles, acyclic DAG, max files per write scope,
    non-overlapping parallel write scopes, subtask limits, and time budget.
  - Retries once with structured error feedback if plan validation fails.
  - Schedules tasks sequentially (LLM_CONCURRENCY=1) in dependency order.
  - Manages worktrees, integration branch, commits, and quality gate triggers.
  - Unloads model from memory every N tasks (UNLOAD_MODEL_EVERY_N_TASKS) to prevent KV cache bloat.
  - Never edits code directly.
  - Supports `status` and `stop` controls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from devswarm.agents.plan_schema import (
    DEFAULT_MAX_SUBTASKS,
    EngineeringPlan,
    TaskPlanItem,
    PlanValidationError,
    validate_engineering_plan,
    normalize_plan_dependencies,
    scopes_overlap,
    build_plan_repair_prompt,
    extract_required_deliverables,
)
from devswarm.agents.roles import RoleRegistry, RoleSpec
from devswarm.agents.loop import run_agent_loop, TaskExecutionResult
from devswarm.gates import GateRunner, GateSuiteResult
from devswarm.reviewer import SwarmReviewer, ReviewReport
from devswarm.pr import PRGenerator
from devswarm.llm.mock_llm import MockLLM
from devswarm.llm.types import ChatResponse as OllamaChatResponse
from devswarm.platform.artifacts import ArtifactStore
from devswarm.platform.budget import SwarmBudget, BudgetExceededError
from devswarm.platform.config_loader import resolve_config_path
from devswarm.platform.events import EventLog, SwarmEvent, redact_secrets
from devswarm.platform.guards import (
    KillSwitch,
    KillSwitchTriggered,
    LoopDetector,
    ThroughputGuard,
    ThroughputCollapsedError,
    CriticalMemoryPressureError,
    check_memory_pressure_critical,
)
from devswarm.platform.manifest import build_manifest, RunManifest
from devswarm.platform.memory import ProjectMemory
from devswarm.platform.readiness import (
    compute_policy_version,
    evaluate_run_readiness,
    resolve_git_sha,
)
from devswarm.platform.sandbox import Sandbox, DockerSandbox, MockSandbox
from devswarm.platform.taskqueue import TaskQueue, SwarmTask, TaskState
from devswarm.platform.worktrees import WorktreeManager, GitConflictError
from devswarm.tools.fs_tools import SecurityPathError, resolve_safe_path
from devswarm.tools.repo_map import generate_repo_map
from devswarm.self_healing import TaskAttemptManager, CloudEscalationHandler, extract_failure_diagnostics
from devswarm.scheduler import TwoPoolScheduler
from devswarm.platform.budget import CloudBudgetTracker
from devswarm.platform.outbound_filter import (
    CloudGateway,
    OutboundFilter,
    SecurityPolicyViolationError,
)
from devswarm.providers.registry import ProviderRegistry
from devswarm.providers.base import BaseProvider, ChatMessage
from devswarm.traceability import TraceabilityMatrix
from devswarm.pipeline import PipelineController, GatePausedException
from devswarm.agents.qa_schema import QARedCheckError, QATestSuite
from devswarm.research import DocsIndex, ResearchManager, SourceVerifier, WebFetcher, create_search_backend

logger = logging.getLogger(__name__)

DEFAULT_ROLES_PATH = "config/roles.yaml"
DEFAULT_MODELS_PATH = "config/models.yaml"
DEFAULT_POLICY_PATH = "config/policy.yaml"
DEFAULT_GATES_PATH = "config/gates.yaml"
MAX_CLARIFYING_QUESTIONS = 3


class OrchestratorError(Exception):
    """Base exception for orchestrator errors."""


class InvalidPlanError(OrchestratorError):
    """Raised when the plan fails validation after retry."""


class DevOrchestrator:
    """Chief Engineering Orchestrator coordinating local specialist agents."""

    def __init__(
        self,
        repo_path: Path | str,
        goal: str,
        client: Any = None,
        sandbox: Sandbox | None = None,
        roles_config_path: str | Path = DEFAULT_ROLES_PATH,
        models_config_path: str | Path = DEFAULT_MODELS_PATH,
        policy_config_path: str | Path = DEFAULT_POLICY_PATH,
        gates_config_path: str | Path = DEFAULT_GATES_PATH,
        swarm_dir: Path | str = ".swarm",
        interactive: bool = False,
        resume_run_id: str | None = None,
        question_prompter: Callable[[str], str] | None = None,
        escalate_to_cloud: bool = False,
        auto_approve_design: bool = False,
        waive_ac: list[str] | None = None,
        offline: bool = False,
        cloud_sees_code: bool = False,
        log_payloads: bool = False,
        mock_mode: bool = False,
        max_fix_attempts: int | None = None,
        roles: list[str] | set[str] | str | None = None,
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.goal = redact_secrets(goal)
        self.interactive = interactive
        self.question_prompter = question_prompter
        self.swarm_dir = Path(swarm_dir).resolve()
        self.escalate_to_cloud = escalate_to_cloud
        self.auto_approve_design = auto_approve_design
        self.waived_acs = waive_ac or []
        self.offline = offline or mock_mode or isinstance(client, MockLLM)
        self.cloud_sees_code = cloud_sees_code
        self.log_payloads = log_payloads
        self.mock_mode = mock_mode
        self.roles = roles

        # Load configurations
        self.roles_config = self._load_yaml(roles_config_path)
        self.models_config = self._load_yaml(models_config_path)
        self.policy_config = self._load_yaml(policy_config_path)
        self.role_registry = RoleRegistry(roles_config_path)

        if max_fix_attempts is not None:
            self.max_fix_attempts = max_fix_attempts
        else:
            env_fix = os.getenv("MAX_FIX_ATTEMPTS")
            if env_fix:
                self.max_fix_attempts = int(env_fix)
            elif self.escalate_to_cloud:
                self.max_fix_attempts = 2
            else:
                self.max_fix_attempts = int(self.policy_config.get("max_fix_attempts", 1))

        # 16 GB Profile Constraints & Defaults
        self.max_files_per_task = int(
            os.getenv("MAX_FILES_PER_TASK") or self.policy_config.get("max_files_per_task", 2)
        )
        self.num_ctx = int(os.getenv("NUM_CTX") or 16384)
        self.num_predict = int(os.getenv("NUM_PREDICT") or 2048)
        self.unload_every_n_tasks = int(
            os.getenv("UNLOAD_MODEL_EVERY_N_TASKS") or self.policy_config.get("unload_model_every_n_tasks", 3)
        )
        self.max_run_minutes = float(os.getenv("MAX_RUN_MINUTES") or 45.0)
        self.max_task_minutes = float(os.getenv("MAX_TASK_MINUTES") or 10.0)

        # Active Cloud Provider & Model (respect .env overrides)
        self.orch_provider_name = os.getenv("ORCHESTRATOR_PROVIDER", "openrouter")
        default_orch_model = "anthropic/claude-sonnet-5.5"
        self.model = os.getenv("ORCHESTRATOR_MODEL") or os.getenv("MODEL") or default_orch_model

        # Run ID, resume snapshot restoration, and directories
        self.resume_run_id = resume_run_id
        self._initial_base_commit = ""
        manifest_snapshot: dict[str, Any] = {}
        if resume_run_id:
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", resume_run_id) or ".." in resume_run_id:
                raise ValueError("Invalid resume run ID")
            self.run_id = resume_run_id
            self.run_dir = self.swarm_dir / "runs" / self.run_id
            manifest_file = self.run_dir / "manifest.json"
            if not manifest_file.is_file() or manifest_file.resolve() != manifest_file:
                raise ValueError("Missing or unsafe resume manifest")
            try:
                m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
                manifest_snapshot = m_data.get("config_snapshot") or {}
                if not isinstance(manifest_snapshot, dict) or not m_data.get("target_repo"):
                    raise ValueError("Incomplete manifest")
                if not self.goal:
                    self.goal = m_data.get("goal", "")
                if "target_repo" in m_data and (not repo_path or str(repo_path) == "." or Path(repo_path).resolve() == Path(".").resolve()):
                    self.repo_path = Path(m_data["target_repo"]).resolve()
                if "model" in m_data and not os.getenv("ORCHESTRATOR_MODEL"):
                    self.model = m_data["model"]
                if m_data.get("target_commit") and m_data["target_commit"] != "unknown":
                    self._initial_base_commit = m_data["target_commit"]
                if not os.getenv("MAX_FILES_PER_TASK") and "max_files_per_task" in manifest_snapshot:
                    self.max_files_per_task = int(manifest_snapshot["max_files_per_task"])
                if not os.getenv("UNLOAD_MODEL_EVERY_N_TASKS") and "unload_every_n_tasks" in manifest_snapshot:
                    self.unload_every_n_tasks = int(manifest_snapshot["unload_every_n_tasks"])
            except (OSError, ValueError, AttributeError, TypeError) as exc:
                raise ValueError("Invalid resume manifest") from exc
            if self.repo_path != Path(m_data["target_repo"]).resolve():
                raise ValueError("Resume target does not match original repository")
        else:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            self.run_id = f"run_{ts}"
            self.run_dir = self.swarm_dir / "runs" / self.run_id

        # Enabled roles (restore manifest snapshot on resume unless explicitly overridden)
        if resume_run_id and self.roles is None and not os.getenv("ROLES") and manifest_snapshot.get("enabled_roles"):
            self.enabled_roles = set(str(r) for r in manifest_snapshot["enabled_roles"] if str(r).strip())
        else:
            self.enabled_roles = self._determine_enabled_roles()

        self.product_review = (bool(manifest_snapshot.get("product_review")) if resume_run_id
                               else bool(os.getenv("DEVSWARM_PRODUCT_SOURCES")))
        self._resume_snapshot = manifest_snapshot
        self.run_dir.mkdir(parents=True, exist_ok=True)

        # Platform components
        self.client = client
        self.sandbox = sandbox or DockerSandbox(
            memory=os.getenv("SANDBOX_MEMORY", "1g"),
            cpus=os.getenv("SANDBOX_CPUS", "2"),
        )
        self.gate_runner = GateRunner(
            sandbox=self.sandbox,
            gates_config_path=gates_config_path,
            policy_config_path=policy_config_path,
        )
        self.event_log = EventLog(run_dir=self.run_dir, run_id=self.run_id)
        self.artifacts = ArtifactStore(run_dir=self.run_dir)
        self.memory = ProjectMemory(memory_file=self.swarm_dir / "memory.jsonl", repo_path=self.repo_path)
        self.task_queue = TaskQueue(db_path=self.run_dir / "tasks.db")
        self.worktrees = WorktreeManager(repo_path=self.repo_path, run_id=self.run_id, swarm_dir=self.swarm_dir)
        self.kill_switch = KillSwitch(stop_file=self.swarm_dir / "STOP")
        self.budget = SwarmBudget(
            max_run_minutes=self.max_run_minutes,
            max_task_minutes=self.max_task_minutes,
            max_tokens=int(os.getenv("MAX_TOKENS", 2_000_000)),
            max_llm_calls=int(os.getenv("MAX_LLM_CALLS", 300)),
        )

        self.tasks_since_last_unload = 0
        self.throughput_guard = ThroughputGuard(
            min_tokens_per_sec=float(os.getenv("MIN_TOKENS_PER_SEC") or 5.0),
            streak_limit=3,
        )

        # Hybrid components (Phase D)
        self.attempt_manager = TaskAttemptManager()
        self.cloud_budget = CloudBudgetTracker.from_config()
        self.outbound_filter = OutboundFilter(
            policy_path=policy_config_path,
            swarm_dir=self.swarm_dir,
            offline=self.offline,
            cloud_sees_code=self.cloud_sees_code,
            log_payloads=self.log_payloads,
            confirmation_callback=(
                (lambda prov, mod, role, cls: str(self.question_prompter(f"Allow cloud calls to {prov} ({mod}) for role '{role}' classes={cls}? [y/N]: ")).strip().lower() in ("y", "yes"))
                if (self.interactive and self.question_prompter)
                else None
            ),
        )

        # Never let a target repository redirect the operator's credentials.
        providers_cfg = resolve_config_path("config/providers.yaml")

        is_mock = self.mock_mode or (hasattr(self.client, "__class__") and self.client.__class__.__name__ == "MockLLM")
        self.cloud_gateway = CloudGateway(
            outbound_filter=self.outbound_filter,
            budget_tracker=self.cloud_budget,
            run_id=self.run_id,
            mock_mode=is_mock,
        )
        self.provider_registry = ProviderRegistry(
            providers_config_path=providers_cfg,
            roles_config_path=roles_config_path,
            mock_mode=is_mock,
            offline=self.offline,
        )

        if self.client is None:
            if is_mock:
                self.client = MockLLM()
            else:
                self.client = self.provider_registry.get_provider(self.orch_provider_name)

        debugger_provider = None
        debugger_model = "claude-3-5-haiku"
        if self.escalate_to_cloud:
            debugger_provider = self.provider_registry.get_provider("anthropic")

        self.escalation_handler = CloudEscalationHandler(
            enabled=self.escalate_to_cloud,
            provider=debugger_provider,
            model=debugger_model,
            outbound_filter=self.outbound_filter,
            budget_tracker=self.cloud_budget,
        )

        self.two_pool_scheduler = TwoPoolScheduler(
            task_queue=self.task_queue,
            local_concurrency=1,
            cloud_concurrency=int(os.getenv("CLOUD_CONCURRENCY", 3)),
        )
        self._merge_lock = asyncio.Lock()
        self._role_token_totals: dict[str, dict[str, int]] = {}
        self.traceability: TraceabilityMatrix | None = None
        research_opt_in = os.getenv("DEVSWARM_ALLOW_RESEARCH", "").lower() in {"1", "yes", "true"}
        if self.offline or not research_opt_in or not self.cloud_sees_code:
            self.research_manager: ResearchManager | None = None
        else:
            search_backend = create_search_backend("fake" if self.mock_mode else None)
            self.research_manager = ResearchManager(
                backend=search_backend,
                fetcher=WebFetcher(),
                docs_index=DocsIndex(self.swarm_dir / "docs_index.db"),
                max_searches=int(os.getenv("MAX_SEARCHES", 10)),
            )

    def _load_yaml(self, path: str | Path) -> dict[str, Any]:
        p = resolve_config_path(path)
        if not p.exists():
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as exc:
            logger.warning("Failed to load %s: %s", path, exc)
            return {}

    def _determine_enabled_roles(self) -> set[str]:
        """Parse roles.yaml and allow role overrides from environment/CLI."""
        roles_dict = self.roles_config.get("roles", {})
        enabled = set()
        for r_name, r_cfg in roles_dict.items():
            if r_cfg.get("enabled", False):
                enabled.add(r_name)

        roles_input = getattr(self, "roles", None) or os.getenv("ROLES")
        if roles_input:
            if isinstance(roles_input, str):
                parsed = [r.strip() for r in roles_input.split(",") if r.strip()]
            else:
                parsed = list(roles_input)
            enabled.update(parsed)

        # Fallback to backend + tester if empty
        if not enabled:
            enabled = {"backend", "tester"}
        return enabled

    def clarify_requirements(self) -> list[str]:
        """Clarify requirements with user or record technical assumptions."""
        assumptions: list[str] = []

        if self.interactive and self.question_prompter:
            print("\n🤔 [Chief Orchestrator] Interactive Requirement Clarification")
            # Ask clarifying questions up to limit
            q1 = "Are there specific files or modules that must not be modified?"
            ans1 = self.question_prompter(q1)
            if ans1:
                assumptions.append(f"User requirement: {ans1}")

            q2 = "What are the key acceptance tests to satisfy?"
            ans2 = self.question_prompter(q2)
            if ans2:
                assumptions.append(f"Acceptance constraint: {ans2}")
        else:
            # Non-interactive mode: record sensible technical assumptions
            assumptions.append("Non-interactive mode: decompose into smallest atomic tasks.")
            assumptions.append(f"Conform to 16 GB profile: max {self.max_files_per_task} files per task.")
            assumptions.append("Use Python standard library only (CLI/core modules); no external uninstalled dependencies (e.g. no Kivy, PyQt).")
            assumptions.append("All tests must pass deterministically before task branch merge.")

        self.event_log.emit("clarification_complete", args={"assumptions": assumptions})
        return assumptions

    async def generate_plan(self, assumptions: list[str]) -> EngineeringPlan:
        """Query planner for structured EngineeringPlan and validate with deterministic retry."""
        p_path = self.run_dir / "plan.json"
        contract_paths: list[str] = []
        deliverable_paths: list[str] = []
        arch_api_endpoints: list[str] = []
        arch_ui_spec = ""
        arch_json = self.run_dir / "artifacts" / "architecture.json"
        if arch_json.exists():
            try:
                adata = json.loads(arch_json.read_text(encoding="utf-8"))
                contract_paths, deliverable_paths = extract_required_deliverables(adata)
                arch_api_endpoints = [str(ep) for ep in adata.get("api_endpoints", []) if ep]
                arch_ui_spec = str(adata.get("ui_prototype_spec", "") or "")
            except Exception:
                pass

        # Keep the usual limit for small designs and allow one task per required file
        # when the architecture is larger. The per-task scope and run budget still apply.
        max_subtasks = max(DEFAULT_MAX_SUBTASKS, len(contract_paths) + len(deliverable_paths))

        def validate_plan(plan: EngineeringPlan) -> EngineeringPlan:
            normalize_plan_dependencies(plan.tasks)
            validate_engineering_plan(
                plan,
                enabled_roles=self.enabled_roles,
                max_files_per_task=self.max_files_per_task,
                max_subtasks=max_subtasks,
                max_run_minutes=self.max_run_minutes,
                contract_paths=contract_paths,
                deliverable_paths=deliverable_paths,
            )
            return plan

        is_mock = self.mock_mode or self.client.__class__.__name__ == "MockLLM"
        if self.resume_run_id and not is_mock and p_path.exists():
            try:
                plan = EngineeringPlan.model_validate_json(p_path.read_text(encoding="utf-8"))
                # After task execution starts, the persisted queue owns scopes and checkpoints.
                if not self.task_queue.get_all_tasks():
                    validate_plan(plan)
                return plan
            except (OSError, ValueError) as exc:
                logger.warning("Existing plan.json rejected (%s); generating new plan", exc)

        repo_map = generate_repo_map(self.repo_path, max_chars=6000)
        if self.cloud_sees_code or self.mock_mode or self.offline:
            repo_map += "\n" + getattr(self, "local_context", "")
        coding_roles = [r for r in sorted(self.enabled_roles) if r not in ("pm", "architect", "qa", "reviewer")]
        if not coding_roles:
            coding_roles = ["backend", "tester"]
        roles_summary = ", ".join(coding_roles)

        qa_test_paths: list[str] = []
        qa_json = self.run_dir / "artifacts" / "qa_suite.json"
        if not qa_json.exists():
            qa_json = self.run_dir / "artifacts" / "qa_tests.json"
        if qa_json.exists():
            try:
                qdata = json.loads(qa_json.read_text(encoding="utf-8"))
                qa_test_paths = [tf.get("path", "") for tf in qdata.get("test_files", []) if tf.get("path")]
            except Exception:
                pass

        system_prompt = (
            "You are the Chief Engineering Orchestrator. You break user goals into a small, "
            "acyclic task DAG for specialist engineers.\n"
            "RULES:\n"
            f"1. Available roles: {roles_summary}.\n"
            f"2. Each task must modify at most {self.max_files_per_task} files (narrow write_scope).\n"
            "3. Acceptance criteria must be at most 5 lines per task.\n"
            f"4. Use as many focused tasks as needed, up to {max_subtasks} tasks and "
            f"{self.max_run_minutes:g} total estimated minutes.\n"
            "5. If two tasks write to the same file, the subsequent task MUST include the previous task in depends_on. Parallel tasks must have completely disjoint write scopes.\n"
            "6. You NEVER edit code directly.\n"
            "7. Output valid, compact JSON matching the schema (keep task descriptions concise: 1-3 sentences).\n"
            "8. STDLIB ONLY: Use ONLY standard Python library unless the user explicitly requested external frameworks.\n"
            "9. CONTRACT COVERAGE: Every interface contract stub file listed below MUST be owned in write_scope by at least one implementation task so no NotImplementedError stubs remain.\n"
            "10. TEST SCOPING: Populate `test_scope` on each task ONLY with test files that already exist in the repository OR are explicitly included in that task's (or an upstream dependency's) `write_scope` (leaving full-suite checks to the final tester task).\n"
            "11. FRONTEND OWNERSHIP: When the frontend role is available, assign browser UI, styling, and client state to frontend tasks. "
            "Make API-driven UI tasks depend on the tasks that implement the API.\n"
            "12. DELIVERABLE COVERAGE: Assign every architecture deliverable listed below to a task's write_scope, including assets and documentation. Schedule integration tests after the tasks that provide the files those tests require.\n"
            "13. BROWSER VERIFICATION: For web UI changes, plan a tester task after frontend and backend integration. "
            "Exercise real clicks or keyboard input in the running app and assert the visible result. "
            "Check relevant mobile layout, focus, and failure states. Keep browser evidence separate from source inspection and HTTP tests.\n\n"
            f"{repo_map}\n"
        )

        contract_block = f"Architect Contract Files (must all be implemented): {contract_paths}\n" if contract_paths else ""
        deliverable_block = f"Architecture Deliverables (must all be assigned): {deliverable_paths}\n" if deliverable_paths else ""
        endpoints_block = (
            "Contracted API Endpoints:\n" + "\n".join(f"- {ep}" for ep in arch_api_endpoints[:20]) + "\n"
            if arch_api_endpoints else ""
        )
        ui_block = f"UI / Prototype Blueprint:\n{arch_ui_spec[:1200]}\n\n" if arch_ui_spec.strip() else ""
        qa_block = f"QA Test-First Files: {qa_test_paths}\n" if qa_test_paths else ""
        user_content = (
            f"Goal: {self.goal}\n"
            + contract_block
            + deliverable_block
            + endpoints_block
            + ui_block
            + qa_block
            + f"Assumptions:\n" + "\n".join(f"- {a}" for a in assumptions) + "\n\n"
            "Generate the engineering plan JSON."
        )

        schema = EngineeringPlan.model_json_schema()
        plan_max_tokens = max(self.num_predict, 8192)

        # Attempt 1
        logger.info("Generating engineering plan with model: %s", self.model)
        if isinstance(self.client, BaseProvider):
            chat_messages = [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ]
            p_resp = await self.cloud_gateway.chat(
                provider=self.client,
                model=self.model,
                messages=chat_messages,
                role="orchestrator",
                content_classes=["goal", "spec", "architecture", "repo_map", "user_answers"],
                run_id=self.run_id,
                response_format=schema,
                temperature=0.1,
                max_tokens=plan_max_tokens,
            )
            resp = OllamaChatResponse(
                model=self.model,
                content=p_resp.content,
                tool_calls=[],
                prompt_eval_count=p_resp.usage.input_tokens,
                eval_count=p_resp.usage.output_tokens,
                tokens_per_sec=(p_resp.usage.output_tokens / p_resp.latency_s) if p_resp.latency_s > 0 else 0.0,
                time_to_first_token_s=p_resp.latency_s,
                load_duration_s=0.0,
            )
        else:
            resp = await self.client.chat(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                format=schema,
                options={"num_ctx": self.num_ctx, "temperature": 0.1, "num_predict": plan_max_tokens},
                keep_alive="-1",
            )

        # Parse & Validate
        try:
            plan = validate_plan(EngineeringPlan.model_validate(resp.parsed_json()))
            self._save_plan(plan)
            return plan
        except (json.JSONDecodeError, ValueError, PlanValidationError) as exc:
            errors = exc.errors if isinstance(exc, PlanValidationError) else [str(exc)]
            logger.warning("Plan attempt 1 failed validation: %s. Retrying once with error feedback...", errors)

            # Attempt 2: Repair retry
            repair_prompt = build_plan_repair_prompt(resp.content, errors) + (
                f"\nRecalculate the sum across ALL tasks. Limit {self.max_run_minutes:g} minutes "
                f"and {self.max_files_per_task} files per task. Combine related edits to one file "
                "in a single task. Preserve existing tests. Required paths: "
                + json.dumps(sorted(set(contract_paths + deliverable_paths)))
            )
            if isinstance(self.client, BaseProvider):
                retry_messages = [
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=user_content),
                    ChatMessage(role="user", content=repair_prompt),
                ]
                p_retry = await self.cloud_gateway.chat(
                    provider=self.client,
                    model=self.model,
                    messages=retry_messages,
                    role="orchestrator",
                    content_classes=["goal", "spec", "architecture", "repo_map", "user_answers"],
                    run_id=self.run_id,
                    response_format=schema,
                    temperature=0.0,
                    max_tokens=plan_max_tokens,
                )
                retry_resp = OllamaChatResponse(
                    model=self.model,
                    content=p_retry.content,
                    tool_calls=[],
                    prompt_eval_count=p_retry.usage.input_tokens,
                    eval_count=p_retry.usage.output_tokens,
                    tokens_per_sec=(p_retry.usage.output_tokens / p_retry.latency_s) if p_retry.latency_s > 0 else 0.0,
                    time_to_first_token_s=p_retry.latency_s,
                    load_duration_s=0.0,
                )
            else:
                retry_resp = await self.client.chat(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                        {"role": "user", "content": repair_prompt},
                    ],
                    format=schema,
                    options={"num_ctx": self.num_ctx, "temperature": 0.0, "num_predict": plan_max_tokens},
                    keep_alive="-1",
                )

            try:
                plan2 = validate_plan(EngineeringPlan.model_validate(retry_resp.parsed_json()))
                self._save_plan(plan2)
                return plan2
            except Exception as final_exc:
                logger.error("Plan retry failed validation: %s", final_exc)
                raise InvalidPlanError(f"Engineering plan failed validation after repair retry: {final_exc}") from final_exc

    def _save_plan(self, plan: EngineeringPlan) -> None:
        """Persist validated plan to plan.json and event log."""
        p_path = self.run_dir / "plan.json"
        p_path.write_text(json.dumps(plan.model_dump(), indent=2), encoding="utf-8")
        self.event_log.emit(
            "plan_created",
            args={"task_count": len(plan.tasks), "tasks": [t.id for t in plan.tasks]},
        )

    async def execute_run(self) -> int:
        """Execute the full devswarm workflow: clarify, plan, schedule, and merge."""
        try:
            return await self._execute_run_inner()
        except (KillSwitchTriggered, BudgetExceededError) as exc:
            self.event_log.emit("run_stopped", args={"reason": str(exc)})
            raise
        except SecurityPolicyViolationError as exc:
            logger.error("Outbound security policy blocked execution: %s", exc)
            self.event_log.emit("run_failed", args={"error": str(exc)})
            print(f"\n❌ Outbound policy blocked: {exc}", file=sys.stderr)
            if "--cloud-sees-code" in str(exc):
                print(
                    "   Keep code sharing disabled unless the project owner permits sending code to this provider.",
                    file=sys.stderr,
                )
            return 1

    async def _execute_run_inner(self) -> int:
        self.kill_switch.check()

        if self.resume_run_id:
            snapshot = self._resume_snapshot
            protected_roles = set(snapshot.get("enabled_roles", [])) & {"pm", "architect", "qa", "reviewer"}
            if not protected_roles.issubset(self.enabled_roles):
                raise ValueError("Cannot remove planning, QA or review roles on resume")
            if (snapshot.get("offline") and not self.offline) or (
                snapshot.get("mock_mode") and not (self.mock_mode or isinstance(self.client, MockLLM))
            ):
                raise ValueError("Resume requires the original --mock --offline settings")

        # 1. Initialize manifest (preserve original target_commit when resuming)
        manifest = build_manifest(
            run_id=self.run_id,
            goal=self.goal,
            repo_path=self.repo_path,
            model=self.model,
            num_ctx=self.num_ctx,
            config_snapshot={
                "max_files_per_task": self.max_files_per_task,
                "unload_every_n_tasks": self.unload_every_n_tasks,
                "enabled_roles": sorted(self.enabled_roles),
                "product_review": self.product_review,
                "offline": self.offline,
                "mock_mode": self.mock_mode or isinstance(self.client, MockLLM),
            },
        )
        if self._initial_base_commit:
            manifest.target_commit = self._initial_base_commit
        else:
            self._initial_base_commit = manifest.target_commit if manifest.target_commit != "unknown" else ""
        manifest.save(self.run_dir)
        self.event_log.emit("run_start", args={"goal": self.goal, "model": self.model})

        # 2. Check git repo readiness
        try:
            is_resume = bool(getattr(self, "resume_run_id", None))
            self.worktrees.ensure_clean_repo(allow_dirty_on_resume=is_resume)
            if self._initial_base_commit:
                self.worktrees.base_commit = self._initial_base_commit
            self.worktrees.setup_integration_branch(allow_dirty_on_resume=is_resume)
            if not is_resume:
                pre_tests = self._list_tracked_test_files()
                if pre_tests:
                    sample = ", ".join(pre_tests[:5]) + ("..." if len(pre_tests) > 5 else "")
                    print(
                        f"⚠️ Pre-existing test files detected ({len(pre_tests)}: {sample}). "
                        "Cumulative quality gates will run all repository tests."
                    )
                    self.event_log.emit(
                        "preexisting_tests_detected",
                        args={"count": len(pre_tests), "files": pre_tests[:20]},
                    )
        except Exception as exc:
            logger.error("Git repo check failed: %s", exc)
            self.event_log.emit("run_failed", args={"error": str(exc)})
            return 1

        if os.getenv("DEVSWARM_LOCAL_RESEARCH") == "1":
            from devswarm.research.local import research_docs

            self.local_context = research_docs(self.repo_path, self.worktrees.base_commit, self.goal)
            (self.run_dir / "LOCAL_RESEARCH.txt").write_text(self.local_context, encoding="utf-8")

        if self.product_review:
            from devswarm.research.product import source_notes

            if not {"pm", "architect", "qa", "reviewer"}.issubset(self.enabled_roles):
                raise ValueError("Product review requires PM, architecture, QA and review")
            evidence = self.run_dir / "artifacts" / "product_sources.json"
            if not is_resume:
                notes = source_notes(Path(os.environ["DEVSWARM_PRODUCT_SOURCES"]))
                evidence.parent.mkdir(exist_ok=True)
                evidence.write_text(json.dumps(notes, indent=2), encoding="utf-8")
            source_notes(evidence)

        # 3. Pre-Implementation Pipeline (PM -> Gate 1 -> Architect -> Gate 2 -> QA Test-First)
        pipeline_ctrl = PipelineController(
            run_id=self.run_id,
            repo_path=self.repo_path,
            artifacts_dir=self.run_dir / "artifacts",
            event_log=self.event_log,
            sandbox=self.sandbox,
            auto_approve_design=self.auto_approve_design,
            waived_acs=self.waived_acs,
            research_manager=self.research_manager,
            cloud_gateway=self.cloud_gateway,
        )

        repo_map = generate_repo_map(self.repo_path, max_chars=6000)
        if self.cloud_sees_code or self.mock_mode or self.offline:
            repo_map += "\n" + getattr(self, "local_context", "")
        assumptions = self.clarify_requirements()

        try:
            # Stage 1: Product Manager Agent
            if "pm" in self.enabled_roles:
                pm_prov, pm_model, _, _, _ = self.provider_registry.get_role_binding("pm")
                print(f"\n📋 [Product Manager] Generating feature specification ({pm_model} via {pm_prov.name})...")
                await pipeline_ctrl.run_pm_stage(
                    provider=pm_prov,
                    model=pm_model,
                    goal=self.goal,
                    repo_map=repo_map,
                    assumptions=assumptions,
                )
                pipeline_ctrl.check_gate_1_spec_approval()

            # Stage 2: Software Architect Agent (do NOT write/commit repo files before Gate 2 approval)
            if "architect" in self.enabled_roles:
                arch_prov, arch_model, _, _, _ = self.provider_registry.get_role_binding("architect")
                print(f"\n🏛️ [Software Architect] Designing architecture and contract stubs ({arch_model} via {arch_prov.name})...")
                await pipeline_ctrl.run_architect_stage(
                    provider=arch_prov,
                    model=arch_model,
                    goal=self.goal,
                    repo_map=repo_map,
                    defer_repo_writes=True,
                )
                design_risk = "high" if self.waived_acs else "low"
                if getattr(pipeline_ctrl, "design", None) and getattr(pipeline_ctrl.design, "contracts", None):
                    hr = self.gate_runner.security_scanner.check_high_risk_paths(
                        [c.path for c in pipeline_ctrl.design.contracts]
                    )
                    if hr:
                        design_risk = "high"
                pipeline_ctrl.check_gate_2_design_approval(risk_tier=design_risk)
                pipeline_ctrl.materialize_contracts()
                self.worktrees.commit_integration_changes("Add architecture interface contract stubs")

            # Stage 3: QA Test-First Agent
            if "qa" in self.enabled_roles:
                qa_prov, qa_model, _, _, _ = self.provider_registry.get_role_binding("qa")
                print(f"\n🧪 [QA Engineer] Writing test-first suite with RED-check validation ({qa_model} via {qa_prov.name})...")
                await pipeline_ctrl.run_qa_test_first_stage(
                    provider=qa_prov,
                    model=qa_model,
                )
                self.worktrees.frozen_tests = {tf.path: tf.content for tf in pipeline_ctrl.test_suite.test_files}
                self.worktrees.commit_integration_changes("Add QA test-first suite")

        except GatePausedException as exc:
            print(str(exc))
            return 0
        except QARedCheckError as exc:
            logger.error("QA test-first stage failed: %s", exc)
            self.event_log.emit("run_failed", args={"error": str(exc)})
            print(f"\n❌ QA test-first stage failed: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            logger.error("Pre-implementation pipeline failed: %s", exc)
            self.event_log.emit("run_failed", args={"error": str(exc)})
            print(f"\n❌ Pipeline stage failed: {exc}", file=sys.stderr)
            return 1

        # 4. Clarify & Plan
        try:
            plan = await self.generate_plan(assumptions)
        except InvalidPlanError as exc:
            print(f"❌ Planning failed: {exc}")
            self.event_log.emit("run_failed", args={"error": str(exc)})
            return 1

        # 5. Populate Task Queue
        swarm_tasks: list[SwarmTask] = []
        for t in plan.tasks:
            desc = t.description
            if pipeline_ctrl.spec or pipeline_ctrl.design:
                desc = pipeline_ctrl.generate_task_brief(
                    task_id=t.id,
                    task_title=t.title,
                    task_description=t.description,
                    write_scope=t.write_scope,
                )

            st = SwarmTask(
                id=t.id,
                title=t.title,
                role=t.role,
                description=desc,
                acceptance_criteria=t.acceptance_criteria,
                depends_on=t.depends_on,
                write_scope=t.write_scope,
                read_scope=t.read_scope,
                test_scope=t.test_scope,
                risk_level=t.risk_level,
                minutes_budget=t.minutes_budget,
            )
            swarm_tasks.append(st)

        if self.resume_run_id and self.task_queue.get_all_tasks():
            recovered = self.task_queue.recover_after_crash()
            if recovered > 0:
                self.event_log.emit("crash_recovery", args={"recovered_tasks": recovered})
            self.task_queue.resolve_dependencies()
        else:
            self.task_queue.add_tasks(swarm_tasks)
        if pipeline_ctrl.design:
            self.memory.record(
                "architecture",
                "stack_decision",
                f"{pipeline_ctrl.design.stack_decision}: {pipeline_ctrl.design.stack_justification[:300]}",
                source_task="architect",
            )
        if pipeline_ctrl.spec:
            qa_map = pipeline_ctrl.test_suite.ac_mapping if pipeline_ctrl.test_suite else None
            self.traceability = TraceabilityMatrix.create_from_spec(
                spec=pipeline_ctrl.spec,
                planned_tasks=plan.tasks,
                qa_mapping=qa_map,
                waived_acs=self.waived_acs,
            )
        print(f"📋 Plan generated: {len(swarm_tasks)} tasks scheduled in dependency order.")

        # 5. Sequential Execution Loop (LLM_CONCURRENCY=1)
        return await self._run_execution_loop()

    async def _run_execution_loop(self) -> int:
        """Process ready tasks concurrently (respecting write-scope isolation and pool limits)."""
        rc = await self._drain_task_queue()
        if rc != 0:
            return rc
        return await self._finalize_run()

    async def _drain_task_queue(self) -> int:
        """Execute ready tasks until the queue finishes or hits a blocked/failed stall."""
        max_parallel = max(1, self.two_pool_scheduler.local_concurrency + self.two_pool_scheduler.cloud_concurrency)
        while not self.task_queue.is_finished():
            # Check kill switch before every scheduling wave
            self.kill_switch.check()
            self.budget.check_run_deadline()

            ready_tasks = self.task_queue.get_next_ready(concurrency_limit=max_parallel)
            if not ready_tasks:
                all_t = self.task_queue.get_all_tasks()
                if any(t.state in (TaskState.BLOCKED, TaskState.FAILED, TaskState.NEEDS_HUMAN) for t in all_t):
                    print("⚠️ Swarm paused: one or more tasks are blocked or require human intervention.")
                    return 1
                await asyncio.sleep(0.1)
                continue

            # Select non-overlapping batch so parallel tasks never edit the same files
            batch: list[SwarmTask] = []
            for candidate in ready_tasks:
                if any(scopes_overlap(candidate.write_scope, chosen.write_scope) for chosen in batch):
                    continue
                batch.append(candidate)

            if len(batch) > 1:
                print(f"\n⚡ Dispatching {len(batch)} independent tasks in parallel: {[t.id for t in batch]}")

            coros = []
            for task in batch:
                r_prov, _, _, _, _ = self.provider_registry.get_role_binding(task.role)
                prov_name = r_prov.name
                coros.append(
                    self.two_pool_scheduler.execute_task_with_pool(
                        task,
                        prov_name,
                        self._execute_single_task,
                    )
                )

            await asyncio.gather(*coros)

            # Check if any task in the wave failed/needs_human to stop early if queue is stalled
            all_t = self.task_queue.get_all_tasks()
            if any(t.state == TaskState.FAILED and t.error == "Budget exceeded reservation" for t in all_t):
                return 1

        return 0

    async def _execute_single_task(self, current_task: SwarmTask) -> Any:
        """Execute a single task inside its isolated worktree and run quality gates."""
        print(f"\n🚀 Starting Task: [{current_task.id}] {current_task.title} (Role: {current_task.role})")

        # Reserve budget
        if not self.budget.reserve(current_task.id, minutes=current_task.minutes_budget):
            print(f"❌ Budget exceeded: cannot reserve resources for {current_task.id}")
            self.task_queue.set_state(current_task.id, TaskState.FAILED, error="Budget exceeded reservation")
            return type("TaskFail", (), {"success": False, "error": "Budget exceeded reservation"})()

        self.task_queue.set_state(current_task.id, TaskState.RUNNING)
        self.event_log.emit("task_running", task_id=current_task.id, role=current_task.role)

        # Create isolated worktree for task
        session = None
        try:
            session = self.worktrees.create_task_worktree(current_task.id, require_clean_base=True)
            task_res = await self._execute_task_work(current_task, session)

            if not task_res.success:
                err_msg = task_res.error or "Agent loop failed"
                if await self._try_auto_replan(current_task, err_msg):
                    return task_res
                self.task_queue.set_state(current_task.id, TaskState.FAILED, error=err_msg)
                print(f"❌ Task [{current_task.id}] failed during agent execution")
                return task_res
            else:
                # Transition to quality gates
                self.task_queue.set_state(current_task.id, TaskState.GATES)
                self.event_log.emit("gates_start", task_id=current_task.id, role=current_task.role)
                print(f"🔍 Running deterministic quality gates for [{current_task.id}]...")

                test_scope = self._resolve_task_test_scope(current_task, session.worktree_path)
                actual_changed = self.worktrees.enforce_write_scope(
                    task_id=current_task.id,
                    write_scope=current_task.write_scope,
                )
                verified_modified = sorted(set(actual_changed))

                gate_res = await self.gate_runner.run_suite(
                    worktree_dir=session.worktree_path,
                    modified_files=verified_modified,
                    test_scope=test_scope,
                    include_e2e=False,
                )

                all_modified = verified_modified
                diag = extract_failure_diagnostics(gate_res) if not gate_res.passed else ""
                self.attempt_manager.record_attempt(
                    task_id=current_task.id,
                    files_modified=all_modified,
                    gate_passed=gate_res.passed,
                    gate_summary=gate_res.summary,
                    diagnostics=diag,
                )

                # Automated self-healing loop up to max_fix_attempts
                local_attempt = 1
                while not gate_res.passed and local_attempt <= self.max_fix_attempts:
                    logger.warning(
                        "Task %s failed quality gates (attempt %d/%d): %s. Initiating local self-healing fix...",
                        current_task.id,
                        local_attempt,
                        self.max_fix_attempts,
                        gate_res.summary,
                    )
                    self.event_log.emit(
                        "gates_failed",
                        task_id=current_task.id,
                        role=current_task.role,
                        args={"attempt": local_attempt, "summary": gate_res.summary},
                    )
                    print(f"⚠️ Task [{current_task.id}] gates failed: attempting local self-healing fix (attempt {local_attempt}/{self.max_fix_attempts})...")
                    for g_name, g_res in gate_res.results.items():
                        if not g_res.passed:
                            msg = g_res.error_message or ""
                            out = (g_res.stderr or g_res.stdout).strip()
                            if out:
                                failed_lines = [l.strip() for l in out.splitlines() if "FAILED " in l]
                                if failed_lines:
                                    print(f"   [{g_name}] {msg} -> " + "; ".join(failed_lines))
                                else:
                                    print(f"   [{g_name}] {msg} -> " + out.splitlines()[-1][:120])
                            else:
                                print(f"   [{g_name}] {msg}")

                    diagnostics_feedback = extract_failure_diagnostics(gate_res)
                    await self._execute_task_work(
                        current_task,
                        session,
                        additional_instructions=diagnostics_feedback,
                    )

                    actual_changed = self.worktrees.enforce_write_scope(
                        task_id=current_task.id,
                        write_scope=current_task.write_scope,
                    )
                    all_modified = sorted(set(actual_changed))

                    gate_res = await self.gate_runner.run_suite(
                        worktree_dir=session.worktree_path,
                        modified_files=all_modified,
                        test_scope=test_scope,
                        include_e2e=False,
                    )
                    diag = extract_failure_diagnostics(gate_res) if not gate_res.passed else ""
                    self.attempt_manager.record_attempt(
                        task_id=current_task.id,
                        files_modified=all_modified,
                        gate_passed=gate_res.passed,
                        gate_summary=gate_res.summary,
                        diagnostics=diag,
                    )
                    if not gate_res.passed and self.attempt_manager.has_stagnant_gate_failures(
                        current_task.id, min_identical=3
                    ):
                        logger.warning(
                            "Task %s hit identical gate failures across 3 consecutive attempts; halting local repair loop early.",
                            current_task.id,
                        )
                        self.event_log.emit(
                            "repair_stagnant_break",
                            task_id=current_task.id,
                            role=current_task.role,
                            args={"attempt": local_attempt, "summary": gate_res.summary},
                        )
                        print(
                            f"⚠️ Task [{current_task.id}] hit identical gate failures 3 times consecutively; stopping local repairs early."
                        )
                        break
                    local_attempt += 1

                # Optional Cloud Escalation if still failing
                if not gate_res.passed and self.escalate_to_cloud and self.escalation_handler.enabled:
                    print(f"🚨 Task [{current_task.id}] exhausted local fix attempts ({self.max_fix_attempts}). Escalating to cloud debugger...")
                    self.event_log.emit("cloud_escalation_started", task_id=current_task.id, role=current_task.role)

                    recent_code = ""
                    for w_file in current_task.write_scope:
                        try:
                            w_p, rel = resolve_safe_path(w_file, session.worktree_path)
                        except (SecurityPathError, OSError, RuntimeError):
                            continue
                        if w_p.is_file() and rel == w_file.removeprefix("./"):
                            recent_code += f"# {w_file}\n" + w_p.read_text(encoding="utf-8")[:1500] + "\n"

                    advice = await self.escalation_handler.request_debug_advice(
                        task_id=current_task.id,
                        task_title=current_task.title,
                        write_scope=current_task.write_scope,
                        diagnostics=extract_failure_diagnostics(gate_res),
                        recent_code=recent_code,
                        run_id=self.run_id,
                    )
                    if advice:
                        print(f"💡 Cloud debugger provided advice for [{current_task.id}]. Local coder applying patch...")
                        self.event_log.emit("cloud_escalation_advice_received", task_id=current_task.id)
                        await self._execute_task_work(
                            current_task,
                            session,
                            additional_instructions=advice,
                        )
                        actual_changed = self.worktrees.enforce_write_scope(
                            task_id=current_task.id,
                            write_scope=current_task.write_scope,
                        )
                        all_modified = sorted(set(actual_changed))
                        gate_res = await self.gate_runner.run_suite(
                            worktree_dir=session.worktree_path,
                            modified_files=all_modified,
                            test_scope=test_scope,
                            include_e2e=False,
                        )
                        diag = extract_failure_diagnostics(gate_res) if not gate_res.passed else ""
                        self.attempt_manager.record_attempt(
                            task_id=current_task.id,
                            files_modified=all_modified,
                            gate_passed=gate_res.passed,
                            gate_summary=gate_res.summary,
                            diagnostics=diag,
                        )

                if not gate_res.passed:
                    failure_detail = f"Quality gates failed: {gate_res.summary}"
                    if diag:
                        failure_detail += f"\nDiagnostics:\n{diag[:1000]}"
                    if await self._try_auto_replan(current_task, failure_detail):
                        return task_res
                    self.task_queue.set_state(
                        current_task.id,
                        TaskState.FAILED,
                        error=f"Quality gates failed after repair: {gate_res.summary}",
                    )
                    self.event_log.emit(
                        "task_failed",
                        task_id=current_task.id,
                        role=current_task.role,
                        args={"error": gate_res.summary},
                    )
                    print(f"❌ Task [{current_task.id}] failed quality gates: {gate_res.summary}")
                    for g_name, g_res in gate_res.results.items():
                        if not g_res.passed:
                            msg = g_res.error_message or ""
                            out = (g_res.stderr or g_res.stdout).strip()
                            if out:
                                failed_lines = [l.strip() for l in out.splitlines() if "FAILED " in l]
                                if failed_lines:
                                    print(f"   [{g_name}] {msg} -> " + "; ".join(failed_lines))
                                else:
                                    print(f"   [{g_name}] {msg} -> " + out.splitlines()[-1][:120])
                            else:
                                print(f"   [{g_name}] {msg}")
                elif gate_res.has_high_risk_changes:
                    # High-risk path modified -> commit verified work on task branch (do NOT merge yet) and pause for human approval
                    task_commit_sha = self.worktrees.commit_changes(
                        current_task.id,
                        f"Gated high-risk checkpoint: {current_task.title}",
                        write_scope=current_task.write_scope,
                    )
                    if task_commit_sha:
                        self.task_queue.record_checkpoint(current_task.id, commit_sha=task_commit_sha)
                    self.task_queue.set_state(
                        current_task.id,
                        TaskState.NEEDS_HUMAN,
                        result_summary=f"Passed quality gates but modified high-risk paths: {', '.join(gate_res.high_risk_files)}",
                    )
                    self.event_log.emit(
                        "task_needs_human",
                        task_id=current_task.id,
                        role=current_task.role,
                        args={"high_risk_files": gate_res.high_risk_files, "commit_sha": task_commit_sha or ""},
                    )
                    print(f"⚠️ Task [{current_task.id}] passed gates but requires HUMAN APPROVAL (high-risk files: {', '.join(gate_res.high_risk_files)})")
                else:
                    # Required gates passed and no high-risk changes
                    self.event_log.emit(
                        "gates_passed",
                        task_id=current_task.id,
                        role=current_task.role,
                        args={"summary": gate_res.summary},
                    )
                    # Commit and merge under lock so parallel tasks never race on integration branch
                    async with self._merge_lock:
                        task_commit_sha = self.worktrees.commit_changes(
                            current_task.id,
                            f"Completed: {current_task.title}",
                            write_scope=current_task.write_scope,
                        )
                        merge_sha = self.worktrees.merge_task_branch(current_task.id)
                    self.task_queue.record_checkpoint(
                        current_task.id,
                        commit_sha=task_commit_sha or "",
                        merge_sha=merge_sha or "",
                    )

                    self.task_queue.set_state(
                        current_task.id,
                        TaskState.DONE,
                        result_summary=f"Completed, passed gates, and merged ({gate_res.summary})",
                    )
                    self.memory.record(
                        "convention",
                        f"task_{current_task.id}",
                        f"{current_task.title} -> modified {current_task.write_scope} ({gate_res.summary})",
                        source_task=current_task.id,
                    )
                    self.event_log.emit("task_done", task_id=current_task.id, role=current_task.role)
                    print(f"✅ Task [{current_task.id}] passed quality gates and merged into {self.worktrees.integration_branch}")
                    return task_res
        except GitConflictError as exc:
            logger.error("Merge conflict in task %s: %s", current_task.id, exc)
            self.task_queue.set_state(current_task.id, TaskState.NEEDS_HUMAN, error=str(exc))
            print(f"⚠️ Merge conflict in task [{current_task.id}] -> flagged as NEEDS_HUMAN")
            return type("TaskFail", (), {"success": False, "error": str(exc)})()
        except Exception as exc:
            logger.exception("Error during task %s: %s", current_task.id, exc)
            self.task_queue.set_state(current_task.id, TaskState.FAILED, error=str(exc))
            return type("TaskFail", (), {"success": False, "error": str(exc)})()
        finally:
            if session is not None:
                self.worktrees.remove_worktree(current_task.id)
            self.budget.release(current_task.id)

            # Memory Safety: UNLOAD_MODEL_EVERY_N_TASKS
            self.tasks_since_last_unload += 1
            if self.tasks_since_last_unload >= self.unload_every_n_tasks:
                logger.info("Unload threshold reached (%d tasks). Unloading model to clear KV cache...", self.tasks_since_last_unload)
                if hasattr(self.client, "unload_model"):
                    await self.client.unload_model(self.model)
                self.tasks_since_last_unload = 0

    def _valid_review_target(self, name: str, scope: list[str]) -> bool:
        """A reviewer may narrow the approved scope, never extend it."""
        if any(char in name for char in "*?[]\\"):
            return False
        try:
            target, rel = resolve_safe_path(name, self.repo_path)
            return (rel == name and not target.is_dir() and rel not in self.worktrees.frozen_tests
                    and self.worktrees.matches_scope(rel, scope))
        except (SecurityPathError, OSError, RuntimeError):
            return False

    async def _candidate_checks(self) -> tuple[str, GateSuiteResult]:
        """Bind cumulative gate evidence to the checked-out, unchanged integration commit."""
        sha = resolve_git_sha(self.repo_path, self.worktrees.integration_branch)
        if not sha or resolve_git_sha(self.repo_path, "HEAD") != sha or self.worktrees.get_changed_files():
            return sha, GateSuiteResult(passed=False, summary="Candidate is not clean before verification")
        # Run the entire suite, but determine risk from the complete Git diff.
        paths = self.worktrees.candidate_paths(sha)
        result = await self.gate_runner.run_suite(worktree_dir=self.repo_path, modified_files=[])
        if (resolve_git_sha(self.repo_path, self.worktrees.integration_branch) != sha
                or resolve_git_sha(self.repo_path, "HEAD") != sha
                or self.worktrees.get_changed_files()):
            return sha, GateSuiteResult(passed=False, summary="Candidate changed during verification")
        flagged = self.gate_runner.security_scanner.check_high_risk_paths(paths)
        result.high_risk_files = sorted(set(result.high_risk_files).union(flagged))
        result.has_high_risk_changes |= bool(flagged)
        for path, content in self.worktrees.frozen_tests.items():
            file = self.repo_path / path
            if (not file.is_file() or file.resolve() != file
                    or file.read_bytes() != content.encode("utf-8")):
                return sha, GateSuiteResult(passed=False, summary=f"Missing or changed frozen QA test: {path}")
        if getattr(self, "product_review", False):
            from devswarm.product_review import evaluate_product

            self.product_evidence = ""
            browser = result.results.get("e2e")
            if not browser or not browser.passed or not browser.required:
                return sha, GateSuiteResult(passed=False, summary="Product review requires a passing required E2E gate")
            try:
                self.product_evidence = await asyncio.to_thread(
                    evaluate_product, self.repo_path, self.sandbox, self.run_dir / "artifacts", sha
                )
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
                return sha, GateSuiteResult(passed=False, summary=f"Product evaluation failed ({type(exc).__name__})")
        return sha, result

    def _product_brief(self, spec: str) -> str:
        if not getattr(self, "product_review", False):
            return spec
        study = (self.run_dir / "artifacts" / "comparison.md").read_text(encoding="utf-8")
        decisions = [part.splitlines()[0] for part in (
            section.strip() for section in study.split("**Design decision**")[1:] if section.strip()
        )]
        return ("Evaluate the actual workflow against these competitive design decisions. Check presentation, "
                "effort, discoverability and mobile usability. Do not infer visual polish from metrics alone. "
                "Request changes for missing behavior. Screenshots are local only.\n"
                + getattr(self, "product_evidence", "") + "\n" + "\n".join(decisions) + "\n" + spec)

    async def _finalize_run(self) -> int:
        """Evaluate final integration state, run senior reviewer, and generate PR."""
        all_tasks = self.task_queue.get_all_tasks()
        has_failures = any(t.state in (TaskState.FAILED, TaskState.BLOCKED) for t in all_tasks)
        has_needs_human = any(t.state == TaskState.NEEDS_HUMAN for t in all_tasks)

        if has_failures:
            print(f"\n❌ Swarm execution finished with failed tasks.")
            base_sha = self.worktrees.base_commit or resolve_git_sha(self.repo_path, "main")
            cand_sha = resolve_git_sha(self.repo_path, self.worktrees.integration_branch)
            evaluate_run_readiness(
                run_id=self.run_id,
                run_dir=self.run_dir,
                repo_path=self.repo_path,
                base_sha=base_sha,
                candidate_sha=cand_sha,
                integration_branch=self.worktrees.integration_branch,
                gates_passed=False,
                gate_summary="Execution did not complete all tasks",
                high_risk_files=[],
                review_verdict="",
                reviewer_confidence=0.0,
                traceability_ready=False,
                waived_acs=self.waived_acs,
            ).save(self.run_dir)
            self.event_log.emit("run_completed_with_failures", args={"integration_branch": self.worktrees.integration_branch})
            return 1

        if has_needs_human:
            print(f"\n⚠️ Swarm execution finished with tasks awaiting human approval.")
            base_sha = self.worktrees.base_commit or resolve_git_sha(self.repo_path, "main")
            cand_sha = resolve_git_sha(self.repo_path, self.worktrees.integration_branch)
            evaluate_run_readiness(
                run_id=self.run_id,
                run_dir=self.run_dir,
                repo_path=self.repo_path,
                base_sha=base_sha,
                candidate_sha=cand_sha,
                integration_branch=self.worktrees.integration_branch,
                gates_passed=False,
                gate_summary="Tasks paused in needs_human state",
                high_risk_files=[],
                review_verdict="NEEDS_HUMAN",
                reviewer_confidence=0.0,
                traceability_ready=False,
                waived_acs=self.waived_acs,
            ).save(self.run_dir)
            self.event_log.emit("run_needs_human", args={"integration_branch": self.worktrees.integration_branch})
            return 1

        # Run cumulative quality gates FIRST so Peer Reviewer evaluates verified test/lint/security evidence
        candidate_sha, cum_gate_res = await self._candidate_checks()

        # Generate Senior Peer Review (Parallel Finders + Skeptic Verifier) with bounded convergence loop
        rev_prov, rev_model, _, _, _ = self.provider_registry.get_role_binding("reviewer")
        use_cloud_reviewer = "reviewer" in self.enabled_roles and rev_prov.name != "ollama"
        prov = rev_prov if use_cloud_reviewer else (self.client if isinstance(self.client, BaseProvider) else None)
        reviewer = SwarmReviewer(
            client=self.client if not isinstance(self.client, BaseProvider) else None,
            provider=prov,
            repo_path=self.repo_path,
            budget=self.budget,
            event_log=self.event_log,
            reviewer_model=rev_model if use_cloud_reviewer else self.model,
            default_model=self.model,
            num_ctx=self.num_ctx,
            cloud_gateway=self.cloud_gateway,
            run_id=self.run_id,
        )

        spec_path = self.run_dir / "artifacts" / "spec.md"
        spec_summary = spec_path.read_text(encoding="utf-8")[:1500] if spec_path.exists() else ""
        is_mock_run = self.mock_mode or (hasattr(self.client, "__class__") and self.client.__class__.__name__ == "MockLLM")
        max_review_rounds = int(os.getenv("MAX_REVIEW_ROUNDS", 2))

        task_summaries = [t.to_dict() for t in all_tasks]
        review_round = 1
        original_scope = list(dict.fromkeys(ws for task in all_tasks for ws in task.write_scope))
        review_report = await reviewer.review_run(
            goal=self.goal,
            base_commit=self.worktrees.base_commit,
            integration_branch=candidate_sha,
            diff_files=self.worktrees.candidate_paths(candidate_sha) if candidate_sha else [],
            task_summaries=task_summaries,
            current_active_model=self.model,
            gate_result=cum_gate_res,
            spec_summary=self._product_brief(spec_summary),
            multi_agent=not is_mock_run,
            review_round=review_round,
            research_manager=self.research_manager,
        )

        while (
            not is_mock_run
            and (review_report.verdict == "REQUEST_CHANGES" or not cum_gate_res.passed)
            and review_round <= max_review_rounds
        ):
            requested = list(dict.fromkeys(
                f.file for f in review_report.findings
                if f.severity == "important" and f.file and f.file != "unknown"
            ))
            if any(not self._valid_review_target(name, original_scope) for name in requested):
                self.event_log.emit("review_remediation_blocked", args={"round": review_round})
                break
            fix_files = (requested or original_scope)[: self.max_files_per_task]
            if not fix_files:
                break

            issues_text = "\n".join(
                f"- [{f.file}:{f.line}] ({f.severity}) {f.title}: {f.description} | Suggestion: {f.suggestion}"
                for f in review_report.findings
                if f.severity == "important"
            )
            if not issues_text:
                issues_text = "\n".join(f"- {c}" for c in review_report.concerns) or cum_gate_res.feedback_prompt

            remediation_id = f"review_fix_{review_round}"
            print(f"\n🔧 Peer Review requested changes (round {review_round}/{max_review_rounds}). Running remediation [{remediation_id}]...")
            self.event_log.emit("review_remediation_start", task_id=remediation_id, args={"round": review_round, "files": fix_files})

            remediation_task = SwarmTask(
                id=remediation_id,
                title=f"Address peer review findings (Round {review_round})",
                role="backend",
                description=(
                    f"Fix the verified peer-review findings and/or failing cumulative gates without introducing unrelated changes:\n\n"
                    f"{issues_text}\n\n"
                    + (f"Gate Feedback:\n{cum_gate_res.feedback_prompt[:1500]}" if not cum_gate_res.passed else "")
                ),
                acceptance_criteria=["Resolve all important peer-review defects", "Pass all quality gates"],
                write_scope=fix_files,
                minutes_budget=10.0,
            )
            self.task_queue.add_tasks([remediation_task])
            fix_res = await self._execute_single_task(remediation_task)
            if not self.task_queue.is_finished():
                # _try_auto_replan may split a failed remediation task into subtasks; drain them before re-reviewing.
                drain_rc = await self._drain_task_queue()
                if drain_rc != 0:
                    break
            elif not getattr(fix_res, "success", False):
                latest_rem = next(
                    (t for t in self.task_queue.get_all_tasks() if t.id == remediation_task.id),
                    None,
                )
                if latest_rem is None or latest_rem.state in (
                    TaskState.FAILED,
                    TaskState.BLOCKED,
                    TaskState.NEEDS_HUMAN,
                ):
                    break

            all_tasks = self.task_queue.get_all_tasks()
            task_summaries = [t.to_dict() for t in all_tasks]
            candidate_sha, cum_gate_res = await self._candidate_checks()
            review_round += 1
            review_report = await reviewer.review_run(
                goal=self.goal,
                base_commit=self.worktrees.base_commit,
                integration_branch=candidate_sha,
                diff_files=self.worktrees.candidate_paths(candidate_sha) if candidate_sha else [],
                task_summaries=task_summaries,
                current_active_model=self.model,
                gate_result=cum_gate_res,
                spec_summary=self._product_brief(spec_summary),
                multi_agent=True,
                review_round=review_round,
                research_manager=self.research_manager,
            )

        # Collect cloud telemetry and accounting for PR across all active roles
        role_telemetry = []
        seen_roles: set[str] = set()
        if hasattr(self, "cloud_budget") and self.cloud_budget:
            seen_roles.update(self.cloud_budget.spent_usd_by_role.keys())
        seen_roles.update(self._role_token_totals.keys())
        seen_roles.update(t.role for t in all_tasks)
        for r_name in sorted(seen_roles):
            spent = self.cloud_budget.spent_usd_by_role.get(r_name, 0.0) if hasattr(self, "cloud_budget") and self.cloud_budget else 0.0
            tok = self._role_token_totals.get(r_name, {})
            in_tok = tok.get("input_tokens", 0)
            out_tok = tok.get("output_tokens", 0)
            try:
                r_prov, r_mod, _, _, _ = self.provider_registry.get_role_binding(r_name)
                p_name = r_prov.name
                m_name = r_mod
            except Exception:
                p_name = "ollama"
                m_name = self.model
            if spent > 0 or in_tok > 0 or out_tok > 0 or p_name != "ollama":
                role_telemetry.append({
                    "role": r_name,
                    "provider": p_name,
                    "model": m_name,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cost_usd": spent,
                })

        cloud_accounting = None
        if hasattr(self, "cloud_budget") and self.cloud_budget:
            cloud_accounting = {
                "spent_usd_total": self.cloud_budget.spent_usd_total,
                "content_classes": ["goal", "spec", "architecture", "test_files", "gate_logs"],
                "bytes_sent": getattr(self.outbound_filter, "total_bytes_sent", 0) if hasattr(self, "outbound_filter") else 0,
            }

        # Update TraceabilityMatrix from cumulative test execution
        trace_md = ""
        unresolved_issues: list[str] = []
        traceability_ready = True
        acceptance_summary: dict[str, int] = {}
        if hasattr(self, "traceability") and self.traceability:
            test_gate = cum_gate_res.results.get("test")
            test_out = (test_gate.stdout + "\n" + test_gate.stderr) if test_gate else ""
            test_rc = test_gate.exit_code if test_gate else (0 if cum_gate_res.passed else 1)
            e2e_gate = cum_gate_res.results.get("e2e")
            e2e_out = e2e_gate.stdout + "\n" + e2e_gate.stderr if e2e_gate else ""
            self.traceability.update_test_results(
                test_out, test_rc, e2e_output=e2e_out, e2e_passed=e2e_gate is not None and e2e_gate.passed
            )
            traceability_ready, unresolved_issues = self.traceability.is_review_ready()
            acceptance_summary = self.traceability.summary_counts()
            if not traceability_ready and unresolved_issues:
                self.event_log.emit("traceability_incomplete", args={"unresolved": unresolved_issues})
            trace_md = self.traceability.render_matrix_markdown()

        # Verify research citations from architecture.md via SourceVerifier
        sources_cited: list[dict[str, str]] = []
        arch_md_path = self.run_dir / "artifacts" / "architecture.md"
        if arch_md_path.exists():
            docs_idx = self.research_manager.docs_index if getattr(self, "research_manager", None) else None
            verifier = SourceVerifier(docs_index=docs_idx)
            verifications = verifier.verify_all(arch_md_path.read_text(encoding="utf-8", errors="ignore"))
            sources_cited = [
                {"title": v.title, "url": v.url, "status": v.status}
                for v in verifications
            ]

        base_sha = self.worktrees.base_commit or resolve_git_sha(self.repo_path, "main")
        readiness = evaluate_run_readiness(
            run_id=self.run_id,
            run_dir=self.run_dir,
            repo_path=self.repo_path,
            base_sha=base_sha,
            candidate_sha=candidate_sha,
            integration_branch=self.worktrees.integration_branch,
            gates_passed=cum_gate_res.passed,
            gate_summary=cum_gate_res.summary,
            high_risk_files=cum_gate_res.high_risk_files,
            review_verdict=review_report.verdict,
            reviewer_confidence=review_report.confidence_score,
            traceability_ready=traceability_ready,
            acceptance_summary=acceptance_summary,
            unresolved_issues=unresolved_issues,
            waived_acs=self.waived_acs,
            expected_policy_version=compute_policy_version(),
        )
        readiness.save(self.run_dir)

        pr_file = PRGenerator.generate(
            run_id=self.run_id,
            goal=self.goal,
            repo_path=self.repo_path,
            base_commit=self.worktrees.base_commit,
            integration_branch=self.worktrees.integration_branch,
            tasks=task_summaries,
            gate_result=cum_gate_res,
            review_report=review_report,
            budget_summary=self.budget.summary(),
            output_dir=self.run_dir,
            traceability_markdown=trace_md,
            role_telemetry=role_telemetry,
            sources_cited=sources_cited or None,
            cloud_accounting=cloud_accounting,
            unresolved_issues=unresolved_issues or None,
            readiness_record=readiness,
        )

        print(f"\n📋 Run finalized: Integration branch {self.worktrees.integration_branch} ({candidate_sha[:12] if candidate_sha else 'unknown'})")
        print(f"✨ Pull Request generated: {pr_file}")
        print(f"   Readiness State : {readiness.state} (Risk Tier: {readiness.risk_tier})")
        print(f"   {'Scripted mock reviewer' if is_mock_run else 'Reviewer'} Verdict: {review_report.verdict} (Confidence: {review_report.confidence_score * 100:.0f}%)")
        if readiness.blockers:
            for blk in readiness.blockers:
                print(f"   ⛔ Blocker: {blk}")

        self.event_log.emit(
            "run_complete",
            args={
                "integration_branch": self.worktrees.integration_branch,
                "candidate_sha": candidate_sha,
                "base_sha": base_sha,
                "readiness_state": readiness.state,
                "pr_path": str(pr_file),
                "reviewer_verdict": review_report.verdict,
            },
        )
        if readiness.state == "blocked":
            print(f"\n⛔ Merge BLOCKED until blockers are resolved.")
            return 1
        print(f"Inspect the handoff with devswarm finalize {self.run_id}")
        print("Only to authorize a separate merge after review:")
        print(f"   devswarm approve {self.run_id}" + (" --accept-risk" if readiness.state == "verified" else ""))
        return 0

    async def _execute_task_work(
        self,
        task: SwarmTask,
        session: Any,
        additional_instructions: str = "",
    ) -> TaskExecutionResult:
        """Execute specialist agent tool loop inside the task worktree."""
        logger.info("Executing specialist agent loop for task %s (Role: %s) in %s", task.id, task.role, session.worktree_path)
        try:
            role_spec = self.role_registry.get_role(task.role)
        except KeyError:
            logger.warning("Role '%s' not explicitly configured; using default RoleSpec", task.role)
            role_spec = RoleSpec(name=task.role, enabled=True)

        is_mock = self.mock_mode or (hasattr(self.client, "__class__") and self.client.__class__.__name__ == "MockLLM")

        desc = task.description
        if (
            not is_mock
            and not additional_instructions
            and getattr(self, "research_manager", None) is not None
            and role_spec.search_enabled
            and task.role in ("frontend", "backend", "security", "devops")
        ):
            try:
                topic = f"{task.title} {self.goal[:90]}".strip()
                role_research = await self.research_manager.search_for_role(task.role, topic, k=3)
                if role_research:
                    desc = f"{desc}\n\nRole Research Findings (Perplexity - {task.role}):\n{role_research[:1200]}"
            except Exception as exc:
                logger.debug("Automatic role research skipped for %s (%s): %s", task.id, task.role, exc)

        mem_summary = self.memory.get_summary(max_chars=1200) if hasattr(self, "memory") and self.memory else ""
        if mem_summary:
            desc = f"{desc}\n\n{mem_summary}"
        if additional_instructions:
            desc = f"{desc}\n\nREPAIR INSTRUCTIONS (Quality Gate Failures):\n{additional_instructions}"

        task_model = self.model
        task_client = self.client
        if not is_mock:
            task_client, task_model, _, _, _ = self.provider_registry.get_role_binding(task.role)

        res = await run_agent_loop(
            task_id=task.id,
            task_title=task.title,
            task_description=desc,
            role_spec=role_spec,
            write_scope=task.write_scope,
            acceptance_criteria=task.acceptance_criteria,
            worktree_dir=session.worktree_path,
            client=task_client,
            sandbox=self.sandbox,
            budget=self.budget,
            kill_switch=self.kill_switch,
            event_log=self.event_log,
            model=task_model,
            num_ctx=self.num_ctx,
            num_predict=max(self.num_predict, getattr(role_spec, "max_tokens", 0) or self.num_predict),
            max_files=self.max_files_per_task,
            throughput_guard=self.throughput_guard,
            research_manager=self.research_manager,
            cloud_gateway=self.cloud_gateway,
        )

        # Record role token telemetry (cloud spend already committed by CloudGateway)
        totals = self._role_token_totals.setdefault(task.role, {"input_tokens": 0, "output_tokens": 0})
        totals["input_tokens"] += res.total_input_tokens
        totals["output_tokens"] += res.total_output_tokens

        return res

    @staticmethod
    def _normalize_test_path(path: str) -> str:
        return path.strip().replace("\\", "/").lstrip("./")

    def _collect_deferred_test_targets(
        self, task: SwarmTask, worktree_path: Path
    ) -> tuple[list[SwarmTask], list[SwarmTask], set[str]]:
        """Collect all tasks, blocking peer tasks, and test targets owned by unfinished or unmerged siblings."""
        all_tasks = self.task_queue.get_all_tasks()
        other_unfinished = [
            t for t in all_tasks
            if t.id != task.id
            and t.role != "tester"
            and t.state in (
                TaskState.PENDING,
                TaskState.READY,
                TaskState.RUNNING,
                TaskState.FAILED,
                TaskState.BLOCKED,
            )
        ]
        deferred_sources = list(other_unfinished)
        if (worktree_path / ".git").exists():
            for t in all_tasks:
                if t.id == task.id or t.role == "tester" or t.state != TaskState.DONE:
                    continue
                sha = t.merge_sha or t.commit_sha
                if not sha:
                    continue
                res = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
                    cwd=str(worktree_path),
                    capture_output=True,
                )
                if res.returncode == 1:
                    deferred_sources.append(t)

        deferred_tests = {
            self._normalize_test_path(tf)
            for t in deferred_sources
            for tf in (t.test_scope or [])
            if tf.strip()
        }
        return all_tasks, deferred_sources, deferred_tests

    def _resolve_task_test_scope(self, task: SwarmTask, worktree_path: Path) -> list[str] | None:
        """Resolve valid gate test targets for a task without crashing on unwritable missing test files."""
        writable = set(task.write_scope)
        writable_norm = {self._normalize_test_path(w) for w in writable}
        if task.test_scope:
            valid = [
                t for t in task.test_scope
                if (worktree_path / t).exists() or t in writable
            ]
            if valid:
                if task.role != "tester":
                    _, _, deferred_tests = self._collect_deferred_test_targets(task, worktree_path)
                    if deferred_tests:
                        return [
                            t for t in valid
                            if self._normalize_test_path(t) in writable_norm
                            or self._normalize_test_path(t) not in deferred_tests
                        ]
                return valid

        writable_tests = [w for w in task.write_scope if w.startswith("tests/")]
        if writable_tests:
            return writable_tests

        return self._infer_task_test_scope(task, worktree_path)

    def _infer_task_test_scope(self, task: SwarmTask, worktree_path: Path) -> list[str] | None:
        """Infer targeted test files for an intermediate task without running unfinished tasks' tests."""
        if task.role == "tester":
            return None
        all_tasks, deferred_sources, deferred_tests = self._collect_deferred_test_targets(task, worktree_path)
        if not deferred_sources:
            return None

        tests_dir = worktree_path / "tests"
        if not tests_dir.is_dir():
            return None

        all_test_files = sorted(
            str(p.relative_to(worktree_path))
            for p in tests_dir.glob("test_*.py")
        )
        if not all_test_files:
            return None
        own_stems = {
            Path(w).stem.lower()
            for w in task.write_scope
            if not w.startswith("tests/")
        }
        own_dirs = {
            Path(w).parts[0].lower()
            for w in task.write_scope
            if len(Path(w).parts) > 1 and not w.startswith("tests/")
        }
        tokens = own_stems | own_dirs
        matched = [
            tf for tf in all_test_files
            if tf not in deferred_tests
            and any(tok and tok in Path(tf).stem.lower() for tok in tokens)
        ]
        upstream_done_tests = [
            norm_tf
            for t in all_tasks
            if t.id != task.id and t.state == TaskState.DONE
            for tf in (t.test_scope or [])
            if tf.strip()
            and (norm_tf := self._normalize_test_path(tf)) not in deferred_tests
            and (worktree_path / norm_tf).exists()
        ]
        combined = sorted(set(matched + upstream_done_tests))
        if combined:
            return combined
        ready_tests = [tf for tf in all_test_files if tf not in deferred_tests]
        if ready_tests:
            return ready_tests
        # If every existing test belongs to unfinished tasks, return [] to skip intermediate pytest
        return [] if deferred_tests else None

    def _list_tracked_test_files(self) -> list[str]:
        """List tracked test files already present in repo_path at run start."""
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo_path), "ls-files"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                return []
            test_files: list[str] = []
            for raw in proc.stdout.splitlines():
                rel = raw.strip()
                if not rel:
                    continue
                name = Path(rel).name
                if rel.startswith("tests/") or name.startswith("test_") or name.endswith("_test.py"):
                    test_files.append(rel)
            return test_files
        except Exception:
            return []

    async def _try_auto_replan(self, failed_task: SwarmTask, failure_reason: str) -> bool:
        """Attempt once to dynamically split a failed task into two smaller subtasks."""
        self.kill_switch.check()
        if self.mock_mode or "_part" in failed_task.id:
            return False
        if failed_task.id.startswith("review_fix_") and "Quality gates failed" in failure_reason:
            logger.info(
                "Skipping auto-replan for remediation task %s after exhausting gate repair attempts.",
                failed_task.id,
            )
            return False
        if not isinstance(self.client, BaseProvider):
            return False

        prompt = (
            f"Task '{failed_task.id}' ({failed_task.title}) failed with: {failure_reason}\n"
            f"Required stack and original task constraints: {failed_task.description[:4800]}\n"
            f"Write scope: {failed_task.write_scope}\n"
            f"Test scope: {failed_task.test_scope}\n\n"
            "Split this into 2 smaller, focused sequential subtasks so each fits easily within turn limits.\n"
            "Preserve the approved architecture. Do not change frameworks or add dependencies.\n"
            "CONSTRAINTS:\n"
            "1. Both subtasks are strictly confined to Write scope above — NEVER invent or require editing files outside Write scope.\n"
            "2. Never tell Subtask 1 'do not create <file>' if <file> is the only file in Write scope / Test scope; instead, have Subtask 1 create the initial working core in that file and Subtask 2 extend it.\n"
            'Return ONLY JSON: {"subtasks": [{"title": "...", "description": "..."}, {"title": "...", "description": "..."}]}'
        )
        try:
            resp = await self.cloud_gateway.chat(
                provider=self.client,
                model=self.model,
                messages=[
                    ChatMessage(role="system", content="You are a technical lead splitting a failed coding task into 2 smaller subtasks. Output valid JSON only."),
                    ChatMessage(role="user", content=prompt),
                ],
                role="orchestrator",
                content_classes=["goal", "gate_logs"],
                run_id=self.run_id,
                temperature=0.1,
                max_tokens=1500,
            )
            data = resp.parsed_json()
            items = data.get("subtasks", [])
            if not isinstance(items, list) or len(items) < 2:
                return False

            sub1_desc = str(items[0].get("description", failed_task.description))
            sub1_desc_lower = sub1_desc.lower()
            missing_tests = [
                t for t in failed_task.test_scope
                if not (self.repo_path / t).exists()
                and (
                    t not in failed_task.write_scope
                    or f"not create {t}".lower() in sub1_desc_lower
                    or f"not add {t}".lower() in sub1_desc_lower
                    or "do not create tests/" in sub1_desc_lower
                    or "do not add tests yet" in sub1_desc_lower
                )
            ]
            sub1_write_scope = [w for w in failed_task.write_scope if w not in missing_tests]
            sub1_test_scope = [t for t in failed_task.test_scope if t not in missing_tests]
            sub2_write_scope = list(dict.fromkeys(list(failed_task.write_scope) + missing_tests))

            sub1 = SwarmTask(
                id=f"{failed_task.id}_part1",
                title=str(items[0].get("title", f"{failed_task.title} (Part 1)"))[:120],
                role=failed_task.role,
                description=sub1_desc,
                acceptance_criteria=failed_task.acceptance_criteria,
                depends_on=list(failed_task.depends_on),
                write_scope=sub1_write_scope,
                read_scope=list(failed_task.read_scope),
                test_scope=sub1_test_scope,
                risk_level=failed_task.risk_level,
                minutes_budget=failed_task.minutes_budget,
            )
            sub2 = SwarmTask(
                id=f"{failed_task.id}_part2",
                title=str(items[1].get("title", f"{failed_task.title} (Part 2)"))[:120],
                role=failed_task.role,
                description=str(items[1].get("description", failed_task.description)),
                acceptance_criteria=failed_task.acceptance_criteria,
                depends_on=[sub1.id],
                write_scope=sub2_write_scope,
                read_scope=list(failed_task.read_scope),
                test_scope=list(failed_task.test_scope),
                risk_level=failed_task.risk_level,
                minutes_budget=failed_task.minutes_budget,
            )
            self.task_queue.insert_subtasks(failed_task.id, [sub1, sub2])
            self.event_log.emit(
                "task_replanned",
                task_id=failed_task.id,
                role=failed_task.role,
                args={"subtasks": [sub1.id, sub2.id], "reason": failure_reason[:200]},
            )
            print(f"🔄 Auto-replanned [{failed_task.id}] into smaller subtasks: [{sub1.id}, {sub2.id}]")
            return True
        except Exception as exc:
            logger.debug("Auto-replan skipped for %s: %s", failed_task.id, exc)
            return False

    def approve_task(self, task_id: str, actor: str = "", notes: str = "") -> str:
        """
        Approve a NEEDS_HUMAN task (merging its committed task branch if present and unblocking dependents).
        """
        task = self.task_queue.get_task(task_id)
        if not task:
            raise OrchestratorError(f"Task '{task_id}' not found in run '{self.run_id}'.")
        if task.state != TaskState.NEEDS_HUMAN:
            raise OrchestratorError(
                f"Task '{task_id}' is in state '{task.state.value}', expected 'needs_human'."
            )

        task_branch = f"swarm-task/{self.run_id}/{task_id}"
        if not task.commit_sha or resolve_git_sha(self.repo_path, task_branch) != task.commit_sha:
            raise OrchestratorError("Missing or stale task checkpoint. Re-verify before approval.")
        self.worktrees.setup_integration_branch()
        merge_sha = self.worktrees.merge_task_branch(task_id)
        self.task_queue.record_checkpoint(task_id, merge_sha=merge_sha)

        self.task_queue.set_state(
            task_id,
            TaskState.DONE,
            result_summary=f"{task.result_summary} | Approved by {actor or 'operator'}: {notes or 'risk accepted'}".strip(" |"),
        )
        self.event_log.emit(
            "task_approved",
            task_id=task_id,
            role=task.role,
            args={"actor": actor or "operator", "notes": notes, "merge_sha": merge_sha},
        )
        print(f"✅ Task [{task_id}] approved by {actor or 'operator'} and merged into {self.worktrees.integration_branch}")
        return merge_sha

    def get_status(self) -> dict[str, Any]:
        """Return formatted status dictionary of the current or resumed run."""
        tasks = self.task_queue.get_all_tasks()
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "model": self.model,
            "tasks": [t.to_dict() for t in tasks],
            "total_tasks": len(tasks),
            "done_tasks": sum(1 for t in tasks if t.state == TaskState.DONE),
            "failed_tasks": sum(1 for t in tasks if t.state == TaskState.FAILED),
            "budget": self.budget.summary(),
        }

    def print_status_table(self) -> None:
        """Print a human-readable table of task states."""
        status = self.get_status()
        print(f"\n📊 Swarm Run Status: {status['run_id']}")
        print(f"Goal: {status['goal']}")
        print(f"Model: {status['model']}")
        print("\n| Task ID | Role | State | Retries | Title |")
        print("|---|---|---|:---:|---|")
        for t in status["tasks"]:
            badge = f"`{t['state']}`"
            print(f"| {t['id']} | {t['role']} | {badge} | {t['retry_count']}/{t['max_retries']} | {t['title']} |")
        print()

    async def run_qa_post_pass(
        self,
        qa_provider: BaseProvider | None = None,
        model: str = "",
    ) -> QATestSuite | None:
        """
        QA reviews implementation vs specification and optionally appends edge-case tests to tests/.
        """
        if not qa_provider:
            return None

        spec_file = self.run_dir / "artifacts" / "spec.md"
        spec_text = spec_file.read_text(encoding="utf-8") if spec_file.exists() else self.goal
        repo_map = generate_repo_map(self.repo_path, max_chars=4000)

        system_prompt = (
            "You are the QA Engineer performing a post-implementation edge-case test pass. "
            "Review the codebase against the specification. "
            "Identify missing edge cases, boundary conditions, and error-handling scenarios. "
            "Generate supplementary test cases strictly in the tests/ directory.\n"
            "RULES:\n"
            "1. Output MUST be valid JSON matching the QATestSuite schema.\n"
            "2. Modify ONLY files within tests/ (never implementation code).\n"
            "3. Tests must be valid Python/pytest code.\n"
        )

        user_content = (
            f"Specification:\n{spec_text}\n\n"
            f"Current Repository:\n{repo_map}\n\n"
            "Generate supplementary edge-case tests."
        )

        schema = QATestSuite.model_json_schema()
        resp = await self.cloud_gateway.chat(
            provider=qa_provider,
            model=model or "claude-3-5-haiku",
            messages=[
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ],
            role="qa",
            content_classes=["goal", "spec", "architecture", "test_files"],
            run_id=self.run_id,
            response_format=schema,
            max_tokens=4096,
        )

        try:
            qa_suite = QATestSuite.model_validate(resp.parsed_json())
            for tf in qa_suite.test_files:
                p = self.repo_path / tf.path
                p.parent.mkdir(parents=True, exist_ok=True)
                if p.exists():
                    existing = p.read_text(encoding="utf-8")
                    if tf.content.strip() not in existing:
                        p.write_text(existing + "\n\n" + tf.content.strip() + "\n", encoding="utf-8")
                else:
                    p.write_text(tf.content, encoding="utf-8")

            gate_res = await self.gate_runner.run_suite(
                worktree_dir=self.repo_path,
                modified_files=[tf.path for tf in qa_suite.test_files],
                include_e2e=False,
            )
            self.event_log.emit(
                "qa_post_pass_complete",
                args={"passed": gate_res.passed, "summary": gate_res.summary},
            )
            return qa_suite
        except Exception as exc:
            logger.warning("QA post-pass failed: %s", exc)
            return None
