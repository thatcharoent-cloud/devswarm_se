"""
devswarm.providers.registry — Provider factory and role resolution.

Resolves provider instances and role bindings from config/providers.yaml and
config/roles.yaml. Offline inference requires mock mode.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any


from devswarm.platform.config_loader import read_mapping, resolve_config_path, validate_bindings
from devswarm.providers.anthropic_adapter import AnthropicAdapter
from devswarm.providers.base import BaseProvider, ModelPricing
from devswarm.providers.mock_provider import MockProvider
from devswarm.providers.openai_adapter import OpenAICompatibleAdapter

logger = logging.getLogger(__name__)

DEFAULT_PROVIDERS_CONFIG = Path("config/providers.yaml")
DEFAULT_ROLES_CONFIG = Path("config/roles.yaml")


class ProviderRegistry:
    """Factory and registry for configured LLM providers."""

    def __init__(
        self,
        providers_config_path: Path | str = DEFAULT_PROVIDERS_CONFIG,
        roles_config_path: Path | str = DEFAULT_ROLES_CONFIG,
        offline: bool = False,
        mock_mode: bool = False,
    ) -> None:
        self.providers_config_path = resolve_config_path(providers_config_path)
        self.roles_config_path = resolve_config_path(roles_config_path)
        self.offline = offline
        self.mock_mode = mock_mode

        self.providers_config: dict[str, Any] = {}
        self.models_catalog: dict[str, Any] = {}
        self.roles_config: dict[str, Any] = {}
        self._instances: dict[str, BaseProvider] = {}

        self.load()

    def load(self) -> None:
        """Load providers and roles YAML configurations."""
        data = read_mapping(self.providers_config_path)
        roles = read_mapping(self.roles_config_path)
        errors = validate_bindings(data, roles)
        if errors:
            raise ValueError("; ".join(errors))
        self.providers_config = data["providers"]
        self.models_catalog = data.get("models", {})
        self.roles_config = roles["roles"]
        self._instances.clear()

    def register_provider(self, name: str, provider: BaseProvider) -> None:
        """Manually register a provider instance (useful for tests and mocks)."""
        self._instances[name] = provider

    def get_provider(self, name: str) -> BaseProvider:
        """Get or lazily instantiate provider by name."""
        if self.mock_mode:
            if name not in self._instances:
                self._instances[name] = MockProvider(name=name)
            return self._instances[name]

        if self.offline:
            raise ValueError("No live provider in offline mode. Use --mock --offline.")
        if name in self._instances:
            return self._instances[name]

        if name not in self.providers_config:
            raise ValueError(f"providers.yaml: unknown provider {name!r}")
        cfg = self.providers_config[name]
        p_type = cfg.get("type", name)
        base_url = cfg.get("base_url", "")
        key_env = cfg.get("api_key_env", "")
        api_key = os.getenv(key_env) if key_env else None
        timeout = float(cfg.get("default_timeout_s", 60.0))
        env_timeout = os.getenv(f"{name.upper()}_TIMEOUT") or os.getenv("PROVIDER_TIMEOUT")
        if env_timeout:
            try:
                timeout = float(env_timeout)
            except ValueError:
                pass
        max_retries = int(cfg.get("max_retries", 3))

        # Instantiate provider adapter
        inst: BaseProvider
        if p_type == "anthropic":
            inst = AnthropicAdapter(
                base_url=base_url or "https://api.anthropic.com/v1",
                api_key=api_key,
                default_timeout_s=timeout,
                max_retries=max_retries,
            )
        elif p_type in ("openai", "openai_compatible", "deepseek", "gemini"):
            inst = OpenAICompatibleAdapter(
                name=name,
                base_url=base_url or "https://api.openai.com/v1",
                api_key=api_key,
                default_timeout_s=timeout,
                max_retries=max_retries,
                models_catalog=self.models_catalog,
            )
        else:
            raise ValueError(f"Unsupported provider type for {name}")

        self._instances[name] = inst
        return inst

    def get_default_provider(self) -> BaseProvider:
        """Get the default provider (respects ORCHESTRATOR_PROVIDER env var, defaulting to openrouter)."""
        provider_name = os.getenv("ORCHESTRATOR_PROVIDER", "openrouter")
        return self.get_provider(provider_name)

    def get_role_binding(self, role: str) -> tuple[BaseProvider, str, bool, int, list[str]]:
        """
        Resolves the provider, model, thinking toggle, max_tokens, and allowed content classes for a role.
        Rejects implicit routing for unconfigured roles.
        """
        if role not in self.roles_config:
            raise ValueError(f"roles.yaml: unconfigured role {role!r}")
        role_cfg = self.roles_config[role]
        default_prov = os.getenv("ORCHESTRATOR_PROVIDER", "openrouter")
        target_provider = role_cfg.get("provider", default_prov)
        target_model = role_cfg.get("model", "")
        thinking = bool(role_cfg.get("thinking", False))
        max_tokens = int(role_cfg.get("max_tokens", 2048))
        content_classes = list(role_cfg.get("allowed_content_classes", ["*"]))

        if self.offline and self.mock_mode:
            target_provider = "mock"
            target_model = target_model or "mock-model"

        provider_inst = self.get_provider(target_provider)
        return provider_inst, target_model, thinking, max_tokens, content_classes

