"""Phase 9 AI building blocks, without a database or a real model."""

from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import httpx2
import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from pydantic import SecretStr

from app.ai import prompts, rag
from app.ai.chunking import chunk_pages, estimate_tokens, normalize
from app.ai.providers import embedding_provider, llm_provider
from app.ai.providers.anthropic import FALLBACK_BETA, AnthropicProvider, segments_from
from app.ai.providers.base import (
    AIProviderError,
    Answer,
    Citation,
    Segment,
    Source,
    Usage,
)
from app.ai.providers.fake import FakeProvider
from app.ai.providers.voyage import VoyageEmbeddings
from app.ai.streams import RedisChatSink, stream_key
from app.core.ai_quota import AIQuota
from app.core.config import Environment, Settings
from app.models import DocChunk
from app.services import gateways
from app.services.gateways import RedisChatStreamReader
from app.worker.pipelines.ai import _Deltas, citations_for

# ----------------------------------------------------------------------------- chunking


def test_chunks_never_span_pages_and_keep_order() -> None:
    pages = [(0, "Alpha beta gamma."), (1, None), (2, "Delta   epsilon\r\n\n\n\nzeta.")]
    chunks = chunk_pages(pages, max_tokens=800, overlap_tokens=100)
    assert [(c.page_index, c.chunk_index) for c in chunks] == [(0, 0), (2, 1)]
    assert chunks[1].content == "Delta epsilon\n\nzeta."


def test_long_pages_split_at_words_with_overlap() -> None:
    words = [f"word{i:04d}" for i in range(600)]  # ~5400 chars
    chunks = chunk_pages([(4, " ".join(words))], max_tokens=200, overlap_tokens=40)
    assert len(chunks) > 1
    assert all(c.page_index == 4 for c in chunks)
    assert all(c.token_count <= 200 for c in chunks)
    for a, b in itertools.pairwise(chunks):
        first_word = b.content.split()[0]
        assert first_word in a.content.split()  # overlap, starting on a whole word
    assert {w for c in chunks for w in c.content.split()} == set(words)


def test_token_estimates() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd" * 10) == 10
    assert normalize("  a \t b  ") == "a b"


# ----------------------------------------------------------------------------- retrieval


def _chunk(index: int, page: int, text: str, tokens: int = 10) -> DocChunk:
    return DocChunk(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        page_start=page,
        page_end=page,
        chunk_index=index,
        content=text,
        token_count=tokens,
    )


def test_rrf_rewards_agreement() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert rag.rrf([[a, b, c], [b, c]]) == [b, c, a]
    assert rag.rrf([[], []]) == []


def test_tsquery_terms_are_safe() -> None:
    assert rag.tsquery_terms("What's the notice period?") == "what | the | notice | period"
    assert rag.tsquery_terms("a & b | !c ':*") == ""
    assert rag.tsquery_terms("Kündigung frist kündigung") == "kündigung | frist"


def test_whole_document_when_it_fits() -> None:
    chunks = [_chunk(1, 1, "two"), _chunk(0, 0, "one")]
    ctx = rag.for_question(None, chunks, "q", budget=100, top_k=1, embedder=None)  # type: ignore[arg-type]
    assert ctx.whole
    assert [c.content for c in ctx.chunks] == ["one", "two"]
    assert ctx.pages == (0, 1)
    assert ctx.sources()[0] == Source(label="Page 1", text="one")


def test_windows_cover_everything_within_budget() -> None:
    chunks = [_chunk(i, i, f"c{i}", tokens=40) for i in range(5)]
    windows = list(rag.windows(chunks, budget=100))
    assert [[c.content for c in w.chunks] for w in windows] == [["c0", "c1"], ["c2", "c3"], ["c4"]]
    assert not any(w.whole for w in windows)
    [single] = list(rag.windows(chunks, budget=1000))
    assert single.whole


# ----------------------------------------------------------------------------- anthropic


