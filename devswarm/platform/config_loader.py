"""
devswarm.platform.config_loader — Packaged YAML resolution and deterministic config validation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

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

    bundled = PACKAGE_DEFAULT_CONFIG_DIR / raw.name
    if bundled.exists():
        return bundled

    return raw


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
        if not p.exists():
            errors.append(f"Missing configuration file: {fname} (checked {rel} and packaged defaults)")
            continue
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                errors.append(f"{fname}: top-level YAML must be a mapping")
                continue
            parsed[fname] = data
        except Exception as exc:
            errors.append(f"{fname}: invalid YAML syntax ({exc})")

    # 1. Validate providers.yaml
    prov_cfg = parsed.get("providers.yaml", {})
    providers_map = prov_cfg.get("providers", {})
    if prov_cfg and not isinstance(providers_map, dict):
        errors.append("providers.yaml: 'providers' must be a mapping")
        providers_map = {}

    # 2. Validate roles.yaml & bindings
    roles_cfg = parsed.get("roles.yaml", {})
    roles_map = roles_cfg.get("roles", {})
    if roles_cfg and not isinstance(roles_map, dict):
        errors.append("roles.yaml: 'roles' must be a mapping")
    elif roles_map:
        for role_name, spec in roles_map.items():
            if not isinstance(spec, dict):
                errors.append(f"roles.yaml: role '{role_name}' must be a mapping")
                continue
            pref_prov = spec.get("preferred_provider")
            if pref_prov and providers_map and pref_prov not in providers_map and pref_prov != "ollama":
                errors.append(f"roles.yaml: role '{role_name}' references unknown provider '{pref_prov}'")

    # 3. Validate policy.yaml
    pol_cfg = parsed.get("policy.yaml", {})
    if pol_cfg:
        cp = pol_cfg.get("cloud_data_policy", {})
        if not isinstance(cp, dict):
            errors.append("policy.yaml: 'cloud_data_policy' must be a mapping")
        else:
            if int(cp.get("max_payload_bytes", 0) or 0) <= 0:
                errors.append("policy.yaml: 'cloud_data_policy.max_payload_bytes' must be positive")
            for idx, pat in enumerate(cp.get("redaction_patterns", []) or []):
                try:
                    re.compile(str(pat))
                except re.error as exc:
                    errors.append(f"policy.yaml: invalid redaction regex #{idx}: {exc}")

    # 4. Validate gates.yaml
    gates_cfg = parsed.get("gates.yaml", {})
    if gates_cfg and not isinstance(gates_cfg.get("gates"), dict):
        errors.append("gates.yaml: 'gates' must be a mapping")

    # 5. Validate models.yaml
    models_cfg = parsed.get("models.yaml", {})
    if models_cfg and not any(k in models_cfg for k in ("tiers", "candidates", "models", "default_model", "profile")):
        errors.append("models.yaml: missing model definitions ('tiers', 'candidates', 'models', or 'default_model')")

    return len(errors) == 0, errors, resolved
