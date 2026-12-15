"""Deterministic stand-in for an LLM: answers from the document text itself.

For tests and local demos without an API key (`AI_PROVIDER=fake`, refused in staging and
production). It exercises every code path the real provider does: streamed deltas, citations
as source indexes, JSON that matches the requested schema, and token usage.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.ai.providers.base import (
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

WORD = re.compile(r"[a-z0-9]{3,}")
SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+?\d[\d ()-]{7,}\d")


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _words(text: str) -> set[str]:
    return set(WORD.findall(text.lower()))


def _first_sentence(text: str) -> str:
    match = SENTENCE.search(text.strip())
    return (match.group(0) if match else text).strip()


def _best_sentence(text: str, wanted: set[str]) -> str:
    """The sentence sharing the most words with the question (the first one on ties)."""
    sentences = [m.group(0).strip() for m in SENTENCE.finditer(text) if m.group(0).strip()]
    if not sentences:
        return text.strip()
    scored = [(len(wanted & _words(s)), -i, s) for i, s in enumerate(sentences)]
    return max(scored)[2]


class FakeProvider:
    model = "fake"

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
        wanted = _words(question)
        scored = sorted(
            ((len(wanted & _words(s.text)), i) for i, s in enumerate(sources)),
            key=lambda t: (-t[0], t[1]),
        )
        best = [i for score, i in scored if score > 0][:2]
        if not best:
            text = "I couldn't find that in the document."
            segments: tuple[Segment, ...] = (Segment(text),)
        else:
            quotes = {i: _best_sentence(sources[i].text, wanted) for i in best}
            segments = tuple(
                Segment(
                    text=f"{sources[i].label} says: {quotes[i]} ",
                    citations=(Citation(i, quotes[i]),),
                )
                for i in best
            )
            text = "".join(s.text for s in segments)
        for word in text.split(" "):
            on_delta(word + " ")
        prompt = system + question + "".join(s.text for s in sources)
        return Answer(
            text=text,
            segments=segments,
            model=self.model,
            usage=Usage(_tokens(prompt), _tokens(text)),
        )

    def complete(
        self, *, system: str, prompt: str, sources: Sequence[Source], title: str
    ) -> Completion:
        points = [f"- {_first_sentence(s.text)} ({s.label})" for s in sources[:5] if s.text]
        text = f"**{title}**\n\n" + ("\n".join(points) or "The document has no text.")
        return Completion(
            text=text,
            model=self.model,
            usage=Usage(_tokens(prompt + "".join(s.text for s in sources)), _tokens(text)),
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
        props = schema.get("properties", {})
        data: dict[str, Any]
        if "findings" in props:
            data = {"findings": self._pii(sources)}
        else:
            names = props["fields"]["items"]["properties"]["field"].get("enum", [])
            data = {"fields": [self._field(str(n), sources) for n in names]}
        usage = Usage(_tokens(prompt + "".join(s.text for s in sources)), 50)
        return Structured(data=data, model=self.model, usage=usage)

    @staticmethod
    def _page(label: str) -> int | None:
        digits = re.findall(r"\d+", label)
        return int(digits[0]) if digits else None

    def _field(self, name: str, sources: Sequence[Source]) -> dict[str, Any]:
        key = re.escape(name.replace("_", " "))
        pattern = re.compile(rf"{key}\s*[:\-]\s*(.+)", re.IGNORECASE)
        for s in sources:
            if match := pattern.search(s.text):
                value = match.group(1).strip()
                return {"field": name, "value": value, "page": self._page(s.label), "quote": value}
        return {"field": name, "value": None, "page": None, "quote": None}

    def _pii(self, sources: Sequence[Source]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in sources:
            page = self._page(s.label)
            for category, rx in (("email", EMAIL), ("phone", PHONE)):
                out.extend(
                    {"page": page, "text": m.group(0), "category": category, "reason": category}
                    for m in rx.finditer(s.text)
                )
        return out