def _final(
    content: list[Any], *, stop: str = "end_turn", model: str = "claude-opus-5-5"
) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        stop_reason=stop,
        model=model,
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=7,
        ),
    )


def _text(text: str, citations: list[Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text, citations=citations)


def _cite(start: int, end: int, cited: str = "quote") -> SimpleNamespace:
    return SimpleNamespace(
        type="content_block_location",
        start_block_index=start,
        end_block_index=end,
        cited_text=cited,
    )


class _Stream:
    def __init__(self, final: Any, deltas: list[str]) -> None:
        self.final, self.deltas = final, deltas

    def __iter__(self) -> Iterator[Any]:
        yield SimpleNamespace(type="message_start")
        for d in self.deltas:
            yield SimpleNamespace(type="text", text=d)

    def get_final_message(self) -> Any:
        return self.final


class _Messages:
    def __init__(self, final: Any, deltas: list[str] | None = None, error: Exception | None = None):
        self.final, self.deltas, self.error = final, deltas or [], error
        self.calls: list[dict[str, Any]] = []

    @contextmanager
    def stream(self, **params: Any) -> Iterator[_Stream]:
        self.calls.append(params)
        if self.error:
            raise self.error
        yield _Stream(self.final, self.deltas)


def _client(messages: _Messages) -> SimpleNamespace:
    return SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))


def _provider(messages: _Messages, *, fallback: bool = False) -> AnthropicProvider:
    return AnthropicProvider(
        api_key="k",
        model="claude-opus-5-5",
        effort="medium",
        max_tokens=1000,
        refusal_fallback=fallback,
        client=_client(messages),
    )


SOURCES = [
    Source("Page 1", "Intro."),
    Source("Page 2", "Notice is 30 days."),
    Source("Page 3", "x"),
]


def test_answer_streams_and_maps_citations_to_sources() -> None:
    final = _final(
        [
            _text("The notice period is 30 days", [_cite(1, 2, "Notice is 30 days.")]),
            _text(" and pages 1-3 agree.", [_cite(0, 3)]),
            SimpleNamespace(type="thinking", thinking=""),
        ]
    )
    messages = _Messages(final, deltas=["The notice", " period"])
    seen: list[str] = []
    answer = _provider(messages).answer(
        system="sys",
        history=[],
        question="Notice?",
        sources=SOURCES,
        title="Contract",
        on_delta=seen.append,
    )
    assert seen == ["The notice", " period"]
    assert answer.text == "The notice period is 30 days and pages 1-3 agree."
    assert [c.source_index for c in answer.segments[0].citations] == [1]
    assert [c.source_index for c in answer.segments[1].citations] == [0, 1, 2]  # end exclusive
    assert answer.usage == Usage(tokens_in=112, tokens_out=20)

    call = messages.calls[0]
    doc = call["messages"][0]["content"][0]
    assert doc["type"] == "document"
    assert doc["citations"] == {"enabled": True}
    assert doc["cache_control"] == {"type": "ephemeral"}
    assert doc["source"]["content"][1] == {"type": "text", "text": "[Page 2]\nNotice is 30 days."}
    assert call["messages"][-1] == {"role": "user", "content": "Notice?"}
    assert call["output_config"] == {"effort": "medium"}
    assert "fallbacks" not in call


def test_refusal_is_reported_and_fallback_is_requested() -> None:
    messages = _Messages(_final([_text("no")], stop="refusal"))
    answer = _provider(messages, fallback=True).answer(
        system="s", history=[], question="q", sources=SOURCES, title="t", on_delta=lambda _: None
    )
    assert answer.refused
    assert answer.text == ""
    assert answer.segments == ()
    assert messages.calls[0]["fallbacks"] == "default"
    assert messages.calls[0]["betas"] == [FALLBACK_BETA]


def test_segments_ignore_out_of_range_citations() -> None:
    final = _final([_text("x", [_cite(5, 6), SimpleNamespace(type="char_location")])])
    assert segments_from(final, 3) == (Segment("x", ()),)


