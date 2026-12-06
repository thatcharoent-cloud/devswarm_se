"""
devswarm.research.verifier — Source and citation verifier for research artifacts.

Verifies citations [Title](URL) in markdown text against the local DocsIndex
cache or live endpoint, and labels sources as [VERIFIED] or [UNVERIFIED].
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from devswarm.research.docs_index import DocsIndex

logger = logging.getLogger(__name__)

CITATION_REGEX = re.compile(r"\[([^\]]+)\]\((https?://[^\)]+)\)")


@dataclass
class CitationVerification:
    title: str
    url: str
    verified: bool
    status: str  # "VERIFIED", "UNVERIFIED"
    match_score: float
    details: str = ""


class SourceVerifier:
    """Verifies that research artifacts cite real, reachable sources."""

    def __init__(self, docs_index: DocsIndex | None = None) -> None:
        self.docs_index = docs_index

    def extract_citations(self, text: str) -> list[tuple[str, str]]:
        """Extract all markdown links [title](url) from text."""
        return CITATION_REGEX.findall(text)

    def verify_citation(self, title: str, url: str, claim_text: str = "") -> CitationVerification:
        """Verify single citation against cached docs index (title + snippet/content support)."""
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return CitationVerification(
                title=title,
                url=url,
                verified=False,
                status="UNVERIFIED",
                match_score=0.0,
                details="Malformed or invalid URL scheme",
            )

        if self.docs_index:
            doc = self.docs_index.get_document(url)
            if doc:
                cached_title = str(doc.get("title", "") or "")
                cached_body = f"{doc.get('snippet') or ''} {doc.get('content') or ''}".strip()
                title_similarity = difflib.SequenceMatcher(
                    None, title.lower().strip(), cached_title.lower().strip()
                ).ratio()

                if title_similarity < 0.3:
                    return CitationVerification(
                        title=title,
                        url=url,
                        verified=False,
                        status="UNVERIFIED",
                        match_score=round(title_similarity, 2),
                        details=f"URL cached but title mismatch ('{title}' vs '{cached_title}')",
                    )

                if not cached_body.strip():
                    return CitationVerification(
                        title=title,
                        url=url,
                        verified=False,
                        status="UNVERIFIED",
                        match_score=round(title_similarity, 2),
                        details="URL cached without snippet/content body to support claim",
                    )

                if claim_text.strip():
                    # Check token overlap between cited claim/context and cached snippet/content
                    stopwords = {
                        "https", "http", "www", "html", "with", "that", "this", "from",
                        "have", "were", "what", "when", "where", "which", "will", "into",
                        "choose", "chosen", "described", "review", "reviewed", "also",
                        "used", "using", "based", "following", "according", "see", "refer",
                        "reference", "section", "guide", "overview", "details", "docs",
                    }
                    claim_tokens = {
                        tok for tok in re.findall(r"[a-z0-9_]{3,}", claim_text.lower())
                        if tok not in stopwords
                    }
                    if claim_tokens:
                        body_lower = (cached_title + " " + cached_body).lower()
                        matched = [
                            tok for tok in claim_tokens
                            if tok in body_lower or (len(tok) > 3 and tok.rstrip("s") in body_lower)
                        ]
                        support_ratio = len(matched) / len(claim_tokens)
                        if support_ratio < 0.25:
                            return CitationVerification(
                                title=title,
                                url=url,
                                verified=False,
                                status="UNVERIFIED",
                                match_score=round(support_ratio, 2),
                                details=f"URL cached but content does not support claim context (token overlap: {support_ratio:.2f})",
                            )
                        combined_score = round((title_similarity + support_ratio) / 2.0, 2)
                        return CitationVerification(
                            title=title,
                            url=url,
                            verified=True,
                            status="VERIFIED",
                            match_score=combined_score,
                            details=f"Matched cached document title & snippet (score: {combined_score:.2f})",
                        )

                return CitationVerification(
                    title=title,
                    url=url,
                    verified=True,
                    status="VERIFIED",
                    match_score=round(title_similarity, 2),
                    details=f"Matched cached document with content body (similarity: {title_similarity:.2f})",
                )

        # Fallback if not in cache
        return CitationVerification(
            title=title,
            url=url,
            verified=False,
            status="UNVERIFIED",
            match_score=0.0,
            details="Source not present in retrieved research cache",
        )

    def verify_all(self, text: str) -> list[CitationVerification]:
        """Verify all citations found in text along with their surrounding sentence/line context."""
        results: list[CitationVerification] = []
        for match in CITATION_REGEX.finditer(text):
            title, url = match.group(1), match.group(2)
            # Extract surrounding line as claim context
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            if line_end == -1:
                line_end = len(text)
            claim_ctx = text[line_start:line_end]
            # Strip the markdown link itself from context so title/URL words don't falsely satisfy claim check
            claim_ctx = claim_ctx.replace(match.group(0), " ").strip()
            results.append(self.verify_citation(title, url, claim_text=claim_ctx))
        return results

    def annotate_markdown(self, text: str) -> str:
        """Append a structured citation verification table to the markdown text."""
        verifications = self.verify_all(text)
        if not verifications:
            return text

        lines = [
            text,
            "",
            "---",
            "### 📚 Cited Sources & Verification",
            "| Source Title | URL | Status | Details |",
            "|---|---|:---:|---|",
        ]

        for v in verifications:
            status_icon = "✅ `[VERIFIED]`" if v.verified else "⚠️ `[UNVERIFIED]`"
            lines.append(f"| {v.title} | `{v.url}` | {status_icon} | {v.details} |")

        return "\n".join(lines)

