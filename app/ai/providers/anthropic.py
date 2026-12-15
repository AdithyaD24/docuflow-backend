"""Anthropic Claude provider (the default, spec §10).

- Document text goes in a `document` content block with a *custom content* source: one text
  block per `Source`. With citations enabled, Claude's answer cites `content_block_location`s
  (`start_block_index` … `end_block_index`, end exclusive), i.e. indexes into our sources, which
  the caller maps to pages. Page numbers in answers are therefore grounded, not generated.
- The document block is the first thing in `messages` and carries `cache_control`, so follow-up
  questions about the same (whole) document reuse the prompt cache.
- Every call streams and reads `get_final_message()`: long documents and long answers never
  hit HTTP timeouts.
- Structured output (extraction, PII) uses `output_config.format` with a JSON schema; it can't
  be combined with citations, so those prompts carry page labels in the text instead.
- Refusals (`stop_reason == "refusal"`) are reported, not raised. With `AI_REFUSAL_FALLBACK=default`
  set, the API's server-side fallback re-runs a declined request on a fallback model.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

import anthropic

from app.ai.providers.base import (
    AIProviderError,
    Answer,
    ChatMessage,
    Citation,
    Completion,
    OnDelta,
    Segment,
    Source,
    Structured,
    Usage,
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def document_block(sources: Sequence[Source], title: str, *, cite: bool) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "document",
        "source": {
            "type": "content",
            "content": [{"type": "text", "text": f"[{s.label}]\n{s.text}"} for s in sources],
        },
        "title": title[:255] or "Document",
        "cache_control": {"type": "ephemeral"},
    }
    if cite:
        block["citations"] = {"enabled": True}
    return block


def _usage(message: Any) -> Usage:
    u = message.usage
    tokens_in = (
        (u.input_tokens or 0)
        + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        + (getattr(u, "cache_read_input_tokens", 0) or 0)
    )
    return Usage(tokens_in=tokens_in, tokens_out=u.output_tokens or 0)


def segments_from(message: Any, source_count: int) -> tuple[Segment, ...]:
    """Text blocks of a final message → segments with citations into our sources."""
    out: list[Segment] = []
    for block in message.content:
        if block.type != "text":
            continue
        cites: list[Citation] = []
        for c in block.citations or []:
            if c.type != "content_block_location":
                continue
            start = int(c.start_block_index)
            end = max(int(c.end_block_index), start + 1)  # end is exclusive
            cites.extend(
                Citation(source_index=i, cited_text=str(c.cited_text or ""))
                for i in range(start, end)
                if 0 <= i < source_count
            )
        out.append(Segment(text=block.text, citations=tuple(cites)))
    return tuple(out)


def _error(exc: anthropic.APIError) -> AIProviderError:
    if isinstance(exc, (anthropic.APIConnectionError, anthropic.RateLimitError)):
        return AIProviderError("The AI service is busy; please try again", transient=True)
    if isinstance(exc, anthropic.APIStatusError):
        transient = exc.status_code >= 500  # incl. 529 overloaded
        return AIProviderError(
            "The AI service is unavailable; please try again"
            if transient
            else "The AI service rejected the request",
            transient=transient,
            extra={"status": exc.status_code, "request_id": exc.request_id},
        )
    return AIProviderError("The AI service failed", transient=False)


class AnthropicProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str,
        max_tokens: int,
        refusal_fallback: bool = False,
        client: Any = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.refusal_fallback = refusal_fallback
        self.client = client or anthropic.Anthropic(api_key=api_key, max_retries=2)

    # ------------------------------------------------------------ plumbing

    def _stream(self, **params: Any) -> AbstractContextManager[Any]:
        params = {"model": self.model, "max_tokens": self.max_tokens, **params}
        if self.refusal_fallback:
            return self.client.beta.messages.stream(
                betas=[FALLBACK_BETA], fallbacks="default", **params
            )
        return self.client.messages.stream(**params)

    def _run(self, on_delta: OnDelta | None, **params: Any) -> Any:
        try:
            with self._stream(**params) as stream:
                for event in stream:
                    if on_delta is not None and event.type == "text":
                        on_delta(event.text)
                return stream.get_final_message()
        except anthropic.APIError as exc:
            raise _error(exc) from exc

    @staticmethod
    def _text(message: Any) -> str:
        return "".join(b.text for b in message.content if b.type == "text")

    # ------------------------------------------------------------ LLMProvider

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
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": [document_block(sources, title, cite=True)]},
            *({"role": m.role, "content": m.content} for m in history),
            {"role": "user", "content": question},
        ]
        final = self._run(
            on_delta,
            system=system,
            messages=messages,
            output_config={"effort": self.effort},
        )
        refused = final.stop_reason == "refusal"
        return Answer(
            text="" if refused else self._text(final),
            segments=() if refused else segments_from(final, len(sources)),
            model=str(final.model),
            usage=_usage(final),
            refused=refused,
        )

    def complete(
        self, *, system: str, prompt: str, sources: Sequence[Source], title: str
    ) -> Completion:
        final = self._run(
            None,
            system=system,
            messages=[
                {
                    "role": "user",
                    "content": [
                        document_block(sources, title, cite=False),
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            output_config={"effort": self.effort},
        )
        refused = final.stop_reason == "refusal"
        return Completion(
            text="" if refused else self._text(final),
            model=str(final.model),
            usage=_usage(final),
            refused=refused,
        )

    def extract(
        self,
        *,
        system: str,
        prompt: str,
        sources: Sequence[Source],
        title: str,
        schema: Mapping[str, Any],
    ) -> Structured:
        final = self._run(
            None,
            system=system,
            messages=[
                {
                    "role": "user",
                    "content": [
                        document_block(sources, title, cite=False),
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            output_config={
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": dict(schema)},
            },
        )
        if final.stop_reason == "refusal":
            return Structured(data={}, model=str(final.model), usage=_usage(final), refused=True)
        if final.stop_reason == "max_tokens":
            raise AIProviderError("The AI response was cut off; try fewer fields or pages")
        try:
            data = json.loads(self._text(final))
        except ValueError as exc:
            raise AIProviderError("The AI service returned invalid data") from exc
        if not isinstance(data, dict):
            raise AIProviderError("The AI service returned invalid data")
        return Structured(data=data, model=str(final.model), usage=_usage(final))
