"""Voyage AI embeddings (Anthropic's recommended embedding partner; spec §10).

Plain HTTPS via httpx: Voyage is not part of the Anthropic SDK. Texts go in batches; the
returned vectors are ordered by their `index`, and their size must match the pgvector column.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

import httpx

from app.ai.providers.base import AIProviderError

VOYAGE_URL = "https://api.voyageai.com/v1/embeddings"
BATCH = 64


class VoyageEmbeddings:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        dimension: int,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self.dimension = dimension
        self._key = api_key
        self._client = client or httpx.Client(timeout=60.0)

    def _batch(self, texts: Sequence[str], input_type: str) -> list[list[float]]:
        try:
            response = self._client.post(
                VOYAGE_URL,
                headers={"Authorization": f"Bearer {self._key}"},
                json={
                    "input": list(texts),
                    "model": self.model,
                    "input_type": input_type,
                    "output_dimension": self.dimension,
                },
            )
        except httpx.HTTPError as exc:
            raise AIProviderError("The embedding service is unreachable", transient=True) from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise AIProviderError("The embedding service is busy", transient=True)
        if response.status_code >= 400:
            raise AIProviderError(
                f"The embedding service rejected the request ({response.status_code})"
            )
        body: dict[str, Any] = response.json()
        rows = sorted(body.get("data", []), key=lambda r: int(r["index"]))
        vectors = [[float(x) for x in r["embedding"]] for r in rows]
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise AIProviderError("The embedding service returned unexpected vectors")
        return vectors

    def embed(
        self, texts: Sequence[str], *, input_type: Literal["document", "query"]
    ) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            out.extend(self._batch(texts[i : i + BATCH], input_type))
        return out
