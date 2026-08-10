from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from typing import cast
from urllib.parse import quote

from hk_movie_rag.kg_types import (
    GraphOccurrenceRecord,
    GraphPredicate,
    GraphSourceField,
    _canonical_query_key,
)

_SEPARATOR_RE = re.compile(r"[、,，/;；]")
_SOURCE_FIELD_MAX_CODEPOINTS = 4096
_SOURCE_LABEL_MAX_CODEPOINTS = 256


def _json_value(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _json_value(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
            key.encode("utf-8", errors="strict")
            result[key] = _json_value(item)
        return result
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("canonical JSON rejects NaN and infinity")
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
        return value
    raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        _json_value(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8", errors="strict")


def canonical_jsonl_bytes(records: Iterable[object]) -> bytes:
    return b"".join(canonical_json_bytes(record) + b"\n" for record in records)


def sha256_hex(domain: str, payload: bytes) -> str:
    domain_bytes = domain.encode("utf-8", errors="strict")
    return hashlib.sha256(domain_bytes + b"\0" + payload).hexdigest()


def _strict_text(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("value must be a string")
    value.encode("utf-8", errors="strict")
    return value


def normalize_source_label(value: str) -> str:
    label = unicodedata.normalize("NFC", _strict_text(value)).strip()
    if len(label) > _SOURCE_LABEL_MAX_CODEPOINTS:
        raise ValueError("source label exceeds 256 Unicode codepoints")
    return label


def normalize_query_key(value: str) -> str:
    return _canonical_query_key(value)


def split_source_value(value: str) -> tuple[tuple[int, str], ...]:
    _strict_text(value)
    if len(value) > _SOURCE_FIELD_MAX_CODEPOINTS:
        raise ValueError("source field exceeds 4096 Unicode codepoints")
    records: list[tuple[int, str]] = []
    for position, segment in enumerate(_SEPARATOR_RE.split(value)):
        label = normalize_source_label(segment)
        if label:
            records.append((position, label))
    return tuple(records)


def person_entity_id(equivalence_key: str) -> str:
    key = normalize_source_label(equivalence_key)
    if not key:
        raise ValueError("person equivalence key must not be empty")
    suffix = sha256_hex("hk-movie-kg/person-id/v1", key.encode("utf-8"))
    return f"person-name:{suffix}"


def genre_entity_id(canonical_token: str) -> str:
    token = normalize_source_label(canonical_token)
    if not token:
        raise ValueError("genre token must not be empty")
    entity_id = f"genre:{quote(token, safe='-._~')}"
    if len(entity_id.encode("ascii")) > 256:
        raise ValueError("genre entity ID exceeds governed ASCII byte limit")
    return entity_id


def alias_id(projection_id: str, entity_id: str, source_label: str) -> str:
    payload = canonical_json_bytes([projection_id, entity_id, normalize_source_label(source_label)])
    return sha256_hex("hk-movie-kg/alias-id/v1", payload)


def edge_id(
    projection_id: str,
    rag_release_id: str,
    subject_entity_id: str,
    predicate: GraphPredicate,
    object_entity_id: str,
    source_movie_id: str,
    source_field: GraphSourceField,
) -> str:
    payload = canonical_json_bytes(
        [
            projection_id,
            rag_release_id,
            subject_entity_id,
            predicate,
            object_entity_id,
            source_movie_id,
            source_field,
        ]
    )
    return sha256_hex("hk-movie-kg/edge-id/v1", payload)


def source_value_sha256(source_value: str) -> str:
    _strict_text(source_value)
    if len(source_value) > _SOURCE_FIELD_MAX_CODEPOINTS:
        raise ValueError("source field exceeds 4096 Unicode codepoints")
    payload = source_value.encode("utf-8", errors="strict")
    return sha256_hex("hk-movie-kg/source-value/v1", payload)


def occurrence_sort_key(
    record: GraphOccurrenceRecord | Mapping[str, object],
) -> tuple[str, str, int, bytes, str]:
    movie_id = cast(str, _field(record, "source_movie_id"))
    source_field = cast(str, _field(record, "source_field"))
    position = cast(int, _field(record, "source_position"))
    label = cast(str, _field(record, "source_label"))
    digest = cast(str, _field(record, "source_value_sha256"))
    return (
        movie_id,
        source_field,
        position,
        label.encode("utf-8"),
        digest,
    )


def evidence_set_sha256(records: Iterable[GraphOccurrenceRecord]) -> str:
    ordered = tuple(sorted(records, key=occurrence_sort_key))
    return sha256_hex("hk-movie-kg/evidence-set/v1", canonical_json_bytes(ordered))


def edge_payload_sha256(
    edge_id: str,
    rag_release_id: str,
    subject_entity_id: str,
    predicate: GraphPredicate,
    object_entity_id: str,
    source_movie_id: str,
    source_field: GraphSourceField,
    source_value_sha256: str,
    source_token_positions: Iterable[int],
    occurrence_count: int,
) -> str:
    positions = sorted(set(source_token_positions))
    payload = [
        edge_id,
        rag_release_id,
        subject_entity_id,
        predicate,
        object_entity_id,
        source_movie_id,
        source_field,
        source_value_sha256,
        positions,
        occurrence_count,
    ]
    return sha256_hex("hk-movie-kg/edge-payload/v1", canonical_json_bytes(payload))


def rag_movie_set_sha256(movie_payloads: Iterable[tuple[str, str]]) -> str:
    ordered = sorted(movie_payloads, key=lambda item: item[0].encode("utf-8"))
    return sha256_hex("hk-movie-kg/rag-movie-set/v1", canonical_json_bytes(ordered))


def _field(record: object, name: str) -> object:
    if isinstance(record, Mapping):
        return record[name]
    return getattr(record, name)


def entity_sort_key(record: object) -> tuple[str, str]:
    return (
        cast(str, _field(record, "entity_type")),
        cast(str, _field(record, "entity_id")),
    )


def alias_sort_key(record: object) -> tuple[str, bytes, str]:
    return (
        cast(str, _field(record, "entity_id")),
        cast(str, _field(record, "source_label")).encode("utf-8"),
        cast(str, _field(record, "alias_id")),
    )


def edge_sort_key(record: object) -> tuple[str, str, str, str, str, str]:
    names: Sequence[str] = (
        "subject_entity_id",
        "predicate",
        "object_entity_id",
        "source_movie_id",
        "source_field",
        "edge_id",
    )
    return cast(
        tuple[str, str, str, str, str, str],
        tuple(cast(str, _field(record, name)) for name in names),
    )
