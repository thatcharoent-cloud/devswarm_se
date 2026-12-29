"""Offline workflow trial. Scripted workers, real Git and independent CLI checks."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from devswarm.dev_orchestrator import DevOrchestrator
from devswarm.llm.mock_llm import MockLLM
from devswarm.platform.sandbox import MockSandbox

GOAL = "Verify SHA256SUMS release archives and reject traversal or altered files."
DOC = """# Release verifier
Run python verify.py from the directory containing SHA256SUMS and the release archives.
Verify every listed SHA-256 digest. Reject traversal, links, duplicate entries and empty manifests.
Only use trusted checksum manifests. A match does not authenticate the publisher.
"""
PROGRAM = '''"""Check a trusted SHA256SUMS manifest in the current directory."""
import hashlib
import re
import sys
from pathlib import Path


def verify():
    seen = set()
    manifest = Path("SHA256SUMS")
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("Missing or linked manifest")
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
        if not match:
            raise ValueError("Invalid manifest entry")
        expected, name = match.groups()
        path = Path(name)
        if name in seen or path.is_symlink() or not path.is_file():
            raise ValueError(f"Duplicate or unavailable file: {name}")
        seen.add(name)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"Checksum mismatch: {name}")
        print(f"{name} OK")
    if not seen:
        raise ValueError("Empty manifest")


if __name__ == "__main__":
    try:
        verify()
    except (OSError, ValueError) as error:
        sys.exit(str(error))
'''
TEST = '''import hashlib

import pytest

from verify import verify


def test_verify(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "archive"
    data.write_bytes(b"example")
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  archive")
    verify()
    data.write_bytes(b"altered")
    with pytest.raises(ValueError, match="mismatch"):
        verify()
'''
FILES = {"verify.py": PROGRAM, "test_verify.py": TEST}


def scripted_team():
    client = MockLLM()
    tasks = [dict(id=role, title=f"Write {path}", role=role, description=GOAL,
                  write_scope=[path], depends_on=[] if role == "backend" else ["backend"],
                  acceptance_criteria=["Reject altered files"], minutes_budget=2)
             for role, path in zip(("backend", "tester"), FILES, strict=True)]
    client.add_response(content=json.dumps(dict(goal=GOAL, tasks=tasks, assumptions=[])))
    for name, code in FILES.items():
        for tool, args in [("write_file", dict(path=name, content=code)),
                           ("finish_task", dict(summary=f"Added {name}", files_modified=[name]))]:
            client.add_response(tool_calls=[{"function": {"name": tool, "arguments": args}}])
    client.add_response(content=json.dumps(dict(verdict="APPROVE", summary="Scripted trial only",
                        strengths=[], concerns=[], security_assessment="No live review", confidence_score=0.8)))
    return client


def check(repo, sha, archives):
    def read(name):
        return subprocess.check_output(["git", "show", f"{sha}:{name}"], cwd=repo, timeout=10)

    results = []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name, code in FILES.items():
            if read(name) != code.encode():
                raise ValueError("Refusing unexpected code")
            (folder / name).write_text(code)
        env = {"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        subprocess.run([sys.executable, "-I", "-m", "pytest", "-q", "-c", os.devnull,
                        "--confcutdir=.", "-o", "pythonpath=" + tmp, "test_verify.py"],
                       cwd=tmp, env=env, check=True, timeout=30)
        manifest = folder / "SHA256SUMS"
        original = (archives / manifest.name).read_text()
        wheel = "devswarm_se-0.3.0rc1-py3-none-any.whl"
        for name in [wheel, "devswarm_se-0.3.0rc1.tar.gz"]:
            (folder / name).write_bytes((archives / name).read_bytes())

        def case(label, content, success=False):
            manifest.write_text(content)
            result = subprocess.run([sys.executable, "-I", "verify.py"], cwd=tmp, env=env,
                                    timeout=10, capture_output=True, text=True)
            if result.returncode != int(not success) or "Traceback" in result.stderr:
                raise ValueError(f"Unexpected result for {label}")
            results.append(f"{label} passed")

        case("intact", original, True)
        case("empty", "")
        case("duplicate", original + original)
        case("traversal", original.replace(wheel, "../" + wheel))
        (folder / wheel).write_bytes(b"changed")
        case("altered", original)
        (folder / wheel).unlink()
        case("missing", original)
        (folder / wheel).symlink_to(archives / wheel)
        case("symlink", original)
    return "\n".join(results)


async def run(archives):
    root = Path(tempfile.mkdtemp(prefix="release-verifier-")).resolve()
    print(root, flush=True)
    repo = root / "verifier"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, timeout=15, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "core.hooksPath", str(root / "no-hooks"))
    git("config", "user.name", "Trial")
    git("config", "user.email", "trial@example.invalid")
    (repo / "README.md").write_text(DOC)
    git("add", "README.md")
    git("commit", "-qm", "Requirements")
    base = git("rev-parse", "HEAD")
    os.environ["DEVSWARM_LOCAL_RESEARCH"] = "1"

    class TrialSandbox(MockSandbox):
        evidence = ""

        def run_command(self, command, worktree_dir, timeout=30, role_allowlist=None):
            result = super().run_command(command, worktree_dir, timeout, role_allowlist)
            if Path(worktree_dir).resolve() == repo and "pytest" in command.split():
                revision = git("rev-parse", "HEAD")
                self.evidence = revision + "\n" + check(repo, revision, archives)
                result.stdout = self.evidence
            return result

    sandbox = TrialSandbox()
    team = DevOrchestrator(repo_path=repo, goal=GOAL, swarm_dir=root / ".swarm",
                           roles="backend,tester", offline=True, mock_mode=True,
                           client=scripted_team(), sandbox=sandbox)
    if await team.execute_run():
        raise RuntimeError("Run blocked")
    record = json.loads((team.run_dir / "READINESS.json").read_text())
    if (record["state"] != "merge-ready" or git("rev-parse", "main") != base
            or not sandbox.evidence.startswith(record["candidate_sha"] + "\n")):
        raise RuntimeError("Missing evidence or unexpected branch change")
    (team.run_dir / "acceptance.txt").write_text("Scripted agents and review. Real pytest and CLI checks.\n"
                                                 + sandbox.evidence)
    print(sandbox.evidence, root, team.run_id, sep="\n")


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]).resolve()))