def test_extract_uses_json_schema_output() -> None:
    messages = _Messages(_final([_text(json.dumps({"fields": []}))]))
    schema = prompts.extract_schema(["total"])
    out = _provider(messages).extract(
        system="s", prompt="p", sources=SOURCES, title="t", schema=schema
    )
    assert out.data == {"fields": []}
    fmt = messages.calls[0]["output_config"]["format"]
    assert fmt == {"type": "json_schema", "schema": schema}
    assert "citations" not in messages.calls[0]["messages"][0]["content"][0]


def test_extract_rejects_truncated_or_invalid_json() -> None:
    with pytest.raises(AIProviderError, match="cut off"):
        _provider(_Messages(_final([_text("{")], stop="max_tokens"))).extract(
            system="s", prompt="p", sources=SOURCES, title="t", schema={}
        )
    with pytest.raises(AIProviderError, match="invalid data"):
        _provider(_Messages(_final([_text("[1]")]))).extract(
            system="s", prompt="p", sources=SOURCES, title="t", schema={}
        )


def test_api_errors_map_to_transient_or_permanent() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    busy = anthropic.RateLimitError(
        "slow down", response=httpx2.Response(429, request=request), body=None
    )
    bad = anthropic.BadRequestError(
        "bad", response=httpx2.Response(400, request=request), body=None
    )
    overloaded = anthropic.APIStatusError(
        "overloaded", response=httpx2.Response(529, request=request), body=None
    )
    for exc, transient in ((busy, True), (bad, False), (overloaded, True)):
        provider = _provider(_Messages(_final([]), error=exc))
        with pytest.raises(AIProviderError) as info:
            provider.complete(system="s", prompt="p", sources=SOURCES, title="t")
        assert info.value.transient is transient


# ----------------------------------------------------------------------------- factory


def test_provider_factory_follows_config() -> None:
    assert isinstance(llm_provider(Settings(ai_provider="fake")), FakeProvider)
    with pytest.raises(AIProviderError, match="not configured"):
        llm_provider(Settings(ai_provider="anthropic", anthropic_api_key=None))
    with pytest.raises(AIProviderError, match="not implemented"):
        llm_provider(Settings(ai_provider="openai"))
    assert embedding_provider(Settings(voyage_api_key=None)) is None
    assert isinstance(embedding_provider(Settings(voyage_api_key=SecretStr("v"))), VoyageEmbeddings)


def test_ai_availability() -> None:
    assert not Settings(ai_enabled=False, ai_provider="fake").ai_available
    assert Settings(ai_enabled=True, ai_provider="fake").ai_available
    assert not Settings(ai_enabled=True, anthropic_api_key=None).ai_available
    assert Settings(ai_enabled=True, anthropic_api_key=SecretStr("sk")).ai_available
    with pytest.raises(ValueError, match="AI_PROVIDER=fake"):
        Settings(
            environment=Environment.PRODUCTION,
            jwt_secret=SecretStr("x" * 64),
            ai_provider="fake",
            clamav_enabled=True,
        )


# ----------------------------------------------------------------------------- voyage


def test_voyage_orders_by_index_and_checks_dimensions() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        rows = [{"index": i, "embedding": [float(i)] * 2} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": rows[::-1]})

    voyage = VoyageEmbeddings(
        api_key="k",
        model="voyage-3.5",
        dimension=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert voyage.embed(["a", "b"], input_type="query") == [[0.0, 0.0], [1.0, 1.0]]
    assert sent[0]["input_type"] == "query"
    assert sent[0]["output_dimension"] == 2

    wrong = VoyageEmbeddings(api_key="k", model="m", dimension=3, client=voyage._client)
    with pytest.raises(AIProviderError, match="unexpected"):
        wrong.embed(["a"], input_type="document")

    busy = VoyageEmbeddings(
        api_key="k",
        model="m",
        dimension=2,
        client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429))),
    )
    with pytest.raises(AIProviderError) as info:
        busy.embed(["a"], input_type="document")
    assert info.value.transient


# ----------------------------------------------------------------------------- fake + output


