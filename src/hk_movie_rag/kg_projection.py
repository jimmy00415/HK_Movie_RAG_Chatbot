"""Pure deterministic projection of governed movie rows into graph records."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Literal, cast

from opencc import OpenCC

from .kg_canonical import (
    alias_id,
    edge_id,
    edge_payload_sha256,
    entity_sort_key,
    evidence_set_sha256,
    genre_entity_id,
    normalize_query_key,
    normalize_source_label,
    person_entity_id,
    source_value_sha256,
    split_source_value,
)
from .kg_types import (
    GraphAliasRecord,
    GraphEdgeRecord,
    GraphEntityRecord,
    GraphNormalizationPolicy,
    GraphOccurrenceRecord,
    GraphPredicate,
    GraphProjectionRecords,
    GraphSourceField,
)
from .rag_payload import build_rag_movie_record, rag_movie_payload_sha256

MOVIE_FIELDS = (
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
    "data_source",
)

EDGE_RULES = (
    ("director", "DIRECTED_BY", "movie_to_person"),
    ("screenwriter", "WRITTEN_BY", "movie_to_person"),
    ("cast", "ACTED_IN", "person_to_movie"),
    ("genre", "HAS_GENRE", "movie_to_genre"),
)

_Direction = Literal["movie_to_person", "person_to_movie", "movie_to_genre"]
_EntityIdentity = tuple[str, str]
_AliasIdentity = tuple[str, str]
_EdgeIdentity = tuple[str, GraphPredicate, str, str, GraphSourceField]


def derive_graph_projection(
    movie_rows: Sequence[Mapping[str, object]],
    *,
    projection_id: str,
    rag_release_id: str,
    policy: GraphNormalizationPolicy,
) -> GraphProjectionRecords:
    """Derive the exact governed entity, alias, and direct-edge projection."""
    if projection_id != policy.projection_id:
        raise ValueError("projection_id does not match the normalization policy")
    if not rag_release_id:
        raise ValueError("rag_release_id must be non-empty")

    rows: list[dict[str, str]] = []
    seen_movie_ids: set[str] = set()
    for source in movie_rows:
        row = _validated_movie_row(source)
        movie_id = row["movie_id"]
        if movie_id in seen_movie_ids:
            raise ValueError(f"duplicate movie_id: {movie_id}")
        seen_movie_ids.add(movie_id)
        rows.append(row)
    if not rows:
        raise ValueError("movie projection must contain at least one row")
    rows.sort(key=lambda item: item["movie_id"].encode("utf-8"))

    entities: dict[str, GraphEntityRecord] = {}
    alias_occurrences: dict[_AliasIdentity, list[GraphOccurrenceRecord]] = defaultdict(list)
    entity_occurrences: dict[str, list[GraphOccurrenceRecord]] = defaultdict(list)
    person_labels: dict[str, set[str]] = defaultdict(set)
    genre_labels: dict[str, str] = {}
    edge_positions: dict[_EdgeIdentity, list[int]] = defaultdict(list)
    edge_source_digests: dict[_EdgeIdentity, str] = {}
    person_equivalence_keys: dict[str, str] = {}
    equivalence_converter = OpenCC(policy.equivalence_config)
    simplified_converter = OpenCC(policy.simplified_query_config)

    for row in rows:
        movie_id = row["movie_id"]
        movie_entity_id = f"movie:{movie_id}"
        chinese_title = _title_label(row, "chinese_title", required=True)
        movie_payload = build_rag_movie_record(row)
        entities[movie_entity_id] = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=movie_entity_id,
            entity_type="movie",
            canonical_label=chinese_title,
            canonical_key=normalize_query_key(chinese_title),
            identity_status="authoritative",
            movie_payload_sha256=rag_movie_payload_sha256(movie_payload),
            evidence_set_sha256=None,
            payload={"movie_id": movie_id},
        )
        for title_field in ("chinese_title", "english_title"):
            label = _title_label(row, title_field, required=title_field == "chinese_title")
            if label:
                occurrence = _occurrence(row, cast(GraphSourceField, title_field), 0, label)
                alias_occurrences[(movie_entity_id, label)].append(occurrence)

        for source_field_value, predicate_value, direction_value in EDGE_RULES:
            source_field = cast(GraphSourceField, source_field_value)
            predicate = cast(GraphPredicate, predicate_value)
            direction = cast(_Direction, direction_value)
            raw_value = row[source_field]
            raw_digest = source_value_sha256(raw_value)
            for position, label in split_source_value(raw_value):
                if direction == "movie_to_genre":
                    related_entity_id = genre_entity_id(label)
                    genre_labels.setdefault(related_entity_id, label)
                    entity_type = "genre"
                else:
                    equivalence_key = normalize_query_key(equivalence_converter.convert(label))
                    related_entity_id = person_entity_id(equivalence_key)
                    prior_key = person_equivalence_keys.setdefault(
                        related_entity_id, equivalence_key
                    )
                    if prior_key != equivalence_key:
                        raise ValueError("person entity ID has conflicting equivalence keys")
                    person_labels[related_entity_id].add(label)
                    entity_type = "person"
                occurrence = _occurrence(row, source_field, position, label)
                entity_occurrences[related_entity_id].append(occurrence)
                alias_occurrences[(related_entity_id, label)].append(occurrence)
                subject, object_ = _edge_endpoints(direction, movie_entity_id, related_entity_id)
                identity = (subject, predicate, object_, movie_id, source_field)
                prior_digest = edge_source_digests.setdefault(identity, raw_digest)
                if prior_digest != raw_digest:
                    raise ValueError("one edge identity has conflicting source values")
                edge_positions[identity].append(position)
                if entity_type == "genre" and related_entity_id not in genre_labels:
                    raise AssertionError("genre identity was not recorded")

    for person_id, labels in person_labels.items():
        occurrences = tuple(entity_occurrences[person_id])
        equivalence_key = person_equivalence_keys[person_id]
        preferred = [label for label in labels if label == equivalence_key]
        canonical_label = min(preferred or labels, key=lambda item: item.encode("utf-8"))
        entities[person_id] = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=person_id,
            entity_type="person",
            canonical_label=canonical_label,
            canonical_key=equivalence_key,
            identity_status="name_only",
            movie_payload_sha256=None,
            evidence_set_sha256=evidence_set_sha256(occurrences),
            payload={},
        )
    for genre_id, label in genre_labels.items():
        occurrences = tuple(entity_occurrences[genre_id])
        entities[genre_id] = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=genre_id,
            entity_type="genre",
            canonical_label=label,
            canonical_key=normalize_query_key(label),
            identity_status="authoritative",
            movie_payload_sha256=None,
            evidence_set_sha256=evidence_set_sha256(occurrences),
            payload={},
        )

    aliases = tuple(
        _alias_record(
            projection_id,
            entity_id,
            label,
            occurrences,
            normalize_query_key(simplified_converter.convert(label)),
        )
        for (entity_id, label), occurrences in alias_occurrences.items()
    )
    edges = tuple(
        _edge_record(
            projection_id,
            rag_release_id,
            identity,
            edge_source_digests[identity],
            positions,
        )
        for identity, positions in edge_positions.items()
    )
    entity_records = tuple(sorted(entities.values(), key=entity_sort_key))
    entity_ids = set(entities)
    if any(
        edge.subject_entity_id not in entity_ids or edge.object_entity_id not in entity_ids
        for edge in edges
    ):
        raise ValueError("projection contains an edge with a missing endpoint")
    return GraphProjectionRecords(entity_records, aliases, edges)


def _validated_movie_row(source: Mapping[str, object]) -> dict[str, str]:
    if set(source) != set(MOVIE_FIELDS):
        raise ValueError("movie row fields do not match the governed RAG payload")
    row: dict[str, str] = {}
    for field in MOVIE_FIELDS:
        value = source[field]
        if not isinstance(value, str):
            raise TypeError(f"movie field must be a string: {field}")
        value.encode("utf-8", errors="strict")
        row[field] = value
    if not row["movie_id"]:
        raise ValueError("movie_id must be non-empty")
    return row


def _title_label(row: Mapping[str, str], field: str, *, required: bool) -> str:
    raw = row[field]
    source_value_sha256(raw)
    label = normalize_source_label(raw)
    if required and not label:
        raise ValueError(f"{field} must contain a non-empty label")
    return label


def _occurrence(
    row: Mapping[str, str], source_field: GraphSourceField, position: int, label: str
) -> GraphOccurrenceRecord:
    return GraphOccurrenceRecord(
        source_movie_id=row["movie_id"],
        source_field=source_field,
        source_position=position,
        source_label=label,
        source_value_sha256=source_value_sha256(row[source_field]),
    )


def _edge_endpoints(
    direction: _Direction, movie_entity_id: str, related_entity_id: str
) -> tuple[str, str]:
    if direction == "person_to_movie":
        return related_entity_id, movie_entity_id
    return movie_entity_id, related_entity_id


def _alias_record(
    projection_id: str,
    entity_id: str,
    label: str,
    occurrences: Sequence[GraphOccurrenceRecord],
    simplified_query_key: str,
) -> GraphAliasRecord:
    ordered = tuple(
        sorted(
            occurrences,
            key=lambda item: (
                item.source_movie_id,
                item.source_field,
                item.source_position,
                item.source_label.encode("utf-8"),
                item.source_value_sha256,
            ),
        )
    )
    return GraphAliasRecord(
        projection_id=projection_id,
        alias_id=alias_id(projection_id, entity_id, label),
        entity_id=entity_id,
        source_label=label,
        normalized_exact_key=normalize_query_key(label),
        simplified_query_key=simplified_query_key,
        source_fields=tuple(
            sorted({item.source_field for item in ordered}, key=lambda item: item.encode("utf-8"))
        ),
        occurrence_count=len(ordered),
        source_occurrences=ordered,
        evidence_set_sha256=evidence_set_sha256(ordered),
    )


def _edge_record(
    projection_id: str,
    rag_release_id: str,
    identity: _EdgeIdentity,
    source_digest: str,
    source_positions: Sequence[int],
) -> GraphEdgeRecord:
    subject, predicate, object_, movie_id, source_field = identity
    positions = tuple(sorted(set(source_positions)))
    identifier = edge_id(
        projection_id,
        rag_release_id,
        subject,
        predicate,
        object_,
        movie_id,
        source_field,
    )
    return GraphEdgeRecord(
        projection_id=projection_id,
        edge_id=identifier,
        rag_release_id=rag_release_id,
        subject_entity_id=subject,
        predicate=predicate,
        object_entity_id=object_,
        source_movie_id=movie_id,
        source_field=source_field,
        source_value_sha256=source_digest,
        source_token_positions=positions,
        occurrence_count=len(source_positions),
        edge_payload_sha256=edge_payload_sha256(
            identifier,
            rag_release_id,
            subject,
            predicate,
            object_,
            movie_id,
            source_field,
            source_digest,
            positions,
            len(source_positions),
        ),
    )
