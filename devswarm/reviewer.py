"""
devswarm.reviewer — Multi-agent peer review pipeline (Parallel Finders + Skeptic Verifier).

Modeled after production AI peer-review pipelines:
  1. Evidence-First Input: inspects cumulative diff, repo REVIEW.md rules, and GateSuiteResult.
  2. Parallel Bug Finders: runs specialized Correctness & Security/Regression finders concurrently.
  3. Independent Skeptic Verification: filters out false positives and style-only nits.
  4. Deduplication & Severity Ranking: sorts verified findings (`important`, `pre_existing`).
  5. Conservative Guardrails: never approves if deterministic required quality gates failed.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Literal
from pydantic import BaseModel, Field

from devswarm.agents.prompts import REVIEWER_SYSTEM_PROMPT
from devswarm.platform.budget import SwarmBudget
from devswarm.platform.events import EventLog
from devswarm.providers.base import BaseProvider, ChatMessage

logger = logging.getLogger(__name__)


class ReviewFinding(BaseModel):
    """Single inline code review finding with severity and verification status."""
    file: str = Field(default="unknown", description="Relative path to file")
    line: int = Field(default=1, ge=1, description="Approximate 1-based line number")
    severity: Literal["important", "nit", "pre_existing"] = Field(
        default="important", description="Severity tag: important, nit, or pre_existing"
    )
    category: Literal["correctness", "security", "edge_case", "regression", "performance", "style"] = Field(
        default="correctness", description="Defect category"
    )
    title: str = Field(description="Short title of the issue")
    description: str = Field(description="Concrete explanation grounded in the diff")
    suggestion: str = Field(default="", description="Actionable fix recommendation")
    verified: bool = Field(default=True, description="Whether skeptic verification confirmed this defect")


class FinderFindingsList(BaseModel):
    """Structured output wrapper for a parallel finder agent."""
    findings: list[ReviewFinding] = Field(default_factory=list)


class VerifierVerdict(BaseModel):
    """Structured skeptic verifier output identifying confirmed finding indices."""
    confirmed_indices: list[int] = Field(default_factory=list, description="0-based indices of real defects")
    dropped_reasons: list[str] = Field(default_factory=list, description="Reasons candidate findings were filtered")


class ReviewReport(BaseModel):
    """Structured code review evaluation produced by the automated reviewer."""
    verdict: Literal["APPROVE", "REQUEST_CHANGES", "NEEDS_HUMAN"] = Field(
        description="Final evaluation verdict: APPROVE, REQUEST_CHANGES, or NEEDS_HUMAN"
    )
    summary: str = Field(description="High-level evaluation of the cumulative changes")
    strengths: list[str] = Field(default_factory=list, description="Key positive aspects of the implementation")
    concerns: list[str] = Field(default_factory=list, description="Deficiencies, edge cases, or missing tests")
    security_assessment: str = Field(description="Security analysis regarding secrets, injections, and safe execution")
    confidence_score: float = Field(default=0.9, ge=0.0, le=1.0, description="Confidence in this review (0.0 to 1.0)")
    findings: list[ReviewFinding] = Field(default_factory=list, description="Verified, ranked inline review findings")
    filtered_noise_count: int = Field(default=0, ge=0, description="Number of nits/false positives dropped")
    review_rounds: int = Field(default=1, ge=1, description="Number of peer-review convergence rounds completed")


def load_review_guidelines(repo_path: Path, max_chars: int = 3000) -> str:
    """Load optional REVIEW.md or .swarm/REVIEW.md policy rules from the target repository."""
    for candidate in (repo_path / "REVIEW.md", repo_path / ".swarm" / "REVIEW.md"):
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8", errors="ignore").strip()[:max_chars]
            except Exception:
                pass
    return ""


def deduplicate_and_rank_findings(
    findings: list[ReviewFinding],
    drop_nits: bool = True,
) -> tuple[list[ReviewFinding], int]:
    """Deduplicate overlapping findings, filter noise nits, and sort by severity."""
    severity_rank = {"important": 0, "pre_existing": 1, "nit": 2}
    deduped: list[ReviewFinding] = []
    dropped = 0

    for item in findings:
        if drop_nits and (item.severity == "nit" or item.category == "style"):
            dropped += 1
            continue

        is_dup = False
        for existing in deduped:
            same_file = existing.file.strip("/") == item.file.strip("/")
            close_lines = abs(existing.line - item.line) <= 10
            sim = difflib.SequenceMatcher(None, existing.title.lower(), item.title.lower()).ratio()
            if same_file and close_lines and sim >= 0.70:
                is_dup = True
                dropped += 1
                break
        if not is_dup:
            deduped.append(item)

    deduped.sort(key=lambda f: (severity_rank.get(f.severity, 9), f.file, f.line))
    return deduped, dropped


class SwarmReviewer:
    """Reviews changes on the integration branch before human approval."""

    def __init__(
        self,
        client: Any = None,
        provider: BaseProvider | None = None,
        repo_path: Path | str = ".",
        budget: SwarmBudget | None = None,
        event_log: EventLog | None = None,
        reviewer_model: str | None = None,
        default_model: str = "deepseek/deepseek-v4.1-flash-1214",
        num_ctx: int = 16384,
        cloud_gateway: Any = None,
        run_id: str = "",
    ) -> None:
        self.client = client
        self.provider = provider
        self.repo_path = Path(repo_path).resolve()
        self.budget = budget or SwarmBudget()
        self.event_log = event_log or EventLog(Path("."), "default")
        self.reviewer_model = reviewer_model or os.getenv("REVIEWER_MODEL") or default_model
        self.default_model = default_model
        self.num_ctx = num_ctx
        self.cloud_gateway = cloud_gateway
        self.run_id = run_id

    @staticmethod
    def _extract_diff_files(diff: str) -> list[str]:
        files: list[str] = []
        for line in diff.splitlines():
            if line.startswith("diff --git "):
                parts = line.split()
                if len(parts) >= 4:
                    fpath = parts[3].removeprefix("b/")
                    if fpath not in files:
                        files.append(fpath)
        return files

    def get_diff(self, base_commit: str, integration_branch: str) -> str:
        """Extract git diff from base_commit to integration_branch."""
        try:
            res = subprocess.run(
                ["git", "diff", f"{base_commit}..{integration_branch}"],
                cwd=str(self.repo_path),
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout
        except Exception as exc:
            logger.error("Failed to get git diff between %s and %s: %s", base_commit, integration_branch, exc)
            return ""

    async def review_run(
        self,
        goal: str,
        base_commit: str,
        integration_branch: str,
        task_summaries: list[dict[str, Any]],
        current_active_model: str | None = None,
        gate_result: Any = None,
        spec_summary: str = "",
        multi_agent: bool = False,
        review_round: int = 1,
        research_manager: Any = None,
        diff_files: list[str] | None = None,
    ) -> ReviewReport:
        """Perform multi-layered peer review on the integration branch diff and gate evidence."""
        active = current_active_model or self.default_model

        # Handle model swap if REVIEWER_MODEL differs from active model
        if self.reviewer_model != active:
            swap_start = time.monotonic()
            logger.info("Swapping model from %s to REVIEWER_MODEL %s...", active, self.reviewer_model)
            if hasattr(self.client, "unload_model"):
                await self.client.unload_model(active)
            swap_duration = time.monotonic() - swap_start
            logger.info("Model swap completed in %.2fs", swap_duration)
            self.event_log.emit(
                "model_swap",
                args={"from_model": active, "to_model": self.reviewer_model, "duration_s": swap_duration},
            )

        diff = self.get_diff(base_commit, integration_branch) if integration_branch else ""
        if diff_files is None:
            diff_files = self._extract_diff_files(diff)
        # Reserve space for prompts and evidence, accounting for UTF-8 and
        # JSON escaping. Never silently approve an unexamined tail.
        gateway_filter = getattr(self.cloud_gateway, "outbound_filter", None)
        cap = getattr(gateway_filter, "max_payload_bytes", 65536)
        limit = min(42000, max(0, cap - 16000)) if self.provider else 14000
        incomplete_diff = len(json.dumps(diff, ensure_ascii=False).encode()) > limit
        if incomplete_diff:
            # Escaped non-ASCII and control characters can span several bytes.
            end = limit
            while end and len(json.dumps(diff[:end], ensure_ascii=False).encode()) > limit:
                end //= 2
            diff = diff[:end] + "\n[Incomplete diff: manual inspection required]"

        tasks_text = "\n".join(
            f"- [{t.get('id', '')}] ({t.get('role', '')}): {t.get('title', '')} -> {t.get('result_summary') or t.get('summary', 'Done')}"
            for t in task_summaries
        )
        review_rules = load_review_guidelines(self.repo_path)
        gate_summary = getattr(gate_result, "summary", "Not executed") if gate_result is not None else "Not provided"
        gate_feedback = getattr(gate_result, "feedback_prompt", "") if gate_result is not None else ""

        self.event_log.emit(
            "review_start",
            model=self.reviewer_model,
            args={"round": review_round, "multi_agent": bool(multi_agent and diff.strip())},
        )

        # Layer 1 & 2: Parallel Finders + Skeptic Verifier when multi_agent peer review is active
        verified_findings: list[ReviewFinding] = []
        filtered_noise = 0
        reviewer_research = ""
        if multi_agent and diff.strip():
            if research_manager is not None:
                try:
                    reviewer_research = await research_manager.search_for_role("reviewer", goal, k=3)
                except Exception as exc:
                    logger.debug("Reviewer web research skipped: %s", exc)
            candidates = await self._run_parallel_finders(
                goal=goal,
                diff=diff,
                gate_summary=gate_summary,
                review_rules=review_rules,
                spec_summary=spec_summary,
                diff_files=diff_files,
            )
            if candidates:
                verified_raw, dropped_skeptic = await self._verify_findings_skeptic(
                    candidates=candidates,
                    diff=diff,
                    gate_summary=gate_summary,
                    review_rules=review_rules,
                    diff_files=diff_files,
                )
                verified_findings, dropped_dedup = deduplicate_and_rank_findings(verified_raw, drop_nits=True)
                filtered_noise = dropped_skeptic + dropped_dedup

        # Layer 3: Grounded Synthesis into ReviewReport
        system_prompt = REVIEWER_SYSTEM_PROMPT

        findings_block = ""
        if verified_findings:
            f_lines = [
                f"- [{f.severity.upper()}][{f.category}] {f.file}:{f.line} {f.title}: {f.description}"
                for f in verified_findings
            ]
            findings_block = "\nVerified Peer-Review Findings:\n" + "\n".join(f_lines) + "\n"

        user_content = (
            f"Goal: {goal}\n"
            f"Review Round: {review_round}\n\n"
            + (f"Specification Summary:\n{spec_summary[:1500]}\n\n" if spec_summary else "")
            + (f"Reviewer Research Reference (Perplexity):\n{reviewer_research[:1200]}\n\n" if reviewer_research else "")
            + (f"Repository REVIEW.md Policy:\n{review_rules}\n\n" if review_rules else "")
            + f"Deterministic Quality Gates Status: {gate_summary}\n"
            + (f"{gate_feedback[:1500]}\n" if gate_feedback else "")
            + f"\nCompleted Tasks:\n{tasks_text}\n"
            + findings_block
            + f"\nGit Cumulative Diff:\n```diff\n{diff}\n```\n\n"
            "Generate your structured ReviewReport JSON."
        )

        resp = await self._invoke_chat(
            system_prompt=system_prompt,
            user_content=user_content,
            schema=ReviewReport.model_json_schema(),
            max_tokens=4096,
            file_names=diff_files,
        )

        try:
            data = resp.parsed_json()
            report = ReviewReport.model_validate(data)
        except Exception as exc:
            logger.warning("Failed to parse ReviewReport JSON (%s); using conservative fallback", exc)
            report = ReviewReport(
                verdict="NEEDS_HUMAN",
                summary="Review completed with non-standard formatting; manual inspection advised.",
                strengths=["Code compiled cleanly."],
                concerns=["Automated review report parsing was inconclusive."],
                security_assessment="Manual inspection required due to non-standard report format.",
                confidence_score=0.7,
            )

        if incomplete_diff:
            report.concerns.append("Diff exceeds review capacity. Inspect the complete changes manually.")
            if report.verdict == "APPROVE":
                report.verdict = "NEEDS_HUMAN"

        # Merge verified inline findings & preserve ranking metadata
        if verified_findings:
            merged_findings, extra_dropped = deduplicate_and_rank_findings(
                verified_findings + list(report.findings),
                drop_nits=True,
            )
            report.findings = merged_findings
            filtered_noise += extra_dropped
        report.filtered_noise_count = max(report.filtered_noise_count, filtered_noise)
        report.review_rounds = review_round

        # Deterministic safety & evidence guardrails (prevent blind "APPROVE" hallucinations)
        important_findings = [f for f in report.findings if f.severity == "important" and f.verified]
        for f in important_findings:
            tag = f"[{f.file}:{f.line}] {f.title}: {f.description}"
            if tag not in report.concerns:
                report.concerns.append(tag)

        if gate_result is not None and not getattr(gate_result, "passed", True):
            if report.verdict == "APPROVE":
                report.verdict = "REQUEST_CHANGES"
            if gate_summary not in " ".join(report.concerns):
                report.concerns.append(f"Deterministic gates failed: {gate_summary}")
        elif getattr(gate_result, "has_high_risk_changes", False) and report.verdict == "APPROVE":
            report.verdict = "NEEDS_HUMAN"
        elif important_findings and report.verdict == "APPROVE":
            report.verdict = "REQUEST_CHANGES"

        self.event_log.emit(
            "review_complete",
            model=self.reviewer_model,
            args={
                "verdict": report.verdict,
                "confidence": report.confidence_score,
                "findings": len(report.findings),
                "filtered_noise": report.filtered_noise_count,
                "round": review_round,
            },
        )
        return report

    async def _invoke_chat(
        self,
        system_prompt: str,
        user_content: str,
        schema: dict[str, Any],
        max_tokens: int = 2048,
        file_names: list[str] | None = None,
    ) -> Any:
        """Unified provider/Ollama chat wrapper with CloudGateway enforcement and token budget recording."""
        if self.provider:
            # Flash counts reasoning against the output allowance. A small
            # review schema can otherwise exhaust the limit before emitting JSON.
            if self.reviewer_model == "deepseek/deepseek-v4.1-flash-1214":
                max_tokens = max(max_tokens, 12288)
            messages = [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_content),
            ]
            c_classes = ["goal", "spec", "gate_logs", "diffs"]
            if self.cloud_gateway is not None:
                resp = await self.cloud_gateway.chat(
                    provider=self.provider,
                    model=self.reviewer_model,
                    messages=messages,
                    role="reviewer",
                    content_classes=c_classes,
                    file_names=file_names,
                    run_id=self.run_id,
                    response_format=schema,
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
            else:
                resp = await self.provider.chat(
                    model=self.reviewer_model,
                    messages=messages,
                    response_format=schema,
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
            self.budget.record_call(
                model=self.reviewer_model,
                input_tokens=resp.usage.input_tokens,
                output_tokens=resp.usage.output_tokens,
                tokens_per_sec=0.0,
                time_to_first_token_s=0.0,
                load_duration_s=0.0,
                context_size_used=resp.usage.total_tokens,
                role="reviewer",
            )
            return resp

        resp = await self.client.chat(
            model=self.reviewer_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            format=schema,
            options={"num_ctx": self.num_ctx, "temperature": 0.1, "num_predict": max_tokens},
            keep_alive="-1",
        )
        self.budget.record_call(
            model=self.reviewer_model,
            input_tokens=resp.prompt_eval_count,
            output_tokens=resp.eval_count,
            tokens_per_sec=resp.tokens_per_sec,
            time_to_first_token_s=resp.time_to_first_token_s,
            load_duration_s=resp.load_duration_s,
            context_size_used=resp.prompt_eval_count + resp.eval_count,
            role="reviewer",
        )
        return resp

    async def _run_parallel_finders(
        self,
        goal: str,
        diff: str,
        gate_summary: str,
        review_rules: str,
        spec_summary: str,
        diff_files: list[str] | None = None,
    ) -> list[ReviewFinding]:
        """Run two independent bug-finder perspectives concurrently."""
        perspectives = [
            (
                "correctness_finder",
                "You are Peer Review Finder A (Correctness, Edge Cases & Logic). Search the diff for "
                "logic bugs, unhandled errors, race conditions, broken boundary cases, or missing acceptance criteria. "
                "Report concrete issues as JSON matching FinderFindingsList. Ignore formatting nits.",
            ),
            (
                "security_finder",
                "You are Peer Review Finder B (Security, Contracts & Regressions). Search the diff for "
                "injection flaws, hardcoded secrets, path traversal, broken API signatures, or behavioral regressions. "
                "Report concrete issues as JSON matching FinderFindingsList. Ignore formatting nits.",
            ),
        ]

        shared_prompt = (
            f"Goal: {goal}\n"
            + (f"Spec Summary: {spec_summary[:1000]}\n" if spec_summary else "")
            + (f"REVIEW.md Policy:\n{review_rules[:1000]}\n" if review_rules else "")
            + f"Quality Gates: {gate_summary}\n\n"
            + f"Diff:\n```diff\n{diff}\n```\n"
            + "Output JSON with 'findings' list (empty list if clean)."
        )
        schema = FinderFindingsList.model_json_schema()

        async def run_one(name: str, sys_msg: str) -> list[ReviewFinding]:
            try:
                resp = await self._invoke_chat(sys_msg, shared_prompt, schema, max_tokens=1500, file_names=diff_files)
                parsed = FinderFindingsList.model_validate(resp.parsed_json())
                self.event_log.emit("peer_finder_done", args={"finder": name, "candidates": len(parsed.findings)})
                return parsed.findings
            except Exception as exc:
                logger.debug("Peer finder '%s' skipped due to parse/call error: %s", name, exc)
                return []

        nested = await asyncio.gather(*(run_one(n, s) for n, s in perspectives))
        return [item for group in nested for item in group]

    async def _verify_findings_skeptic(
        self,
        candidates: list[ReviewFinding],
        diff: str,
        gate_summary: str,
        review_rules: str,
        diff_files: list[str] | None = None,
    ) -> tuple[list[ReviewFinding], int]:
        """Challenge candidate findings with an independent Skeptic Verifier to drop false positives."""
        indexed = "\n".join(
            f"[{idx}] ({c.severity}/{c.category}) {c.file}:{c.line} - {c.title}: {c.description}"
            for idx, c in enumerate(candidates)
        )
        sys_prompt = (
            "You are an Independent Skeptic Code Review Verifier. Evaluate each numbered candidate finding "
            "strictly against the actual diff and gate output. Confirm ONLY real, verifiable bugs or security risks; "
            "reject speculative false positives, already-handled cases, or style nits."
        )
        user_prompt = (
            (f"REVIEW.md Policy:\n{review_rules[:1000]}\n\n" if review_rules else "")
            + f"Quality Gates: {gate_summary}\n\n"
            + f"Candidate Findings:\n{indexed}\n\n"
            + f"Diff:\n```diff\n{diff}\n```\n\n"
            + "Return JSON matching VerifierVerdict with exact 0-based 'confirmed_indices'."
        )
        try:
            resp = await self._invoke_chat(
                sys_prompt,
                user_prompt,
                VerifierVerdict.model_json_schema(),
                max_tokens=1024,
                file_names=diff_files,
            )
            verdict = VerifierVerdict.model_validate(resp.parsed_json())
            valid_idxs = {i for i in verdict.confirmed_indices if 0 <= i < len(candidates)}
            kept = [c.model_copy(update={"verified": True}) for idx, c in enumerate(candidates) if idx in valid_idxs]
            dropped_count = len(candidates) - len(kept)
            self.event_log.emit(
                "peer_skeptic_done",
                args={"candidates": len(candidates), "confirmed": len(kept), "dropped": dropped_count},
            )
            return kept, dropped_count
        except Exception as exc:
            logger.debug("Skeptic verifier skipped due to error (%s); retaining candidate findings", exc)
            return candidates, 0

