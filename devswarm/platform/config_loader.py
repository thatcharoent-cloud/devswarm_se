"""
devswarm.platform.config_loader — Packaged YAML resolution and deterministic config validation.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

PACKAGE_DEFAULT_CONFIG_DIR = Path(__file__).resolve().parent.parent / "default_config"
REQUIRED_CONFIG_FILES = (
    "roles.yaml",
    "models.yaml",
    "policy.yaml",
    "gates.yaml",
    "providers.yaml",
)


def resolve_config_path(config_path: str | Path, repo_path: str | Path | None = None) -> Path:
    """
    Resolve a config path cleanly across local checkouts and installed wheels:
      1. Exact path as provided if it exists on disk.
      2. Relative to repo_path if provided and present there.
      3. Bundled default_config/<filename> packaged inside the wheel.
    """
    raw = Path(config_path)
    if raw.exists():
        return raw

    if repo_path is not None:
        candidate_repo = Path(repo_path) / raw
        if candidate_repo.exists():
            return candidate_repo
        candidate_cfg = Path(repo_path) / "config" / raw.name
        if candidate_cfg.exists():
            return candidate_cfg

    if raw.is_absolute() or raw.parent not in (Path("."), Path("config")):
        return raw
    bundled = PACKAGE_DEFAULT_CONFIG_DIR / raw.name
    if bundled.exists():
        return bundled

    return raw


def read_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"Missing configuration file: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        # Parser exceptions can quote secret-bearing lines from malformed files.
        raise ValueError(f"{path.name}: unreadable file or invalid YAML syntax") from None
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{path.name}: expected a non-empty YAML mapping")
    return data


def validate_bindings(config: dict, role_config: dict) -> list[str]:
    """Single routing contract for validation and the runtime registry."""
    providers = config.get("providers")
    if not isinstance(providers, dict) or not providers:
        return ["providers.yaml: 'providers' must be a non-empty mapping"]
    errors = []
    for name, entry in providers.items():
        if not isinstance(name, str) or not name.strip() or name.lower() in {"mock", "ollama"}:
            errors.append("providers.yaml: invalid or reserved provider name")
            continue
        if not isinstance(entry, dict) or entry.get("type") not in (
            "anthropic", "openai", "openai_compatible", "deepseek", "gemini"
        ):
            errors.append(f"providers.yaml: unsupported provider type for {name}")
            continue
        try:
            endpoint = urlsplit(str(entry.get("base_url", "")))
            if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None or endpoint.query or endpoint.fragment:
                raise ValueError
            _ = endpoint.port
        except ValueError:
            errors.append(f"providers.yaml: {name} requires an HTTPS base_url without credentials")
        if "api_key" in entry or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(entry.get("api_key_env") or "")):
            errors.append(f"providers.yaml: use only an api_key_env variable name for {name}")
        timeout, retries = entry.get("default_timeout_s", 60), entry.get("max_retries", 3)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0 or type(retries) is not int or retries < 0:
            errors.append(f"providers.yaml: invalid timeout or retries for {name}")
    models = config.get("models", {})
    if not isinstance(models, dict):
        return [*errors, "providers.yaml: models must be a mapping"]
    for model, details in models.items():
        if not isinstance(details, dict) or not isinstance(details.get("provider"), str) or details["provider"] not in providers:
            errors.append(f"providers.yaml: model {model} references unknown provider")
    roles = role_config.get("roles")
    if not isinstance(roles, dict) or not roles:
        return [*errors, "roles.yaml: roles must be a non-empty mapping"]
    for role, entry in roles.items():
        if not isinstance(entry, dict):
            errors.append(f"roles.yaml: role {role} must be a mapping")
            continue
        budget = entry.get("budget_usd", 0)
        if type(budget) not in (float, int) or not math.isfinite(budget) or budget < 0:
            errors.append(f"roles.yaml: invalid budget_usd for {role}")
        provider, model = entry.get("provider"), entry.get("model")
        if not isinstance(provider, str) or provider not in providers:
            errors.append(f"roles.yaml: role {role} references missing or unknown provider")
        elif not isinstance(model, str) or not model.strip() or model == "<set model id>":
            errors.append(f"roles.yaml: set an explicit model for {role}")
        elif model in models and isinstance(models[model], dict) and models[model].get("provider") != provider:
            errors.append(f"roles.yaml: model/provider mismatch for {role}")
    return errors


class GateConfigurationError(ValueError):
    """The configured suite cannot be used safely."""


def validated_gates(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate the entire suite before accepting any gate at runtime."""
    gates = config.get("gates")
    if not isinstance(gates, dict) or not gates:
        raise GateConfigurationError("gates.yaml: 'gates' must be a non-empty mapping")
    for name, gate in gates.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(gate, dict):
            raise GateConfigurationError("gates.yaml: each named gate must be a mapping")
        for key in ("enabled", "required"):
            if not isinstance(gate.get(key, True), bool):
                raise GateConfigurationError(f"gates.yaml: {name}.{key} must be boolean")
        timeout = gate.get("timeout_s", 30)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise GateConfigurationError(f"gates.yaml: invalid timeout_s for {name}")
        if name in {"compile", "lint", "test", "e2e"} and gate.get("type", "command") != "command":
            raise GateConfigurationError(f"gates.yaml: {name} must be a command gate")
        command = gate.get("command", "")
        if not isinstance(command, str):
            raise GateConfigurationError(f"gates.yaml: command for {name} must be a string")
        if gate.get("enabled", True) and name not in ("security", "e2e") and not command.strip():
            raise GateConfigurationError(f"gates.yaml: missing command for {name}")
    return gates


