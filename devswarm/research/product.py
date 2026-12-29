"""Ground product planning in an explicit, reusable set of public source notes."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from devswarm.platform.events import redact_secrets


class Comparison(BaseModel):
    model_config = {"str_strip_whitespace": True, "str_min_length": 1}
    source: str
    observation: str
    tradeoff: str
    decision: str
    browser_check: str


class ProductStudy(BaseModel):
    comparisons: list[Comparison] = Field(min_length=3, max_length=8)


def source_notes(path: Path) -> dict[str, str]:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 16000:
        raise ValueError("Use a small local JSON file of public product notes")
    notes = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(notes, dict) or not 3 <= len(notes) <= 8:
        raise ValueError("Provide three to eight product sources")
    hosts = set()
    for url, note in notes.items():
        loc = urlsplit(url)
        if (loc.scheme != "https" or not loc.hostname or loc.username or loc.query
                or not isinstance(note, str) or not 20 <= len(note.strip()) <= 1200):
            raise ValueError("Expected HTTPS product documentation and a concise public note")
        hosts.add(loc.hostname)
    if len(hosts) < 3:
        raise ValueError("Use at least three distinct documentation hosts")
    return redact_secrets(notes)


def render_study(study: ProductStudy, notes: dict[str, str]) -> str:
    if len(study.comparisons) != len(notes) or {row.source for row in study.comparisons} != set(notes):
        raise ValueError("Research must cover each supplied source exactly once")
    lines = ["# Product comparison", "", "Based on supplied public documentation notes."]
    for row in study.comparisons:
        if any(not value.strip() for value in row.model_dump().values()):
            raise ValueError("Incomplete comparison")
        lines.extend(["", f"## {urlsplit(row.source).hostname}", "", row.source, "",
                      "**Source note**  ", notes[row.source], "", "**Agent assessment**  ",
                      row.observation, "", row.tradeoff, "", "**Design decision**  ",
                      row.decision, "", "**Browser check**  ", row.browser_check])
    return "\n".join(lines) + "\n"