def test_fake_provider_answers_with_citations_and_schema_output() -> None:
    fake = FakeProvider()
    deltas: list[str] = []
    answer = fake.answer(
        system="s",
        history=[],
        question="What is the notice period?",
        sources=SOURCES,
        title="t",
        on_delta=deltas.append,
    )
    assert answer.segments[0].citations[0].source_index == 1
    assert "".join(deltas).strip() == answer.text.strip()

    src = [
        Source("Page 4", "Invoice total: 1,200 EUR\nContact ada@example.com or +44 20 7946 0958")
    ]
    fields = fake.extract(
        system="s",
        prompt="p",
        sources=src,
        title="t",
        schema=prompts.extract_schema(["invoice_total", "iban"]),
    ).data["fields"]
    assert fields[0] == {
        "field": "invoice_total",
        "value": "1,200 EUR",
        "page": 4,
        "quote": "1,200 EUR",
    }
    assert fields[1]["value"] is None
    found = fake.extract(
        system="s", prompt="p", sources=src, title="t", schema=prompts.pii_schema()
    )
    assert {(f["category"], f["text"]) for f in found.data["findings"]} == {
        ("email", "ada@example.com"),
        ("phone", "+44 20 7946 0958"),
    }


def test_schemas_are_strict() -> None:
    for schema in (prompts.extract_schema(["a"]), prompts.pii_schema()):
        item = next(iter(schema["properties"].values()))["items"]
        assert item["additionalProperties"] is False
        assert set(item["required"]) == set(item["properties"])


def test_citations_become_pages_with_spans() -> None:
    chunks = (_chunk(0, 0, "Intro text"), _chunk(1, 4, "Notice is 30 days."))
    answer = Answer(
        text="Notice is 30 days. It starts on signing.",
        segments=(
            Segment("Notice is 30 days.", (Citation(1, "Notice is 30 days."),)),
            Segment(" It starts on signing.", (Citation(1, ""), Citation(7, "bogus"))),
        ),
        model="m",
        usage=Usage(),
    )
    [cite] = citations_for(answer, chunks)
    assert cite["page"] == 5
    assert cite["chunk_id"] == str(chunks[1].id)
    assert cite["snippet"] == "Notice is 30 days."
    assert cite["spans"] == [[0, 18], [18, 40]]


def test_deltas_are_batched() -> None:
    out: list[str] = []
    d = _Deltas(out.append, size=5)
    for piece in ("ab", "cd", "ef", "g\n", "h"):
        d(piece)
    d.flush()
    assert out == ["abcdef", "g\n", "h"]


# ----------------------------------------------------------------------------- quota + streams


async def test_quota_counts_user_and_workspace() -> None:
    quota = AIQuota(FakeAsyncRedis(decode_responses=True), user_limit=100, workspace_limit=150)
    user, ws = uuid.uuid4(), uuid.uuid4()
    assert not (await quota.state(user, ws)).exceeded
    await quota.record(user, ws, 60)
    await quota.record(uuid.uuid4(), ws, 90)
    state = await quota.state(user, ws)
    assert (state.user_used, state.workspace_used) == (60, 150)
    assert state.exceeded  # the workspace is at its limit
    assert await quota.user_used(user) == 60


async def test_chat_events_flow_from_worker_sink_to_sse_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = FakeServer()
    server = FakeRedis(server=shared)
    reader_redis = FakeAsyncRedis(server=shared, decode_responses=True)
    sink = RedisChatSink(server)
    message_id = uuid.uuid4()
    sink.emit(message_id, "delta", {"text": "Hello"})
    sink.emit(message_id, "done", {"message": {"id": "m"}})
    assert server.ttl(stream_key(message_id)) > 0

    monkeypatch.setattr(gateways, "get_redis", lambda: reader_redis)
    events = [e async for e in RedisChatStreamReader().events(message_id, max_wait=5)]
    assert events == [("delta", {"text": "Hello"}), ("done", {"message": {"id": "m"}})]
