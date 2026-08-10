from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, TypeAlias

GraphEntityType: TypeAlias = Literal["movie", "person", "genre"]
GraphPredicate: TypeAlias = Literal["DIRECTED_BY", "WRITTEN_BY", "ACTED_IN", "HAS_GENRE"]
GraphIdentityStatus: TypeAlias = Literal["authoritative", "name_only"]
GraphSourceField: TypeAlias = Literal[
    "chinese_title", "english_title", "director", "screenwriter", "cast", "genre"
]
GraphRecommendationComponent: TypeAlias = Literal[
    "shared_director", "shared_screenwriter", "shared_cast", "shared_genre"
]

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SOURCE_LABEL_MAX_CODEPOINTS = 256
_SOURCE_MOVIE_ID_RE = re.compile(r"[A-Za-z0-9._~-]+\Z")
_MOVIE_ID_RE = re.compile(r"movie:[A-Za-z0-9._~-]+\Z")
_PERSON_ID_RE = re.compile(r"person-name:[0-9a-f]{64}\Z")
_GENRE_ID_RE = re.compile(r"genre:(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+\Z")


def _require_text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    value.encode("utf-8", errors="strict")


def _require_sha256(name: str, value: str | None) -> None:
    if value is None or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")


def _require_int(name: str, value: object, *, minimum: int) -> None:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if value < minimum:
        qualifier = "non-negative" if minimum == 0 else "positive"
        raise ValueError(f"{name} must be a {qualifier} integer")


