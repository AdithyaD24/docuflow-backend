"""Provider factory: config picks the implementation (spec §10)."""

from __future__ import annotations

from app.ai.providers.base import AIProviderError, EmbeddingProvider, LLMProvider
from app.core.config import Settings


def _secret(value: object) -> str:
    getter = getattr(value, "get_secret_value", None)
    return str(getter()) if getter else ""


def llm_provider(settings: Settings) -> LLMProvider:
    if settings.ai_provider == "fake":
        from app.ai.providers.fake import FakeProvider  # noqa: PLC0415

        return FakeProvider()
    if settings.ai_provider == "openai":
        from app.ai.providers.openai import unavailable  # noqa: PLC0415

        raise unavailable()
    key = _secret(settings.anthropic_api_key)
    if not key:
        raise AIProviderError("ANTHROPIC_API_KEY is not configured")
    from app.ai.providers.anthropic import AnthropicProvider  # noqa: PLC0415

    return AnthropicProvider(
        api_key=key,
        model=settings.ai_chat_model,
        effort=settings.ai_effort,
        max_tokens=settings.ai_max_output_tokens,
        refusal_fallback=settings.ai_refusal_fallback == "default",
    )


def embedding_provider(settings: Settings) -> EmbeddingProvider | None:
    """None when embeddings are off or unconfigured: retrieval then ranks by full text only."""
    if not settings.embeddings_available or settings.ai_embedding_provider != "voyage":
        return None
    from app.ai.providers.voyage import VoyageEmbeddings  # noqa: PLC0415

    return VoyageEmbeddings(
        api_key=_secret(settings.voyage_api_key),
        model=settings.ai_embedding_model,
        dimension=settings.ai_embedding_dim,
    )
