"""Offline checks for the repository's contribution and reporting routes."""

import re
from pathlib import Path

import pytest
import yaml

FORMS = Path(".github/ISSUE_TEMPLATE")


@pytest.mark.parametrize(("name", "fields"), [
    ("bug_report", {"version", "platform", "mode", "steps", "outcome", "verification"}),
    ("feature_request", {"problem", "use_case", "workaround", "expected"}),
])
def test_public_forms(name, fields):
    form = yaml.safe_load((FORMS / f"{name}.yml").read_text())
    assert form["name"] and form["description"]
    warning, *body = form["body"]
    assert warning["type"] == "markdown"
    for term in ("SECURITY.md", "privately", "credentials"):
        assert term in warning["attributes"]["value"]
    assert {item["id"] for item in body} == fields
    assert len(body) == len(fields)
    for item in body:
        assert item["type"] in {"input", "textarea", "dropdown"}
        assert item["attributes"]["label"]
        if item["type"] == "dropdown":
            assert item["attributes"]["options"]
        if "validations" in item:
            assert type(item["validations"]["required"]) is bool


def test_policies_and_review_template():
    config = yaml.safe_load((FORMS / "config.yml").read_text())
    assert config["blank_issues_enabled"] is False
    contact, = config["contact_links"]
    assert contact["name"] and contact["about"]
    assert contact["url"] == "https://github.com/thatcharoent-cloud/devswarm_se/security/policy"
    routes = []
    for file in ("SECURITY.md", "CODE_OF_CONDUCT.md"):
        route, = re.findall(r"[\w.+-]+@[\w.-]+", Path(file).read_text())
        routes.append(route)
        assert file in Path("CONTRIBUTING.md").read_text()
    assert routes[0] == routes[1] and not routes[0].endswith(".invalid")
    review = Path(".github/pull_request_template.md").read_text()
    for term in ("scope", "Verification", "Risks", "evidence", "secrets", "maintainer"):
        assert term in review
