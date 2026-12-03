"""Unit tests for Claude-style multi-agent peer review, skeptic verification, dedup, REVIEW.md, and PR rendering."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from devswarm.gates import GateResult, GateSuiteResult
from devswarm.platform.budget import SwarmBudget
from devswarm.platform.events import EventLog
from devswarm.pr import PRGenerator
from devswarm.providers.base import BaseProvider, ProviderResponse, TokenUsage
from devswarm.reviewer import (
    ReviewFinding,
    ReviewReport,
    SwarmReviewer,
    deduplicate_and_rank_findings,
    load_review_guidelines,
)


def test_deduplicate_and_rank_findings_filters_nits_and_dups() -> None:
    findings = [
        ReviewFinding(
            file="api.py",
            line=10,
            severity="nit",
            category="style",
            title="Rename variable",
            description="Style preference",
        ),
        ReviewFinding(
            file="api.py",
            line=42,
            severity="important",
            category="security",
            title="Missing input validation",
            description="User payload not validated",
        ),
        ReviewFinding(
            file="api.py",
            line=44,
            severity="important",
            category="correctness",
            title="Missing input validation check",
            description="Duplicate near line 42",
        ),
        ReviewFinding(
            file="todo.py",
            line=5,
            severity="pre_existing",
            category="edge_case",
            title="Legacy encoding fallback",
            description="Pre-existing issue",
        ),
    ]
    ranked, dropped = deduplicate_and_rank_findings(findings, drop_nits=True)
    assert dropped == 2  # 1 nit + 1 overlapping duplicate
    assert len(ranked) == 2
    assert ranked[0].severity == "important"
    assert ranked[1].severity == "pre_existing"


@pytest.mark.asyncio
async def test_multi_agent_peer_review_finders_skeptic_and_gate_guardrail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "REVIEW.md").write_text("Ignore whitespace nits. Focus on crashes and security.", encoding="utf-8")
    assert "Ignore whitespace nits" in load_review_guidelines(tmp_path)

    class PeerReviewFakeProvider(BaseProvider):
        def __init__(self) -> None:
            super().__init__(name="fake_peer")
            self.calls: list[str] = []

        async def chat(self, model: str, messages: list[Any], **kwargs: Any) -> ProviderResponse:
            sys_msg = messages[0].content
            self.calls.append(sys_msg)
            if "Peer Review Finder A" in sys_msg:
                payload = {
                    "findings": [
                        {
                            "file": "app.py",
                            "line": 22,
                            "severity": "important",
                            "category": "correctness",
                            "title": "Unhandled KeyError",
                            "description": "Missing key lookup crashes request handler.",
                            "suggestion": "Use .get() and return 400.",
                        },
                        {
                            "file": "app.py",
                            "line": 30,
                            "severity": "nit",
                            "category": "style",
                            "title": "Minor naming nit",
                            "description": "Prefer descriptive var name.",
                            "suggestion": "",
                        },
                    ]
                }
            elif "Peer Review Finder B" in sys_msg:
                payload = {
                    "findings": [
                        {
                            "file": "app.py",
                            "line": 50,
                            "severity": "important",
                            "category": "security",
                            "title": "False positive secret warning",
                            "description": "Mentions password field name in schema.",
                            "suggestion": "",
                        }
                    ]
                }
            elif "Independent Skeptic Code Review Verifier" in sys_msg:
                # Confirm index 0 (KeyError), drop index 1 (nit) and index 2 (false positive)
                payload = {"confirmed_indices": [0], "dropped_reasons": ["Style nit", "False positive"]}
            else:
                # Even if synthesizer tries to say APPROVE, verified important findings + failing gate override it
                payload = {
                    "verdict": "APPROVE",
                    "summary": "Looks mostly clean",
                    "strengths": ["Clear modularity"],
                    "concerns": [],
                    "security_assessment": "No secrets found",
                    "confidence_score": 0.92,
                }
            return ProviderResponse(
                content=json.dumps(payload),
                model=model,
                usage=TokenUsage(input_tokens=50, output_tokens=30),
            )

        async def list_models(self) -> list[str]:
            return []

        async def health_check(self) -> bool:
            return True

    fake_prov = PeerReviewFakeProvider()
    reviewer = SwarmReviewer(
        provider=fake_prov,
        repo_path=tmp_path,
        budget=SwarmBudget(),
        event_log=EventLog(run_dir=tmp_path, run_id="peer_test"),
        reviewer_model="deepseek-pro",
        default_model="deepseek-pro",
    )
    monkeypatch.setattr(reviewer, "get_diff", lambda base, br: "+++ b/app.py\n@@ -20,3 +20,3 @@\n+x = d['id']")

    failed_gates = GateSuiteResult(
        passed=False,
        results={"test": GateResult(name="test", stage="test", passed=False, exit_code=1)},
        summary="Quality Gates FAILED (test) in 0.20s",
    )

    report = await reviewer.review_run(
        goal="Build safe endpoint",
        base_commit="abc123",
        integration_branch="swarm/peer_test",
        task_summaries=[{"id": "T1", "role": "backend", "title": "API"}],
        current_active_model="deepseek-pro",
        gate_result=failed_gates,
        multi_agent=True,
        review_round=2,
    )

    assert len(fake_prov.calls) == 4  # 2 finders + 1 skeptic + 1 synthesis
    assert report.verdict == "REQUEST_CHANGES"
    assert report.review_rounds == 2
    assert report.filtered_noise_count >= 2
    assert len(report.findings) == 1
    assert report.findings[0].title == "Unhandled KeyError"


def test_pr_generator_renders_inline_findings_and_convergence(tmp_path: Path) -> None:
    gate_res = GateSuiteResult(
        passed=True,
        results={"test": GateResult(name="test", stage="test", passed=True, exit_code=0)},
        summary="Quality Gates PASSED in 0.10s",
    )
    review = ReviewReport(
        verdict="APPROVE",
        summary="Converged cleanly after remediation.",
        security_assessment="Clean",
        findings=[
            ReviewFinding(
                file="todo.py",
                line=88,
                severity="pre_existing",
                category="edge_case",
                title="Empty file path check",
                description="Consider checking parent directory permissions.",
            )
        ],
        filtered_noise_count=4,
        review_rounds=2,
    )
    pr_path = PRGenerator.generate(
        run_id="run_peer_pr",
        goal="Production swarm test",
        repo_path=tmp_path,
        base_commit="abc12345",
        integration_branch="swarm/run_peer_pr",
        tasks=[],
        gate_result=gate_res,
        review_report=review,
        budget_summary={"elapsed_minutes": 1.2, "total_llm_calls": 4, "total_input_tokens": 200, "total_output_tokens": 100},
        output_dir=tmp_path,
    )
    text = pr_path.read_text(encoding="utf-8")
    assert "Peer Review Convergence:** 2 round(s) (4 low-signal/unverified candidate(s) filtered)" in text
    assert "### Inline Peer-Review Findings" in text
    assert "`todo.py:88`" in text
    assert "Empty file path check" in text
