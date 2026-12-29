import json

import pytest

from devswarm.platform.readiness import compute_run_artifact_hashes
from devswarm.product_review import validate_views
from devswarm.research.product import ProductStudy, render_study, source_notes


def test_study_requires_public_sources_and_coverage(tmp_path):
    path = tmp_path / "notes.json"
    notes = {f"https://{n}.example.org": "A filter narrows visible tasks." for n in range(3)}
    path.write_text(json.dumps(notes))
    assert source_notes(path) == notes
    rows = [{"source": url, "observation": text, "decision": "Show count", "tradeoff": "Space",
                 "browser_check": "Filter tasks"} for url, text in notes.items()]
    assert "Show count" in render_study(ProductStudy(comparisons=rows), notes)
    rows[0]["source"] = "https://invented.example.org"
    with pytest.raises(ValueError):
        render_study(ProductStudy(comparisons=rows), notes)
    rows[0]["tradeoff"] = " "
    with pytest.raises(ValueError):
        ProductStudy(comparisons=rows)
    path.write_text(json.dumps({f"https://example.org/{i}": "A filter narrows visible tasks." for i in range(3)}))
    with pytest.raises(ValueError):
        source_notes(path)


def test_review_evidence_bound_to_run(tmp_path):
    folder = tmp_path / "artifacts"
    folder.mkdir()
    for name in ("comparison.md", "product_sources.json", "product-review.json",
                 "viewport-390.png", "viewport-1440.png"):
        before = compute_run_artifact_hashes(tmp_path)
        (folder / name).write_bytes(b"changed")
        assert compute_run_artifact_hashes(tmp_path) != before


@pytest.mark.parametrize("rows", [[], [{"width": 390, "overflow": True}], [{}]])
def test_missing_or_broken_render_rejected(rows):
    with pytest.raises(ValueError):
        validate_views(rows)
