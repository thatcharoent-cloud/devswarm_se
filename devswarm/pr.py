"""
devswarm.pr — Pull Request generator creating comprehensive PR.md reports.

Generates .swarm/runs/<run_id>/PR.md with:
  - Goal and executive summary
  - Completed task DAG breakdown
  - Deterministic Quality Gate verification matrix
  - Automated Reviewer verdict and security comments
  - Time and token budget telemetry ($0.00 pricing, throughput, TTFT)
  - Git diff statistics
  - Explicit CLI commands for human approval and merge
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

from devswarm.gates import GateSuiteResult
from devswarm.reviewer import ReviewReport

logger = logging.getLogger(__name__)


class PRGenerator:
    """Generates standardized Markdown Pull Request documentation."""

    @classmethod
    def generate(
        cls,
        run_id: str,
        goal: str,
        repo_path: Path | str,
        base_commit: str,
        integration_branch: str,
        tasks: list[dict[str, Any]],
        gate_result: GateSuiteResult,
        review_report: ReviewReport,
        budget_summary: dict[str, Any],
        output_dir: Path | str,
        traceability_markdown: str = "",
        role_telemetry: list[dict[str, Any]] | None = None,
        sources_cited: list[dict[str, str]] | None = None,
        cloud_accounting: dict[str, Any] | None = None,
        unresolved_issues: list[str] | None = None,
        readiness_record: Any = None,
    ) -> Path:
        """Create and write comprehensive hybrid PR.md artifact."""
        out_path = Path(output_dir) / "PR.md"
        repo_dir = Path(repo_path).resolve()

        # Extract git diff stats
        diff_stats = ""
        try:
            res = subprocess.run(
                ["git", "diff", "--stat", f"{base_commit}..{integration_branch}"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=True,
            )
            diff_stats = res.stdout.strip()
        except Exception:
            diff_stats = "Git diff stats unavailable."

        # Format Tasks Table
        task_rows = []
        for t in tasks:
            tid = t.get("id", "")
            role = t.get("role", "")
            title = t.get("title", "")
            state = t.get("state", "done")
            scope = ", ".join(t.get("write_scope", [])) or "none"
            task_rows.append(f"| `{tid}` | `{role}` | `{state}` | `{scope}` | {title} |")
        tasks_table = (
            "| Task ID | Role | State | Write Scope | Title |\n"
            "|---|---|:---:|---|---|\n"
            + "\n".join(task_rows)
        )

        # Format Quality Gates Table
        gate_rows = []
        for g_name, g_res in gate_result.results.items():
            status_icon = "✅ PASSED" if g_res.passed else "❌ FAILED"
            req_str = "Yes" if g_res.required else "No"
            gate_rows.append(f"| `{g_name}` | {status_icon} | {req_str} | {g_res.duration_s:.2f}s |")
        e2e_result = gate_result.results.get("e2e")
        if e2e_result is None:
            gate_rows.append("| `e2e` | Not run | No | — |")
        e2e_details = (
            f"\n\n**End-to-end check:** {e2e_result.error_message}"
            if e2e_result and e2e_result.error_message else ""
        )
        gates_table = (
            "| Gate | Result | Required | Duration |\n"
            "|---|:---:|:---:|:---:|\n"
            + "\n".join(gate_rows)
        )

        # Reviewer Strengths & Concerns
        strengths_list = "\n".join(f"- {s}" for s in review_report.strengths) if review_report.strengths else "- Code meets quality expectations."
        concerns_list = "\n".join(f"- {c}" for c in review_report.concerns) if review_report.concerns else "- None noted."

        # High-Risk Change Alert
        high_risk_notice = ""
        if gate_result.has_high_risk_changes:
            high_risk_notice = (
                "\n> [!CAUTION]\n"
                "> **HIGH-RISK PATHS MODIFIED**: This pull request modifies security-sensitive files:\n"
                + "\n".join(f"> - `{f}`" for f in gate_result.high_risk_files)
                + "\n> **Human approval is mandatory before merge.**\n"
            )

        if readiness_record is not None:
            r_state = getattr(readiness_record, "state", "blocked")
            if r_state == "merge-ready":
                status_badge = "READY FOR MERGE"
            elif r_state == "verified":
                status_badge = "NEEDS HUMAN APPROVAL"
            else:
                status_badge = "BLOCKED"
        elif not gate_result.passed or unresolved_issues or review_report.verdict == "REQUEST_CHANGES":
            status_badge = "BLOCKED"
        elif review_report.verdict == "APPROVE" and not gate_result.has_high_risk_changes:
            status_badge = "READY FOR MERGE"
        else:
            status_badge = "NEEDS HUMAN APPROVAL"

        readiness_meta = ""
        if readiness_record is not None:
            c_sha = getattr(readiness_record, "candidate_sha", "")
            b_sha = getattr(readiness_record, "base_sha", "")
            pol_v = getattr(readiness_record, "policy_version", "")
            r_tier = getattr(readiness_record, "risk_tier", "low")
            blockers_list = getattr(readiness_record, "blockers", []) or []
            blockers_block = (
                "\n**Readiness Blockers:**\n" + "\n".join(f"- ⛔ {b}" for b in blockers_list) + "\n"
                if blockers_list else ""
            )
            acc_summary = getattr(readiness_record, "acceptance_summary", None) or {}
            acc_line = ""
            if acc_summary and acc_summary.get("required_total", 0) > 0:
                acc_line = (
                    f"**Acceptance Criteria:** {acc_summary.get('required_passed', 0)}/{acc_summary.get('required_total', 0)} required passing "
                    f"(Documentation: {acc_summary.get('documentation_passed', 0)}/{acc_summary.get('documentation_total', 0)}, "
                    f"Waived: {acc_summary.get('waived_count', 0)})  \n"
                )
            readiness_meta = (
                f"**Readiness State:** `{readiness_record.state}` | **Risk Tier:** `{r_tier}`  \n"
                f"**Candidate SHA:** `{c_sha[:12] if c_sha else 'unknown'}` | "
                f"**Base SHA:** `{b_sha[:12] if b_sha else 'unknown'}` | "
                f"**Policy Version:** `{pol_v or 'unknown'}`\n"
                + acc_line
                + blockers_block
            )

        # Format Traceability Matrix section
        trace_section = ""
        if traceability_markdown:
            trace_section = f"\n---\n\n## 5. Specification & Acceptance Traceability\n{traceability_markdown}\n"

        # Format Roles & Cost Telemetry Table
        roles_table = ""
        if role_telemetry:
            r_rows = []
            for r in role_telemetry:
                cost_s = "$0.00 (Local)" if r.get("cost_usd", 0.0) == 0.0 else f"${r.get('cost_usd', 0.0):.4f}"
                r_rows.append(
                    f"| `{r.get('role')}` | `{r.get('provider')}` | `{r.get('model')}` | "
                    f"{r.get('input_tokens', 0):,} | {r.get('output_tokens', 0):,} | {cost_s} |"
                )
            roles_table = (
                "\n### Specialist Roles & Cost Accounting\n"
                "| Role | Provider | Model | Input Tokens | Output Tokens | Cost (USD) |\n"
                "|---|---|---|:---:|:---:|:---:|\n"
                + "\n".join(r_rows)
                + "\n"
            )

        # Format Sources Cited section
        sources_section = ""
        if sources_cited:
            s_rows = []
            for s in sources_cited:
                st = s.get("status", "UNVERIFIED")
                icon = "✅ `[VERIFIED]`" if st == "VERIFIED" else "⚠️ `[UNVERIFIED]`"
                s_rows.append(f"| {s.get('title', 'Doc')} | `{s.get('url', '')}` | {icon} |")
            sources_section = (
                "\n---\n\n## 6. Research Sources & Citations\n"
                "| Title | URL | Verification |\n"
                "|---|---|:---:|\n"
                + "\n".join(s_rows)
                + "\n"
            )

        # Format Outbound Cloud Security Accounting
        cloud_sec_section = ""
        if cloud_accounting:
            total_spent = cloud_accounting.get("spent_usd_total", 0.0)
            classes = ", ".join(f"`{c}`" for c in cloud_accounting.get("content_classes", ["goal", "spec", "architecture"]))
            bytes_out = cloud_accounting.get("bytes_sent", 0)
            cloud_sec_section = (
                f"\n### Cloud Data Policy & Outbound Telemetry\n"
                f"- **Total Cloud Spend:** **${total_spent:.4f} USD**\n"
                f"- **Outbound Content Classes:** {classes}\n"
                f"- **Total Bytes Sent to Cloud:** {bytes_out:,} bytes\n"
            )

        # Unresolved issues
        unresolved_section = ""
        if unresolved_issues:
            unresolved_section = "\n### Unresolved Issues & Open Questions\n" + "\n".join(f"- ❓ {q}" for q in unresolved_issues) + "\n"

        # Inline Peer Review Findings Table
        findings_section = ""
        findings_list = getattr(review_report, "findings", None) or []
        if findings_list:
            f_rows = []
            for f in findings_list:
                sev_badge = f"`{f.severity.upper()}`"
                loc = f"`{f.file}:{f.line}`"
                f_rows.append(f"| {sev_badge} | `{f.category}` | {loc} | **{f.title}**: {f.description} |")
            findings_section = (
                "\n### Inline Peer-Review Findings\n"
                "| Severity | Category | Location | Details |\n"
                "|:---:|:---:|---|---|\n"
                + "\n".join(f_rows)
                + "\n"
            )

        review_rounds = getattr(review_report, "review_rounds", 1)
        filtered_noise = getattr(review_report, "filtered_noise_count", 0)

        has_cloud = bool(role_telemetry and any(r.get("provider", "ollama") != "ollama" for r in role_telemetry))
        has_local = bool(role_telemetry and any(r.get("provider", "ollama") == "ollama" for r in role_telemetry)) or not has_cloud
        if role_telemetry and all(r.get("provider") == "mock" for r in role_telemetry):
            inference_mode = "Scripted mock inference"
        elif has_cloud and has_local:
            inference_mode = "Hybrid (Cloud + Local Inference)"
        elif has_cloud:
            providers_used = sorted({str(r.get("provider", "cloud")) for r in (role_telemetry or []) if r.get("provider") != "ollama"})
            inference_mode = f"Cloud Inference ({', '.join(providers_used)})"
        else:
            inference_mode = "No cloud provider recorded"

        markdown = f"""# Pull Request: {goal}

