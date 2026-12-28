"""
devswarm.platform.worktrees — Git worktree and branch isolation manager.

Security principles:
  1. Agents NEVER run git commands directly. All branching, committing, and merging
     are executed exclusively by this platform module.
  2. The swarm NEVER merges into or pushes to the repository's default branch.
  3. Every task gets an isolated branch and worktree: .swarm/worktrees/<run_id>/<task_id>.
  4. Changes are merged into the integration branch `swarm/<run_id>` in dependency order.
  5. Merge conflicts are strictly detected and flagged as `needs_human` (never auto-resolved).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devswarm.tools.fs_tools import is_protected_path

logger = logging.getLogger(__name__)

SWARM_COMMITTER_NAME = "Swarm Platform"
SWARM_COMMITTER_EMAIL = "swarm@local"


class GitWorktreeError(Exception):
    """Base exception for Git worktree operations."""


class GitConflictError(GitWorktreeError):
    """Raised when a task branch cannot be merged cleanly without conflict."""


@dataclass
class WorktreeSession:
    """Active worktree location and branch metadata for a task."""
    run_id: str
    task_id: str
    worktree_path: Path
    branch_name: str
    integration_branch: str
    base_commit: str


class WorktreeManager:
    """Manages git branches and worktrees for tasks in a run."""

    def __init__(self, repo_path: Path | str, run_id: str, swarm_dir: Path | str = ".swarm") -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", run_id) or ".." in run_id:
            raise GitWorktreeError("Invalid run ID")
        self.repo_path = Path(repo_path).resolve()
        self.frozen_tests: dict[str, str] = {}
        self.run_id = run_id
        self.swarm_dir = Path(swarm_dir).resolve()
        self.worktrees_root = self.swarm_dir / "worktrees" / run_id
        self.integration_branch = f"swarm/{run_id}"
        self._base_commit: str = ""

    @property
    def base_commit(self) -> str:
        if not self._base_commit:
            _, head_commit, _ = self._run_git(["rev-parse", "HEAD"], check=False)
            self._base_commit = head_commit
        return self._base_commit

    @base_commit.setter
    def base_commit(self, val: str) -> None:
        self._base_commit = val

    def _run_git(self, args: list[str], cwd: Path | None = None, check: bool = True) -> tuple[int, str, str]:
        """Execute a git command safely in repo or worktree."""
        exec_cwd = str(cwd or self.repo_path)
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = SWARM_COMMITTER_NAME
        env["GIT_AUTHOR_EMAIL"] = SWARM_COMMITTER_EMAIL
        env["GIT_COMMITTER_NAME"] = SWARM_COMMITTER_NAME
        env["GIT_COMMITTER_EMAIL"] = SWARM_COMMITTER_EMAIL

        res = subprocess.run(
            ["git"] + args,
            cwd=exec_cwd,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if check and res.returncode != 0:
            raise GitWorktreeError(
                f"git {' '.join(args)} failed in {exec_cwd} (exit {res.returncode}): {res.stderr.strip()}"
            )
        return res.returncode, res.stdout if "-z" in args else res.stdout.strip(), res.stderr.strip()

    def ensure_clean_repo(self, allow_dirty_on_resume: bool = False) -> str:
        """Verify the repo is git-initialized and has no uncommitted changes."""
        # 1. Check directory existence and git repo status
        if not self.repo_path.exists():
            self.repo_path.mkdir(parents=True, exist_ok=True)

        rc, out, _ = self._run_git(["rev-parse", "--is-inside-work-tree"], check=False)
        if rc != 0 or out != "true":
            logger.info("Initializing new git repository at %s", self.repo_path)
            self._run_git(["init", "-b", "main"])
            self._run_git(["commit", "--allow-empty", "-m", "Initial commit"])

        # Ignore only untracked transient files. A cleanliness check must not
        # modify the user's checkout, even for tracked OS metadata.
        _, status_out, _ = self._run_git(["status", "--porcelain"])
        relevant_lines = [
            line for line in status_out.strip().splitlines()
            if line.strip() and not (line.startswith("?? ") and self._is_transient_path(line[3:]))
        ]
        if relevant_lines:
            status_text = "\n".join(relevant_lines)
            rc_curr, curr_b, _ = self._run_git(["branch", "--show-current"], check=False)
            on_integration = rc_curr == 0 and curr_b.strip() == self.integration_branch
            if allow_dirty_on_resume and on_integration:
                logger.info(
                    "Resuming integration branch '%s' with uncommitted worktree changes (%s); committing checkpoint cleanly.",
                    self.integration_branch,
                    status_text.replace("\n", ", "),
                )
                self.commit_integration_changes("Checkpoint uncommitted changes on integration branch resume")
            else:
                raise GitWorktreeError(
                    f"Repository has uncommitted changes. Refusing silent auto-commit on non-integration branch:\n{status_text}"
                )

        # 3. Get current commit (or create initial empty commit if empty repository)
        rc_head, head_commit, _ = self._run_git(["rev-parse", "HEAD"], check=False)
        if rc_head != 0:
            logger.info("Git repository at %s has no commits; creating initial commit", self.repo_path)
            self._run_git(["commit", "--allow-empty", "-m", "Initial commit"])
            _, head_commit, _ = self._run_git(["rev-parse", "HEAD"])
        return head_commit

    def setup_integration_branch(self, base_commit: str | None = None, allow_dirty_on_resume: bool = False) -> str:
        """Create integration branch swarm/<run_id> from current HEAD and switch to it."""
        # Check if integration branch already exists
        rc, _, _ = self._run_git(["rev-parse", "--verify", self.integration_branch], check=False)
        if rc == 0:
            rc_curr, curr_b, _ = self._run_git(["branch", "--show-current"], check=False)
            if rc_curr == 0 and curr_b.strip() == self.integration_branch:
                return self.integration_branch
            self._run_git(["checkout", self.integration_branch])
            return self.integration_branch

        base = base_commit or self.ensure_clean_repo(allow_dirty_on_resume=allow_dirty_on_resume)
        self._run_git(["checkout", "-b", self.integration_branch, base])
        if not self._base_commit:
            self._base_commit = self._run_git(["rev-parse", "HEAD"])[1]
        logger.info("Created and switched to integration branch '%s' at %s", self.integration_branch, base[:8])
        return self.integration_branch

    _TRANSIENT_PATTERNS = (
        "__pycache__",
        "*/__pycache__/*",
        "*.pyc",
        ".pytest_cache",
        "*/.pytest_cache/*",
        ".ruff_cache",
        "*/.ruff_cache/*",
        ".DS_Store",
        "*/.DS_Store",
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*id_rsa*",
        ".swarm",
        ".swarm/**",
    )

    @staticmethod
    def _is_transient_path(rel_path: str) -> bool:
        parts = Path(rel_path).parts
        return (
            "__pycache__" in parts
            or ".pytest_cache" in parts
            or ".ruff_cache" in parts
            or Path(rel_path).name == ".DS_Store"
            or rel_path.endswith(".pyc")
        )

    def candidate_paths(self, candidate_sha: str) -> list[str]:
        """Keep both sides of renames when evaluating a candidate's risk."""
        _, paths, _ = self._run_git([
            "diff", "--name-only", "--no-renames", "-z", self.base_commit, candidate_sha, "--",
        ])
        return [path for path in paths.split("\0") if path]

    def get_changed_files(self, task_id: str | None = None, cwd: Path | None = None) -> list[str]:
        """Return actual non-transient modified, staged, or untracked files in git worktree."""
        target_cwd = cwd or (self._task_dir(task_id) if task_id else self.repo_path)
        if not target_cwd.exists():
            return []
        changed: list[str] = []
        queries = (
            ["diff", "--name-only", "--no-renames", "-z", "HEAD"],
            ["diff", "--cached", "--no-renames", "--name-only", "-z"],
            ["ls-files", "--others", "--exclude-standard", "-z"],
        )
        for q in queries:
            _, out, _ = self._run_git(q, cwd=target_cwd)
            for fpath in out.split("\0"):
                if not fpath or (q[0] == "ls-files" and self._is_transient_path(fpath)):
                    continue
                if fpath not in changed:
                    changed.append(fpath)
        return changed

    @staticmethod
    def matches_scope(path: str, scope: list[str]) -> bool:
        """Use the same file, directory and glob rules for review and commit."""
        name = path.removeprefix("./")
        for entry in scope:
            pattern = entry.strip().replace("\\", "/").removeprefix("./")
            if not pattern:
                continue
            prefix = pattern.rstrip("/")
            if name == prefix or name.startswith(f"{prefix}/"):
                return True
            if ("*" in pattern or "?" in pattern) and fnmatch.fnmatch(name, pattern):
                return True
        return False

    def enforce_write_scope(
        self,
        task_id: str,
        write_scope: list[str],
    ) -> list[str]:
        """
        Inspect real git changes in task worktree and block commits that modify files outside write_scope.
        Returns verified list of changed file paths.
        """
        changed = self.get_changed_files(task_id=task_id)
        if not write_scope and changed:
            raise GitWorktreeError("No write_scope for modified files")

        norm_scope = [s.strip().replace("\\", "/").removeprefix("./") for s in write_scope if s.strip()]
        out_of_scope: list[str] = []
        for fpath in changed:
            if fpath in self.frozen_tests or is_protected_path(fpath) or (self._task_dir(task_id) / fpath).is_symlink():
                raise GitWorktreeError(f"Protected or frozen file in task changes: {fpath}")
            if not self.matches_scope(fpath, norm_scope):
                out_of_scope.append(fpath)

        if out_of_scope:
            raise GitWorktreeError(
                f"Task '{task_id}' modified files outside write_scope ({norm_scope}): {out_of_scope}"
            )
        return changed

    def _stage_clean_changes(self, cwd: Path | None = None) -> bool:
        """Stage modifications while excluding transient cache/OS files. Returns True if anything is staged."""
        self._run_git(["add", "-A"], cwd=cwd)
        for pat in self._TRANSIENT_PATTERNS:
            self._run_git(["reset", "-q", "HEAD", "--", pat], cwd=cwd, check=False)
        rc, _, _ = self._run_git(["diff", "--cached", "--quiet"], cwd=cwd, check=False)
        return rc != 0

    def commit_integration_changes(self, message: str) -> str | None:
        """Stage and commit changes directly on the integration branch."""
        if not self._stage_clean_changes():
            return None
        commit_msg = f"[devswarm:pre-impl] {message}"
        self._run_git(["commit", "-m", commit_msg])
        _, commit_hash, _ = self._run_git(["rev-parse", "HEAD"])
        logger.info("Committed pre-implementation changes to integration branch: %s", commit_hash[:8])
        return commit_hash

    def _task_dir(self, task_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", task_id) or ".." in task_id:
            raise GitWorktreeError("Invalid task ID")
        path = self.worktrees_root / task_id
        if path.resolve() != path:
            raise GitWorktreeError("Refusing a symlinked task directory")
        return path

    def create_task_worktree(self, task_id: str, *, require_clean_base: bool = False) -> WorktreeSession:
        """Create an isolated branch and worktree for task_id based off integration_branch."""
        self.setup_integration_branch()

        task_branch = f"swarm-task/{self.run_id}/{task_id}"
        worktree_dir = self._task_dir(task_id)

        if worktree_dir.exists():
            raise GitWorktreeError("Existing task worktree requires inspection before retry")

        worktree_dir.parent.mkdir(parents=True, exist_ok=True)

        # Check if task branch exists; if missing or strictly behind integration_branch
        # (no unmerged task commits), align it to integration_branch so resumed/retried
        # tasks do not run against stale pre-cleanup/pre-merge snapshots.
        rc, _, _ = self._run_git(["rev-parse", "--verify", task_branch], check=False)
        if rc != 0:
            self._run_git(["branch", task_branch, self.integration_branch])
        else:
            anc_rc, _, _ = self._run_git(
                ["merge-base", "--is-ancestor", task_branch, self.integration_branch],
                check=False,
            )
            if anc_rc == 0:
                self._run_git(["branch", "-f", task_branch, self.integration_branch])
            elif require_clean_base:
                raise GitWorktreeError("Unmerged task branch requires human inspection before retry")
            else:
                logger.warning("Opening preserved checkpoint for manual inspection: %s", task_branch)

        # Create git worktree
        self._run_git(["worktree", "add", str(worktree_dir), task_branch])
        logger.info("Created worktree for '%s' at %s", task_id, worktree_dir)

        _, base_commit, _ = self._run_git(["rev-parse", "HEAD"], cwd=worktree_dir)

        return WorktreeSession(
            run_id=self.run_id,
            task_id=task_id,
            worktree_path=worktree_dir,
            branch_name=task_branch,
            integration_branch=self.integration_branch,
            base_commit=base_commit,
        )

    def commit_changes(self, task_id: str, message: str, write_scope: list[str] | None = None) -> str | None:
        """Stage all modified files in the task worktree (enforcing write_scope if set) and create a commit."""
        worktree_dir = self._task_dir(task_id)
        if not worktree_dir.exists():
            raise GitWorktreeError(f"Worktree for task {task_id} does not exist at {worktree_dir}")

        # Verify actual git changes stay within write_scope (prevents out-of-scope edits via run_command)
        if write_scope is not None:
            self.enforce_write_scope(task_id=task_id, write_scope=write_scope)

        # Check status
        _, status_out, _ = self._run_git(["status", "--porcelain"], cwd=worktree_dir)
        if not status_out.strip():
            logger.info("No modifications to commit in worktree %s", task_id)
            return None

        # Stage and commit (excluding transient caches/OS files)
        if not self._stage_clean_changes(cwd=worktree_dir):
            logger.info("No non-transient modifications to commit in worktree %s", task_id)
            return None
        commit_msg = f"[devswarm:{task_id}] {message}"
        self._run_git(["commit", "-m", commit_msg], cwd=worktree_dir)

        _, commit_hash, _ = self._run_git(["rev-parse", "HEAD"], cwd=worktree_dir)
        logger.info("Committed changes for %s: %s", task_id, commit_hash[:8])
        return commit_hash

    def merge_task_branch(self, task_id: str) -> str:
        """Merge task branch into integration branch. Raises GitConflictError if merge fails."""
        task_branch = f"swarm-task/{self.run_id}/{task_id}"

        # 1. Switch repo or a temporary worktree to integration_branch to test/execute merge
        # Run merge in the repository root or dedicated integration worktree
        rc, _, _ = self._run_git(["checkout", self.integration_branch], check=False)
        if rc != 0:
            raise GitWorktreeError(f"Could not switch to integration branch '{self.integration_branch}'")

        # 2. Attempt merge with conflict detection
        merge_msg = f"Merge task {task_id} into {self.integration_branch}"
        m_rc, m_out, m_err = self._run_git(
            ["merge", "--no-ff", "-m", merge_msg, task_branch],
            check=False,
        )

        if m_rc != 0:
            # Abort merge immediately on conflict
            self._run_git(["merge", "--abort"], check=False)
            logger.error("Merge conflict detected while merging '%s' into '%s'", task_branch, self.integration_branch)
            raise GitConflictError(
                f"Merge conflict detected merging {task_branch} into {self.integration_branch}: {m_out} {m_err}"
            )

        _, merge_commit, _ = self._run_git(["rev-parse", "HEAD"])
        logger.info("Merged %s into %s (commit %s)", task_branch, self.integration_branch, merge_commit[:8])
        return merge_commit

    def remove_worktree(self, task_id: str) -> None:
        """Remove a task worktree safely."""
        worktree_dir = self._task_dir(task_id)
        if worktree_dir.exists():
            self._run_git(["worktree", "remove", "--force", str(worktree_dir)], check=False)
            if worktree_dir.exists():
                shutil.rmtree(worktree_dir, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)

    def cleanup_all(self) -> None:
        """Remove all task worktrees for this run."""
        if self.worktrees_root.exists():
            for child in self.worktrees_root.iterdir():
                if child.is_dir():
                    self.remove_worktree(child.name)
            shutil.rmtree(self.worktrees_root, ignore_errors=True)
        self._run_git(["worktree", "prune"], check=False)