def _canonical_query_key(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("query-key value must be a string")
    value.encode("utf-8", errors="strict")
    label = unicodedata.normalize("NFC", value).strip()
    if len(label) > _SOURCE_LABEL_MAX_CODEPOINTS:
        raise ValueError("source label exceeds 256 Unicode codepoints")
    return " ".join(label.split()).casefold()


def _entity_kind(entity_id: str) -> GraphEntityType | None:
    try:
        entity_id_bytes = entity_id.encode("ascii", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("entity_id must contain only ASCII characters") from exc
    if len(entity_id_bytes) > 256:
        raise ValueError("entity_id exceeds the governed 256 ASCII byte limit")
    if _MOVIE_ID_RE.fullmatch(entity_id):
        return "movie"
    if _PERSON_ID_RE.fullmatch(entity_id):
        return "person"
    if _GENRE_ID_RE.fullmatch(entity_id):
        return "genre"
    return None


@dataclass(frozen=True, slots=True)
class GraphOccurrenceRecord:
    source_movie_id: str
    source_field: GraphSourceField
    source_position: int
    source_label: str
    source_value_sha256: str

    def __post_init__(self) -> None:
        _require_text("source_movie_id", self.source_movie_id)
        if _SOURCE_MOVIE_ID_RE.fullmatch(self.source_movie_id) is None:
            raise ValueError("source_movie_id does not match the governed grammar")
        if self.source_field not in {
            "chinese_title",
            "english_title",
            "director",
            "screenwriter",
            "cast",
            "genre",
        }:
            raise ValueError("source_field is not governed")
        _require_int("source_position", self.source_position, minimum=0)
        if self.source_field in {"chinese_title", "english_title"} and self.source_position != 0:
            raise ValueError("title occurrences must use source position 0")
        _require_text("source_label", self.source_label)
        if len(self.source_label) > _SOURCE_LABEL_MAX_CODEPOINTS:
            raise ValueError("source_label exceeds 256 Unicode codepoints")
        if self.source_label != unicodedata.normalize("NFC", self.source_label).strip():
            raise ValueError("source_label must be NFC-normalized and trimmed")
        _require_sha256("source_value_sha256", self.source_value_sha256)


def _occurrence_key(record: GraphOccurrenceRecord) -> tuple[str, str, int, bytes, str]:
    return (
        record.source_movie_id,
        record.source_field,
        record.source_position,
        record.source_label.encode("utf-8"),
        record.source_value_sha256,
    )


@dataclass(frozen=True, slots=True)
class GraphEntityRecord:
    projection_id: str
    entity_id: str
    entity_type: GraphEntityType
    canonical_label: str
    canonical_key: str
    identity_status: GraphIdentityStatus
    movie_payload_sha256: str | None
    evidence_set_sha256: str | None
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_text("projection_id", self.projection_id)
        _require_text("entity_id", self.entity_id)
        if _entity_kind(self.entity_id) != self.entity_type:
            raise ValueError("entity_id prefix must match entity_type")
        _require_text("canonical_label", self.canonical_label)
        _require_text("canonical_key", self.canonical_key)
        if len(self.canonical_label) > 256 or len(self.canonical_key) > 256:
            raise ValueError("canonical labels and keys must not exceed 256 codepoints")
        if self.canonical_label != unicodedata.normalize("NFC", self.canonical_label):
            raise ValueError("canonical_label must use NFC")
        if self.canonical_key != unicodedata.normalize("NFC", self.canonical_key):
            raise ValueError("canonical_key must use NFC")
        if self.entity_type == "person":
            if self.identity_status != "name_only":
                raise ValueError("person identity_status must be name_only")
            if self.movie_payload_sha256 is not None:
                raise ValueError("person movie payload digest must be null")
            _require_sha256("evidence_set_sha256", self.evidence_set_sha256)
        else:
            if self.identity_status != "authoritative":
                raise ValueError("movie and genre identity_status must be authoritative")
            if self.entity_type == "movie":
                _require_sha256("movie_payload_sha256", self.movie_payload_sha256)
                if self.evidence_set_sha256 is not None:
                    raise ValueError("movie evidence-set digest must be null")
            else:
                if self.movie_payload_sha256 is not None:
                    raise ValueError("genre movie payload digest must be null")
                _require_sha256("evidence_set_sha256", self.evidence_set_sha256)
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be an object")
        payload = dict(self.payload)
        if self.entity_type == "movie":
            if set(payload) != {"movie_id"}:
                raise ValueError("movie payload must contain exactly movie_id")
            movie_id = payload["movie_id"]
            if not isinstance(movie_id, str):
                raise TypeError("movie payload movie_id must be a string")
            if _SOURCE_MOVIE_ID_RE.fullmatch(movie_id) is None:
                raise ValueError("movie payload movie_id does not match the governed grammar")
            if self.entity_id != f"movie:{movie_id}":
                raise ValueError("movie payload movie_id must match entity_id")
        elif payload:
            raise ValueError("person and genre payloads must be empty")
        object.__setattr__(self, "payload", MappingProxyType(payload))


@dataclass(frozen=True, slots=True)
class GraphAliasRecord:
    projection_id: str
    alias_id: str
    entity_id: str
    source_label: str
    normalized_exact_key: str
    simplified_query_key: str
    source_fields: tuple[GraphSourceField, ...]
    occurrence_count: int
    source_occurrences: tuple[GraphOccurrenceRecord, ...]
    evidence_set_sha256: str

    def __post_init__(self) -> None:
        _require_text("projection_id", self.projection_id)
        _require_sha256("alias_id", self.alias_id)
        if _entity_kind(self.entity_id) is None:
            raise ValueError("entity_id is invalid")
        for name, value in (
            ("source_label", self.source_label),
            ("normalized_exact_key", self.normalized_exact_key),
            ("simplified_query_key", self.simplified_query_key),
        ):
            _require_text(name, value)
            if len(value) > _SOURCE_LABEL_MAX_CODEPOINTS:
                raise ValueError(f"{name} exceeds 256 Unicode codepoints")
        if self.normalized_exact_key != _canonical_query_key(self.source_label):
            raise ValueError(
                "normalized_exact_key must be the canonical query key for source_label"
            )
        if self.simplified_query_key != _canonical_query_key(self.simplified_query_key):
            raise ValueError("simplified_query_key must already be in canonical query-key form")
        fields = tuple(self.source_fields)
        occurrences = tuple(self.source_occurrences)
        _require_int("occurrence_count", self.occurrence_count, minimum=1)
        if not fields or fields != tuple(
            sorted(set(fields), key=lambda value: value.encode("utf-8"))
        ):
            raise ValueError("source_fields must be non-empty, sorted, and unique")
        if not occurrences or occurrences != tuple(sorted(occurrences, key=_occurrence_key)):
            raise ValueError("source_occurrences must be non-empty and deterministically sorted")
        if self.occurrence_count != len(occurrences):
            raise ValueError("occurrence_count must equal source_occurrences length")
        if {item.source_field for item in occurrences} != set(fields):
            raise ValueError("source_fields must match occurrence fields")
        if any(item.source_label != self.source_label for item in occurrences):
            raise ValueError("alias occurrences must match source_label")
        _require_sha256("evidence_set_sha256", self.evidence_set_sha256)
        object.__setattr__(self, "source_fields", fields)
        object.__setattr__(self, "source_occurrences", occurrences)


_EDGE_CONTRACTS: dict[GraphPredicate, tuple[GraphSourceField, GraphEntityType, GraphEntityType]] = {
    "DIRECTED_BY": ("director", "movie", "person"),
    "WRITTEN_BY": ("screenwriter", "movie", "person"),
    "ACTED_IN": ("cast", "person", "movie"),
    "HAS_GENRE": ("genre", "movie", "genre"),
}


@dataclass(frozen=True, slots=True)
class GraphEdgeRecord:
    projection_id: str
    edge_id: str
    rag_release_id: str
    subject_entity_id: str
    predicate: GraphPredicate
    object_entity_id: str
    source_movie_id: str
    source_field: GraphSourceField
    source_value_sha256: str
    source_token_positions: tuple[int, ...]
    occurrence_count: int
    edge_payload_sha256: str

    def __post_init__(self) -> None:
        _require_text("projection_id", self.projection_id)
        _require_sha256("edge_id", self.edge_id)
        _require_text("rag_release_id", self.rag_release_id)
        _require_text("source_movie_id", self.source_movie_id)
        contract = _EDGE_CONTRACTS.get(self.predicate)
        if contract is None:
            raise ValueError("predicate is not governed")
        source_field, subject_kind, object_kind = contract
        if (
            self.source_field != source_field
            or _entity_kind(self.subject_entity_id) != subject_kind
            or _entity_kind(self.object_entity_id) != object_kind
        ):
            raise ValueError("predicate direction or source field is invalid")
        movie_id = f"movie:{self.source_movie_id}"
        if movie_id not in {self.subject_entity_id, self.object_entity_id}:
            raise ValueError("source movie must be the edge movie endpoint")
        _require_sha256("source_value_sha256", self.source_value_sha256)
        positions = tuple(self.source_token_positions)
        for position in positions:
            _require_int("source_token_positions item", position, minimum=0)
        _require_int("occurrence_count", self.occurrence_count, minimum=1)
        if not positions or positions != tuple(sorted(set(positions))):
            raise ValueError("source_token_positions must be non-empty, sorted, and unique")
        if self.occurrence_count != len(positions):
            raise ValueError("occurrence_count must equal source_token_positions length")
        _require_sha256("edge_payload_sha256", self.edge_payload_sha256)
        object.__setattr__(self, "source_token_positions", positions)


@dataclass(frozen=True, slots=True)
class GraphProjectionRecords:
    entities: tuple[GraphEntityRecord, ...]
    aliases: tuple[GraphAliasRecord, ...]
    edges: tuple[GraphEdgeRecord, ...]

    def __post_init__(self) -> None:
        entities = tuple(sorted(self.entities, key=lambda item: (item.entity_type, item.entity_id)))
        aliases = tuple(
            sorted(
                self.aliases,
                key=lambda item: (
                    item.entity_id,
                    item.source_label.encode("utf-8"),
                    item.alias_id,
                ),
            )
        )
        edges = tuple(
            sorted(
                self.edges,
                key=lambda item: (
                    item.subject_entity_id,
                    item.predicate,
                    item.object_entity_id,
                    item.source_movie_id,
                    item.source_field,
                    item.edge_id,
                ),
            )
        )
        object.__setattr__(self, "entities", entities)
        object.__setattr__(self, "aliases", aliases)
        object.__setattr__(self, "edges", edges)


@dataclass(frozen=True, slots=True)
class GraphSemanticTiebreakPolicy:
    embedding_calls: int
    enabled: bool
    max_preference_codepoints: int
    passage_kind: Literal["movie_metadata"]
    within_equal_graph_score_only: bool


@dataclass(frozen=True, slots=True)
class GraphNormalizationPolicy:
    entity_id_max_ascii_bytes: int
    opencc_package: str
    opencc_version: str
    equivalence_config: str
    simplified_query_config: str
    policy_id: str
    projection_id: str
    query_casefold: Literal["unicode-default"]
    schema_version: Literal["1.0"]
    separator_pattern: str
    source_field_max_codepoints: int
    source_label_max_codepoints: int
    unicode_normalization: Literal["NFC"]

    def equivalence_key(self, value: str) -> str:
        from opencc import OpenCC

        from hk_movie_rag.kg_canonical import normalize_query_key

        return normalize_query_key(OpenCC(self.equivalence_config).convert(value))

    def simplified_query_key(self, value: str) -> str:
        from opencc import OpenCC

        from hk_movie_rag.kg_canonical import normalize_query_key

        return normalize_query_key(OpenCC(self.simplified_query_config).convert(value))


@dataclass(frozen=True, slots=True)
class GraphRecommendationPolicy:
    candidate_requires_positive_graph_score: bool
    component_order: tuple[GraphRecommendationComponent, ...]
    contribution_caps: tuple[tuple[GraphRecommendationComponent, int], ...]
    policy_id: str
    same_role_only: bool
    schema_version: Literal["1.0"]
    semantic_tiebreak: GraphSemanticTiebreakPolicy
    weights: tuple[tuple[GraphRecommendationComponent, int], ...]