**Status:** `{status_badge}`  
**Run ID:** `{run_id}`  
**Integration Branch:** `{integration_branch}`  
**Base Commit:** `{base_commit[:8] if len(base_commit) >= 8 else base_commit}`
{readiness_meta}{high_risk_notice}
---

## 1. Executive Summary
{review_report.summary}

---

## 2. Completed Tasks
{tasks_table}

---

## 3. Deterministic Quality Gates
{gates_table}

**Gate Suite Summary:** {gate_result.summary}{e2e_details}

---

## 4. Senior Reviewer Evaluation
- **Verdict:** `{review_report.verdict}` (Confidence: {review_report.confidence_score * 100:.0f}%)
- **Peer Review Convergence:** {review_rounds} round(s) ({filtered_noise} low-signal/unverified candidate(s) filtered)
- **Security Assessment:** {review_report.security_assessment}

### Strengths
{strengths_list}

### Considerations & Concerns
{concerns_list}
{findings_section}{unresolved_section}{trace_section}
---

## Resource & Telemetry Accounting
- **Inference Mode:** {inference_mode}
- **Local Model Cost:** **$0.000000**
- **Total Runtime:** {budget_summary.get('elapsed_minutes', 0.0):.2f} minutes
- **Total LLM Inferences:** {budget_summary.get('total_llm_calls', 0)}
- **Tokens In / Out:** {budget_summary.get('total_input_tokens', 0):,} / {budget_summary.get('total_output_tokens', 0):,}
{roles_table}{cloud_sec_section}{sources_section}
---

## Git Diff Statistics
```text
{diff_stats}
```

---

## Human Product Owner Actions

From the run launcher directory, only after reviewing the evidence and resolving blockers, approve with
```bash
devswarm approve {run_id}
```

To decline and retain the branch for inspection, use
```bash
devswarm reject {run_id} --reason "Your feedback here"
```
"""

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")
        logger.info("Generated PR artifact at %s", out_path)
        return out_path

