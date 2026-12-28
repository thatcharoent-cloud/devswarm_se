"""
devswarm.gates — Deterministic Quality Gates engine for pre-commit verification.

Stages:
  1. Compile / Syntax Check: bytecode compilation check (python -m py_compile {files}).
  2. Lint Check: static style check (ruff check {files}).
  3. Deterministic Test Suite: unit test execution (pytest -q).
  4. Security Scan:
     - Scan for secrets / tokens (regex matching).
     - AST analysis for dangerous builtins (eval, exec, __import__).
     - High-risk path detection (auth, payments, migrations, CI, dependencies).

If required gates pass:
  - If high-risk changes detected -> route to human approval (NEEDS_HUMAN).
  - Otherwise -> commit and merge.
If required gates fail:
  - Generate structured repair feedback for 1 automated agent retry turn.
  - If repair fails, abort task merge.
"""

from __future__ import annotations

import ast
import fnmatch
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import yaml

from devswarm.platform.config_loader import resolve_config_path
from devswarm.platform.events import SECRET_PATTERNS, redact_secrets, truncate_output
from devswarm.platform.sandbox import CommandResult, Sandbox

logger = logging.getLogger(__name__)

DEFAULT_GATES_CONFIG_PATH = Path("config/gates.yaml")
DEFAULT_POLICY_CONFIG_PATH = Path("config/policy.yaml")


@dataclass
class GateConfig:
    """Configuration for an individual deterministic quality gate."""
    name: str
    enabled: bool = True
    required: bool = True
    description: str = ""
    command: str = ""
    type: str = "command"
    timeout_s: float = 30.0


@dataclass
class GateResult:
    """Execution result for a single quality gate."""
    name: str
    stage: str
    passed: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    error_message: str | None = None
    required: bool = True


@dataclass
class GateSuiteResult:
    """Aggregated outcome of running the deterministic quality gate suite."""
    passed: bool
    results: dict[str, GateResult] = field(default_factory=dict)
    duration_s: float = 0.0
    summary: str = ""
    feedback_prompt: str = ""
    has_high_risk_changes: bool = False
    high_risk_files: list[str] = field(default_factory=list)


# Alias for backward/forward compatibility
QualityGateResult = GateSuiteResult


