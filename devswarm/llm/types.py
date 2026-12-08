"""Shared LLM response and exception types for mock/test harnesses and adapters."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


class LLMError(Exception):
    """Base exception for LLM client errors."""


class LLMConnectionError(LLMError):
    """Raised when an LLM endpoint cannot be reached."""


class LLMAPIError(LLMError):
    """Raised when an LLM endpoint returns a non-200 HTTP response."""

    def __init__(self, status_code: int, message: str, details: Any = None) -> None:
        super().__init__(f"LLM API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.details = details


class LLMStallError(LLMError):
    """Raised when streaming from an LLM endpoint stalls without tokens."""


# Backward-compatible aliases kept for mock harnesses/tests
OllamaError = LLMError
OllamaConnectionError = LLMConnectionError
OllamaAPIError = LLMAPIError
OllamaStallError = LLMStallError


@dataclass
class ChatResponse:
    """Normalized response payload and generation metrics from a chat completion call."""

    model: str
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    prompt_eval_count: int = 0
    prompt_eval_duration_s: float = 0.0
    eval_count: int = 0
    eval_duration_s: float = 0.0
    load_duration_s: float = 0.0
    total_duration_s: float = 0.0
    time_to_first_token_s: float = 0.0
    tokens_per_sec: float = 0.0
    done: bool = True
    raw_final_chunk: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_eval_count + self.eval_count

    def parsed_json(self) -> Any:
        """Parse content as JSON if structured output was requested."""
        if not self.content.strip():
            raise ValueError("Response content is empty; cannot parse JSON")
        return json.loads(self.content)


OllamaChatResponse = ChatResponse
