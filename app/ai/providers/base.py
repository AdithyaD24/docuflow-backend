"""Provider-agnostic LLM interface (spec §10). Concrete providers arrive in Phase 9.

Model names and embedding dimensions come from config, never hard-coded.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class Completion:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    stop_reason: str | None = None


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """A text delta, or the final usage summary when `done` is true."""

    delta: str = ""
    done: bool = False
    completion: Completion | None = None
    extra: dict[str, object] = field(default_factory=dict)


@runtime_checkable
class LLMProvider(Protocol):
    async def complete(
        self, *, system: str, messages: Sequence[ChatMessage], max_tokens: int
    ) -> Completion: ...

    def stream(
        self, *, system: str, messages: Sequence[ChatMessage], max_tokens: int
    ) -> AsyncIterator[StreamEvent]: ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    dimension: int

    async def embed(
        self, texts: Sequence[str], *, input_type: Literal["document", "query"]
    ) -> list[list[float]]: ...
