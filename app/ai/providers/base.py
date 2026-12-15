"""Provider-agnostic LLM interface (spec §10).

Providers run only in the `ai` Celery worker (never in the request path), so the interface is
synchronous. Model names and embedding dimensions come from config, never hard-coded.

Document text reaches a provider as a list of `Source`s (one per chunk or page). Providers that
support grounded citations report them as indexes into that list, which the caller maps back to
pages; the model never has to write page numbers itself.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class Source:
    """One delimited block of untrusted document text, e.g. a chunk of page 3."""

    label: str  # "Page 3"
    text: str


@dataclass(frozen=True, slots=True)
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def total(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True, slots=True)
class Citation:
    source_index: int  # index into the `sources` the provider was given
    cited_text: str


@dataclass(frozen=True, slots=True)
class Segment:
    """A run of answer text and the sources that support it."""

    text: str
    citations: tuple[Citation, ...] = ()


@dataclass(frozen=True, slots=True)
class Answer:
    text: str
    segments: tuple[Segment, ...]
    model: str
    usage: Usage
    refused: bool = False


@dataclass(frozen=True, slots=True)
class Completion:
    text: str
    model: str
    usage: Usage
    refused: bool = False


@dataclass(frozen=True, slots=True)
class Structured:
    data: Mapping[str, Any]
    model: str
    usage: Usage
    refused: bool = False


@dataclass(slots=True)
class AIProviderError(Exception):
    """A provider call failed. `transient` errors (429, 5xx, network) are worth retrying."""

    message: str
    transient: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


OnDelta = Callable[[str], None]


@runtime_checkable
class LLMProvider(Protocol):
    model: str

    def answer(
        self,
        *,
        system: str,
        history: Sequence[ChatMessage],
        question: str,
        sources: Sequence[Source],
        title: str,
        on_delta: OnDelta,
    ) -> Answer:
        """Answer `question` from `sources`, streaming text through `on_delta`, with citations."""
        ...

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        sources: Sequence[Source],
        title: str,
    ) -> Completion:
        """Free-form text about the sources (summaries)."""
        ...

    def extract(
        self,
        *,
        system: str,
        prompt: str,
        sources: Sequence[Source],
        title: str,
        schema: Mapping[str, Any],
    ) -> Structured:
        """JSON that validates against `schema` (field extraction, PII detection)."""
        ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    dimension: int

    def embed(
        self, texts: Sequence[str], *, input_type: Literal["document", "query"]
    ) -> list[list[float]]: ...
