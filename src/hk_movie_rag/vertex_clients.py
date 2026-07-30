"""Small, retry-bounded Vertex AI adapters used by ingestion and querying."""

from __future__ import annotations

import math
import random
import time
from collections.abc import Sequence
from typing import Any, Protocol

from google import genai
from google.auth.credentials import Credentials
from google.genai import types

_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 5


class VertexEmbeddingError(RuntimeError):
    """Raised when Vertex cannot return one safe embedding vector."""


class EmbeddingClient(Protocol):
    """Embedding boundary shared by ingestion and the query service."""

    model: str
    dimension: int

    def embed_document(self, text: str, *, title: str) -> list[float]: ...

    def embed_query(self, text: str) -> list[float]: ...


class VertexEmbeddingClient:
    """Vertex AI embedding client with narrow retries and strict vector validation."""

    def __init__(
        self,
        project_id: str,
        location: str,
        model: str,
        dimension: int,
        *,
        credentials: Credentials | None = None,
    ) -> None:
        if not project_id.strip():
            raise VertexEmbeddingError("project_id must be non-empty")
        if location != "global":
            raise VertexEmbeddingError("Vertex embedding location must be global")
        if not model.strip():
            raise VertexEmbeddingError("embedding model must be non-empty")
        if dimension != 768:
            raise VertexEmbeddingError("embedding dimension must be 768")
        self.project_id = project_id
        self.location = location
        self.model = model
        self.dimension = dimension
        self._client = genai.Client(
            vertexai=True,
            project=project_id,
            location=location,
            credentials=credentials,
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )

    def embed_document(self, text: str, *, title: str) -> list[float]:
        """Embed a passage using the release's deterministic document envelope."""
        return self._embed(f"title: {title} | text: {text}")

    def embed_query(self, text: str) -> list[float]:
        """Embed a caller-prepared query task string without rewriting it."""
        return self._embed(text)

    def _embed(self, contents: str) -> list[float]:
        response: Any | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = self._client.models.embed_content(
                    model=self.model,
                    contents=contents,
                    config=types.EmbedContentConfig(output_dimensionality=self.dimension),
                )
                break
            except Exception as exc:
                status = _status_code(exc)
                if status in _TRANSIENT_STATUS_CODES and attempt < _MAX_ATTEMPTS:
                    delay = min(8.0, float(2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                    time.sleep(delay)
                    continue
                suffix = "attempt" if attempt == 1 else "attempts"
                status_text = f"status {status} " if status is not None else ""
                raise VertexEmbeddingError(
                    f"embedding request failed ({status_text}after {attempt} {suffix})"
                ) from exc
        if response is None:  # pragma: no cover - the bounded loop always returns or raises
            raise VertexEmbeddingError("embedding request failed")
        return _validated_vector(response, self.dimension)


def _status_code(exc: Exception) -> int | None:
    for candidate in (
        getattr(exc, "status_code", None),
        getattr(exc, "code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return None


def _validated_vector(response: object, dimension: int) -> list[float]:
    embeddings = getattr(response, "embeddings", None)
    if not isinstance(embeddings, Sequence) or len(embeddings) != 1:
        raise VertexEmbeddingError(f"embedding response must contain exactly {dimension} finite floats")
    values = getattr(embeddings[0], "values", None)
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise VertexEmbeddingError(f"embedding response must contain exactly {dimension} finite floats")
    try:
        vector = [float(value) for value in values if not isinstance(value, bool)]
    except (TypeError, ValueError, OverflowError) as exc:
        raise VertexEmbeddingError(
            f"embedding response must contain exactly {dimension} finite floats"
        ) from exc
    if len(vector) != dimension or len(values) != dimension or not all(
        math.isfinite(value) for value in vector
    ):
        raise VertexEmbeddingError(f"embedding response must contain exactly {dimension} finite floats")
    return vector
