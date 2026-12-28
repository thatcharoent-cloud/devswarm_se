"""
devswarm.dashboard — Lightweight, zero-dependency Web UI dashboard for DevSwarm.

Provides a local HTTP dashboard (`python main.py ui`) to inspect runs,
track task DAG progress, read spec/architecture/PR artifacts, and approve gates.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from devswarm.approval import ApprovalManager
from devswarm.pipeline import PipelineController
from devswarm.platform.events import EventLog
from devswarm.platform.readiness import ReadinessRecord, default_operator_actor
from devswarm.platform.sandbox import MockSandbox


class DashboardDataProvider:
    """Reads run state, tasks, and artifacts from .swarm/runs/."""

    def __init__(self, swarm_dir: Path | str = ".swarm") -> None:
        self.swarm_dir = Path(swarm_dir).resolve()
        self.runs_dir = self.swarm_dir / "runs"

    def list_runs(self) -> list[dict[str, Any]]:
        """Return summary metadata for all recorded runs (newest first)."""
        if not self.runs_dir.exists():
            return []
        runs: list[dict[str, Any]] = []
        for d in sorted(self.runs_dir.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            manifest_path = d / "manifest.json"
            manifest = {}
            if manifest_path.exists():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            tasks = self._read_tasks(d / "tasks.db")
            readiness_info: dict[str, Any] | None = None
            try:
                rec = ApprovalManager(swarm_dir=self.swarm_dir).inspect_readiness(run_id=d.name)
                readiness_info = rec.to_dict()
            except Exception:
                rec = ReadinessRecord.load(d)
                if rec is not None:
                    readiness_info = rec.to_dict()
            runs.append({
                "run_id": d.name,
                "goal": manifest.get("goal", ""),
                "model": manifest.get("model", ""),
                "created_at": manifest.get("created_at", ""),
                "target_repo": manifest.get("target_repo", ""),
                "total_tasks": len(tasks),
                "done_tasks": sum(1 for t in tasks if t.get("state") == "done"),
                "failed_tasks": sum(1 for t in tasks if t.get("state") == "failed"),
                "has_pr": (d / "PR.md").exists(),
                "spec_approved": (d / "SPEC_APPROVED").exists(),
                "design_approved": (d / "DESIGN_APPROVED").exists(),
                "approved": (d / "APPROVED").exists(),
                "rejected": (d / "REJECTED").exists(),
                "readiness": readiness_info,
            })
        return runs

    def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Return full run details, task list, and markdown artifacts."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            return None
        run_dir = self.runs_dir / run_id
        if run_dir.is_symlink():
            return None
        if not run_dir.exists():
            return None

        manifest_path = run_dir / "manifest.json"
        manifest = {}
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        artifacts_dir = run_dir / "artifacts"
        spec_md = (artifacts_dir / "spec.md").read_text(encoding="utf-8") if (artifacts_dir / "spec.md").exists() else ""
        arch_md = (artifacts_dir / "architecture.md").read_text(encoding="utf-8") if (artifacts_dir / "architecture.md").exists() else ""
        pr_md = (run_dir / "PR.md").read_text(encoding="utf-8") if (run_dir / "PR.md").exists() else ""
        readiness_info: dict[str, Any] | None = None
        try:
            readiness_info = ApprovalManager(swarm_dir=self.swarm_dir).inspect_readiness(run_id=run_id).to_dict()
        except Exception:
            rec = ReadinessRecord.load(run_dir)
            if rec is not None:
                readiness_info = rec.to_dict()

        return {
            "run_id": run_id,
            "manifest": manifest,
            "tasks": self._read_tasks(run_dir / "tasks.db"),
            "spec_approved": (run_dir / "SPEC_APPROVED").exists(),
            "design_approved": (run_dir / "DESIGN_APPROVED").exists(),
            "approved": (run_dir / "APPROVED").exists(),
            "rejected": (run_dir / "REJECTED").exists(),
            "readiness": readiness_info,
            "spec_md": spec_md,
            "architecture_md": arch_md,
            "pr_md": pr_md,
        }

    def _read_tasks(self, db_path: Path) -> list[dict[str, Any]]:
        if not db_path.exists():
            return []
        try:
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT id, title, role, state, error, retry_count FROM tasks ORDER BY created_at ASC").fetchall()
                return [dict(r) for r in rows]
        except Exception:
            return []


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DevSwarm Dashboard</title>
  <style>
    :root { --bg:#0f172a; --card:#1e293b; --border:#334155; --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --err:#ef4444; --warn:#f59e0b; }
    * { box-sizing: border-box; }
    body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:var(--bg); color:var(--text); display:flex; height:100vh; }
    aside { width:320px; border-right:1px solid var(--border); padding:16px; overflow-y:auto; background:#0b1220; }
    main { flex:1; padding:24px; overflow-y:auto; }
    h1 { font-size:18px; margin:0 0 16px; color:var(--accent); }
    .run-item { padding:12px; border:1px solid var(--border); border-radius:8px; margin-bottom:10px; cursor:pointer; background:var(--card); }
    .run-item.active { border-color:var(--accent); }
    .run-id { font-weight:600; font-size:13px; }
    .run-goal { font-size:12px; color:var(--muted); margin-top:4px; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
    .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; background:#334155; }
    .badge.done { background:rgba(34,197,94,.2); color:var(--ok); }
    .badge.failed { background:rgba(239,68,68,.2); color:var(--err); }
    .badge.running, .badge.gates { background:rgba(56,189,248,.2); color:var(--accent); }
    .toolbar { display:flex; gap:10px; flex-wrap:wrap; margin:16px 0; }
    button { background:var(--accent); color:#0f172a; border:none; padding:8px 14px; border-radius:6px; font-weight:600; cursor:pointer; }
    button.secondary { background:#334155; color:var(--text); }
    button:disabled { opacity:0.4; cursor:not-allowed; }
    table { width:100%; border-collapse:collapse; margin:16px 0; background:var(--card); border-radius:8px; overflow:hidden; }
    th, td { text-align:left; padding:10px 12px; border-bottom:1px solid var(--border); font-size:13px; }
    pre { background:#0b1220; border:1px solid var(--border); padding:16px; border-radius:8px; white-space:pre-wrap; font-size:13px; line-height:1.5; max-height:420px; overflow-y:auto; }
    .tabs { display:flex; gap:8px; margin-top:16px; }
  </style>
</head>
<body>
  <aside>
    <h1>DevSwarm Runs</h1>
    <div id="runs">Loading...</div>
  </aside>
  <main id="detail">
    <p style="color:var(--muted)">Select a run from the left panel to inspect tasks, specs, and pull requests.</p>
  </main>
  <script>
    let currentRun = null;
    let currentTab = 'pr';
    function esc(value) {
      return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }
    async function loadRuns() {
      const res = await fetch('/api/runs');
      const runs = await res.json();
      const el = document.getElementById('runs');
      if (!runs.length) { el.innerHTML = '<p style="color:var(--muted)">No runs yet.</p>'; return; }
      el.innerHTML = runs.map(r => `
        <div class="run-item ${currentRun === r.run_id ? 'active' : ''}" data-select-run="${esc(r.run_id)}">
          <div class="run-id">${esc(r.run_id)}</div>
          <div class="run-goal">${esc(r.goal || 'No goal')}</div>
          <div style="margin-top:8px;font-size:11px;color:var(--muted)">Tasks: ${esc(r.done_tasks)}/${esc(r.total_tasks)} ${r.has_pr ? '• PR Ready' : ''}</div>
        </div>
      `).join('');
      if (!currentRun && runs.length) selectRun(runs[0].run_id);
    }
    async function selectRun(id) {
      currentRun = id;
      const res = await fetch('/api/runs/' + encodeURIComponent(id));
      const d = await res.json();
      const rows = (d.tasks || []).map(t => `
        <tr><td><code>${esc(t.id)}</code></td><td>${esc(t.role)}</td><td><span class="badge ${esc(t.state)}">${esc(t.state)}</span></td><td>${esc(t.title)}</td></tr>
      `).join('');
      const artifactMap = { pr: d.pr_md, spec: d.spec_md, arch: d.architecture_md };
      const content = artifactMap[currentTab] || 'No artifact generated yet.';
      const rd = d.readiness || {};
      const stateText = rd.state ? `Readiness: <strong>${esc(rd.state)}</strong> | Candidate: <code>${esc((rd.candidate_sha||'').slice(0,12))}</code> | Base: <code>${esc((rd.base_sha||'').slice(0,12))}</code>` : 'No verification record yet.';
      const blockersHtml = (rd.blockers && rd.blockers.length) ? `<div style="margin:10px 0;padding:10px;border:1px solid var(--err);border-radius:6px;font-size:12px;color:var(--err)">Blockers:<br>${rd.blockers.map(b => '• ' + esc(b)).join('<br>')}</div>` : '';
      document.getElementById('detail').innerHTML = `
        <h2 style="margin:0 0 6px">${esc(d.run_id)}</h2>
        <div style="color:var(--muted);font-size:14px">${esc((d.manifest && d.manifest.goal) || '')}</div>
        <div style="margin-top:8px;font-size:12px;color:var(--muted)">${stateText}</div>
        ${blockersHtml}
        <div class="toolbar">
          <button data-action="approve-spec" ${d.spec_approved ? 'disabled' : ''}>${d.spec_approved ? 'Spec Approved ✓' : 'Approve Spec (Gate 1)'}</button>
          <button data-action="approve-design" ${d.design_approved ? 'disabled' : ''}>${d.design_approved ? 'Design Approved ✓' : 'Approve Design (Gate 2)'}</button>
          <button data-action="approve" ${(rd.state === 'merge-ready' && !d.approved) ? '' : 'disabled'}>Approve & Merge PR</button>
          <button class="secondary" data-action="approve" data-risk="accepted" ${rd.state === 'verified' ? '' : 'disabled'}>Accept High-Risk & Merge</button>
          <button class="secondary" data-action="reject" ${d.rejected ? 'disabled' : ''}>Reject PR</button>
          <button class="secondary" data-refresh-run="${esc(d.run_id)}">Refresh</button>
        </div>
        <table><thead><tr><th>ID</th><th>Role</th><th>State</th><th>Title</th></tr></thead><tbody>${rows}</tbody></table>
        <div class="tabs">
          <button class="${currentTab==='pr'?'':'secondary'}" data-tab="pr" data-refresh-run="${esc(d.run_id)}">PR.md</button>
          <button class="${currentTab==='spec'?'':'secondary'}" data-tab="spec" data-refresh-run="${esc(d.run_id)}">spec.md</button>
          <button class="${currentTab==='arch'?'':'secondary'}" data-tab="arch" data-refresh-run="${esc(d.run_id)}">architecture.md</button>
        </div>
        <pre>${esc(content)}</pre>
      `;
    }
    async function action(act, extra) {
      if (!currentRun) return;
      const body = Object.assign({}, extra || {});
      const res = await fetch('/api/runs/' + encodeURIComponent(currentRun) + '/' + act, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-DevSwarm-Action': '1' },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      alert(data.message || data.error || 'Done');
      loadRuns();
      selectRun(currentRun);
    }
    document.getElementById('runs').addEventListener('click', (ev) => {
      const card = ev.target && ev.target.closest ? ev.target.closest('[data-select-run]') : null;
      if (card) selectRun(card.getAttribute('data-select-run'));
    });
    document.getElementById('detail').addEventListener('click', (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
      if (!btn || btn.disabled) return;
      const act = btn.getAttribute('data-action');
      if (act) {
        const extra = act === 'reject'
          ? { reason: 'Rejected via Dashboard' }
          : (btn.getAttribute('data-risk') ? { risk_decision: btn.getAttribute('data-risk') } : {});
        action(act, extra);
        return;
      }
      const tab = btn.getAttribute('data-tab');
      if (tab) currentTab = tab;
      const runId = btn.getAttribute('data-refresh-run');
      if (runId) selectRun(runId);
    });
    loadRuns();
  </script>
</body>
</html>
"""


