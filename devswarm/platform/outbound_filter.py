"""
devswarm.platform.outbound_filter — Single security gatekeeper for all outbound cloud calls.

Enforces:
  1. Explicit first-call cloud acknowledgment (.swarm/cloud_ack.json).
  2. Role-based content class allowlists.
  3. Hard deny list against sensitive files (.env, keys, certs, .git, .swarm).
  4. Automatic redaction of API keys, tokens, and private secrets.
  5. Maximum payload byte size caps.
  6. Append-only outbound audit logging (.swarm/runs/<run_id>/outbound_audit.jsonl).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from devswarm.platform.config_loader import resolve_config_path
from devswarm.providers.base import ChatMessage

logger = logging.getLogger(__name__)

DEFAULT_POLICY_PATH = Path("config/policy.yaml")
DEFAULT_SWARM_DIR = Path(".swarm")


class SecurityPolicyViolationError(Exception):
    """Raised when an outbound payload violates security policy."""


class CloudConfirmationRequiredError(SecurityPolicyViolationError):
    """Raised when the user has not confirmed cloud usage for the repository."""


class PayloadSizeExceededError(SecurityPolicyViolationError):
    """Raised when payload exceeds max_payload_bytes."""


class OfflineModeActiveError(Exception):
    """Raised when cloud calls are attempted while --offline is active."""


class OutboundFilter:
    """Security filter through which every cloud LLM request must pass."""

    def __init__(
        self,
        policy_path: Path | str = DEFAULT_POLICY_PATH,
        swarm_dir: Path | str = DEFAULT_SWARM_DIR,
        offline: bool = False,
        cloud_sees_code: bool = False,
        log_payloads: bool = False,
        confirmation_callback: Callable[[str, str, str, list[str]], bool] | None = None,
    ) -> None:
        self.policy_path = resolve_config_path(policy_path)
        self.swarm_dir = Path(swarm_dir)
        self.offline = offline
        self.cloud_sees_code = cloud_sees_code
        self.log_payloads = log_payloads
        self.confirmation_callback = confirmation_callback

        self.max_payload_bytes = 65536
        self.hard_deny_patterns: list[str] = []
        self.allowed_classes_by_role: dict[str, list[str]] = {}
        self.redaction_regexes: list[re.Pattern[str]] = []
        self.total_bytes_sent: int = 0

        self._load_policy()

    def _load_policy(self) -> None:
        if not self.policy_path.exists():
            return

        try:
            data = yaml.safe_load(self.policy_path.read_text(encoding="utf-8")) or {}
            cp = data.get("cloud_data_policy", {})
            self.max_payload_bytes = int(cp.get("max_payload_bytes", 65536))
            self.hard_deny_patterns = list(cp.get("hard_deny_patterns", []))
            self.allowed_classes_by_role = cp.get("allowed_content_classes_per_role", {})

            raw_redactions = cp.get("redaction_patterns", [])
            self.redaction_regexes = []
            for pat in raw_redactions:
                try:
                    self.redaction_regexes.append(re.compile(pat))
                except re.error as err:
                    logger.warning("Invalid regex in policy redaction patterns: %s (%s)", pat, err)
        except Exception as exc:
            logger.warning("Failed loading cloud policy from %s: %s", self.policy_path, exc)

    def check_cloud_acknowledgment(self, provider: str, model: str, role: str, content_classes: list[str]) -> bool:
        """Verify that human confirmed cloud calls for this repo, or request it."""
        ack_file = self.swarm_dir / "cloud_ack.json"
        if ack_file.exists():
            return True

        if self.confirmation_callback:
            approved = self.confirmation_callback(provider, model, role, content_classes)
            if approved:
                self.record_acknowledgment(provider, model)
                return True

        raise CloudConfirmationRequiredError(
            f"Explicit confirmation required before first cloud call to [{provider} ({model})].\n"
            f"Role: {role}, Content Classes: {content_classes}.\n"
            f"Run with human approval or create {ack_file}."
        )

    def record_acknowledgment(self, provider: str = "", model: str = "") -> None:
        """Save human acknowledgment to .swarm/cloud_ack.json."""
        self.swarm_dir.mkdir(parents=True, exist_ok=True)
        ack_file = self.swarm_dir / "cloud_ack.json"
        data = {
            "acknowledged_at": datetime.now(timezone.utc).isoformat(),
            "first_provider": provider,
            "first_model": model,
            "confirmed": True,
        }
        ack_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def filter_and_validate(
        self,
        role: str,
        provider: str,
        model: str,
        messages: list[ChatMessage],
        content_classes: list[str],
        file_names: list[str] | None = None,
        run_id: str = "",
    ) -> list[ChatMessage]:
        """Validate, redact, and audit an outbound cloud call."""
        # Local Ollama bypasses cloud outbound filter
        if provider.lower() == "ollama":
            return messages

        # 1. Offline check for any cloud provider
        if self.offline:
            raise OfflineModeActiveError(
                f"Cloud call blocked: --offline flag is active. Role '{role}' cannot call provider '{provider}'."
            )

        # 2. Human acknowledgment check
        self.check_cloud_acknowledgment(provider, model, role, content_classes)

        # 3. Deny list check on file names
        checked_files = file_names or []
        for fn in checked_files:
            for pat in self.hard_deny_patterns:
                if fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(os.path.basename(fn), pat):
                    raise SecurityPolicyViolationError(
                        f"Outbound payload contains forbidden file '{fn}' matching deny pattern '{pat}'"
                    )

        # 4. Content class validation per role
        role_allowed = self.allowed_classes_by_role.get(role, [])
        if "*" not in role_allowed:
            for cls in content_classes:
                if cls in ("diffs", "source_code") and not self.cloud_sees_code:
                    raise SecurityPolicyViolationError(
                        f"Role '{role}' attempted to send '{cls}' to cloud without --cloud-sees-code flag."
                    )
                if cls not in role_allowed:
                    raise SecurityPolicyViolationError(
                        f"Content class '{cls}' not permitted for cloud role '{role}' (allowed: {role_allowed})"
                    )

        # 5. Redaction and serialization
        redacted_messages: list[ChatMessage] = []
        total_bytes = 0
        sensitive_env_values = [
            v
            for k, v in os.environ.items()
            if v
            and len(v) >= 8
            and (
                k in (
                    "ANTHROPIC_API_KEY",
                    "OPENAI_API_KEY",
                    "DEEPSEEK_API_KEY",
                    "GEMINI_API_KEY",
                    "PERPLEXITY_API_KEY",
                    "BRAVE_SEARCH_API_KEY",
                    "BRAVE_API_KEY",
                    "SILICONFLOW_API_KEY",
                    "OPENROUTER_API_KEY",
                    "DEVSWARM_DASHBOARD_TOKEN",
                )
                or k.upper().endswith(("_API_KEY", "_SECRET", "_TOKEN", "_PRIVATE_KEY"))
            )
        ]

        for msg in messages:
            content = msg.content
            # Redact known sensitive patterns
            for regex in self.redaction_regexes:
                content = regex.sub("[REDACTED_SECRET]", content)

            # Redact any env var secrets/API keys currently loaded
            for val in sensitive_env_values:
                content = content.replace(val, "[REDACTED_API_KEY]")

            total_bytes += len(content.encode("utf-8"))
            redacted_messages.append(
                ChatMessage(
                    role=msg.role,
                    content=content,
                    tool_calls=msg.tool_calls,
                    tool_call_id=msg.tool_call_id,
                    name=msg.name,
                )
            )

        # 6. Size cap check
        if total_bytes > self.max_payload_bytes:
            raise PayloadSizeExceededError(
                f"Outbound payload size ({total_bytes} bytes) exceeds maximum permitted limit ({self.max_payload_bytes} bytes)."
            )

        self.total_bytes_sent += total_bytes

        # 7. Audit log
        self._write_audit_log(
            run_id=run_id,
            provider=provider,
            model=model,
            role=role,
            bytes_count=total_bytes,
            content_classes=content_classes,
            file_names=checked_files,
            messages=redacted_messages,
        )

        return redacted_messages

    def _write_audit_log(
        self,
        run_id: str,
        provider: str,
        model: str,
        role: str,
        bytes_count: int,
        content_classes: list[str],
        file_names: list[str],
        messages: list[ChatMessage],
    ) -> None:
        """Append record to outbound_audit.jsonl."""
        audit_dir = (self.swarm_dir / "runs" / run_id) if run_id else self.swarm_dir
        audit_dir.mkdir(parents=True, exist_ok=True)
        audit_file = audit_dir / "outbound_audit.jsonl"

        # Compute payload hash
        full_text = "\n".join(m.content for m in messages)
        payload_hash = hashlib.sha256(full_text.encode("utf-8")).hexdigest()

        entry: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "provider": provider,
            "model": model,
            "role": role,
            "bytes": bytes_count,
            "content_classes": content_classes,
            "file_names": file_names,
            "payload_hash": payload_hash,
        }

        if self.log_payloads:
            entry["payload"] = [m.to_dict() for m in messages]

        with audit_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


class CloudGateway:
    """
    Single mandatory gateway for ALL BaseProvider.chat() calls.

    Enforces OutboundFilter (offline blocking, acknowledgment, hard deny list,
    content class allowlist, secret redaction, payload cap, audit log) and
    pre-dispatch CloudBudgetTracker.reserve() / post-call commit() / release().
    """

    def __init__(
        self,
        outbound_filter: OutboundFilter,
        budget_tracker: Any = None,
        run_id: str = "",
        mock_mode: bool = False,
    ) -> None:
        self.outbound_filter = outbound_filter
        self.budget_tracker = budget_tracker
        self.run_id = run_id
        self.mock_mode = mock_mode

    def _is_bypassed_provider(self, provider: Any) -> bool:
        prov_name = str(getattr(provider, "name", "") or "").lower()
        if prov_name == "ollama":
            return True
        if self.mock_mode and provider.__class__.__name__ in ("MockLLM", "MockProvider"):
            return True
        if prov_name == "mock":
            return True
        return False

    async def chat(
        self,
        *,
        provider: Any,
        model: str,
        messages: list[ChatMessage],
        role: str,
        content_classes: list[str],
        file_names: list[str] | None = None,
        run_id: str | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[Any] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> Any:
        """Validate, budget-reserve, invoke provider.chat, and commit actual spend."""
        effective_run_id = run_id if run_id is not None else self.run_id
        prov_name = str(getattr(provider, "name", "") or provider.__class__.__name__.lower())

        if self._is_bypassed_provider(provider):
            return await provider.chat(
                model=model,
                messages=messages,
                tools=tools,
                response_format=response_format,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        safe_messages = self.outbound_filter.filter_and_validate(
            role=role,
            provider=prov_name,
            model=model,
            messages=messages,
            content_classes=content_classes,
            file_names=file_names,
            run_id=effective_run_id,
        )

        res_id: str | None = None
        if self.budget_tracker is not None:
            est_in_tokens = max(16, sum(len(m.content) for m in safe_messages) // 3)
            est_cost = self.budget_tracker.estimate_cost(model, est_in_tokens, max_tokens=max_tokens)
            res_id = self.budget_tracker.reserve(
                role=role,
                provider=prov_name,
                model=model,
                estimated_cost=est_cost,
            )

        try:
            resp = await provider.chat(
                model=model,
                messages=safe_messages,
                tools=tools,
                response_format=response_format,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except Exception:
            if res_id and self.budget_tracker is not None:
                self.budget_tracker.release(res_id)
            raise

        if res_id and self.budget_tracker is not None:
            usage = getattr(resp, "usage", None)
            in_tok = int(getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "output_tokens", 0) or 0)
            pricing = self.budget_tracker.get_pricing(model)
            actual_cost = pricing.calculate_cost(in_tok, out_tok)
            self.budget_tracker.commit(res_id, actual_cost)

        return resp
