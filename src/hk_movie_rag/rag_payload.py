"""Canonical payload contracts for governed RAG movie records."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping


class RagPayloadError(ValueError):
    """Raised when a movie record cannot satisfy the RAG payload contract."""


def build_rag_movie_record(movie: Mapping[str, object]) -> dict[str, object]:
    """Return an independent, explicitly movie-kind RAG record."""
    if "record_kind" in movie and movie["record_kind"] != "movie":
        raise RagPayloadError("RAG movie record_kind must be movie")
    return {"record_kind": "movie", **movie}


def canonical_rag_movie_payload_bytes(record: Mapping[str, object]) -> bytes:
    """Serialize one complete movie record into its governed canonical bytes."""
    if record.get("record_kind") != "movie":
        raise RagPayloadError("RAG movie record_kind must be movie")
    return json.dumps(
        dict(record),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def rag_movie_payload_sha256(record: Mapping[str, object]) -> str:
    """Return the SHA-256 for one canonical complete movie record."""
    return hashlib.sha256(canonical_rag_movie_payload_bytes(record)).hexdigest()