def validate_all_configs(base_dir: str | Path | None = None) -> tuple[bool, list[str], dict[str, str]]:
    """
    Validate all 5 core DevSwarm YAML configurations (syntax, schema keys, regexes, role/provider bindings).
    Returns (ok, errors, resolved_paths_map).
    """
    errors: list[str] = []
    resolved: dict[str, str] = {}
    parsed: dict[str, dict[str, Any]] = {}

    for fname in REQUIRED_CONFIG_FILES:
        rel = Path("config") / fname
        p = resolve_config_path(rel, repo_path=base_dir)
        resolved[fname] = str(p)
        try:
            parsed[fname] = read_mapping(p)
        except ValueError as exc:
            errors.append(str(exc))

    if "providers.yaml" in parsed and "roles.yaml" in parsed:
        config = parsed["providers.yaml"]
        errors.extend(validate_bindings(config, parsed["roles.yaml"]))
        if not errors and os.getenv("ORCHESTRATOR_PROVIDER", "openrouter") not in config["providers"]:
            errors.append("ORCHESTRATOR_PROVIDER: unknown provider, check providers.yaml")

    # 3. Validate policy.yaml
    pol_cfg = parsed.get("policy.yaml", {})
    if pol_cfg:
        cp = pol_cfg.get("cloud_data_policy", {})
        if not isinstance(cp, dict):
            errors.append("policy.yaml: 'cloud_data_policy' must be a mapping")
        else:
            if type(cp.get("max_payload_bytes")) is not int or cp["max_payload_bytes"] <= 0:
                errors.append("policy.yaml: 'cloud_data_policy.max_payload_bytes' must be positive")
            patterns = cp.get("redaction_patterns")
            if not isinstance(patterns, list) or not patterns:
                errors.append("policy.yaml: provide a list of redaction_patterns")
                patterns = []
            for idx, pat in enumerate(patterns):
                try:
                    re.compile(str(pat))
                except re.error as exc:
                    errors.append(f"policy.yaml: invalid redaction regex #{idx}: {exc}")

    # 4. Validate gates.yaml
    if "gates.yaml" in parsed:
        try:
            validated_gates(parsed["gates.yaml"])
        except ValueError as exc:
            errors.append(str(exc))

    # 5. Validate models.yaml
    models_cfg = parsed.get("models.yaml", {})
    if models_cfg and not any(k in models_cfg for k in ("tiers", "candidates", "models", "default_model", "profile")):
        errors.append("models.yaml: missing model definitions ('tiers', 'candidates', 'models', or 'default_model')")

    return len(errors) == 0, errors, resolved
