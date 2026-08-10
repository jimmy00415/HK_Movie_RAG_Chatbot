"""Contracts for the canonical RAG movie payload serializer."""

from __future__ import annotations

import pytest

from hk_movie_rag.rag_payload import (
    RagPayloadError,
    build_rag_movie_record,
    canonical_rag_movie_payload_bytes,
    rag_movie_payload_sha256,
)


def test_rag_movie_payload_has_one_canonical_byte_contract() -> None:
    """Breaks if movie records no longer share their governed payload bytes."""
    record = build_rag_movie_record(
        {"movie_id": "1978_ZQ_001", "chinese_title": "醉拳"}
    )

    assert canonical_rag_movie_payload_bytes(record) == (
        '{"chinese_title":"醉拳","movie_id":"1978_ZQ_001",'
        '"record_kind":"movie"}'
    ).encode()
    assert rag_movie_payload_sha256(record) == (
        "81599e7fbea2c8fd12173094a1ca9e1ffddd67b2f3e91767f8da77334a2f5d85"
    )


def test_movie_record_builder_rejects_a_conflicting_kind_without_mutating_input() -> None:
    """Breaks if a caller can override or mutate the mandatory movie kind."""
    source = {"movie_id": "1978_ZQ_001", "record_kind": "poster"}

    with pytest.raises(RagPayloadError, match="record_kind must be movie"):
        build_rag_movie_record(source)

    assert source == {"movie_id": "1978_ZQ_001", "record_kind": "poster"}


def test_canonical_movie_payload_rejects_non_movie_records() -> None:
    """Breaks if a non-movie record can enter the movie-only hash domain."""
    with pytest.raises(RagPayloadError, match="record_kind must be movie"):
        canonical_rag_movie_payload_bytes({"record_kind": "poster"})
