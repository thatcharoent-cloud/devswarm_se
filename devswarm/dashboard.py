"""
devswarm.dashboard — Lightweight, zero-dependency Web UI dashboard for DevSwarm.

Provides a local HTTP dashboard (`python main.py ui`) to inspect runs,
track task DAG progress, read spec/architecture/PR artifacts, and approve gates.
"""

from __future__ import annotations

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from devswarm.approval import ApprovalManager
from devswarm.pipeline import PipelineController
from devswarm.platform.events import EventLog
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
            })
        return runs

    def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Return full run details, task list, and markdown artifacts."""
        run_dir = self.runs_dir / run_id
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

        return {
            "run_id": run_id,
            "manifest": manifest,
            "tasks": self._read_tasks(run_dir / "tasks.db"),
            "spec_approved": (run_dir / "SPEC_APPROVED").exists(),
            "design_approved": (run_dir / "DESIGN_APPROVED").exists(),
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
    async function loadRuns() {
      const res = await fetch('/api/runs');
      const runs = await res.json();
      const el = document.getElementById('runs');
      if (!runs.length) { el.innerHTML = '<p style="color:var(--muted)">No runs yet.</p>'; return; }
      el.innerHTML = runs.map(r => `
        <div class="run-item ${currentRun === r.run_id ? 'active' : ''}" onclick="selectRun('${r.run_id}')">
          <div class="run-id">${r.run_id}</div>
          <div class="run-goal">${r.goal || 'No goal'}</div>
          <div style="margin-top:8px;font-size:11px;color:var(--muted)">Tasks: ${r.done_tasks}/${r.total_tasks} ${r.has_pr ? '• PR Ready' : ''}</div>
        </div>
      `).join('');
      if (!currentRun && runs.length) selectRun(runs[0].run_id);
    }
    async function selectRun(id) {
      currentRun = id;
      const res = await fetch('/api/runs/' + encodeURIComponent(id));
      const d = await res.json();
      const rows = (d.tasks || []).map(t => `
        <tr><td><code>${t.id}</code></td><td>${t.role}</td><td><span class="badge ${t.state}">${t.state}</span></td><td>${t.title}</td></tr>
      `).join('');
      const artifactMap = { pr: d.pr_md, spec: d.spec_md, arch: d.architecture_md };
      const content = artifactMap[currentTab] || 'No artifact generated yet.';
      document.getElementById('detail').innerHTML = `
        <h2 style="margin:0 0 6px">${d.run_id}</h2>
        <div style="color:var(--muted);font-size:14px">${(d.manifest && d.manifest.goal) || ''}</div>
        <div class="toolbar">
          <button onclick="action('approve-spec')" ${d.spec_approved ? 'disabled' : ''}>${d.spec_approved ? 'Spec Approved ✓' : 'Approve Spec (Gate 1)'}</button>
          <button onclick="action('approve-design')" ${d.design_approved ? 'disabled' : ''}>${d.design_approved ? 'Design Approved ✓' : 'Approve Design (Gate 2)'}</button>
          <button onclick="action('approve')" ${d.pr_md ? '' : 'disabled'}>Approve & Merge PR</button>
          <button class="secondary" onclick="selectRun('${d.run_id}')">Refresh</button>
        </div>
        <table><thead><tr><th>ID</th><th>Role</th><th>State</th><th>Title</th></tr></thead><tbody>${rows}</tbody></table>
        <div class="tabs">
          <button class="${currentTab==='pr'?'':'secondary'}" onclick="currentTab='pr';selectRun('${d.run_id}')">PR.md</button>
          <button class="${currentTab==='spec'?'':'secondary'}" onclick="currentTab='spec';selectRun('${d.run_id}')">spec.md</button>
          <button class="${currentTab==='arch'?'':'secondary'}" onclick="currentTab='arch';selectRun('${d.run_id}')">architecture.md</button>
        </div>
        <pre>${content.replace(/</g,'&lt;')}</pre>
      `;
    }
    async function action(act) {
      if (!currentRun) return;
      const res = await fetch('/api/runs/' + encodeURIComponent(currentRun) + '/' + act, { method: 'POST' });
      const data = await res.json();
      alert(data.message || data.error || 'Done');
      loadRuns();
      selectRun(currentRun);
    }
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

        def do_GET(self) -> None:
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

        def do_POST(self) -> None:
            parsed = urlparse(self.path).path
            parts = [p for p in parsed.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs":
                run_id, act = parts[2], parts[3]
                run_dir = swarm_path / "runs" / run_id
                try:
                    if act in ("approve-spec", "approve-design"):
                        ctrl = PipelineController(
                            run_id=run_id,
                            repo_path=".",
                            artifacts_dir=run_dir / "artifacts",
                            event_log=EventLog(run_dir=run_dir, run_id=run_id),
                            sandbox=MockSandbox(),
                        )
                        if act == "approve-spec":
                            ctrl.approve_spec("Approved via Web Dashboard")
                            self._send_json(200, {"ok": True, "message": f"Spec approved for {run_id}"})
                        else:
                            ctrl.approve_design("Approved via Web Dashboard")
                            self._send_json(200, {"ok": True, "message": f"Design approved for {run_id}"})
                        return
                    if act == "approve":
                        mgr = ApprovalManager(swarm_dir=swarm_path)
                        mgr.approve_run(run_id=run_id)
                        self._send_json(200, {"ok": True, "message": f"PR approved and merged for {run_id}"})
                        return
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
            self._send_json(404, {"error": "Unknown action"})

    return DashboardHandler


def run_dashboard(swarm_dir: str | Path = ".swarm", host: str = "127.0.0.1", port: int = 8787) -> None:
    """Start the blocking DevSwarm Web UI server."""
    server = HTTPServer((host, port), create_dashboard_handler(swarm_dir))
    print(f"🌐 DevSwarm Web Dashboard running at http://{host}:{port}")
    print("   Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n🛑 Dashboard stopped.")
    finally:
        server.server_close()
