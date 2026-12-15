"""OpenAI provider slot (spec §10 lists it as optional).

Not implemented in v1 (backend D-067): the provider protocol in `base.py` is what an
implementation must satisfy, and `AI_PROVIDER=openai` fails loudly instead of half-working.
"""

from __future__ import annotations

from app.ai.providers.base import AIProviderError


def unavailable() -> AIProviderError:
    return AIProviderError("AI_PROVIDER=openai is not implemented; use anthropic")
