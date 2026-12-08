"""
devswarm.traceability — AC -> Tasks -> Tests -> Gate Results Traceability Matrix.

Ensures that every Acceptance Criterion (AC-1..n) is covered by:
  1. At least one planned task
  2. At least one automated test
  3. A passing test result before PR review (unless explicitly waived by human).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from devswarm.agents.pm_schema import PMSpecification


@dataclass
class TraceabilityRecord:
    ac_id: str
    description: str
    tasks: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    status: str = "PENDING"  # PENDING, PASS, FAIL, WAIVED
    waived: bool = False
    category: str = "functional"
    doc_deliverable: str = ""
    doc_owner: str = ""
    requires_e2e: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ac_id": self.ac_id,
            "description": self.description,
            "tasks": self.tasks,
            "tests": self.tests,
            "status": self.status,
            "waived": self.waived,
            "category": self.category,
            "doc_deliverable": self.doc_deliverable,
            "doc_owner": self.doc_owner,
            "requires_e2e": self.requires_e2e,
        }


class TraceabilityMatrix:
    """Manages full traceability from acceptance criteria to passing gates."""

    def __init__(self, records: dict[str, TraceabilityRecord] | None = None) -> None:
        self.records: dict[str, TraceabilityRecord] = records or {}

    @classmethod
    def create_from_spec(
        cls,
        spec: PMSpecification,
        planned_tasks: list[Any] | None = None,
        qa_mapping: dict[str, list[str]] | None = None,
        waived_acs: list[str] | None = None,
    ) -> TraceabilityMatrix:
        """Construct matrix from PM spec, task DAG, and QA test mapping."""
        records: dict[str, TraceabilityRecord] = {}
        waived_set = set(waived_acs or [])
        qa_map = qa_mapping or {}

        for ac in spec.acceptance_criteria:
            is_waived = ac.id in waived_set
            rec = TraceabilityRecord(
                ac_id=ac.id,
                description=ac.description,
                tasks=[],
                tests=qa_map.get(ac.id, []),
                status="WAIVED" if is_waived else "PENDING",
                waived=is_waived,
                category=str(getattr(ac, "category", "functional") or "functional"),
                doc_deliverable=str(getattr(ac, "doc_deliverable", "") or ""),
                doc_owner=str(getattr(ac, "doc_owner", "") or ""),
                requires_e2e=ac.verification_method.strip().casefold().startswith("browser e2e"),
            )
            records[ac.id] = rec

        # Map planned tasks to ACs
        if planned_tasks:
            for task in planned_tasks:
                t_id = getattr(task, "id", "") or (task.get("id") if isinstance(task, dict) else "")
                t_desc = (getattr(task, "description", "") or (task.get("description", "") if isinstance(task, dict) else "")).lower()
                t_title = (getattr(task, "title", "") or (task.get("title", "") if isinstance(task, dict) else "")).lower()

                # Link tasks that mention AC or relevant keywords
                for ac_id, rec in records.items():
                    if ac_id.lower() in t_desc or ac_id.lower() in t_title or len(records) == 1:
                        if t_id and t_id not in rec.tasks:
                            rec.tasks.append(t_id)

            # Fallback: if task didn't explicitly link AC id, map in order
            unlinked_acs = [r for r in records.values() if not r.tasks]
            if unlinked_acs and planned_tasks:
                for r in unlinked_acs:
                    r.tasks.append(getattr(planned_tasks[0], "id", "task_1"))

        return cls(records=records)

    @staticmethod
    def _classify_test_in_output(test_name: str, lines: list[str], output_text: str) -> str:
        """
        Inspect pytest verbose (-v) / summary (-rA) output for explicit execution evidence.
        Qualified test names (containing '::' or '/') must match their exact node ID;
        unrelated tests sharing only the same short function name NEVER count as a pass.
        Returns one of: 'PASS', 'FAIL', 'SKIPPED', or 'MISSING'.
        """
        norm_name = test_name.strip().lstrip("./")
        if not norm_name:
            return "MISSING"

        is_qualified = "::" in norm_name or "/" in norm_name
        if is_qualified:
            # Strict node ID match: left boundary is start-of-line or whitespace (optional ./),
            # never another file path or class prefix.
            node_pattern = re.compile(rf"(?:^|\s)(?:\./)?{re.escape(norm_name)}(?:$|[\s\[\(])")
        else:
            node_pattern = re.compile(rf"(?:^|[\s/::]){re.escape(norm_name)}(?:$|[\s\[\(])")

        matched_lines = [ln.strip() for ln in lines if ln.strip() and node_pattern.search(ln.strip())]
        if not matched_lines:
            return "MISSING"

        saw_pass = False
        name_re = re.compile(re.escape(norm_name), re.IGNORECASE)
        for ml in matched_lines:
            # Strip the matched test node ID before scanning pytest status words so names like
            # `test_import_errors` or `test_failed_login` never trigger false FAIL verdicts.
            status_text = name_re.sub(" ", ml)
            if re.search(r"\b(?:FAILED|ERROR|XPASS)\b", status_text):
                return "FAIL"
            if re.search(r"\b(?:SKIPPED|XFAIL)\b", status_text):
                return "SKIPPED"
            if re.search(r"\bPASSED\b", status_text):
                saw_pass = True

        return "PASS" if saw_pass else "MISSING"

    def update_test_results(
        self, test_output: str, exit_code: int, *, e2e_output: str = "", e2e_passed: bool = True
    ) -> None:
        """Update pass/fail status per AC based strictly on observed test execution evidence."""
        lines = test_output.splitlines()
        e2e_lines = e2e_output.splitlines()
        for rec in self.records.values():
            if rec.waived:
                rec.status = "WAIVED"
                continue

            if not rec.tests:
                rec.status = "PENDING"
                continue

            if rec.requires_e2e:
                outcomes = [self._classify_test_in_output(t, e2e_lines, e2e_output) for t in rec.tests]
                if "FAIL" in outcomes:
                    rec.status = "FAIL"
                elif e2e_passed and all(outcome == "PASS" for outcome in outcomes):
                    rec.status = "PASS"
                else:
                    rec.status = "PENDING"
                continue

            if exit_code == 5:
                # Exit code 5 means no tests collected at all
                rec.status = "FAIL"
                continue

            outcomes = [self._classify_test_in_output(t, lines, test_output) for t in rec.tests]
            if exit_code == 0 and all(o == "PASS" for o in outcomes):
                rec.status = "PASS"
            elif exit_code != 0 and all(o == "PASS" for o in outcomes):
                # Even if an unrelated test failed elsewhere, confirm mapped tests actually passed
                # Only treat as PASS if every mapped test explicitly reported PASSED and did not fail
                rec.status = "PASS"
            elif any(o == "FAIL" for o in outcomes):
                rec.status = "FAIL"
            elif any(o in ("MISSING", "SKIPPED") for o in outcomes):
                rec.status = "FAIL"
            else:
                rec.status = "FAIL"

    def is_review_ready(self) -> tuple[bool, list[str]]:
        """Verify that all acceptance criteria are either passing or explicitly waived."""
        unresolved: list[str] = []
        for ac_id, rec in self.records.items():
            if rec.status not in ("PASS", "WAIVED"):
                unresolved.append(f"{ac_id}: {rec.description} (status: {rec.status})")
        return len(unresolved) == 0, unresolved

    def summary_counts(self) -> dict[str, int]:
        """Compute required and documentation criterion pass/total denominators."""
        required = [r for r in self.records.values() if not r.waived]
        docs = [r for r in required if r.category == "documentation"]
        waived = [r for r in self.records.values() if r.waived]
        return {
            "required_passed": sum(1 for r in required if r.status == "PASS"),
            "required_total": len(required),
            "documentation_passed": sum(1 for r in docs if r.status == "PASS"),
            "documentation_total": len(docs),
            "waived_count": len(waived),
        }

    def to_markdown(self) -> str:
        """Render markdown traceability table and pass/denominator summary for PR report."""
        lines = [
            "### 📋 Acceptance Criteria Traceability Matrix",
            "| AC ID | Category | Description | Planned Tasks | Automated Tests | Gate Status |",
            "|---|---|---|---|---|:---:|",
        ]

        for rec in self.records.values():
            tasks_str = ", ".join(f"`{t}`" for t in rec.tasks) if rec.tasks else "*None*"
            tests_str = ", ".join(f"`{t.split('::')[-1]}`" for t in rec.tests) if rec.tests else "*None*"
            if rec.status == "PASS":
                status_icon = "✅ `PASS`"
            elif rec.status == "WAIVED":
                status_icon = "⚠️ `WAIVED`"
            elif rec.status == "FAIL":
                status_icon = "❌ `FAIL`"
            else:
                status_icon = "⏳ `PENDING`"

            doc_note = f" *(Owner: `{rec.doc_owner}`, Path: `{rec.doc_deliverable}`)*" if (rec.category == "documentation" and (rec.doc_owner or rec.doc_deliverable)) else ""
            evidence_note = " *(Browser E2E)*" if rec.requires_e2e else ""
            lines.append(f"| `{rec.ac_id}` | `{rec.category}` | {rec.description}{doc_note}{evidence_note} | {tasks_str} | {tests_str} | {status_icon} |")

        counts = self.summary_counts()
        lines.append("")
        lines.append(
            f"**Acceptance Coverage:** {counts['required_passed']}/{counts['required_total']} required criteria passing "
            f"(Documentation: {counts['documentation_passed']}/{counts['documentation_total']}, "
            f"Waived: {counts['waived_count']})"
        )

        return "\n".join(lines)

    render_matrix_markdown = to_markdown

    def save(self, path: Path | str) -> None:
        """Save matrix as JSON artifact."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {ac_id: rec.to_dict() for ac_id, rec in self.records.items()}
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")