def create_dashboard_handler(swarm_dir: Path | str = ".swarm") -> type[BaseHTTPRequestHandler]:
    """Build an HTTP handler class bound to swarm_dir."""
    provider = DashboardDataProvider(swarm_dir=swarm_dir)
    swarm_path = Path(swarm_dir).resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _local_request(self) -> bool:
            host = self.headers.get("Host", "").lower()
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost)(:[0-9]+)?", host)) and (
                self.headers.get("Origin", f"http://{host}") == f"http://{host}"
            )

        def do_GET(self) -> None:
            if not self._local_request():
                self._send_json(403, {"error": "Local requests only"})
                return
            parsed = urlparse(self.path).path
            if parsed == "/":
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed == "/api/runs":
                self._send_json(200, provider.list_runs())
                return
            if parsed.startswith("/api/runs/"):
                run_id = parsed.split("/api/runs/", 1)[1].strip("/")
                detail = provider.get_run_detail(run_id)
                if detail is None:
                    self._send_json(404, {"error": f"Run '{run_id}' not found"})
                else:
                    self._send_json(200, detail)
                return
            self._send_json(404, {"error": "Not found"})

        def _read_post_body(self) -> dict[str, Any]:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise ValueError("Expected JSON")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid body length")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise TypeError("Expected a JSON object")
            return body

        def _authorize_post(self, body: dict[str, Any]) -> tuple[bool, str]:
            expected_token = os.getenv("DEVSWARM_DASHBOARD_TOKEN", "").strip()
            if expected_token:
                auth_hdr = self.headers.get("Authorization", "")
                provided = auth_hdr.removeprefix("Bearer ").strip() if auth_hdr.startswith("Bearer ") else self.headers.get("X-DevSwarm-Token", "").strip()
                if not hmac.compare_digest(provided.encode(), expected_token.encode()):
                    return False, "Unauthorized: valid dashboard bearer token required."
                actor_from_hdr = self.headers.get("X-DevSwarm-Actor", "").strip() or str(body.get("actor", "")).strip()
                if not actor_from_hdr:
                    return False, "Operator attribution required: supply X-DevSwarm-Actor or 'actor' field."
                return True, actor_from_hdr

            if self.headers.get("X-DevSwarm-Action") != "1":
                return False, "Missing dashboard action header"
            actor_val = (
                self.headers.get("X-DevSwarm-Actor", "").strip()
                or str(body.get("actor", "")).strip()
                or default_operator_actor()
            )
            return True, actor_val

        def do_POST(self) -> None:
            if not self._local_request():
                self._send_json(403, {"ok": False, "error": "Invalid host or origin"})
                return
            try:
                body = self._read_post_body()
            except (ValueError, TypeError, RecursionError):
                self._send_json(400, {"ok": False, "error": "Invalid JSON request"})
                return
            parsed = urlparse(self.path).path
            parts = [p for p in parsed.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs":
                run_id, act = parts[2], parts[3]
                run_dir = swarm_path / "runs" / run_id
                if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id) or run_dir.is_symlink() or not run_dir.is_dir():
                    self._send_json(404, {"ok": False, "error": f"Run '{run_id}' not found"})
                    return
                auth_ok, auth_or_actor = self._authorize_post(body)
                if not auth_ok:
                    self._send_json(403, {"ok": False, "error": auth_or_actor})
                    return
                actor = auth_or_actor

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

                try:
                    if act in ("approve-spec", "approve-design"):
                        ctrl = PipelineController(
                            run_id=run_id,
                            repo_path=manifest_repo,
                            artifacts_dir=run_dir / "artifacts",
                            event_log=EventLog(run_dir=run_dir, run_id=run_id),
                            sandbox=MockSandbox(),
                        )
                        notes = str(body.get("notes", "Approved via Web Dashboard"))
                        risk_dec = str(body.get("risk_decision", "accepted"))
                        if act == "approve-spec":
                            ctrl.approve_spec(notes=notes, actor=actor, risk_decision=risk_dec, base_sha=manifest_base_sha)
                            self._send_json(200, {"ok": True, "actor": actor, "message": f"Spec approved for {run_id}"})
                        else:
                            ctrl.approve_design(notes=notes, actor=actor, risk_decision=risk_dec, base_sha=manifest_base_sha)
                            self._send_json(200, {"ok": True, "actor": actor, "message": f"Design approved for {run_id}"})
                        return
                    if act == "approve":
                        mgr = ApprovalManager(swarm_dir=swarm_path)
                        risk_dec = str(body.get("risk_decision", ""))
                        mgr.approve_run(run_id=run_id, actor=actor, risk_decision=risk_dec, source="dashboard")
                        self._send_json(200, {"ok": True, "actor": actor, "message": f"PR approved and merged for {run_id}"})
                        return
                    if act == "reject":
                        mgr = ApprovalManager(swarm_dir=swarm_path)
                        reason = str(body.get("reason", "Operator rejected pull request via dashboard"))
                        mgr.reject_run(run_id=run_id, reason=reason, actor=actor)
                        self._send_json(200, {"ok": True, "actor": actor, "message": f"PR rejected for {run_id}"})
                        return
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "tasks" and parts[5] == "approve":
                run_id, task_id = parts[2], parts[4]
                run_dir = swarm_path / "runs" / run_id
                if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id) or run_dir.is_symlink() or not run_dir.is_dir():
                    self._send_json(404, {"ok": False, "error": f"Run '{run_id}' not found"})
                    return
                auth_ok, auth_or_actor = self._authorize_post(body)
                if not auth_ok:
                    self._send_json(403, {"ok": False, "error": auth_or_actor})
                    return
                actor = auth_or_actor
                try:
                    from devswarm.dev_orchestrator import DevOrchestrator

                    orch = DevOrchestrator(
                        repo_path=".",
                        goal="",
                        swarm_dir=swarm_path,
                        resume_run_id=run_id,
                        sandbox=MockSandbox(),
                    )
                    notes = str(body.get("notes", "Approved via Web Dashboard"))
                    merge_sha = orch.approve_task(task_id=task_id, actor=actor, notes=notes)
                    self._send_json(200, {"ok": True, "actor": actor, "task_id": task_id, "merge_sha": merge_sha})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return
            self._send_json(404, {"error": "Unknown action"})

    return DashboardHandler


def run_dashboard(swarm_dir: str | Path = ".swarm", host: str = "127.0.0.1", port: int = 8787) -> None:
    """Start the blocking DevSwarm Web UI server."""
    if host not in {"localhost", "127.0.0.1"}:
        raise ValueError("The dashboard requires a loopback host")
    server = HTTPServer((host, port), create_dashboard_handler(swarm_dir))
    print(f"🌐 DevSwarm Web Dashboard running at http://{host}:{port}")
    print("   Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n🛑 Dashboard stopped.")
    finally:
        server.server_close()
