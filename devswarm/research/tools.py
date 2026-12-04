"""
devswarm.research.tools — Host-side research tools (web_search, fetch_page, search_docs).

Enforces per-run caps (MAX_SEARCHES, MAX_FETCHES, MAX_FETCH_BYTES) and outbound
query secret sanitization.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from devswarm.research.docs_index import DocsIndex
from devswarm.research.search_backend import SearchBackend, SearchResult
from devswarm.research.web_fetcher import WebFetcher

logger = logging.getLogger(__name__)


ROLE_SEARCH_FOCUS: dict[str, str] = {
    "pm": "competitor product benchmarks, commercial UX workflows, user stories, acceptance criteria, and functional edge cases",
    "architect": "software architecture, API and UI/DOM contract schemas, modular layout hierarchy, and stdlib/stack trade-offs",
    "qa": "test-first TDD strategies, API and UI contract verification, pytest boundary cases, failure modes, and assertion patterns",
    "backend": "server-side Python/API implementation, HTTP/JSON contract routes, data persistence, concurrency, and error handling",
    "frontend": "modern commercial web UI components, layout systems, responsive CSS design patterns, accessible HTML/JS/React DOM state, and API error handling",
    "tester": "deterministic unit and integration test patterns, pytest fixtures, API round-trip assertions, and zero-flakiness mocking",
    "security": "OWASP Top 10 vulnerabilities, CWE patterns, input validation, auth isolation, and secret/injection defense",
    "devops": "Dockerfiles, pinned build environments, CI/CD GitHub Actions pipelines, packaging, and reproducible builds",
    "reviewer": "code review defect patterns, UI-to-API contract drift, security regressions, and backward-compatibility checks",
}


class ResearchBudgetExceededError(Exception):
    """Raised when web research caps are exceeded."""


class SensitiveQueryBlockedError(Exception):
    """Raised when a search query contains secrets or forbidden patterns."""


@dataclass
class ResearchManager:
    """Manages research tools, budget caps, and caching."""

    backend: SearchBackend
    fetcher: WebFetcher
    docs_index: DocsIndex
    max_searches: int = 30
    per_role_max_searches: int = 5
    max_fetches: int = 15
    max_fetch_bytes: int = 1_000_000

    searches_done: int = 0
    fetches_done: int = 0
    fetch_bytes_done: int = 0
    searches_by_role: dict[str, int] = field(default_factory=dict)
    _query_cache: dict[tuple[str, int], str] = field(default_factory=dict, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # Secret patterns blocked from search queries
    secret_patterns: list[re.Pattern[str]] = field(
        default_factory=lambda: [
            re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
            re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
            re.compile(r"AIza[0-9A-Za-z-_]{35}"),
            re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}"),
            re.compile(r"(?i)(password|secret|apikey|api_key)\s*[:=]"),
        ]
    )

    def validate_query(self, query: str) -> None:
        """Verify search query does not contain sensitive API keys or credentials."""
        for pat in self.secret_patterns:
            if pat.search(query):
                raise SensitiveQueryBlockedError(
                    "Search query blocked: contains sensitive API key or secret pattern."
                )

    async def web_search(self, query: str, k: int = 5, role: str = "") -> str:
        """Execute web search, enforce caps/concurrency lock, deduplicate queries, index results."""
        self.validate_query(query)
        cache_key = (query.lower().strip(), k)

        async with self._lock:
            if cache_key in self._query_cache:
                return self._query_cache[cache_key]

            if self.searches_done >= self.max_searches:
                raise ResearchBudgetExceededError(
                    f"MAX_SEARCHES ({self.max_searches}) reached for this run."
                )
            if role:
                used = self.searches_by_role.get(role, 0)
                if used >= self.per_role_max_searches:
                    # Fall back cleanly to local cached docs instead of failing the agent
                    cached_fallback = self.search_docs(query, k=k)
                    return (
                        f"Per-role search cap ({self.per_role_max_searches}) reached for role '{role}'. "
                        f"Using cached documentation instead:\n{cached_fallback}"
                    )
                self.searches_by_role[role] = used + 1

            self.searches_done += 1

        results = await self.backend.search(query, k=k)
        if not results:
            return f"No search results found for query: '{query}'"

        now_iso = datetime.now(timezone.utc).isoformat()
        role_tag = f" [{role}]" if role else ""
        lines = [f"### Web Search Results{role_tag} for: `{query}`\n"]
        for i, r in enumerate(results, 1):
            lines.append(f"{i}. [{r.title}]({r.url})\n   {r.snippet}\n")
        formatted = "\n".join(lines)

        async with self._lock:
            for r in results:
                self.docs_index.insert_document(
                    url=r.url,
                    title=r.title,
                    snippet=r.snippet,
                    retrieved_at=now_iso,
                )
            self._query_cache[cache_key] = formatted

        return formatted

    async def search_for_role(self, role: str, topic: str, k: int = 4) -> str:
        """Execute a role-scoped Perplexity search focused strictly on that role's domain."""
        focus = ROLE_SEARCH_FOCUS.get(role, "software engineering best practices")
        clean_topic = " ".join(topic.strip().split())[:180]
        role_query = f"{clean_topic} — focus strictly on {focus}"
        return await self.web_search(role_query, k=k, role=role)

    async def fetch_page(self, url: str) -> str:
        """Fetch web page, sanitize HTML, wrap in untrusted delimiter, and track bytes."""
        if self.fetches_done >= self.max_fetches:
            raise ResearchBudgetExceededError(
                f"MAX_FETCHES ({self.max_fetches}) reached for this run."
            )

        content = await self.fetcher.fetch(url)
        content_size = len(content.encode("utf-8"))

        if self.fetch_bytes_done + content_size > self.max_fetch_bytes:
            raise ResearchBudgetExceededError(
                f"MAX_FETCH_BYTES ({self.max_fetch_bytes}) exceeded. Total would be {self.fetch_bytes_done + content_size} bytes."
            )

        self.fetches_done += 1
        self.fetch_bytes_done += content_size
        return content

    def search_docs(self, query: str, k: int = 5) -> str:
        """Offline full-text search across all cached documents."""
        hits = self.docs_index.search(query, limit=k)
        if not hits:
            return f"No local cached research documents matched '{query}'."

        lines = [f"### Cached Documentation Matches for: `{query}`\n"]
        for i, hit in enumerate(hits, 1):
            lines.append(
                f"{i}. [{hit['title']}]({hit['url']}) (Retrieved: {hit.get('retrieved_at', 'unknown')})\n"
                f"   {hit['snippet']}\n"
            )
        return "\n".join(lines)

