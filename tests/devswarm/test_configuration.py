"""Configuration and user-facing offline behavior."""

import re
from pathlib import Path

import pytest
import yaml

from devswarm.platform.config_loader import validate_all_configs
from devswarm.providers.registry import ProviderRegistry
from main import async_main, build_parser


@pytest.mark.parametrize("file,content,problem", [
    ("providers", "providers: {}", "non-empty"),
    ("providers", "providers: {test: {type: typo}}", "type"),
    ("providers", "providers: {mock: {type: openai}}", "reserved"),
    ("providers", "providers: {a: {type: openai, api_key: confidential}}", "api_key_env"),
    ("providers", "providers: {a: {type: openai, base_url: 'http://example.com'}}", "HTTPS"),
    ("roles", "roles: {backend: {provider: typo, model: custom}}", "unknown provider"),
    ("roles", "roles: {backend: {provider: openai, model: '<set model id>'}}", "model"),
    ("roles", "roles: {backend: {provider: openai, model: deepseek-chat}}", "model"),
    ("roles", "roles: {backend: {preferred_provider: typo}}", "provider"),
    ("roles", "roles: [confidential", "syntax"),
])
def test_invalid_configuration(tmp_path, monkeypatch, file, content, problem):
    monkeypatch.chdir(tmp_path)
    Path("config").mkdir()
    Path(f"config/{file}.yaml").write_text(content)
    ok, errors, _ = validate_all_configs()
    assert not ok and problem in str(errors) and "confidential" not in str(errors)
    with pytest.raises(ValueError, match=problem):
        ProviderRegistry()


def test_no_implicit_provider(tmp_path):
    with pytest.raises(ValueError, match="unknown provider"):
        ProviderRegistry().get_provider("typo")
    with pytest.raises(ValueError, match="Missing"):
        ProviderRegistry(tmp_path / "providers.yaml")
    with pytest.raises(ValueError, match="offline"):
        ProviderRegistry(offline=True).get_provider("openrouter")


async def test_cli_offline(monkeypatch, capsys):
    parse = build_parser().parse_args
    assert await async_main(parse(["providers", "doctor", "--mock"])) == 0
    assert parse(["--mock", "providers", "doctor"]).mock
    report = capsys.readouterr().out
    assert "catalog only" in report and "10ms" not in report and "PASS" not in report
    assert await async_main(parse(["--offline", "--goal", "example"])) != 0
    assert "--mock" in capsys.readouterr().err
    monkeypatch.setenv("ORCHESTRATOR_PROVIDER", "unconfigured")
    assert await async_main(parse(["config", "validate"])) != 0
    assert "ORCHESTRATOR_PROVIDER" in capsys.readouterr().err


def test_documented_commands_and_links():
    parser = build_parser()
    for args in ["config validate", "providers doctor --mock", "approve-spec ID",
                 "approve-design ID", "status ID", "approve ID", "reject ID --reason test",
                 "--resume ID --offline --mock", "confirm-cloud --provider openrouter",
                 "--mock --offline --repo demo --goal-file goal.md --roles backend,tester",
                 "--mock --offline --goal example", "ui", "stop"]:
        parser.parse_args(args.split())
    for doc in [*Path(".").glob("*.md"), *Path("docs").glob("*.md"), *Path("examples").rglob("*.md")]:
        for link in re.findall(r"\]\(([^)# ]+)", doc.read_text()):
            if "://" not in link:
                assert (doc.parent / link).exists(), (doc, link)
    assert "ORCHESTRATOR_PROVIDER=ollama" not in Path("README.md").read_text()
    assert yaml.safe_load(Path("config/providers.yaml").read_text())["providers"]