class BuiltinSecurityScanner:
    """Static security analysis inspecting file diffs, secrets, and AST structures."""

    def __init__(self, high_risk_patterns: list[str] | None = None) -> None:
        self.high_risk_patterns = high_risk_patterns or [
            "*auth*", "*payment*", "*migration*", "*secret*", "*.github/workflows/*",
            "package-lock.json", "poetry.lock", "Pipfile.lock", "requirements.txt",
        ]

    def scan_file_for_secrets(self, path: Path) -> list[str]:
        """Scan file text for hardcoded API keys, private keys, or passwords."""
        if not path.is_file():
            return []
        findings: list[str] = []
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
            for pattern in SECRET_PATTERNS:
                matches = pattern.findall(content)
                if matches:
                    findings.append(f"Hardcoded secret detected matching pattern: {pattern.pattern[:30]}...")
        except Exception as exc:
            findings.append(f"Error reading file for secret scan: {exc}")
        return findings

    def scan_file_for_dangerous_ast(self, path: Path) -> list[str]:
        """Parse Python AST to detect dangerous builtins like eval or exec."""
        if not path.is_file() or path.suffix != ".py":
            return []
        findings: list[str] = []
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(content, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        if node.func.id in ("eval", "exec"):
                            findings.append(
                                f"Disallowed function '{node.func.id}()' called at line {node.lineno}"
                            )
                        elif node.func.id == "__import__":
                            findings.append(
                                f"Dynamic import '__import__()' called at line {node.lineno}"
                            )
        except SyntaxError as exc:
            findings.append(f"Syntax error during AST security analysis: {exc}")
        except Exception as exc:
            findings.append(f"AST scan error: {exc}")
        return findings

    def check_high_risk_paths(self, modified_files: list[str]) -> list[str]:
        """Return list of modified files that match high-risk security patterns."""
        flagged: list[str] = []
        for file_str in modified_files:
            norm = file_str.strip("/\\")
            for pattern in self.high_risk_patterns:
                if fnmatch.fnmatch(norm, pattern) or fnmatch.fnmatch(Path(norm).name, pattern):
                    flagged.append(norm)
                    break
        return sorted(list(set(flagged)))


class GateRunner:
    """Manages the execution of the deterministic quality gate suite."""

    def __init__(
        self,
        sandbox: Sandbox,
        gates_config_path: str | Path = DEFAULT_GATES_CONFIG_PATH,
        policy_config_path: str | Path = DEFAULT_POLICY_CONFIG_PATH,
    ) -> None:
        self.sandbox = sandbox
        self.gates_config_path = resolve_config_path(gates_config_path)
        self.policy_config_path = resolve_config_path(policy_config_path)
        self.gates: dict[str, GateConfig] = {}
        self.high_risk_patterns: list[str] = []
        self._load_configs()
        self.security_scanner = BuiltinSecurityScanner(high_risk_patterns=self.high_risk_patterns)

    def _load_configs(self) -> None:
        """Load gates and security policy configurations."""
        if self.gates_config_path.exists():
            try:
                with open(self.gates_config_path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                gates_dict = data.get("gates", {})
                for name, g_data in gates_dict.items():
                    self.gates[name] = GateConfig(
                        name=name,
                        enabled=bool(g_data.get("enabled", True)),
                        required=bool(g_data.get("required", True)),
                        description=g_data.get("description", ""),
                        command=g_data.get("command", ""),
                        type=g_data.get("type", "command"),
                        timeout_s=float(g_data.get("timeout_s", 30.0)),
                    )
            except Exception as exc:
                logger.error("Failed to load gates config: %s", exc)

        # Fallback default gates if empty
        if not self.gates:
            self.gates = {
                "compile": GateConfig(
                    name="compile",
                    enabled=True,
                    required=True,
                    description="Compile syntax check",
                    command="python -m py_compile {files}",
                    timeout_s=15.0,
                ),
                "test": GateConfig(
                    name="test",
                    enabled=True,
                    required=True,
                    description="Pytest unit tests",
                    command="pytest -q",
                    timeout_s=30.0,
                ),
                "security": GateConfig(
                    name="security",
                    enabled=True,
                    required=True,
                    description="Static security scanner",
                    type="builtin_security_scan",
                    timeout_s=15.0,
                ),
            }

        if self.policy_config_path.exists():
            try:
                with open(self.policy_config_path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                self.high_risk_patterns = data.get("high_risk_paths", [])
            except Exception:
                pass

    async def run_suite(
        self,
        worktree_dir: Path | str,
        modified_files: list[str] | None = None,
        test_scope: list[str] | None = None,
        *,
        include_e2e: bool = True,
    ) -> GateSuiteResult:
        """Execute all enabled gates in deterministic sequence."""
        start_time = time.monotonic()
        worktree_path = Path(worktree_dir).resolve()
        files = modified_files or []

        # Find python files among modified files
        py_files = [f for f in files if f.endswith(".py")]
        if not py_files and not files:
            # Cumulative check fallback: scan worktree for python source files
            ignored_dirs = {".git", ".swarm", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
            py_files = [
                str(p.relative_to(worktree_path))
                for p in worktree_path.rglob("*.py")
                if not any(part in ignored_dirs or part.startswith(".") for part in p.relative_to(worktree_path).parts)
            ]
        files_arg = " ".join(py_files) if py_files else "."
        stacks = self._detect_project_stacks(worktree_path, files, py_files)
        stack = stacks[0]

        suite_results: dict[str, GateResult] = {}
        all_passed = True
        failing_gates: list[str] = []

        # Check for high-risk path changes
        high_risk_flagged = self.security_scanner.check_high_risk_paths(files)
        has_high_risk = len(high_risk_flagged) > 0

        e2e_override = os.getenv("DEVSWARM_E2E_CMD", "").strip() if include_e2e else ""
        require_e2e = include_e2e and os.getenv("DEVSWARM_E2E_REQUIRED", "").strip().lower() in ("1", "true", "yes")
        gates = self.gates
        if (e2e_override or require_e2e) and "e2e" not in gates:
            gates = {**gates, "e2e": GateConfig(name="e2e", enabled=False, required=False, timeout_s=60)}

        for gate_name, gate in gates.items():
            is_e2e = gate_name == "e2e"
            if is_e2e and not include_e2e:
                continue
            enabled = gate.enabled or (is_e2e and (e2e_override or require_e2e))
            if not enabled:
                continue
            required = gate.required or (is_e2e and require_e2e)

            gate_start = time.monotonic()
            e2e_command = (e2e_override or gate.command).strip() if is_e2e else ""

            if is_e2e and not e2e_command:
                res = GateResult(
                    name=gate_name,
                    stage=gate_name,
                    passed=False,
                    exit_code=1,
                    error_message="No end-to-end command configured. Set DEVSWARM_E2E_CMD or gates.e2e.command.",
                    required=required,
                )
            elif gate.type == "builtin_security_scan" or gate_name == "security":
                # Builtin Security Scan
                sec_errors: list[str] = []
                # Scan modified files, or recursively scan all non-ignored repo source files on cumulative check
                target_paths = [worktree_path / f for f in files if (worktree_path / f).exists()]
                if not target_paths:
                    ignored_dirs = {".git", ".swarm", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
                    target_paths = [
                        p
                        for p in worktree_path.rglob("*.py")
                        if not any(part in ignored_dirs or part.startswith(".") for part in p.relative_to(worktree_path).parts)
                    ]

                for p in target_paths:
                    sec_errors.extend(self.security_scanner.scan_file_for_secrets(p))
                    sec_errors.extend(self.security_scanner.scan_file_for_dangerous_ast(p))

                gate_duration = time.monotonic() - gate_start
                passed = len(sec_errors) == 0

                res = GateResult(
                    name=gate_name,
                    stage="security",
                    passed=passed,
                    exit_code=0 if passed else 1,
                    stdout="No security violations detected." if passed else "",
                    stderr="\n".join(sec_errors) if sec_errors else "",
                    duration_s=gate_duration,
                    error_message=None if passed else f"Security violations: {sec_errors[0]}",
                    required=required,
                )
            else:
                # Command gate executed inside sandbox
                cmd = e2e_command if is_e2e else self._resolve_gate_command(
                    gate_name, gate.command, stack, worktree_path, files_arg, test_scope
                )
                if cmd is None:
                    res = GateResult(
                        name=gate_name,
                        stage=gate_name,
                        passed=True,
                        exit_code=0,
                        stdout=f"No applicable files to verify for {gate_name} gate.",
                        stderr="",
                        duration_s=0.0,
                        error_message=None,
                        required=required,
                    )
                    if gate_name == "compile":
                        web_errs = self._check_web_syntax(worktree_path, files)
                        if web_errs:
                            res.passed = False
                            res.exit_code = 1
                            res.stderr = "\n".join(web_errs)
                            res.error_message = f"Web syntax validation failed: {web_errs[0]}"
                    suite_results[gate_name] = res
                    if required and not res.passed:
                        all_passed = False
                        failing_gates.append(gate_name)
                    continue

                res_cmd = self.sandbox.run_command(
                    command=cmd,
                    worktree_dir=worktree_path,
                    timeout=gate.timeout_s,
                )

                gate_duration = time.monotonic() - gate_start
                passed = res_cmd.exit_code == 0 and not getattr(res_cmd, "timed_out", False) and not getattr(res_cmd, "denied", False)

                # Pytest exit code 5 means zero tests were collected.
                # Only tolerate exit code 5 during early mid-task non-test edits when zero test files exist yet.
                # Final cumulative checks (modified_files == [] and no test_scope) or scoped test runs MUST fail on empty collection.
                if gate_name == "test" and res_cmd.exit_code == 5:
                    test_files = list(worktree_path.glob("**/test_*.py")) + list(worktree_path.glob("**/*_test.py"))
                    is_cumulative_final = not modified_files and not test_scope
                    has_test_file_changes = any(
                        Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py")
                        for f in modified_files or []
                    )
                    if not test_files and not is_cumulative_final and not test_scope and not has_test_file_changes:
                        passed = True

                stderr_text = redact_secrets(res_cmd.stderr)
                if is_e2e and required and passed and not re.search(
                    r"\b[1-9]\d* passed\b|::\S+\s+PASSED\b|^PASSED\s+\S+::",
                    res_cmd.stdout + "\n" + res_cmd.stderr, re.MULTILINE,
                ):
                    passed = False
                    error_msg = "Required end-to-end gate has no passing test evidence"
                    stderr_text = error_msg
                elif gate_name == "test" and res_cmd.exit_code == 5 and not passed:
                    error_msg = "Pytest collected 0 tests (exit code 5); acceptance tests are missing or uncollectable."
                else:
                    error_msg = None if passed else f"Command '{cmd}' failed with exit code {res_cmd.exit_code}"

                if gate_name == "compile":
                    web_errs = self._check_web_syntax(worktree_path, files)
                    if web_errs:
                        passed = False
                        joined = "\n".join(web_errs)
                        stderr_text = f"{stderr_text}\n{joined}".strip() if stderr_text else joined
                        error_msg = error_msg or f"Web syntax validation failed: {web_errs[0]}"

                res = GateResult(
                    name=gate_name,
                    stage=gate_name,
                    passed=passed,
                    exit_code=res_cmd.exit_code if passed or res_cmd.exit_code != 0 else 1,
                    stdout=redact_secrets(res_cmd.stdout),
                    stderr=stderr_text,
                    duration_s=gate_duration,
                    error_message=error_msg,
                    required=required,
                )

            suite_results[gate_name] = res

            if required and not res.passed:
                all_passed = False
                failing_gates.append(gate_name)

            # In mixed-stack repos (e.g. Python API + Node web frontend), also execute secondary stack checks
            if not is_e2e and gate.type != "builtin_security_scan" and gate_name != "security":
                for extra_stack in stacks[1:]:
                    extra_cmd = self._resolve_gate_command(gate_name, gate.command, extra_stack, worktree_path, files_arg, test_scope)
                    if not extra_cmd:
                        continue
                    extra_start = time.monotonic()
                    extra_res_cmd = self.sandbox.run_command(
                        command=extra_cmd,
                        worktree_dir=worktree_path,
                        timeout=gate.timeout_s,
                    )
                    extra_passed = (
                        extra_res_cmd.exit_code == 0
                        and not getattr(extra_res_cmd, "timed_out", False)
                        and not getattr(extra_res_cmd, "denied", False)
                    )
                    if gate_name == "test" and extra_res_cmd.exit_code == 5:
                        test_files = list(worktree_path.glob("**/test_*.py")) + list(worktree_path.glob("**/*_test.py"))
                        if not test_files and modified_files and not test_scope:
                            extra_passed = True
                    extra_key = f"{gate_name}:{extra_stack}"
                    extra_gate_res = GateResult(
                        name=extra_key,
                        stage=gate_name,
                        passed=extra_passed,
                        exit_code=extra_res_cmd.exit_code if extra_passed or extra_res_cmd.exit_code != 0 else 1,
                        stdout=redact_secrets(extra_res_cmd.stdout),
                        stderr=redact_secrets(extra_res_cmd.stderr),
                        duration_s=time.monotonic() - extra_start,
                        error_message=None if extra_passed else f"[{extra_stack}] Command '{extra_cmd}' failed with exit code {extra_res_cmd.exit_code}",
                        required=gate.required,
                    )
                    suite_results[extra_key] = extra_gate_res
                    if gate.required and not extra_gate_res.passed:
                        all_passed = False
                        failing_gates.append(extra_key)

        total_duration = time.monotonic() - start_time

        # Formulate feedback prompt for agent repair
        feedback_prompt = ""
        if not all_passed:
            feedback_parts = [
                "❌ DETERMINISTIC QUALITY GATES FAILED",
                "Your changes must pass all required quality gates before merging. Please repair the following issues:\n",
            ]
            for fg in failing_gates:
                r = suite_results[fg]
                feedback_parts.append(f"--- [Gate: {fg.upper()}] ---")
                if r.error_message:
                    feedback_parts.append(f"Error: {r.error_message}")
                if r.stderr.strip():
                    feedback_parts.append(f"STDERR:\n{r.stderr.strip()}")
                if r.stdout.strip():
                    feedback_parts.append(f"STDOUT:\n{r.stdout.strip()}")
                feedback_parts.append("")

            feedback_parts.append("Inspect the files, fix the syntax/test/security errors, and call finish_task when resolved.")
            feedback_prompt = "\n".join(feedback_parts)

        summary_status = "PASSED" if all_passed else f"FAILED ({', '.join(failing_gates)})"
        summary = f"Quality Gates {summary_status} in {total_duration:.2f}s"

        return GateSuiteResult(
            passed=all_passed,
            results=suite_results,
            duration_s=total_duration,
            summary=summary,
            feedback_prompt=feedback_prompt,
            has_high_risk_changes=has_high_risk,
            high_risk_files=high_risk_flagged,
        )

    @staticmethod
    def _check_web_syntax(worktree_path: Path, files: list[str]) -> list[str]:
        """Validate inline <script> blocks in modified HTML files and standalone .js files."""
        web_targets = [
            f for f in files
            if f.lower().endswith((".html", ".htm", ".js")) and (worktree_path / f).is_file()
        ]
        if not web_targets:
            return []

        class _ScriptExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.in_script = False
                self.has_src = False
                self.is_module = False
                self.start_line = 1
                self.blocks: list[tuple[int, bool, str]] = []
                self.buf: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag.lower() == "script":
                    attr_dict = {k.lower(): (v or "") for k, v in attrs}
                    script_type = attr_dict.get("type", "").strip().lower()
                    # Skip non-JS data blocks such as application/json
                    is_non_js = bool(script_type and script_type not in ("module", "text/javascript", "application/javascript"))
                    self.in_script = True
                    self.has_src = bool(attr_dict.get("src")) or is_non_js
                    self.is_module = script_type == "module"
                    self.start_line = self.getpos()[0]
                    self.buf = []

            def handle_data(self, data: str) -> None:
                if self.in_script and not self.has_src:
                    self.buf.append(data)

            def handle_endtag(self, tag: str) -> None:
                if tag.lower() == "script" and self.in_script:
                    if not self.has_src:
                        code = "".join(self.buf)
                        if code.strip():
                            self.blocks.append((self.start_line, self.is_module, code))
                    self.in_script = False
                    self.has_src = False
                    self.is_module = False
                    self.buf = []

        errors: list[str] = []
        node_bin = shutil.which("node")

        for rel in web_targets:
            path = worktree_path / rel
            text = path.read_text(encoding="utf-8", errors="ignore")
            if rel.lower().endswith(".js"):
                scripts = [(1, False, text)]
            else:
                parser = _ScriptExtractor()
                parser.feed(text)
                parser.close()
                if parser.in_script:
                    errors.append(f"{rel}:{parser.start_line}: unclosed <script> tag")
                    continue
                scripts = parser.blocks

            if not node_bin:
                continue
            for start_line, is_module, code in scripts:
                try:
                    cmd = [node_bin, "--check", "--input-type=module"] if is_module else [node_bin, "--check"]
                    proc = subprocess.run(
                        cmd,
                        input=code,
                        text=True,
                        capture_output=True,
                        timeout=10,
                    )
                    if proc.returncode != 0:
                        msg = (proc.stderr or proc.stdout).strip().splitlines()
                        detail = "; ".join(msg[:4]) if msg else "JavaScript syntax error"
                        errors.append(f"{rel} (script starting line {start_line}): {detail}")
                except Exception as exc:
                    logger.debug("node --check skipped for %s: %s", rel, exc)

        return errors

    @staticmethod
    def _detect_project_stacks(worktree_path: Path, files: list[str], py_files: list[str]) -> list[str]:
        """Detect all applicable language/runtime stacks present in modified files or repository root."""
        primary = GateRunner._detect_project_stack(worktree_path, files, py_files)
        stacks: list[str] = [primary]

        has_py = bool(py_files) or any(
            (worktree_path / marker).exists() for marker in ("pyproject.toml", "requirements.txt", "pytest.ini", "setup.py")
        )
        has_node = (worktree_path / "package.json").exists() or any(
            f.endswith((".ts", ".tsx", ".jsx")) for f in files
        )
        has_go = (worktree_path / "go.mod").exists() or any(f.endswith(".go") for f in files)
        has_rust = (worktree_path / "Cargo.toml").exists() or any(f.endswith(".rs") for f in files)

        if has_py and "python" not in stacks:
            stacks.append("python")
        if has_node and "node" not in stacks:
            stacks.append("node")
        if has_go and "go" not in stacks:
            stacks.append("go")
        if has_rust and "rust" not in stacks:
            stacks.append("rust")
        return stacks

    @staticmethod
    def _detect_project_stack(worktree_path: Path, files: list[str], py_files: list[str]) -> str:
        """Detect primary stack for the modified files / repository."""
        if py_files:
            return "python"
        if (worktree_path / "package.json").exists() or any(
            f.endswith((".ts", ".tsx", ".jsx")) for f in files
        ):
            return "node"
        if (worktree_path / "go.mod").exists() or any(f.endswith(".go") for f in files):
            return "go"
        if (worktree_path / "Cargo.toml").exists() or any(f.endswith(".rs") for f in files):
            return "rust"
        return "python"

    @staticmethod
    def _resolve_gate_command(
        gate_name: str,
        default_command: str,
        stack: str,
        worktree_path: Path,
        files_arg: str,
        test_scope: list[str] | None,
    ) -> str | None:
        """Resolve the gate command for the detected project stack."""
        if stack == "python":
            if "{files}" in default_command and files_arg == ".":
                return None
            cmd = default_command.replace("{files}", files_arg)
            if gate_name == "test" and test_scope is not None:
                if not test_scope:
                    return None
                cmd = f"{default_command.replace('{files}', '').strip()} {' '.join(test_scope)}".strip()
            return cmd

        stack_commands: dict[str, dict[str, str | None]] = {
            "node": {
                "compile": "npx tsc --noEmit" if (worktree_path / "tsconfig.json").exists() else None,
                "lint": "npm run lint --if-present",
                "test": "npm test",
            },
            "go": {
                "compile": "go build ./...",
                "lint": "go vet ./...",
                "test": "go test ./...",
            },
            "rust": {
                "compile": "cargo check",
                "lint": "cargo clippy -- -D warnings",
                "test": "cargo test",
            },
        }
        if stack == "node" and not (worktree_path / "package.json").exists() and gate_name in ("lint", "test"):
            return None
        if stack in stack_commands and gate_name in stack_commands[stack]:
            return stack_commands[stack][gate_name]
        return default_command.replace("{files}", files_arg) or None

