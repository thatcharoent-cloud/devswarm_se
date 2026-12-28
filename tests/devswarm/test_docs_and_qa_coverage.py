"""Regression tests for product documentation criteria, denominators, and QA AC coverage."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from devswarm.agents.pm_schema import AcceptanceCriterion, PMSpecification, render_spec_markdown
from devswarm.agents.qa_schema import QARedCheckError, QATestFile, QATestSuite, validate_qa_ac_coverage
from devswarm.gates import GateResult, GateSuiteResult
from devswarm.pipeline import PipelineController
from devswarm.platform.events import EventLog
from devswarm.platform.readiness import ReadinessRecord
from devswarm.platform.sandbox import MockSandbox
from devswarm.pr import PRGenerator
from devswarm.providers.base import BaseProvider, ProviderResponse
from devswarm.reviewer import ReviewReport
from devswarm.traceability import TraceabilityMatrix


def _sample_spec_with_docs() -> PMSpecification:
    return PMSpecification(
        problem_statement="Add task snooze API and update product docs",
        user_stories=["As a user I can snooze tasks and read updated docs"],
        acceptance_criteria=[
            AcceptanceCriterion(
                id="AC-1",
                category="backend",
                description="PUT /todos/<id> supports snooze='tomorrow'",
                verification_method="pytest",
                observable_result="Returns 200 with updated due date",
            ),
            AcceptanceCriterion(
                id="AC-2",
                category="doc",
                doc_deliverable="README.md",
                doc_owner="backend",
                description="Document PUT /todos/<id> snooze example in README",
                verification_method="pytest doc check",
                observable_result="README contains snooze example matching API",
            ),
            AcceptanceCriterion(
                id="AC-3",
                category="ux",
                description="UI displays Tomorrow snooze button",
                verification_method="pytest",
                observable_result="Button rendered",
            ),
        ],
    )


def test_pm_doc_criterion_normalization_and_markdown() -> None:
    spec = _sample_spec_with_docs()
    assert spec.acceptance_criteria[1].category == "documentation"
    assert spec.acceptance_criteria[1].doc_deliverable == "README.md"
    assert spec.acceptance_criteria[1].doc_owner == "backend"

    md = render_spec_markdown(spec, run_id="run_doc_1")
    assert "`documentation`" in md
    assert "### Product Documentation Deliverables" in md
    assert "`README.md`" in md
    assert "`backend`" in md


def test_validate_qa_ac_coverage_catches_unmapped_criteria() -> None:
    spec = _sample_spec_with_docs()
    incomplete_suite = QATestSuite(
        test_files=[QATestFile(path="tests/test_api.py", content="def test_snooze():\n    assert False\n")],
        ac_mapping={"AC-1": ["tests/test_api.py::test_snooze"]},
    )
    errs = validate_qa_ac_coverage(incomplete_suite, spec)
    assert len(errs) == 2
    assert any("AC-2" in e for e in errs)
    assert any("AC-3" in e for e in errs)

    # Waiving AC-3 leaves only AC-2 uncovered
    errs_waived = validate_qa_ac_coverage(incomplete_suite, spec, waived_acs=["AC-3"])
    assert len(errs_waived) == 1
    assert "AC-2" in errs_waived[0]


def test_traceability_and_pr_report_documentation_denominators(tmp_path: Path) -> None:
    spec = _sample_spec_with_docs()
    matrix = TraceabilityMatrix.create_from_spec(
        spec=spec,
        qa_mapping={
            "AC-1": ["tests/test_api.py::test_snooze"],
            "AC-2": ["tests/test_docs.py::test_readme_snooze"],
            "AC-3": ["tests/test_ui.py::test_snooze_btn"],
        },
        waived_acs=["AC-3"],
    )
    output = (
        "tests/test_api.py::test_snooze PASSED [50%]\n"
        "tests/test_docs.py::test_readme_snooze FAILED [100%]\n"
    )
    matrix.update_test_results(output, exit_code=1)

    counts = matrix.summary_counts()
    assert counts == {
        "required_passed": 1,
        "required_total": 2,
        "documentation_passed": 0,
        "documentation_total": 1,
        "waived_count": 1,
    }
    md = matrix.to_markdown()
    assert "1/2 required criteria passing (Documentation: 0/1, Waived: 1)" in md

    readiness = ReadinessRecord(
        run_id="r_doc",
        state="blocked",
        candidate_sha="abcdef123456",
        base_sha="123456abcdef",
        policy_version="v1",
        acceptance_summary=counts,
        blockers=["AC-2 failed"],
    )
    pr_path = PRGenerator.generate(
        run_id="r_doc",
        goal="Snooze + docs",
        repo_path=tmp_path,
        base_commit="123456abcdef",
        integration_branch="swarm/r_doc",
        tasks=[{"id": "T1", "role": "backend", "state": "done", "write_scope": ["README.md"], "title": "Update docs"}],
        gate_result=GateSuiteResult(
            passed=False,
            results={"test": GateResult(name="test", stage="test", passed=False, exit_code=1, required=True)},
            duration_s=0.2,
        ),
        review_report=ReviewReport(
            verdict="REQUEST_CHANGES",
            summary="Doc check failed",
            security_assessment="Clean",
            confidence_score=0.9,
        ),
        budget_summary={"total_calls": 1, "total_tokens": 50, "elapsed_minutes": 0.1},
        output_dir=tmp_path,
        traceability_markdown=md,
        readiness_record=readiness,
    )
    pr_text = pr_path.read_text(encoding="utf-8")
    assert "**Acceptance Criteria:** 1/2 required passing (Documentation: 0/1, Waived: 1)" in pr_text


def test_pipeline_qa_stage_repairs_incomplete_ac_mapping(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = tmp_path / ".swarm" / "runs" / "r_qa_cov"
    ctrl = PipelineController(
        run_id="r_qa_cov",
        repo_path=repo,
        artifacts_dir=run_dir / "artifacts",
        event_log=EventLog(run_dir=run_dir, run_id="r_qa_cov"),
        sandbox=MockSandbox(),
    )
    ctrl.spec = PMSpecification(
        problem_statement="Validate complete AC mapping during QA stage",
        user_stories=["As QA I map every criterion"],
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", description="First behavior works"),
            AcceptanceCriterion(id="AC-2", category="documentation", description="README documents first behavior"),
        ],
    )

    class FakeQAProvider(BaseProvider):
        name = "anthropic"

        def __init__(self) -> None:
            super().__init__(name="anthropic")
            self.calls = 0

        async def chat(self, model, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                # First response misses AC-2
                payload = {
                    "test_files": [{"path": "tests/test_one.py", "content": "def test_ac1():\n    assert False\n"}],
                    "ac_mapping": {"AC-1": ["tests/test_one.py::test_ac1"]},
                }
            else:
                payload = {
                    "test_files": [
                        {
                            "path": "tests/test_one.py",
                            "content": "def test_ac1():\n    assert False\n\ndef test_ac2():\n    assert False\n",
                        }
                    ],
                    "ac_mapping": {
                        "AC-1": ["tests/test_one.py::test_ac1"],
                        "AC-2": ["tests/test_one.py::test_ac2"],
                    },
                }
            return ProviderResponse(content=json.dumps(payload), model=model)

        async def list_models(self):
            return []

        async def health_check(self):
            return True

    # Script baseline failure explicitly. Runtime must never invent a RED result.
    ctrl.sandbox.add_result(stdout="2 tests collected")
    ctrl.sandbox.add_result(exit_code=1, stdout="FAILED tests/test_behavior.py AssertionError")
    prov = FakeQAProvider()
    suite = asyncio.run(ctrl.run_qa_test_first_stage(prov, "claude-test"))
    assert prov.calls == 2
    assert set(suite.ac_mapping.keys()) == {"AC-1", "AC-2"}
