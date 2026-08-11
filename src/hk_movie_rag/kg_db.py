"""Immutable PostgreSQL persistence boundary for verified graph projections."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast

from psycopg_pool import ConnectionPool

from .kg_bundle import GraphBundleError, VerifiedGraphProjection, verify_graph_projection
from .kg_canonical import (
    alias_id as canonical_alias_id,
)
from .kg_canonical import (
    canonical_json_bytes,
    genre_entity_id,
    normalize_query_key,
    normalize_source_label,
    occurrence_sort_key,
    person_entity_id,
    rag_movie_set_sha256,
    source_value_sha256,
)
from .kg_canonical import (
    edge_id as canonical_edge_id,
)
from .kg_canonical import (
    edge_payload_sha256 as canonical_edge_payload_sha256,
)
from .kg_canonical import (
    evidence_set_sha256 as canonical_evidence_set_sha256,
)
from .kg_cursor import (
    GraphCursorError,
    validate_graph_cursor_sort_key,
    validate_graph_entity_id,
)
from .kg_policy import (
    load_graph_normalization_policy_bytes,
    load_graph_recommendation_policy_bytes,
)
from .kg_projection import MOVIE_FIELDS, derive_graph_projection
from .kg_types import (
    GraphAliasRecord,
    GraphEdgeRecord,
    GraphEntityRecord,
    GraphEntityType,
    GraphNormalizationPolicy,
    GraphOccurrenceRecord,
    GraphPredicate,
    GraphProjectionRecords,
)
from .rag_db import DB_POOL_CHECKOUT_TIMEOUT_SECONDS
from .rag_payload import canonical_rag_movie_payload_bytes, rag_movie_payload_sha256

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
_GRAPH_PROJECTION_ID = "v1.2-kg1"
_GRAPH_RELEASE_ID = "v1.2-demo"
_UNSAFE_PUBLIC_SCHEME_RE = re.compile(r"(?i)(?:postgres(?:ql)?|gcs|gs|s3a?|abfss?|wasbs?|file)://")
_OBJECT_STORAGE_URI_RE = re.compile(
    r"(?:https?://)?(?:[a-z0-9.-]+\.)?storage\.(?:googleapis|cloud\.google)\.com(?:[/:]|$)"
    r"|(?:https?://)?(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com(?:[/:]|$)"
    r"|(?:https?://)?(?:[a-z0-9.-]+\.)?(?:blob|dfs)\.core\.windows\.net(?:[/:]|$)",
    re.IGNORECASE,
)
_PATH_DELIMITER = r"(?:^|[\s=:'\"\[\(\{;])"
_WINDOWS_ABSOLUTE_RE = re.compile(_PATH_DELIMITER + r"[a-z]:[\\/]", re.IGNORECASE)
_POSIX_ABSOLUTE_RE = re.compile(_PATH_DELIMITER + r"/(?!/)[^/\s\]\)\}'\";]+")
_UNC_ABSOLUTE_RE = re.compile(_PATH_DELIMITER + r"\\\\[^\\/\s]+[\\/][^\\/\s]+")
_TRAVERSAL_RE = re.compile(_PATH_DELIMITER + r"\.\.(?:[\\/]|$)")
_MAPPING_PROXY_TYPE: type[object] = type(MappingProxyType({}))
_MOVIE_PAYLOAD_KEYS = {"record_kind", *MOVIE_FIELDS}
_PROJECTION_FIELDS = (
    "projection_id",
    "rag_release_id",
    "schema_version",
    "release_manifest_file_sha256",
    "upstream_source_manifest_sha256",
    "movies_artifact_sha256",
    "rag_config_sha256",
    "rag_movie_set_sha256",
    "normalization_policy_sha256",
    "recommendation_policy_sha256",
    "projection_digest",
    "expected_counts",
    "actual_counts",
    "status",
)
_ENTITY_COLUMNS = (
    "projection_id",
    "rag_release_id",
    "entity_id",
    "entity_type",
    "canonical_label",
    "canonical_key",
    "identity_status",
    "movie_payload_sha256",
    "evidence_set_sha256",
    "payload",
)
_ALIAS_COLUMNS = (
    "projection_id",
    "alias_id",
    "entity_id",
    "source_label",
    "normalized_exact_key",
    "simplified_query_key",
    "source_fields",
    "occurrence_count",
    "source_occurrences",
    "evidence_set_sha256",
)
_EDGE_COLUMNS = (
    "projection_id",
    "edge_id",
    "rag_release_id",
    "subject_entity_id",
    "predicate",
    "object_entity_id",
    "source_movie_id",
    "source_field",
    "source_value_sha256",
    "source_token_positions",
    "occurrence_count",
    "edge_payload_sha256",
)


class GraphError(RuntimeError):
    """Base class for graph persistence failures safe to expose to callers."""


class GraphDatabaseError(GraphError):
    """Raised when a database operation fails behind the redaction boundary."""


class GraphValidationError(GraphError):
    """Raised when authority or persisted graph evidence fails closed."""


class GraphConflictError(GraphError):
    """Raised when an immutable projection identity is reused with different content."""


class GraphNotReadyError(GraphError):
    """Raised when an exact active projection binding cannot be proven."""


GraphSearchMatchKind = Literal["exact_source_label", "query_key", "prefix", "contained"]
GraphSearchSortKey = tuple[int, str, str, str]
GraphNeighborhoodSortKey = tuple[int, int, int, str, str]


@dataclass(frozen=True, slots=True)
class GraphBinding:
    """Exact immutable projection/release identity required by every graph read."""

    projection_id: str
    projection_digest: str
    rag_release_id: str

    def __post_init__(self) -> None:
        validate_graph_binding_values(
            self.projection_id, self.projection_digest, self.rag_release_id
        )


@dataclass(frozen=True, slots=True)
class GraphEntitySnapshot:
    """Validated entity, aliases, and optional complete governed movie payload."""

    record: GraphEntityRecord
    aliases: tuple[GraphAliasRecord, ...]
    movie_payload: Mapping[str, object] | None
    rag_release_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.record, GraphEntityRecord):
            raise GraphValidationError("graph entity record is invalid")
        try:
            _require_identifier("rag_release_id", self.rag_release_id)
        except (TypeError, ValueError):
            raise GraphValidationError("graph entity release binding is invalid") from None
        aliases = tuple(self.aliases)
        if any(
            not isinstance(alias, GraphAliasRecord)
            or alias.projection_id != self.record.projection_id
            or alias.entity_id != self.record.entity_id
            for alias in aliases
        ):
            raise GraphValidationError("graph entity aliases are invalid")
        alias_key = lambda item: (item.source_label.encode("utf-8"), item.alias_id)
        if aliases != tuple(sorted(aliases, key=alias_key)) or len(
            {item.alias_id for item in aliases}
        ) != len(aliases):
            raise GraphValidationError("graph entity aliases are not deterministic")
        if self.record.entity_type == "movie":
            if not isinstance(self.movie_payload, Mapping):
                raise GraphValidationError("graph movie payload is invalid")
            payload = dict(self.movie_payload)
            movie_id = self.record.payload.get("movie_id")
            if (
                payload.get("record_kind") != "movie"
                or payload.get("movie_id") != movie_id
                or rag_movie_payload_sha256(payload) != self.record.movie_payload_sha256
            ):
                raise GraphValidationError("graph movie payload binding is invalid")
            frozen_payload: Mapping[str, object] | None = MappingProxyType(
                {key: _freeze_json(value) for key, value in payload.items()}
            )
        else:
            if self.movie_payload is not None:
                raise GraphValidationError("non-movie graph entity has a movie payload")
            frozen_payload = None
        object.__setattr__(self, "aliases", aliases)
        object.__setattr__(self, "movie_payload", frozen_payload)


@dataclass(frozen=True, slots=True)
class GraphSearchRow:
    entity: GraphEntitySnapshot
    match_kind: GraphSearchMatchKind
    matched_aliases: tuple[GraphAliasRecord, ...]
    collision_witness: GraphAliasRecord | None
    sort_key: GraphSearchSortKey

    def __post_init__(self) -> None:
        if not isinstance(self.entity, GraphEntitySnapshot):
            raise GraphValidationError("graph search entity is invalid")
        ranks = {
            "exact_source_label": 0,
            "query_key": 1,
            "prefix": 2,
            "contained": 3,
        }
        if self.match_kind not in ranks:
            raise GraphValidationError("graph search match metadata is invalid")
        witness = self.collision_witness
        if witness is not None and (
            self.match_kind != "query_key"
            or not isinstance(witness, GraphAliasRecord)
            or witness.projection_id != self.entity.record.projection_id
            or witness.entity_id == self.entity.record.entity_id
        ):
            raise GraphValidationError("graph search collision witness is invalid")
        aliases = tuple(self.matched_aliases)
        available = {item.alias_id: item for item in self.entity.aliases}
        if any(available.get(item.alias_id) != item for item in aliases) or len(
            {item.alias_id for item in aliases}
        ) != len(aliases):
            raise GraphValidationError("graph search matched aliases are invalid")
        if aliases != tuple(
            sorted(aliases, key=lambda item: (item.source_label.encode("utf-8"), item.alias_id))
        ):
            raise GraphValidationError("graph search matched aliases are not deterministic")
        expected_key = (
            ranks[self.match_kind],
            self.entity.record.entity_type,
            self.entity.record.canonical_label,
            self.entity.record.entity_id,
        )
        if tuple(self.sort_key) != expected_key:
            raise GraphValidationError("graph search continuation key is invalid")
        object.__setattr__(self, "matched_aliases", aliases)
        object.__setattr__(self, "sort_key", expected_key)

    @property
    def simplified_collision(self) -> bool:
        return self.collision_witness is not None


@dataclass(frozen=True, slots=True)
class GraphSearchPage:
    items: tuple[GraphSearchRow, ...]
    next_after: GraphSearchSortKey | None

    def __post_init__(self) -> None:
        items = tuple(self.items)
        if any(not isinstance(item, GraphSearchRow) for item in items):
            raise GraphValidationError("graph search page is invalid")
        keys = [item.sort_key for item in items]
        if keys != sorted(keys, key=_search_sort_order) or len(
            {item.entity.record.entity_id for item in items}
        ) != len(items):
            raise GraphValidationError("graph search page order is invalid")
        if self.next_after is not None and (
            not items or tuple(self.next_after) != items[-1].sort_key
        ):
            raise GraphValidationError("graph search continuation is invalid")
        object.__setattr__(self, "items", items)
        object.__setattr__(
            self, "next_after", None if self.next_after is None else tuple(self.next_after)
        )


@dataclass(frozen=True, slots=True)
class GraphPathSnapshot:
    entities: tuple[GraphEntitySnapshot, ...]
    edges: tuple[GraphEdgeRecord, ...]

    def __post_init__(self) -> None:
        entities = tuple(self.entities)
        edges = tuple(self.edges)
        if not 1 <= len(entities) <= 3 or len(edges) != len(entities) - 1:
            raise GraphValidationError("graph path cardinality is invalid")
        entity_ids = tuple(item.record.entity_id for item in entities)
        edge_ids = tuple(item.edge_id for item in edges)
        if len(set(entity_ids)) != len(entity_ids) or len(set(edge_ids)) != len(edge_ids):
            raise GraphValidationError("graph path must be simple")
        for index, edge in enumerate(edges):
            if not isinstance(edge, GraphEdgeRecord) or {
                edge.subject_entity_id,
                edge.object_entity_id,
            } != {entity_ids[index], entity_ids[index + 1]}:
                raise GraphValidationError("graph path is discontinuous")
        object.__setattr__(self, "entities", entities)
        object.__setattr__(self, "edges", edges)


@dataclass(frozen=True, slots=True)
class GraphAdjacentGroupSnapshot:
    entity: GraphEntitySnapshot
    edges: tuple[GraphEdgeRecord, ...]
    sort_key: GraphNeighborhoodSortKey

    def __post_init__(self) -> None:
        edges = tuple(self.edges)
        if not isinstance(self.entity, GraphEntitySnapshot) or not edges:
            raise GraphValidationError("graph adjacent group is invalid")
        if any(
            not isinstance(edge, GraphEdgeRecord)
            or self.entity.record.entity_id not in {edge.subject_entity_id, edge.object_entity_id}
            for edge in edges
        ):
            raise GraphValidationError("graph adjacent group edge is invalid")
        if edges != tuple(sorted(edges, key=lambda item: (item.predicate, item.edge_id))) or len(
            {item.edge_id for item in edges}
        ) != len(edges):
            raise GraphValidationError("graph adjacent group edges are not deterministic")
        key = _validate_neighborhood_sort_key(self.sort_key, self.entity)
        object.__setattr__(self, "edges", edges)
        object.__setattr__(self, "sort_key", key)


@dataclass(frozen=True, slots=True)
class GraphNeighborhoodPage:
    groups: tuple[GraphAdjacentGroupSnapshot, ...]
    next_after: GraphNeighborhoodSortKey | None
    has_more: bool

    def __post_init__(self) -> None:
        groups = tuple(self.groups)
        if type(self.has_more) is not bool or len(groups) > 30:
            raise GraphValidationError("graph neighborhood page is invalid")
        if any(not isinstance(group, GraphAdjacentGroupSnapshot) for group in groups):
            raise GraphValidationError("graph neighborhood group is invalid")
        if sum(len(group.edges) for group in groups) > 120:
            raise GraphValidationError("graph neighborhood edge budget is invalid")
        if len({group.entity.record.entity_id for group in groups}) != len(groups):
            raise GraphValidationError("graph neighborhood contains duplicate groups")
        keys = [group.sort_key for group in groups]
        if keys != sorted(keys):
            raise GraphValidationError("graph neighborhood group order is invalid")
        if self.has_more:
            if (
                not groups
                or self.next_after is None
                or tuple(self.next_after) != groups[-1].sort_key
            ):
                raise GraphValidationError("graph neighborhood continuation is invalid")
        elif self.next_after is not None:
            raise GraphValidationError("graph neighborhood continuation is invalid")
        object.__setattr__(self, "groups", groups)
        object.__setattr__(
            self, "next_after", None if self.next_after is None else tuple(self.next_after)
        )


@dataclass(frozen=True, slots=True)
class GraphProjectionState:
    projection_id: str
    rag_release_id: str
    projection_digest: str
    status: str
    expected_counts: Mapping[str, object]
    actual_counts: Mapping[str, object] | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected_counts", _frozen_counts(self.expected_counts))
        if self.actual_counts is not None:
            object.__setattr__(self, "actual_counts", _frozen_counts(self.actual_counts))


@dataclass(frozen=True, slots=True)
class GraphProjectionStats:
    entity_count: int
    alias_count: int
    edge_count: int
    predicate_counts: Mapping[str, int]

    def __post_init__(self) -> None:
        for name, value in (
            ("entity_count", self.entity_count),
            ("alias_count", self.alias_count),
            ("edge_count", self.edge_count),
        ):
            if type(value) is not int or value < 0:
                raise GraphValidationError(f"{name} must be a non-negative integer")
        counts = dict(self.predicate_counts)
        if set(counts) != set(_PREDICATES) or any(
            type(value) is not int or value < 0 for value in counts.values()
        ):
            raise GraphValidationError("predicate counts do not match the governed contract")
        if sum(counts.values()) != self.edge_count:
            raise GraphValidationError("predicate counts do not equal edge_count")
        object.__setattr__(self, "predicate_counts", MappingProxyType(counts))


@dataclass(frozen=True, slots=True)
class _ActivationSnapshot:
    manifest: Mapping[str, object]
    downloaded: tuple[
        list[dict[str, object]],
        list[dict[str, object]],
        list[dict[str, object]],
    ]
    normalization_policy: GraphNormalizationPolicy
    artifact_bytes: Mapping[str, bytes]
    normalization_policy_bytes: bytes
    recommendation_policy_bytes: bytes


class GraphRepository:
    """Projection-scoped graph loader with immutable replay and exact readiness gates."""

    def __init__(
        self,
        connection: Any,
        *,
        _pool: Any | None = None,
        authority_path: Path | None = None,
    ) -> None:
        if connection is None and _pool is None:
            raise TypeError("a direct connection or pool is required")
        self.connection = connection
        self._pool = _pool
        self._authority_path: Any = (
            authority_path
            if authority_path is not None
            else files("hk_movie_rag.authorities").joinpath("kg_projection_v1_2_kg1.json")
        )

    @classmethod
    def from_pool(
        cls, pool: ConnectionPool[Any] | Any, *, authority_path: Path | None = None
    ) -> GraphRepository:
        return cls(None, _pool=pool, authority_path=authority_path)

    def ensure_schema(self) -> None:
        schema_exists, schema_ready = self._schema_status()
        if schema_exists:
            if not schema_ready:
                raise GraphDatabaseError("graph schema contract is outdated")
            return
        migration = files("hk_movie_rag.migrations").joinpath("0004_knowledge_graph.sql")
        with self._cursor() as cursor:
            cursor.execute(migration.read_text(encoding="utf-8"))
        schema_exists, schema_ready = self._schema_status()
        if not schema_exists or not schema_ready:
            raise GraphDatabaseError("graph schema contract is outdated")

    def _schema_status(self) -> tuple[bool, bool]:
        with self._cursor() as cursor:
            cursor.execute(
                """
                /* kg:schema_status */
                /* Exact catalog rendering and fingerprints below are pinned to PostgreSQL 16. */
                WITH expected_graph_columns(
                    table_name, column_name, ordinal_position, data_type,
                    udt_name, is_nullable, column_default
                ) AS (
                    VALUES
                    ('ingestion_runs', 'run_kind', 9, 'text', 'text', 'NO', '''rag_release''::text'),
                    ('ingestion_runs', 'projection_id', 10, 'text', 'text', 'YES', ''),
                    ('kg_projections', 'projection_id', 1, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'rag_release_id', 2, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'schema_version', 3, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'release_manifest_file_sha256', 4, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'upstream_source_manifest_sha256', 5, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'movies_artifact_sha256', 6, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'rag_config_sha256', 7, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'rag_movie_set_sha256', 8, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'normalization_policy_sha256', 9, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'recommendation_policy_sha256', 10, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'projection_digest', 11, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'expected_counts', 12, 'jsonb', 'jsonb', 'NO', ''),
                    ('kg_projections', 'actual_counts', 13, 'jsonb', 'jsonb', 'YES', ''),
                    ('kg_projections', 'status', 14, 'text', 'text', 'NO', ''),
                    ('kg_projections', 'created_at', 15, 'timestamp with time zone', 'timestamptz', 'NO', 'now()'),
                    ('kg_projections', 'activated_at', 16, 'timestamp with time zone', 'timestamptz', 'YES', ''),
                    ('kg_entities', 'projection_id', 1, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'rag_release_id', 2, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'entity_id', 3, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'entity_type', 4, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'canonical_label', 5, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'canonical_key', 6, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'identity_status', 7, 'text', 'text', 'NO', ''),
                    ('kg_entities', 'movie_payload_sha256', 8, 'text', 'text', 'YES', ''),
                    ('kg_entities', 'evidence_set_sha256', 9, 'text', 'text', 'YES', ''),
                    ('kg_entities', 'payload', 10, 'jsonb', 'jsonb', 'NO', ''),
                    ('kg_aliases', 'projection_id', 1, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'alias_id', 2, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'entity_id', 3, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'source_label', 4, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'normalized_exact_key', 5, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'simplified_query_key', 6, 'text', 'text', 'NO', ''),
                    ('kg_aliases', 'source_fields', 7, 'ARRAY', '_text', 'NO', ''),
                    ('kg_aliases', 'occurrence_count', 8, 'integer', 'int4', 'NO', ''),
                    ('kg_aliases', 'source_occurrences', 9, 'jsonb', 'jsonb', 'NO', ''),
                    ('kg_aliases', 'evidence_set_sha256', 10, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'projection_id', 1, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'edge_id', 2, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'rag_release_id', 3, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'subject_entity_id', 4, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'predicate', 5, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'object_entity_id', 6, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'source_movie_id', 7, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'source_field', 8, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'source_value_sha256', 9, 'text', 'text', 'NO', ''),
                    ('kg_edges', 'source_token_positions', 10, 'ARRAY', '_int4', 'NO', ''),
                    ('kg_edges', 'occurrence_count', 11, 'integer', 'int4', 'NO', ''),
                    ('kg_edges', 'edge_payload_sha256', 12, 'text', 'text', 'NO', '')
                ),
                actual_graph_columns AS (
                    SELECT table_name::text, column_name::text, ordinal_position,
                           data_type::text, udt_name::text, is_nullable::text,
                           COALESCE(column_default, '')::text AS column_default
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND (
                          table_name IN ('kg_projections', 'kg_entities', 'kg_aliases', 'kg_edges')
                          OR (table_name = 'ingestion_runs'
                              AND column_name IN ('run_kind', 'projection_id'))
                      )
                ),
                /*
                 * PostgreSQL 16 canonical constraint contract.  PK/UNIQUE/FK
                 * definitions are represented structurally so search_path cannot
                 * alter their rendering.  CHECK expressions are the committed
                 * PG16 pg_get_expr(..., pretty_bool => true) form after removing
                 * redundant text/jsonb casts and whitespace-only differences.
                 */
                expected_graph_constraint_definitions(
                    table_schema, table_name, constraint_name, constraint_type,
                    local_columns, reference_schema, reference_table,
                    reference_columns, match_type, update_action, delete_action,
                    check_expression, is_validated, is_deferrable,
                    is_initially_deferred
                ) AS (
                    VALUES
                    ('public', 'ingestion_runs', 'ingestion_runs_run_kind_check', 'c',
                     ARRAY[]::text[], NULL::text, NULL::text, ARRAY[]::text[],
                     NULL::text, NULL::text, NULL::text,
                     'run_kind = ANY (ARRAY[''rag_release'', ''kg_projection''])',
                     true, false, false),
                    ('public', 'ingestion_runs',
                     'ingestion_runs_graph_projection_required', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'run_kind <> ''kg_projection'' OR projection_id IS NOT NULL',
                     true, false, false),
                    ('public', 'ingestion_runs', 'ingestion_runs_projection_release_fk', 'f',
                     ARRAY['projection_id', 'release_id'], 'public', 'kg_projections',
                     ARRAY['projection_id', 'rag_release_id'], 's', 'a', 'r', NULL,
                     true, false, false),
                    ('public', 'kg_projections', 'kg_projections_pkey', 'p',
                     ARRAY['projection_id'], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_projections', 'kg_projections_rag_release_id_fkey', 'f',
                     ARRAY['rag_release_id'], 'public', 'rag_releases',
                     ARRAY['release_id'], 's', 'a', 'r', NULL, true, false, false),
                    ('public', 'kg_projections', 'kg_projections_projection_digest_key', 'u',
                     ARRAY['projection_digest'], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_projection_id_rag_release_id_key', 'u',
                     ARRAY['projection_id', 'rag_release_id'], NULL, NULL,
                     ARRAY[]::text[], NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_release_manifest_file_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'release_manifest_file_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_upstream_source_manifest_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'upstream_source_manifest_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_movies_artifact_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'movies_artifact_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_rag_config_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'rag_config_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_rag_movie_set_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'rag_movie_set_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_normalization_policy_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'normalization_policy_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_recommendation_policy_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'recommendation_policy_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections',
                     'kg_projections_projection_digest_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'projection_digest ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_projections', 'kg_projections_status_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'status = ANY (ARRAY[''loading'', ''active'', ''failed''])',
                     true, false, false),
                    ('public', 'kg_projections', 'kg_projections_lifecycle_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     '(status = ''active'' AND actual_counts IS NOT NULL AND '
                     'activated_at IS NOT NULL) OR (status = ANY '
                     '(ARRAY[''loading'', ''failed'']) AND activated_at IS NULL)',
                     true, false, false),
                    ('public', 'kg_entities', 'kg_entities_pkey', 'p',
                     ARRAY['projection_id', 'entity_id'], NULL, NULL,
                     ARRAY[]::text[], NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_entities', 'kg_entities_projection_release_fkey', 'f',
                     ARRAY['projection_id', 'rag_release_id'], 'public',
                     'kg_projections', ARRAY['projection_id', 'rag_release_id'],
                     's', 'a', 'r', NULL, true, false, false),
                    ('public', 'kg_entities', 'kg_entities_entity_type_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'entity_type = ANY (ARRAY[''movie'', ''person'', ''genre''])',
                     true, false, false),
                    ('public', 'kg_entities', 'kg_entities_canonical_label_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'canonical_label <> ''''',
                     true, false, false),
                    ('public', 'kg_entities', 'kg_entities_canonical_key_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'canonical_key <> ''''',
                     true, false, false),
                    ('public', 'kg_entities', 'kg_entities_identity_status_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'identity_status = ANY (ARRAY[''authoritative'', ''name_only''])',
                     true, false, false),
                    ('public', 'kg_entities',
                     'kg_entities_movie_payload_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'movie_payload_sha256 IS NULL OR '
                     'movie_payload_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_entities',
                     'kg_entities_evidence_set_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'evidence_set_sha256 IS NULL OR '
                     'evidence_set_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_entities', 'kg_entities_semantics_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     '(entity_type = ''movie'' AND entity_id ~~ ''movie:%'' '
                     'AND identity_status = ''authoritative'' '
                     'AND movie_payload_sha256 IS NOT NULL '
                     'AND evidence_set_sha256 IS NULL '
                     'AND jsonb_typeof(payload) = ''object'' '
                     'AND payload ? ''movie_id'') '
                     'OR (entity_type = ''person'' '
                     'AND entity_id ~~ ''person-name:%'' '
                     'AND identity_status = ''name_only'' '
                     'AND movie_payload_sha256 IS NULL '
                     'AND evidence_set_sha256 IS NOT NULL AND payload = ''{}'') '
                     'OR (entity_type = ''genre'' AND entity_id ~~ ''genre:%'' '
                     'AND identity_status = ''authoritative'' '
                     'AND movie_payload_sha256 IS NULL '
                     'AND evidence_set_sha256 IS NOT NULL AND payload = ''{}'')',
                     true, false, false),
                    ('public', 'kg_aliases', 'kg_aliases_pkey', 'p',
                     ARRAY['projection_id', 'alias_id'], NULL, NULL,
                     ARRAY[]::text[], NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_aliases', 'kg_aliases_projection_entity_fkey', 'f',
                     ARRAY['projection_id', 'entity_id'], 'public', 'kg_entities',
                     ARRAY['projection_id', 'entity_id'], 's', 'a', 'r', NULL,
                     true, false, false),
                    ('public', 'kg_aliases', 'kg_aliases_alias_id_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'alias_id ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_aliases', 'kg_aliases_source_label_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'source_label <> ''''',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_normalized_exact_key_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'normalized_exact_key <> ''''',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_simplified_query_key_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'simplified_query_key <> ''''',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_occurrence_count_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'occurrence_count > 0',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_evidence_set_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'evidence_set_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_aliases', 'kg_aliases_source_fields_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'cardinality(source_fields) > 0',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_source_occurrences_type_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'jsonb_typeof(source_occurrences) = ''array''',
                     true, false, false),
                    ('public', 'kg_aliases',
                     'kg_aliases_source_occurrences_count_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'jsonb_array_length(source_occurrences) = occurrence_count',
                     true, false, false),
                    ('public', 'kg_edges', 'kg_edges_pkey', 'p',
                     ARRAY['projection_id', 'edge_id'], NULL, NULL,
                     ARRAY[]::text[], NULL, NULL, NULL, NULL, true, false, false),
                    ('public', 'kg_edges', 'kg_edges_projection_release_fkey', 'f',
                     ARRAY['projection_id', 'rag_release_id'], 'public',
                     'kg_projections', ARRAY['projection_id', 'rag_release_id'],
                     's', 'a', 'r', NULL, true, false, false),
                    ('public', 'kg_edges', 'kg_edges_subject_entity_fkey', 'f',
                     ARRAY['projection_id', 'subject_entity_id'], 'public',
                     'kg_entities', ARRAY['projection_id', 'entity_id'],
                     's', 'a', 'r', NULL, true, false, false),
                    ('public', 'kg_edges', 'kg_edges_object_entity_fkey', 'f',
                     ARRAY['projection_id', 'object_entity_id'], 'public',
                     'kg_entities', ARRAY['projection_id', 'entity_id'],
                     's', 'a', 'r', NULL, true, false, false),
                    ('public', 'kg_edges', 'kg_edges_source_movie_fkey', 'f',
                     ARRAY['rag_release_id', 'source_movie_id'], 'public', 'movies',
                     ARRAY['release_id', 'movie_id'], 's', 'a', 'r', NULL,
                     true, false, false),
                    ('public', 'kg_edges', 'kg_edges_edge_id_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'edge_id ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_edges', 'kg_edges_predicate_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'predicate = ANY (ARRAY[''DIRECTED_BY'', ''WRITTEN_BY'', '
                     '''ACTED_IN'', ''HAS_GENRE''])',
                     true, false, false),
                    ('public', 'kg_edges', 'kg_edges_source_field_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'source_field = ANY (ARRAY[''director'', ''screenwriter'', '
                     '''cast'', ''genre''])',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_source_value_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'source_value_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_occurrence_count_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL, 'occurrence_count > 0',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_edge_payload_sha256_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'edge_payload_sha256 ~ ''^[0-9a-f]{64}$''',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_source_token_positions_nonempty_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'cardinality(source_token_positions) > 0',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_source_token_positions_count_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     'cardinality(source_token_positions) = occurrence_count',
                     true, false, false),
                    ('public', 'kg_edges',
                     'kg_edges_source_movie_endpoint_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     '''movie:'' || source_movie_id = '
                     'ANY (ARRAY[subject_entity_id, object_entity_id])',
                     true, false, false),
                    ('public', 'kg_edges', 'kg_edges_semantics_check', 'c',
                     ARRAY[]::text[], NULL, NULL, ARRAY[]::text[],
                     NULL, NULL, NULL,
                     '(predicate = ''DIRECTED_BY'' AND source_field = ''director'' '
                     'AND subject_entity_id ~~ ''movie:%'' '
                     'AND object_entity_id ~~ ''person-name:%'') '
                     'OR (predicate = ''WRITTEN_BY'' '
                     'AND source_field = ''screenwriter'' '
                     'AND subject_entity_id ~~ ''movie:%'' '
                     'AND object_entity_id ~~ ''person-name:%'') '
                     'OR (predicate = ''ACTED_IN'' AND source_field = ''cast'' '
                     'AND subject_entity_id ~~ ''person-name:%'' '
                     'AND object_entity_id ~~ ''movie:%'') '
                     'OR (predicate = ''HAS_GENRE'' AND source_field = ''genre'' '
                     'AND subject_entity_id ~~ ''movie:%'' '
                     'AND object_entity_id ~~ ''genre:%'')',
                     true, false, false)
                ),
                expected_graph_constraints AS (
                    SELECT definition.*,
                           true AS is_local,
                           0 AS inheritance_count,
                           definition.constraint_type <> 'c' AS no_inherit,
                           true AS parent_oid_zero,
                           true AS type_oid_zero,
                           true AS delete_set_columns_absent,
                           true AS exclusion_operators_absent
                    FROM expected_graph_constraint_definitions AS definition
                ),
                actual_graph_constraints AS (
                    SELECT table_namespace.nspname::text AS table_schema,
                           table_class.relname::text AS table_name,
                           database_constraint.conname::text AS constraint_name,
                           database_constraint.contype::text AS constraint_type,
                           CASE WHEN database_constraint.contype IN ('p', 'u', 'f')
                               THEN ARRAY(
                                   SELECT local_attribute.attname::text
                                   FROM unnest(database_constraint.conkey)
                                       WITH ORDINALITY AS local_key(
                                           attribute_number, ordinality
                                       )
                                   JOIN pg_attribute AS local_attribute
                                     ON local_attribute.attrelid =
                                        database_constraint.conrelid
                                    AND local_attribute.attnum =
                                        local_key.attribute_number
                                   ORDER BY local_key.ordinality
                               )
                               ELSE ARRAY[]::text[]
                           END AS local_columns,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN reference_namespace.nspname::text
                               ELSE NULL::text
                           END AS reference_schema,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN reference_class.relname::text
                               ELSE NULL::text
                           END AS reference_table,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN ARRAY(
                                   SELECT reference_attribute.attname::text
                                   FROM unnest(database_constraint.confkey)
                                       WITH ORDINALITY AS reference_key(
                                           attribute_number, ordinality
                                       )
                                   JOIN pg_attribute AS reference_attribute
                                     ON reference_attribute.attrelid =
                                        database_constraint.confrelid
                                    AND reference_attribute.attnum =
                                        reference_key.attribute_number
                                   ORDER BY reference_key.ordinality
                               )
                               ELSE ARRAY[]::text[]
                           END AS reference_columns,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN database_constraint.confmatchtype::text
                               ELSE NULL::text
                           END AS match_type,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN database_constraint.confupdtype::text
                               ELSE NULL::text
                           END AS update_action,
                           CASE WHEN database_constraint.contype = 'f'
                               THEN database_constraint.confdeltype::text
                               ELSE NULL::text
                           END AS delete_action,
                           CASE WHEN database_constraint.contype = 'c'
                               THEN regexp_replace(
                                   regexp_replace(
                                       pg_get_expr(database_constraint.conbin,
                                           database_constraint.conrelid,
                                           true
                                       ),
                                       '::(text|jsonb)', '', 'g'
                                   ),
                                   '\\s+', ' ', 'g'
                               )::text
                               ELSE NULL::text
                           END AS check_expression,
                           database_constraint.convalidated AS is_validated,
                           database_constraint.condeferrable AS is_deferrable,
                           database_constraint.condeferred AS is_initially_deferred,
                           database_constraint.conislocal AS is_local,
                           database_constraint.coninhcount::integer
                               AS inheritance_count,
                           database_constraint.connoinherit AS no_inherit,
                           database_constraint.conparentid = 0 AS parent_oid_zero,
                           database_constraint.contypid = 0 AS type_oid_zero,
                           database_constraint.confdelsetcols IS NULL
                               AS delete_set_columns_absent,
                           database_constraint.conexclop IS NULL
                               AS exclusion_operators_absent
                    FROM pg_constraint AS database_constraint
                    JOIN pg_class AS table_class
                      ON table_class.oid = database_constraint.conrelid
                    JOIN pg_namespace AS table_namespace
                      ON table_namespace.oid = table_class.relnamespace
                    LEFT JOIN pg_class AS reference_class
                      ON reference_class.oid = database_constraint.confrelid
                    LEFT JOIN pg_namespace AS reference_namespace
                      ON reference_namespace.oid = reference_class.relnamespace
                    WHERE table_namespace.nspname = 'public'
                      AND database_constraint.contype IN ('c', 'f', 'p', 'u')
                      AND (
                          table_class.relname IN (
                              'kg_projections', 'kg_entities', 'kg_aliases', 'kg_edges'
                          )
                          OR (
                              table_class.relname = 'ingestion_runs'
                              AND database_constraint.conname IN (
                                  'ingestion_runs_run_kind_check',
                                  'ingestion_runs_graph_projection_required',
                                  'ingestion_runs_projection_release_fk'
                              )
                          )
                      )
                ),
                expected_graph_indexes(
                    table_schema, table_name, index_schema, index_name,
                    index_relation_kind, index_persistence, access_method,
                    column_names, collation_schemas, collation_names,
                    operator_schemas, operator_classes, sort_options,
                    sort_orders, nulls_orders, is_unique, nulls_not_distinct,
                    is_primary, is_exclusion, is_immediate, is_clustered,
                    is_valid, check_xmin, is_ready, is_live,
                    is_replica_identity, has_predicate, has_expressions,
                    index_definition, key_attribute_count,
                    total_attribute_count, relation_options
                ) AS (
                    VALUES
                    ('public', 'kg_aliases', 'public', 'kg_aliases_normalized_exact_lookup',
                     'i', 'p', 'btree',
                     ARRAY['projection_id', 'normalized_exact_key', 'entity_id'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['default', 'default', 'default'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['text_ops', 'text_ops', 'text_ops'], ARRAY[0, 0, 0],
                     ARRAY['ASC', 'ASC', 'ASC'], ARRAY['LAST', 'LAST', 'LAST'],
                     false, false, false, false, true, false, true, false,
                     true, true, false, false, false,
                     'CREATE INDEX kg_aliases_normalized_exact_lookup ON public.kg_aliases USING btree (projection_id, normalized_exact_key, entity_id)',
                     3, 3, ARRAY[]::text[]),
                    ('public', 'kg_aliases', 'public', 'kg_aliases_simplified_query_lookup',
                     'i', 'p', 'btree',
                     ARRAY['projection_id', 'simplified_query_key', 'entity_id'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['default', 'default', 'default'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['text_ops', 'text_ops', 'text_ops'], ARRAY[0, 0, 0],
                     ARRAY['ASC', 'ASC', 'ASC'], ARRAY['LAST', 'LAST', 'LAST'],
                     false, false, false, false, true, false, true, false,
                     true, true, false, false, false,
                     'CREATE INDEX kg_aliases_simplified_query_lookup ON public.kg_aliases USING btree (projection_id, simplified_query_key, entity_id)',
                     3, 3, ARRAY[]::text[]),
                    ('public', 'kg_edges', 'public', 'kg_edges_forward_lookup',
                     'i', 'p', 'btree',
                     ARRAY['projection_id', 'subject_entity_id', 'predicate',
                           'object_entity_id', 'edge_id'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['default', 'default', 'default', 'default', 'default'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['text_ops', 'text_ops', 'text_ops', 'text_ops', 'text_ops'],
                     ARRAY[0, 0, 0, 0, 0],
                     ARRAY['ASC', 'ASC', 'ASC', 'ASC', 'ASC'],
                     ARRAY['LAST', 'LAST', 'LAST', 'LAST', 'LAST'],
                     false, false, false, false, true, false, true, false,
                     true, true, false, false, false,
                     'CREATE INDEX kg_edges_forward_lookup ON public.kg_edges USING btree (projection_id, subject_entity_id, predicate, object_entity_id, edge_id)',
                     5, 5, ARRAY[]::text[]),
                    ('public', 'kg_edges', 'public', 'kg_edges_reverse_lookup',
                     'i', 'p', 'btree',
                     ARRAY['projection_id', 'object_entity_id', 'predicate',
                           'subject_entity_id', 'edge_id'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['default', 'default', 'default', 'default', 'default'],
                     ARRAY['pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog', 'pg_catalog'],
                     ARRAY['text_ops', 'text_ops', 'text_ops', 'text_ops', 'text_ops'],
                     ARRAY[0, 0, 0, 0, 0],
                     ARRAY['ASC', 'ASC', 'ASC', 'ASC', 'ASC'],
                     ARRAY['LAST', 'LAST', 'LAST', 'LAST', 'LAST'],
                     false, false, false, false, true, false, true, false,
                     true, true, false, false, false,
                     'CREATE INDEX kg_edges_reverse_lookup ON public.kg_edges USING btree (projection_id, object_entity_id, predicate, subject_entity_id, edge_id)',
                     5, 5, ARRAY[]::text[])
                ),
                expected_constraint_index_bindings(
                    table_name, index_name, column_names, is_primary,
                    index_definition
                ) AS (
                    VALUES
                    ('kg_projections', 'kg_projections_pkey',
                     ARRAY['projection_id'], true,
                     'CREATE UNIQUE INDEX kg_projections_pkey ON public.kg_projections USING btree (projection_id)'),
                    ('kg_projections', 'kg_projections_projection_digest_key',
                     ARRAY['projection_digest'], false,
                     'CREATE UNIQUE INDEX kg_projections_projection_digest_key ON public.kg_projections USING btree (projection_digest)'),
                    ('kg_projections',
                     'kg_projections_projection_id_rag_release_id_key',
                     ARRAY['projection_id', 'rag_release_id'], false,
                     'CREATE UNIQUE INDEX kg_projections_projection_id_rag_release_id_key ON public.kg_projections USING btree (projection_id, rag_release_id)'),
                    ('kg_entities', 'kg_entities_pkey',
                     ARRAY['projection_id', 'entity_id'], true,
                     'CREATE UNIQUE INDEX kg_entities_pkey ON public.kg_entities USING btree (projection_id, entity_id)'),
                    ('kg_aliases', 'kg_aliases_pkey',
                     ARRAY['projection_id', 'alias_id'], true,
                     'CREATE UNIQUE INDEX kg_aliases_pkey ON public.kg_aliases USING btree (projection_id, alias_id)'),
                    ('kg_edges', 'kg_edges_pkey',
                     ARRAY['projection_id', 'edge_id'], true,
                     'CREATE UNIQUE INDEX kg_edges_pkey ON public.kg_edges USING btree (projection_id, edge_id)')
                ),
                expected_constraint_indexes AS (
                    SELECT 'public'::text AS table_schema,
                           binding.table_name::text AS table_name,
                           'public'::text AS index_schema,
                           binding.index_name::text AS index_name,
                           'i'::text AS index_relation_kind,
                           'p'::text AS index_persistence,
                           'btree'::text AS access_method,
                           binding.column_names,
                           array_fill(
                               'pg_catalog'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS collation_schemas,
                           array_fill(
                               'default'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS collation_names,
                           array_fill(
                               'pg_catalog'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS operator_schemas,
                           array_fill(
                               'text_ops'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS operator_classes,
                           array_fill(
                               0, ARRAY[cardinality(binding.column_names)]
                           ) AS sort_options,
                           array_fill(
                               'ASC'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS sort_orders,
                           array_fill(
                               'LAST'::text,
                               ARRAY[cardinality(binding.column_names)]
                           ) AS nulls_orders,
                           true AS is_unique,
                           false AS nulls_not_distinct,
                           binding.is_primary,
                           false AS is_exclusion,
                           true AS is_immediate,
                           false AS is_clustered,
                           true AS is_valid,
                           false AS check_xmin,
                           true AS is_ready,
                           true AS is_live,
                           false AS is_replica_identity,
                           false AS has_predicate,
                           false AS has_expressions,
                           binding.index_definition::text AS index_definition,
                           cardinality(binding.column_names) AS key_attribute_count,
                           cardinality(binding.column_names) AS total_attribute_count,
                           ARRAY[]::text[] AS relation_options
                    FROM expected_constraint_index_bindings AS binding
                ),
                expected_constraint_index_support AS (
                    SELECT 'public'::text AS table_schema,
                           binding.table_name::text AS table_name,
                           binding.index_name::text AS constraint_name,
                           'public'::text AS index_schema,
                           binding.index_name::text AS index_name
                    FROM expected_constraint_index_bindings AS binding
                ),
                actual_index_catalog AS (
                    SELECT table_namespace.nspname::text AS table_schema,
                           table_class.relname::text AS table_name,
                           index_namespace.nspname::text AS index_schema,
                           index_class.relname::text AS index_name,
                           index_class.relkind::text AS index_relation_kind,
                           index_class.relpersistence::text AS index_persistence,
                           access_method.amname::text AS access_method,
                           ARRAY(
                               SELECT attribute.attname::text
                               FROM unnest(database_index.indkey)
                                   WITH ORDINALITY AS index_key(
                                       attribute_number, ordinality
                                   )
                               JOIN pg_attribute AS attribute
                                 ON attribute.attrelid = table_class.oid
                                AND attribute.attnum = index_key.attribute_number
                               ORDER BY index_key.ordinality
                           ) AS column_names,
                           ARRAY(
                               SELECT collation_namespace.nspname::text
                               FROM unnest(database_index.indcollation)
                                   WITH ORDINALITY AS index_collation(collation_oid, ordinality)
                               JOIN pg_collation AS database_collation
                                 ON database_collation.oid = index_collation.collation_oid
                               JOIN pg_namespace AS collation_namespace
                                 ON collation_namespace.oid = database_collation.collnamespace
                               ORDER BY index_collation.ordinality
                           ) AS collation_schemas,
                           ARRAY(
                               SELECT database_collation.collname::text
                               FROM unnest(database_index.indcollation)
                                   WITH ORDINALITY AS index_collation(collation_oid, ordinality)
                               JOIN pg_collation AS database_collation
                                 ON database_collation.oid = index_collation.collation_oid
                               ORDER BY index_collation.ordinality
                           ) AS collation_names,
                           ARRAY(
                               SELECT operator_namespace.nspname::text
                               FROM unnest(database_index.indclass)
                                   WITH ORDINALITY AS index_operator(class_oid, ordinality)
                               JOIN pg_opclass AS operator_class
                                 ON operator_class.oid = index_operator.class_oid
                               JOIN pg_namespace AS operator_namespace
                                 ON operator_namespace.oid = operator_class.opcnamespace
                               ORDER BY index_operator.ordinality
                           ) AS operator_schemas,
                           ARRAY(
                               SELECT operator_class.opcname::text
                               FROM unnest(database_index.indclass)
                                   WITH ORDINALITY AS index_operator(class_oid, ordinality)
                               JOIN pg_opclass AS operator_class
                                 ON operator_class.oid = index_operator.class_oid
                               ORDER BY index_operator.ordinality
                           ) AS operator_classes,
                           ARRAY(
                               SELECT option_value::integer
                               FROM unnest(database_index.indoption)
                                   WITH ORDINALITY AS index_option(option_value, ordinality)
                               ORDER BY index_option.ordinality
                           ) AS sort_options,
                           ARRAY(
                               SELECT CASE
                                   WHEN (option_value::integer & 1) = 1
                                   THEN 'DESC'::text ELSE 'ASC'::text
                               END
                               FROM unnest(database_index.indoption)
                                   WITH ORDINALITY AS index_option(
                                       option_value, ordinality
                                   )
                               ORDER BY index_option.ordinality
                           ) AS sort_orders,
                           ARRAY(
                               SELECT CASE
                                   WHEN (option_value::integer & 2) = 2
                                   THEN 'FIRST'::text ELSE 'LAST'::text
                               END
                               FROM unnest(database_index.indoption)
                                   WITH ORDINALITY AS index_option(
                                       option_value, ordinality
                                   )
                               ORDER BY index_option.ordinality
                           ) AS nulls_orders,
                           database_index.indisunique AS is_unique,
                           database_index.indnullsnotdistinct AS nulls_not_distinct,
                           database_index.indisprimary AS is_primary,
                           database_index.indisexclusion AS is_exclusion,
                           database_index.indimmediate AS is_immediate,
                           database_index.indisclustered AS is_clustered,
                           database_index.indisvalid AS is_valid,
                           database_index.indcheckxmin AS check_xmin,
                           database_index.indisready AS is_ready,
                           database_index.indislive AS is_live,
                           database_index.indisreplident AS is_replica_identity,
                           database_index.indpred IS NOT NULL AS has_predicate,
                           database_index.indexprs IS NOT NULL AS has_expressions,
                           pg_get_indexdef(database_index.indexrelid, 0, false)::text
                               AS index_definition,
                           database_index.indnkeyatts::integer AS key_attribute_count,
                           database_index.indnatts::integer AS total_attribute_count,
                           COALESCE(index_class.reloptions, ARRAY[]::text[])
                               AS relation_options
                    FROM pg_index AS database_index
                    JOIN pg_class AS table_class ON table_class.oid = database_index.indrelid
                    JOIN pg_namespace AS table_namespace
                      ON table_namespace.oid = table_class.relnamespace
                    JOIN pg_class AS index_class ON index_class.oid = database_index.indexrelid
                    JOIN pg_namespace AS index_namespace
                      ON index_namespace.oid = index_class.relnamespace
                    JOIN pg_am AS access_method ON access_method.oid = index_class.relam
                    WHERE table_namespace.nspname = 'public'
                      AND index_namespace.nspname = 'public'
                      AND table_class.relname IN (
                          'kg_projections', 'kg_entities', 'kg_aliases', 'kg_edges'
                      )
                ),
                actual_constraint_indexes AS (
                    SELECT catalog.*
                    FROM actual_index_catalog AS catalog
                    WHERE catalog.index_name IN (
                        'kg_projections_pkey',
                        'kg_projections_projection_digest_key',
                        'kg_projections_projection_id_rag_release_id_key',
                        'kg_entities_pkey', 'kg_aliases_pkey', 'kg_edges_pkey'
                    )
                ),
                actual_constraint_index_support AS (
                    SELECT table_namespace.nspname::text AS table_schema,
                           table_class.relname::text AS table_name,
                           database_constraint.conname::text AS constraint_name,
                           index_namespace.nspname::text AS index_schema,
                           index_class.relname::text AS index_name
                    FROM pg_constraint AS database_constraint
                    JOIN pg_class AS table_class
                      ON table_class.oid = database_constraint.conrelid
                    JOIN pg_namespace AS table_namespace
                      ON table_namespace.oid = table_class.relnamespace
                    JOIN pg_class AS index_class
                      ON index_class.oid = database_constraint.conindid
                    JOIN pg_namespace AS index_namespace
                      ON index_namespace.oid = index_class.relnamespace
                    WHERE table_namespace.nspname = 'public'
                      AND database_constraint.contype IN ('p', 'u')
                      AND table_class.relname IN (
                          'kg_projections', 'kg_entities', 'kg_aliases', 'kg_edges'
                      )
                ),
                actual_graph_indexes AS (
                    SELECT catalog.*
                    FROM actual_index_catalog AS catalog
                    WHERE catalog.index_name NOT IN (
                        'kg_projections_pkey',
                        'kg_projections_projection_digest_key',
                        'kg_projections_projection_id_rag_release_id_key',
                        'kg_entities_pkey', 'kg_aliases_pkey', 'kg_edges_pkey'
                    )
                ),
                expected_graph_triggers(
                    table_schema, table_name, trigger_name, trigger_type,
                    enabled_mode, is_internal, parent_oid_zero,
                    constraint_relation_oid_zero, constraint_index_oid_zero,
                    constraint_oid_zero, trigger_deferrable,
                    trigger_initially_deferred, trigger_attributes_empty,
                    row_level, before_event, insert_event, update_event, delete_event,
                    function_schema, function_name, function_language,
                    function_result_schema, function_result, function_arguments,
                    function_body_hash,
                    when_clause_absent, trigger_argument_count, trigger_argument_bytes,
                    old_transition_table, new_transition_table,
                    function_config_absent,
                    security_definer, volatility, parallel_safety, strict,
                    leakproof, function_kind, returns_set, function_argument_count,
                    function_argument_default_count, variadic_type_oid_zero,
                    support_function_oid_zero
                ) AS (
                    VALUES
                    ('public', 'kg_entities', 'kg_entities_immutable', 31, 'O',
                     false, true, true, true, true, false, false, true,
                     true, true, true, true, true, 'public',
                     'reject_immutable_graph_record_change', 'plpgsql',
                     'pg_catalog', 'trigger', '',
                     md5(btrim($kg_child_body$
DECLARE
    projection_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT status INTO projection_status
        FROM public.kg_projections
        WHERE projection_id = NEW.projection_id
        FOR SHARE;
        IF projection_status IS DISTINCT FROM 'loading' THEN
            RAISE EXCEPTION 'graph records may be inserted only while the projection is loading';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'graph projection records are immutable';
END;
$kg_child_body$)), true, 0, '', NULL, NULL, true,
                     false, 'v', 'u', false, false, 'f', false, 0, 0, true, true),
                    ('public', 'kg_aliases', 'kg_aliases_immutable', 31, 'O',
                     false, true, true, true, true, false, false, true,
                     true, true, true, true, true, 'public',
                     'reject_immutable_graph_record_change', 'plpgsql',
                     'pg_catalog', 'trigger', '',
                     md5(btrim($kg_child_body$
DECLARE
    projection_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT status INTO projection_status
        FROM public.kg_projections
        WHERE projection_id = NEW.projection_id
        FOR SHARE;
        IF projection_status IS DISTINCT FROM 'loading' THEN
            RAISE EXCEPTION 'graph records may be inserted only while the projection is loading';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'graph projection records are immutable';
END;
$kg_child_body$)), true, 0, '', NULL, NULL, true,
                     false, 'v', 'u', false, false, 'f', false, 0, 0, true, true),
                    ('public', 'kg_edges', 'kg_edges_immutable', 31, 'O',
                     false, true, true, true, true, false, false, true,
                     true, true, true, true, true, 'public',
                     'reject_immutable_graph_record_change', 'plpgsql',
                     'pg_catalog', 'trigger', '',
                     md5(btrim($kg_child_body$
DECLARE
    projection_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT status INTO projection_status
        FROM public.kg_projections
        WHERE projection_id = NEW.projection_id
        FOR SHARE;
        IF projection_status IS DISTINCT FROM 'loading' THEN
            RAISE EXCEPTION 'graph records may be inserted only while the projection is loading';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'graph projection records are immutable';
END;
$kg_child_body$)), true, 0, '', NULL, NULL, true,
                     false, 'v', 'u', false, false, 'f', false, 0, 0, true, true),
                    ('public', 'kg_projections', 'kg_projections_lifecycle', 31, 'O',
                     false, true, true, true, true, false, false, true,
                     true, true, true, true, true, 'public',
                     'enforce_kg_projection_lifecycle', 'plpgsql',
                     'pg_catalog', 'trigger', '',
                     md5(btrim($kg_projection_body$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS DISTINCT FROM 'loading'
            OR NEW.actual_counts IS NOT NULL
            OR NEW.activated_at IS NOT NULL THEN
            RAISE EXCEPTION 'initial graph projections must be loading without counts or activation time';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'graph projections cannot be deleted';
    END IF;
    IF OLD.status IN ('active', 'failed') THEN
        RAISE EXCEPTION 'terminal graph projections are immutable';
    END IF;
    IF (NEW.projection_id, NEW.rag_release_id, NEW.schema_version,
        NEW.release_manifest_file_sha256, NEW.upstream_source_manifest_sha256,
        NEW.movies_artifact_sha256, NEW.rag_config_sha256, NEW.rag_movie_set_sha256,
        NEW.normalization_policy_sha256, NEW.recommendation_policy_sha256,
        NEW.projection_digest, NEW.expected_counts, NEW.created_at)
        IS DISTINCT FROM
       (OLD.projection_id, OLD.rag_release_id, OLD.schema_version,
        OLD.release_manifest_file_sha256, OLD.upstream_source_manifest_sha256,
        OLD.movies_artifact_sha256, OLD.rag_config_sha256, OLD.rag_movie_set_sha256,
        OLD.normalization_policy_sha256, OLD.recommendation_policy_sha256,
        OLD.projection_digest, OLD.expected_counts, OLD.created_at) THEN
        RAISE EXCEPTION 'graph projection identity and authority are immutable';
    END IF;
    IF NEW.status = 'loading' AND NEW.activated_at IS DISTINCT FROM OLD.activated_at THEN
        RAISE EXCEPTION 'loading projections cannot set activation time';
    END IF;
    IF NEW.status = 'active' AND (NEW.actual_counts IS NULL OR NEW.activated_at IS NULL) THEN
        RAISE EXCEPTION 'active graph projections require verified counts and activation time';
    END IF;
    IF NEW.status = 'failed' AND NEW.activated_at IS NOT NULL THEN
        RAISE EXCEPTION 'failed graph projections cannot have an activation time';
    END IF;
    RETURN NEW;
END;
$kg_projection_body$)), true, 0, '', NULL, NULL, true,
                     false, 'v', 'u', false, false, 'f', false, 0, 0, true, true),
                    ('public', 'kg_projections',
                     'kg_projections_failed_id_no_retry', 7, 'O',
                     false, true, true, true, true, false, false, true,
                     true, true, true, false, false, 'public',
                     'reject_failed_kg_projection_retry', 'plpgsql',
                     'pg_catalog', 'trigger', '',
                     md5(btrim($kg_retry_body$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.kg_projections
        WHERE projection_id = NEW.projection_id AND status = 'failed'
    ) THEN
        RAISE EXCEPTION 'failed graph projection IDs cannot be retried';
    END IF;
    RETURN NEW;
END;
$kg_retry_body$)), true, 0, '', NULL, NULL, true,
                     false, 'v', 'u', false, false, 'f', false, 0, 0, true, true)
                ),
                actual_graph_triggers AS (
                    SELECT trigger_namespace.nspname::text AS table_schema,
                           table_class.relname::text AS table_name,
                           database_trigger.tgname::text AS trigger_name,
                           database_trigger.tgtype::integer AS trigger_type,
                           database_trigger.tgenabled::text AS enabled_mode,
                           database_trigger.tgisinternal AS is_internal,
                           database_trigger.tgparentid = 0 AS parent_oid_zero,
                           database_trigger.tgconstrrelid = 0
                               AS constraint_relation_oid_zero,
                           database_trigger.tgconstrindid = 0
                               AS constraint_index_oid_zero,
                           database_trigger.tgconstraint = 0 AS constraint_oid_zero,
                           database_trigger.tgdeferrable AS trigger_deferrable,
                           database_trigger.tginitdeferred
                               AS trigger_initially_deferred,
                           database_trigger.tgattr = ''::int2vector
                               AS trigger_attributes_empty,
                           (database_trigger.tgtype & 1) = 1 AS row_level,
                           (database_trigger.tgtype & 2) = 2 AS before_event,
                           (database_trigger.tgtype & 4) = 4 AS insert_event,
                           (database_trigger.tgtype & 16) = 16 AS update_event,
                           (database_trigger.tgtype & 8) = 8 AS delete_event,
                           function_namespace.nspname::text AS function_schema,
                           trigger_function.proname::text AS function_name,
                           function_language.lanname::text AS function_language,
                           result_namespace.nspname::text AS function_result_schema,
                           pg_get_function_result(trigger_function.oid)::text AS function_result,
                           pg_get_function_identity_arguments(trigger_function.oid)::text
                               AS function_arguments,
                           md5(btrim(trigger_function.prosrc)) AS function_body_hash,
                           database_trigger.tgqual IS NULL AS when_clause_absent,
                           database_trigger.tgnargs::integer AS trigger_argument_count,
                           encode(database_trigger.tgargs, 'hex')::text AS trigger_argument_bytes,
                           database_trigger.tgoldtable::text AS old_transition_table,
                           database_trigger.tgnewtable::text AS new_transition_table,
                           trigger_function.proconfig IS NULL AS function_config_absent,
                           trigger_function.prosecdef AS security_definer,
                           trigger_function.provolatile::text AS volatility,
                           trigger_function.proparallel::text AS parallel_safety,
                           trigger_function.proisstrict AS strict,
                           trigger_function.proleakproof AS leakproof,
                           trigger_function.prokind::text AS function_kind,
                           trigger_function.proretset AS returns_set,
                           trigger_function.pronargs::integer AS function_argument_count,
                           trigger_function.pronargdefaults::integer
                               AS function_argument_default_count,
                           trigger_function.provariadic = 0 AS variadic_type_oid_zero,
                           trigger_function.prosupport = 0 AS support_function_oid_zero
                    FROM pg_trigger AS database_trigger
                    JOIN pg_class AS table_class ON table_class.oid = database_trigger.tgrelid
                    JOIN pg_namespace AS trigger_namespace
                      ON trigger_namespace.oid = table_class.relnamespace
                    JOIN pg_proc AS trigger_function
                      ON trigger_function.oid = database_trigger.tgfoid
                    JOIN pg_namespace AS function_namespace
                      ON function_namespace.oid = trigger_function.pronamespace
                    JOIN pg_language AS function_language
                      ON function_language.oid = trigger_function.prolang
                    JOIN pg_type AS result_type
                      ON result_type.oid = trigger_function.prorettype
                    JOIN pg_namespace AS result_namespace
                      ON result_namespace.oid = result_type.typnamespace
                    WHERE NOT database_trigger.tgisinternal
                      AND trigger_namespace.nspname = 'public'
                      AND table_class.relname IN (
                          'kg_projections', 'kg_entities', 'kg_aliases', 'kg_edges'
                      )
                )
                SELECT
                    to_regclass('public.kg_projections') IS NOT NULL
                    OR to_regclass('public.kg_entities') IS NOT NULL
                    OR to_regclass('public.kg_aliases') IS NOT NULL
                    OR to_regclass('public.kg_edges') IS NOT NULL
                    OR EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'ingestion_runs'
                          AND column_name IN ('run_kind', 'projection_id')
                    ) AS graph_schema_exists,
                    to_regclass('public.kg_projections') IS NOT NULL
                    AND to_regclass('public.kg_entities') IS NOT NULL
                    AND to_regclass('public.kg_aliases') IS NOT NULL
                    AND to_regclass('public.kg_edges') IS NOT NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_graph_columns
                             EXCEPT ALL
                             SELECT * FROM expected_graph_columns)
                            UNION ALL
                            (SELECT * FROM expected_graph_columns
                             EXCEPT ALL
                             SELECT * FROM actual_graph_columns)
                        ) AS graph_column_drift
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_graph_constraints
                             EXCEPT ALL
                             SELECT * FROM expected_graph_constraints)
                            UNION ALL
                            (SELECT * FROM expected_graph_constraints
                             EXCEPT ALL
                             SELECT * FROM actual_graph_constraints)
                        ) AS graph_constraint_drift
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_constraint_indexes
                             EXCEPT ALL
                             SELECT * FROM expected_constraint_indexes)
                            UNION ALL
                            (SELECT * FROM expected_constraint_indexes
                             EXCEPT ALL
                             SELECT * FROM actual_constraint_indexes)
                        ) AS constraint_index_drift
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_constraint_index_support
                             EXCEPT ALL
                             SELECT * FROM expected_constraint_index_support)
                            UNION ALL
                            (SELECT * FROM expected_constraint_index_support
                             EXCEPT ALL
                             SELECT * FROM actual_constraint_index_support)
                        ) AS constraint_index_support_drift
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_graph_indexes
                             EXCEPT ALL
                             SELECT * FROM expected_graph_indexes)
                            UNION ALL
                            (SELECT * FROM expected_graph_indexes
                             EXCEPT ALL
                             SELECT * FROM actual_graph_indexes)
                        ) AS graph_index_drift
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM (
                            (SELECT * FROM actual_graph_triggers
                             EXCEPT ALL
                             SELECT * FROM expected_graph_triggers)
                            UNION ALL
                            (SELECT * FROM expected_graph_triggers
                             EXCEPT ALL
                             SELECT * FROM actual_graph_triggers)
                        ) AS graph_trigger_drift
                    )
                    AND (
                        SELECT COUNT(*) = 2
                           AND COUNT(*) FILTER (
                               WHERE column_name = 'run_kind'
                                 AND is_nullable = 'NO'
                                 AND column_default LIKE '%rag_release%'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE column_name = 'projection_id'
                                 AND is_nullable = 'YES'
                           ) = 1
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'ingestion_runs'
                          AND column_name IN ('run_kind', 'projection_id')
                    )
                    AND (
                        SELECT array_agg(column_name::text ORDER BY ordinal_position) =
                            ARRAY['projection_id', 'rag_release_id', 'schema_version',
                                  'release_manifest_file_sha256',
                                  'upstream_source_manifest_sha256',
                                  'movies_artifact_sha256', 'rag_config_sha256',
                                  'rag_movie_set_sha256', 'normalization_policy_sha256',
                                  'recommendation_policy_sha256', 'projection_digest',
                                  'expected_counts', 'actual_counts', 'status',
                                  'created_at', 'activated_at']
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'kg_projections'
                    )
                    AND (
                        SELECT array_agg(column_name::text ORDER BY ordinal_position) =
                            ARRAY['projection_id', 'rag_release_id', 'entity_id', 'entity_type',
                                  'canonical_label', 'canonical_key', 'identity_status',
                                  'movie_payload_sha256', 'evidence_set_sha256', 'payload']
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'kg_entities'
                    )
                    AND (
                        SELECT array_agg(column_name::text ORDER BY ordinal_position) =
                            ARRAY['projection_id', 'alias_id', 'entity_id', 'source_label',
                                  'normalized_exact_key', 'simplified_query_key',
                                  'source_fields', 'occurrence_count', 'source_occurrences',
                                  'evidence_set_sha256']
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'kg_aliases'
                    )
                    AND (
                        SELECT array_agg(column_name::text ORDER BY ordinal_position) =
                            ARRAY['projection_id', 'edge_id', 'rag_release_id',
                                  'subject_entity_id', 'predicate', 'object_entity_id',
                                  'source_movie_id', 'source_field', 'source_value_sha256',
                                  'source_token_positions', 'occurrence_count',
                                  'edge_payload_sha256']
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'kg_edges'
                    )
                    AND (
                        SELECT COUNT(*) = 14
                           AND COUNT(*) FILTER (WHERE contype = 'p') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'f') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'u') = 2
                           AND COUNT(*) FILTER (WHERE contype = 'c') = 10
                        FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_projections')
                    )
                    AND (
                        SELECT COUNT(*) = 9
                           AND COUNT(*) FILTER (WHERE contype = 'p') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'f') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'c') = 7
                        FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_entities')
                    )
                    AND (
                        SELECT COUNT(*) = 11
                           AND COUNT(*) FILTER (WHERE contype = 'p') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'f') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'c') = 9
                        FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_aliases')
                    )
                    AND (
                        SELECT COUNT(*) = 15
                           AND COUNT(*) FILTER (WHERE contype = 'p') = 1
                           AND COUNT(*) FILTER (WHERE contype = 'f') = 4
                           AND COUNT(*) FILTER (WHERE contype = 'c') = 10
                        FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_edges')
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.ingestion_runs')
                          AND conname = 'ingestion_runs_run_kind_check'
                          AND contype = 'c'
                          AND pg_get_constraintdef(oid) LIKE '%rag_release%'
                          AND pg_get_constraintdef(oid) LIKE '%kg_projection%'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.ingestion_runs')
                          AND conname = 'ingestion_runs_graph_projection_required'
                          AND contype = 'c'
                          AND pg_get_constraintdef(oid) LIKE
                              '%run_kind%kg_projection%projection_id IS NOT NULL%'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.ingestion_runs')
                          AND conname = 'ingestion_runs_projection_release_fk'
                          AND contype = 'f'
                          AND pg_get_constraintdef(oid) LIKE
                              'FOREIGN KEY (projection_id, release_id)%'
                          AND pg_get_constraintdef(oid) LIKE
                              '%REFERENCES kg_projections(projection_id, rag_release_id)%'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_projections')
                          AND contype = 'u'
                          AND pg_get_constraintdef(oid) =
                              'UNIQUE (projection_id, rag_release_id)'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_projections')
                          AND contype = 'c'
                          AND pg_get_constraintdef(oid) LIKE '%status = ''active''%'
                          AND pg_get_constraintdef(oid) LIKE '%actual_counts IS NOT NULL%'
                          AND pg_get_constraintdef(oid) LIKE '%activated_at IS NOT NULL%'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_entities')
                          AND contype = 'f'
                          AND pg_get_constraintdef(oid) LIKE
                              'FOREIGN KEY (projection_id, rag_release_id)%'
                          AND pg_get_constraintdef(oid) LIKE
                              '%REFERENCES kg_projections(projection_id, rag_release_id)%'
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_aliases')
                          AND contype = 'f'
                          AND pg_get_constraintdef(oid) LIKE
                              'FOREIGN KEY (projection_id, entity_id)%'
                          AND pg_get_constraintdef(oid) LIKE
                              '%REFERENCES kg_entities(projection_id, entity_id)%'
                    )
                    AND (
                        SELECT COUNT(*) = 4
                           AND COUNT(*) FILTER (
                               WHERE pg_get_constraintdef(oid) LIKE
                                   'FOREIGN KEY (projection_id, rag_release_id)%'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE pg_get_constraintdef(oid) LIKE
                                   'FOREIGN KEY (projection_id, subject_entity_id)%'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE pg_get_constraintdef(oid) LIKE
                                   'FOREIGN KEY (projection_id, object_entity_id)%'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE pg_get_constraintdef(oid) LIKE
                                   'FOREIGN KEY (rag_release_id, source_movie_id)%'
                           ) = 1
                        FROM pg_constraint
                        WHERE conrelid = to_regclass('public.kg_edges')
                          AND contype = 'f'
                    )
                    AND (
                        SELECT COUNT(*) = 4
                           AND COUNT(*) FILTER (
                               WHERE tablename = 'kg_aliases'
                                 AND indexname = 'kg_aliases_normalized_exact_lookup'
                                 AND indexdef LIKE
                                     '%(projection_id, normalized_exact_key, entity_id)'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE tablename = 'kg_aliases'
                                 AND indexname = 'kg_aliases_simplified_query_lookup'
                                 AND indexdef LIKE
                                     '%(projection_id, simplified_query_key, entity_id)'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE tablename = 'kg_edges'
                                 AND indexname = 'kg_edges_forward_lookup'
                                 AND indexdef LIKE
                                     '%(projection_id, subject_entity_id, predicate, '
                                     'object_entity_id, edge_id)'
                           ) = 1
                           AND COUNT(*) FILTER (
                               WHERE tablename = 'kg_edges'
                                 AND indexname = 'kg_edges_reverse_lookup'
                                 AND indexdef LIKE
                                     '%(projection_id, object_entity_id, predicate, '
                                     'subject_entity_id, edge_id)'
                           ) = 1
                        FROM pg_indexes
                        WHERE schemaname = 'public'
                          AND indexname IN (
                              'kg_aliases_normalized_exact_lookup',
                              'kg_aliases_simplified_query_lookup',
                              'kg_edges_forward_lookup',
                              'kg_edges_reverse_lookup'
                          )
                    )
                    AND (
                        SELECT COUNT(*) = 3
                        FROM pg_trigger AS database_trigger
                        JOIN pg_proc AS trigger_function
                          ON trigger_function.oid = database_trigger.tgfoid
                        WHERE NOT database_trigger.tgisinternal
                          AND database_trigger.tgenabled = 'O'
                          AND (database_trigger.tgtype & 1) = 1
                          AND (database_trigger.tgtype & 2) = 2
                          AND (database_trigger.tgtype & 4) = 4
                          AND (database_trigger.tgtype & 8) = 8
                          AND (database_trigger.tgtype & 16) = 16
                          AND trigger_function.proname =
                              'reject_immutable_graph_record_change'
                          AND (database_trigger.tgrelid, database_trigger.tgname) IN (
                              (to_regclass('public.kg_entities'), 'kg_entities_immutable'),
                              (to_regclass('public.kg_aliases'), 'kg_aliases_immutable'),
                              (to_regclass('public.kg_edges'), 'kg_edges_immutable')
                          )
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_trigger AS database_trigger
                        JOIN pg_proc AS trigger_function
                          ON trigger_function.oid = database_trigger.tgfoid
                        WHERE database_trigger.tgrelid =
                              to_regclass('public.kg_projections')
                          AND database_trigger.tgname = 'kg_projections_lifecycle'
                          AND NOT database_trigger.tgisinternal
                          AND database_trigger.tgenabled = 'O'
                          AND (database_trigger.tgtype & 1) = 1
                          AND (database_trigger.tgtype & 2) = 2
                          AND (database_trigger.tgtype & 4) = 4
                          AND (database_trigger.tgtype & 8) = 8
                          AND (database_trigger.tgtype & 16) = 16
                          AND trigger_function.proname = 'enforce_kg_projection_lifecycle'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_trigger AS database_trigger
                        JOIN pg_proc AS trigger_function
                          ON trigger_function.oid = database_trigger.tgfoid
                        WHERE database_trigger.tgrelid =
                              to_regclass('public.kg_projections')
                          AND database_trigger.tgname =
                              'kg_projections_failed_id_no_retry'
                          AND NOT database_trigger.tgisinternal
                          AND database_trigger.tgenabled = 'O'
                          AND (database_trigger.tgtype & 1) = 1
                          AND (database_trigger.tgtype & 2) = 2
                          AND (database_trigger.tgtype & 4) = 4
                          AND (database_trigger.tgtype & 8) = 0
                          AND (database_trigger.tgtype & 16) = 0
                          AND trigger_function.proname =
                              'reject_failed_kg_projection_retry'
                    ) AS graph_schema_ready
                """
            )
            row = cursor.fetchone()
        if row is None or len(row) != 2:
            raise GraphDatabaseError("graph schema status is unavailable")
        return bool(row[0]), bool(row[1])

    def begin_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState:
        manifest = self._assert_projection_authority(projection)
        _require_identifier("run_id", run_id)
        values = _projection_insert_values(projection, manifest)
        metadata_conflict = False
        with self._cursor() as cursor:
            cursor.execute(
                """
                /* kg:insert_projection */
                INSERT INTO kg_projections (
                    projection_id, rag_release_id, schema_version,
                    release_manifest_file_sha256, upstream_source_manifest_sha256,
                    movies_artifact_sha256, rag_config_sha256, rag_movie_set_sha256,
                    normalization_policy_sha256, recommendation_policy_sha256,
                    projection_digest, expected_counts, status
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'loading'
                )
                ON CONFLICT (projection_id) DO NOTHING
                """,
                values,
            )
            cursor.execute(
                f"""
                /* kg:select_projection_after_begin */
                SELECT {", ".join(_PROJECTION_FIELDS)}
                FROM kg_projections
                WHERE projection_id = %s
                FOR UPDATE
                """,
                (projection.projection_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise GraphConflictError("projection loading state is missing after insert")
            state = _state_from_row(row)
            if state.status == "failed":
                raise GraphConflictError("failed projection ID cannot be retried")
            if not _projection_metadata_matches(row, values):
                if state.status != "active":
                    raise GraphConflictError(
                        "stored projection metadata conflicts with verified input"
                    )
                cursor.execute(
                    """
                    /* kg:insert_metadata_conflict_run */
                    INSERT INTO ingestion_runs (
                        release_id, run_id, status, run_kind, projection_id,
                        error_summary, completed_at
                    ) VALUES (
                        %s, %s, 'failed', 'kg_projection', %s,
                        'PROJECTION_METADATA_CONFLICT', now()
                    )
                    """,
                    (state.rag_release_id, run_id, state.projection_id),
                )
                if cursor.rowcount != 1:
                    raise GraphConflictError("graph metadata conflict audit run cannot be recorded")
                metadata_conflict = True
            else:
                if state.status == "loading":
                    cursor.execute(
                        """
                        /* kg:check_running_first_load */
                        SELECT run_id
                        FROM ingestion_runs
                        WHERE release_id = %s AND projection_id = %s
                          AND run_kind = 'kg_projection' AND status = 'running'
                          AND run_id <> %s
                        ORDER BY run_id
                        FOR UPDATE
                        LIMIT 1
                        """,
                        (projection.rag_release_id, projection.projection_id, run_id),
                    )
                    if cursor.fetchone() is not None:
                        raise GraphConflictError(
                            "a graph projection first-load run is already running"
                        )
                cursor.execute(
                    """
                    /* kg:insert_run */
                    INSERT INTO ingestion_runs (
                        release_id, run_id, status, run_kind, projection_id
                    ) VALUES (%s, %s, 'running', 'kg_projection', %s)
                    ON CONFLICT (release_id, run_id) DO NOTHING
                    """,
                    (projection.rag_release_id, run_id, projection.projection_id),
                )
                cursor.execute(
                    """
                    /* kg:select_run_after_begin */
                    SELECT projection_id, status
                    FROM ingestion_runs
                    WHERE release_id = %s AND run_id = %s AND run_kind = 'kg_projection'
                    FOR UPDATE
                    """,
                    (projection.rag_release_id, run_id),
                )
                run_row = cursor.fetchone()
                if run_row != (projection.projection_id, "running"):
                    raise GraphConflictError("graph ingestion run identity is not reusable")
        if metadata_conflict:
            if state.rag_release_id != projection.rag_release_id:
                raise GraphConflictError("projection ID is bound to a different parent release")
            raise GraphConflictError("stored projection metadata conflicts with verified input")
        return state

    def load_and_activate_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState:
        _require_identifier("run_id", run_id)
        snapshot = self._activation_snapshot(projection)
        manifest = snapshot.manifest
        downloaded = snapshot.downloaded
        actual_counts, stats = _projection_counts(downloaded)
        expected_counts = _counts_mapping(manifest.get("expected_counts"), "expected counts")
        if actual_counts != expected_counts:
            raise GraphValidationError("downloaded records do not match expected counts")

        with self._cursor() as cursor:
            cursor.execute(
                """
                /* kg:set_timeout */
                SELECT set_config('statement_timeout', '600000ms', true)
                """
            )
            cursor.execute(
                """
                /* kg:advisory_lock */
                SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))
                """,
                (projection.projection_id,),
            )
            cursor.execute(
                """
                /* kg:lock_parent */
                SELECT status
                FROM rag_releases
                WHERE release_id = %s
                FOR UPDATE
                """,
                (projection.rag_release_id,),
            )
            parent = cursor.fetchone()
            if parent != ("active",):
                raise GraphValidationError("parent RAG release is not active")
            cursor.execute(
                f"""
                /* kg:lock_projection */
                SELECT {", ".join(_PROJECTION_FIELDS)}
                FROM kg_projections
                WHERE projection_id = %s AND rag_release_id = %s
                FOR UPDATE
                """,
                (projection.projection_id, projection.rag_release_id),
            )
            projection_row = cursor.fetchone()
            if projection_row is None:
                raise GraphValidationError("projection loading state is missing")
            state = _state_from_row(projection_row)
            if state.status == "failed":
                raise GraphConflictError("failed projection ID cannot be retried")
            values = _projection_insert_values(projection, manifest)
            if not _projection_metadata_matches(projection_row, values):
                raise GraphConflictError("stored projection metadata conflicts with verified input")

            cursor.execute(
                """
                /* kg:lock_movies */
                SELECT movie_id, payload_sha256, payload
                FROM movies
                WHERE release_id = %s
                ORDER BY movie_id
                FOR SHARE
                """,
                (projection.rag_release_id,),
            )
            movie_rows = cursor.fetchall()
            derived = self._derive_locked_projection(
                projection,
                manifest,
                movie_rows,
                snapshot.normalization_policy,
            )
            self._stage_and_compare(cursor, projection, downloaded, derived)
            self._insert_or_verify_permanent(
                cursor,
                projection,
                downloaded,
                allow_insert=state.status == "loading",
            )
            self._validate_persisted_graph(cursor, projection, actual_counts)

            if state.status == "loading":
                cursor.execute(
                    """
                    /* kg:activate_projection */
                    UPDATE kg_projections
                    SET actual_counts = %s::jsonb, status = 'active', activated_at = now()
                    WHERE projection_id = %s AND rag_release_id = %s
                      AND projection_digest = %s AND status = 'loading'
                    """,
                    (
                        _canonical_json_text(actual_counts),
                        projection.projection_id,
                        projection.rag_release_id,
                        projection.projection_digest,
                    ),
                )
                if cursor.rowcount != 1:
                    raise GraphConflictError("projection activation transition was rejected")
            elif state.status != "active" or state.actual_counts != actual_counts:
                raise GraphConflictError("active projection replay counts conflict")
            self._finish_run(
                cursor,
                projection.projection_id,
                projection.rag_release_id,
                run_id,
                stats,
                actual_counts,
            )
        return GraphProjectionState(
            projection_id=projection.projection_id,
            rag_release_id=projection.rag_release_id,
            projection_digest=projection.projection_digest,
            status="active",
            expected_counts=expected_counts,
            actual_counts=actual_counts,
        )

    def finish_projection_run(self, run_id: str, stats: GraphProjectionStats) -> None:
        _require_identifier("run_id", run_id)
        with self._cursor() as cursor:
            cursor.execute(
                """
                /* kg:lock_completed_run_for_finish_confirmation */
                SELECT run.release_id, run.projection_id, run.status,
                       projection.status,
                       projection.expected_counts, projection.actual_counts,
                       run.embedded_count, run.completed_at
                FROM ingestion_runs AS run
                JOIN kg_projections AS projection
                  ON projection.projection_id = run.projection_id
                 AND projection.rag_release_id = run.release_id
                WHERE run.run_id = %s AND run.run_kind = 'kg_projection'
                ORDER BY run.release_id, run.projection_id
                FOR SHARE OF run, projection
                """,
                (run_id,),
            )
            rows = cursor.fetchall()
            if len(rows) != 1 or len(rows[0]) != 8:
                raise GraphConflictError(
                    "graph ingestion run is not uniquely bound as already completed"
                )
            (
                release_id,
                projection_id,
                run_status,
                status,
                expected_value,
                actual_value,
                embedded_count,
                completed_at,
            ) = rows[0]
            if not isinstance(release_id, str) or not isinstance(projection_id, str):
                raise GraphConflictError("graph ingestion run binding is invalid")
            if run_status != "complete":
                raise GraphConflictError(
                    "graph ingestion run requires an already-completed verified replay"
                )
            if status != "active" or actual_value is None:
                raise GraphConflictError(
                    "graph ingestion run requires an active verified projection"
                )
            expected = _counts_mapping(expected_value, "stored expected counts")
            actual = _counts_mapping(actual_value, "stored actual counts")
            if actual != expected:
                raise GraphConflictError(
                    "graph ingestion run requires an active verified projection"
                )
            authoritative_stats = _stats_from_counts(actual)
            if stats != authoritative_stats:
                raise GraphConflictError(
                    "graph ingestion run statistics differ from locked projection counts"
                )
            authoritative_total = (
                authoritative_stats.entity_count
                + authoritative_stats.alias_count
                + authoritative_stats.edge_count
            )
            if (
                type(embedded_count) is not int
                or embedded_count != authoritative_total
                or completed_at is None
            ):
                raise GraphConflictError(
                    "graph ingestion run completion receipt conflicts with verified counts"
                )

    def fail_projection_ingestion(
        self,
        projection_id: str,
        rag_release_id: str,
        run_id: str,
        error_code: str,
    ) -> None:
        for name, value in (
            ("projection_id", projection_id),
            ("rag_release_id", rag_release_id),
            ("run_id", run_id),
        ):
            _require_identifier(name, value)
        if not isinstance(error_code, str) or _ERROR_CODE_RE.fullmatch(error_code) is None:
            raise GraphValidationError("error code must be bounded uppercase snake case")
        with self._cursor() as cursor:
            cursor.execute(
                """
                /* kg:fail_projection */
                UPDATE kg_projections
                SET status = 'failed'
                WHERE projection_id = %s AND rag_release_id = %s AND status = 'loading'
                """,
                (projection_id, rag_release_id),
            )
            cursor.execute(
                """
                /* kg:fail_run */
                UPDATE ingestion_runs
                SET status = 'failed', error_summary = %s, completed_at = now()
                WHERE release_id = %s AND run_id = %s
                  AND projection_id = %s AND run_kind = 'kg_projection'
                  AND status = 'running'
                """,
                (error_code, rag_release_id, run_id, projection_id),
            )
            if cursor.rowcount != 1:
                raise GraphConflictError("graph ingestion run cannot be marked failed")

    def assert_projection_ready(
        self, projection_id: str, projection_digest: str, rag_release_id: str
    ) -> GraphProjectionState:
        _require_identifier("projection_id", projection_id)
        _require_sha256("projection_digest", projection_digest)
        _require_identifier("rag_release_id", rag_release_id)
        with self._read_cursor() as cursor:
            cursor.execute(
                f"""
                /* kg:readiness */
                SELECT {", ".join(f"projection.{name}" for name in _PROJECTION_FIELDS)},
                       parent.status
                FROM kg_projections AS projection
                JOIN rag_releases AS parent
                  ON parent.release_id = projection.rag_release_id
                WHERE projection.projection_id = %s
                  AND projection.projection_digest = %s
                  AND projection.rag_release_id = %s
                  AND projection.status = 'active'
                  AND parent.status = 'active'
                """,
                (projection_id, projection_digest, rag_release_id),
            )
            row = cursor.fetchone()
            if row is None or len(row) != len(_PROJECTION_FIELDS) + 1 or row[-1] != "active":
                raise GraphNotReadyError("exact active graph projection binding is not ready")
            state = _state_from_row(row[:-1])
            if state.actual_counts is None or state.actual_counts != state.expected_counts:
                raise GraphNotReadyError("graph projection counts are not ready")
            return state

    def search_entities(
        self,
        binding: GraphBinding,
        *,
        exact_key: str,
        simplified_key: str,
        entity_types: Sequence[GraphEntityType],
        limit: int,
        after: Sequence[object] | None,
        source_label: str | None = None,
    ) -> GraphSearchPage:
        safe_binding = _graph_binding(binding)
        safe_exact_key = _query_key("exact query key", exact_key)
        safe_simplified_key = _query_key("simplified query key", simplified_key)
        safe_source_label = _query_label(source_label if source_label is not None else exact_key)
        safe_types = _entity_types(entity_types)
        safe_limit = _bounded_int("search limit", limit, minimum=1, maximum=20)
        safe_after = None if after is None else _search_after(after)
        after_rank, after_type, after_label, after_id = safe_after or (None, "", "", "")
        with self._read_cursor() as cursor:
            self._prove_query_binding(cursor, safe_binding)
            cursor.execute(
                """
                /* kg:query_search */
                WITH matched_aliases AS (
                    SELECT alias.projection_id, alias.entity_id,
                           MIN(CASE
                               WHEN alias.source_label = %s THEN 0
                               WHEN alias.normalized_exact_key = %s
                                 OR alias.simplified_query_key = %s THEN 1
                               WHEN strpos(alias.normalized_exact_key, %s) = 1
                                 OR strpos(alias.simplified_query_key, %s) = 1 THEN 2
                               WHEN strpos(alias.normalized_exact_key, %s) > 0
                                 OR strpos(alias.simplified_query_key, %s) > 0 THEN 3
                           END) AS match_rank
                    FROM kg_aliases AS alias
                    WHERE alias.projection_id = %s
                      AND (
                          alias.source_label = %s
                          OR alias.normalized_exact_key = %s
                          OR alias.simplified_query_key = %s
                          OR strpos(alias.normalized_exact_key, %s) > 0
                          OR strpos(alias.simplified_query_key, %s) > 0
                      )
                    GROUP BY alias.projection_id, alias.entity_id
                )
                SELECT entity.projection_id, entity.rag_release_id, entity.entity_id,
                       entity.entity_type, entity.canonical_label, entity.canonical_key,
                       entity.identity_status, entity.movie_payload_sha256,
                       entity.evidence_set_sha256, entity.payload,
                       COALESCE(alias_rows.aliases, '[]'::jsonb), movie.payload,
                       COALESCE(winning_alias_rows.aliases, '[]'::jsonb),
                       matched.match_rank,
                       CASE matched.match_rank
                           WHEN 0 THEN 'exact_source_label'
                           WHEN 1 THEN 'query_key'
                           WHEN 2 THEN 'prefix'
                           ELSE 'contained'
                       END,
                       collision_witness_row.collision_witness AS collision_witness
                FROM matched_aliases AS matched
                JOIN kg_entities AS entity
                  ON entity.projection_id = matched.projection_id
                 AND entity.entity_id = matched.entity_id
                LEFT JOIN movies AS movie
                  ON movie.release_id = entity.rag_release_id
                 AND movie.movie_id = entity.payload ->> 'movie_id'
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(to_jsonb(alias) ORDER BY
                                     convert_to(alias.source_label, 'UTF8'), alias.alias_id) AS aliases
                    FROM kg_aliases AS alias
                    WHERE alias.projection_id = entity.projection_id
                      AND alias.entity_id = entity.entity_id
                ) AS alias_rows ON true
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(to_jsonb(winning_alias) ORDER BY
                                     convert_to(winning_alias.source_label, 'UTF8'),
                                     convert_to(winning_alias.alias_id, 'UTF8')) AS aliases
                    FROM kg_aliases AS winning_alias
                    WHERE winning_alias.projection_id = entity.projection_id
                      AND winning_alias.entity_id = entity.entity_id
                      AND (
                          (matched.match_rank = 0 AND winning_alias.source_label = %s)
                          OR (matched.match_rank = 1 AND (
                              winning_alias.normalized_exact_key = %s
                              OR winning_alias.simplified_query_key = %s
                          ))
                          OR (matched.match_rank = 2 AND (
                              strpos(winning_alias.normalized_exact_key, %s) = 1
                              OR strpos(winning_alias.simplified_query_key, %s) = 1
                          ))
                          OR (matched.match_rank = 3 AND (
                              strpos(winning_alias.normalized_exact_key, %s) > 0
                              OR strpos(winning_alias.simplified_query_key, %s) > 0
                          ))
                      )
                ) AS winning_alias_rows ON true
                LEFT JOIN LATERAL (
                    SELECT to_jsonb(witness) AS collision_witness
                    FROM kg_aliases AS witness
                    JOIN kg_entities AS witness_entity
                      ON witness_entity.projection_id = witness.projection_id
                     AND witness_entity.entity_id = witness.entity_id
                    WHERE matched.match_rank = 1
                      AND witness.projection_id = entity.projection_id
                      AND witness.entity_id <> entity.entity_id
                      AND witness_entity.rag_release_id = %s
                      AND witness_entity.entity_type = ANY(%s::text[])
                      AND (
                          witness.normalized_exact_key = %s
                          OR witness.simplified_query_key = %s
                      )
                    ORDER BY convert_to(witness.entity_id, 'UTF8'),
                             convert_to(witness.source_label, 'UTF8'),
                             convert_to(witness.alias_id, 'UTF8')
                    LIMIT 1
                ) AS collision_witness_row ON true
                WHERE entity.projection_id = %s
                  AND entity.rag_release_id = %s
                  AND entity.entity_type = ANY(%s::text[])
                  AND (
                      %s::integer IS NULL
                      OR matched.match_rank > %s::integer
                      OR (matched.match_rank = %s::integer AND entity.entity_type > %s)
                      OR (matched.match_rank = %s::integer AND entity.entity_type = %s
                          AND convert_to(entity.canonical_label, 'UTF8') > convert_to(%s, 'UTF8'))
                      OR (matched.match_rank = %s::integer AND entity.entity_type = %s
                          AND entity.canonical_label = %s
                          AND convert_to(entity.entity_id, 'UTF8') > convert_to(%s, 'UTF8'))
                  )
                ORDER BY matched.match_rank, entity.entity_type,
                         convert_to(entity.canonical_label, 'UTF8'),
                         convert_to(entity.entity_id, 'UTF8')
                LIMIT %s
                """,
                (
                    safe_source_label,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_binding.projection_id,
                    safe_source_label,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_source_label,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_exact_key,
                    safe_simplified_key,
                    safe_binding.rag_release_id,
                    list(safe_types),
                    safe_exact_key,
                    safe_simplified_key,
                    safe_binding.projection_id,
                    safe_binding.rag_release_id,
                    list(safe_types),
                    after_rank,
                    after_rank,
                    after_rank,
                    after_type,
                    after_rank,
                    after_type,
                    after_label,
                    after_rank,
                    after_type,
                    after_label,
                    after_id,
                    safe_limit + 1,
                ),
            )
            raw_rows = cursor.fetchall()
        rows: list[GraphSearchRow] = []
        by_entity: dict[str, GraphSearchRow] = {}
        for raw in raw_rows:
            row = _search_row_from_db(raw, safe_binding)
            existing = by_entity.get(row.entity.record.entity_id)
            if existing is not None:
                if existing != row:
                    raise GraphValidationError("graph search contains conflicting duplicate rows")
                continue
            if rows and _search_sort_order(row.sort_key) <= _search_sort_order(rows[-1].sort_key):
                raise GraphValidationError("graph search rows are not deterministic")
            by_entity[row.entity.record.entity_id] = row
            rows.append(row)
        has_more = len(rows) > safe_limit
        returned = tuple(rows[:safe_limit])
        return GraphSearchPage(returned, returned[-1].sort_key if has_more else None)

    def get_entity(self, binding: GraphBinding, entity_id: str) -> GraphEntitySnapshot | None:
        safe_binding = _graph_binding(binding)
        safe_entity_id = _graph_entity_id(entity_id)
        with self._read_cursor() as cursor:
            self._prove_query_binding(cursor, safe_binding)
            cursor.execute(
                """
                /* kg:query_entity */
                SELECT entity.projection_id, entity.rag_release_id, entity.entity_id,
                       entity.entity_type, entity.canonical_label, entity.canonical_key,
                       entity.identity_status, entity.movie_payload_sha256,
                       entity.evidence_set_sha256, entity.payload,
                       COALESCE(alias_rows.aliases, '[]'::jsonb), movie.payload
                FROM kg_entities AS entity
                LEFT JOIN movies AS movie
                  ON movie.release_id = entity.rag_release_id
                 AND movie.movie_id = entity.payload ->> 'movie_id'
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(to_jsonb(alias) ORDER BY
                                     convert_to(alias.source_label, 'UTF8'), alias.alias_id) AS aliases
                    FROM kg_aliases AS alias
                    WHERE alias.projection_id = entity.projection_id
                      AND alias.entity_id = entity.entity_id
                ) AS alias_rows ON true
                WHERE entity.projection_id = %s
                  AND entity.rag_release_id = %s
                  AND entity.entity_id = %s
                """,
                (safe_binding.projection_id, safe_binding.rag_release_id, safe_entity_id),
            )
            rows = cursor.fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise GraphValidationError("graph entity result is ambiguous")
        return _entity_snapshot_from_db(rows[0], safe_binding)

    def load_path(
        self,
        binding: GraphBinding,
        entity_ids: Sequence[str],
        edge_ids: Sequence[str],
    ) -> GraphPathSnapshot:
        safe_binding = _graph_binding(binding)
        safe_entity_ids = tuple(_graph_entity_id(item) for item in entity_ids)
        safe_edge_ids = tuple(_graph_edge_id(item) for item in edge_ids)
        if (
            not 1 <= len(safe_entity_ids) <= 3
            or len(safe_edge_ids) != len(safe_entity_ids) - 1
            or len(set(safe_entity_ids)) != len(safe_entity_ids)
            or len(set(safe_edge_ids)) != len(safe_edge_ids)
        ):
            raise GraphValidationError("graph path selection is invalid")
        with self._read_cursor() as cursor:
            self._prove_query_binding(cursor, safe_binding)
            cursor.execute(
                """
                /* kg:query_path_entities */
                SELECT entity.projection_id, entity.rag_release_id, entity.entity_id,
                       entity.entity_type, entity.canonical_label, entity.canonical_key,
                       entity.identity_status, entity.movie_payload_sha256,
                       entity.evidence_set_sha256, entity.payload,
                       COALESCE(alias_rows.aliases, '[]'::jsonb), movie.payload
                FROM kg_entities AS entity
                LEFT JOIN movies AS movie
                  ON movie.release_id = entity.rag_release_id
                 AND movie.movie_id = entity.payload ->> 'movie_id'
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(to_jsonb(alias) ORDER BY
                                     convert_to(alias.source_label, 'UTF8'), alias.alias_id) AS aliases
                    FROM kg_aliases AS alias
                    WHERE alias.projection_id = entity.projection_id
                      AND alias.entity_id = entity.entity_id
                ) AS alias_rows ON true
                WHERE entity.projection_id = %s
                  AND entity.rag_release_id = %s
                  AND entity.entity_id = ANY(%s::text[])
                """,
                (safe_binding.projection_id, safe_binding.rag_release_id, list(safe_entity_ids)),
            )
            raw_entities = cursor.fetchall()
            cursor.execute(
                """
                /* kg:query_path_edges */
                SELECT edge.projection_id, edge.edge_id, edge.rag_release_id,
                       edge.subject_entity_id, edge.predicate, edge.object_entity_id,
                       edge.source_movie_id, edge.source_field, edge.source_value_sha256,
                       edge.source_token_positions, edge.occurrence_count,
                       edge.edge_payload_sha256
                FROM kg_edges AS edge
                WHERE edge.projection_id = %s
                  AND edge.rag_release_id = %s
                  AND edge.edge_id = ANY(%s::text[])
                """,
                (safe_binding.projection_id, safe_binding.rag_release_id, list(safe_edge_ids)),
            )
            raw_edges = cursor.fetchall()
        entity_map: dict[str, GraphEntitySnapshot] = {}
        for raw in raw_entities:
            entity = _entity_snapshot_from_db(raw, safe_binding)
            if entity.record.entity_id in entity_map:
                raise GraphValidationError("graph path contains duplicate entity rows")
            entity_map[entity.record.entity_id] = entity
        edge_map: dict[str, GraphEdgeRecord] = {}
        for raw in raw_edges:
            edge = _edge_from_db(raw, safe_binding)
            if edge.edge_id in edge_map:
                raise GraphValidationError("graph path contains duplicate edge rows")
            edge_map[edge.edge_id] = edge
        if set(entity_map) != set(safe_entity_ids) or set(edge_map) != set(safe_edge_ids):
            raise GraphValidationError("graph path selection cannot be reconstructed")
        return GraphPathSnapshot(
            tuple(entity_map[item] for item in safe_entity_ids),
            tuple(edge_map[item] for item in safe_edge_ids),
        )

    def neighborhood(
        self,
        binding: GraphBinding,
        expanded_entity_id: str,
        *,
        predicates: Sequence[GraphPredicate],
        page_size: int,
        after: Sequence[object] | None,
    ) -> GraphNeighborhoodPage:
        safe_binding = _graph_binding(binding)
        safe_expanded_id = _graph_entity_id(expanded_entity_id)
        safe_predicates = _graph_predicates(predicates)
        safe_page_size = _bounded_int("neighborhood page size", page_size, minimum=1, maximum=30)
        safe_after = None if after is None else _neighborhood_after(after)
        with self._read_cursor() as cursor:
            self._prove_query_binding(cursor, safe_binding)
            cursor.execute(
                """
                /* kg:query_neighborhood */
                WITH adjacent_edges AS (
                    SELECT edge.*,
                           CASE WHEN edge.subject_entity_id = %s
                                THEN edge.object_entity_id ELSE edge.subject_entity_id END
                                AS adjacent_entity_id
                    FROM kg_edges AS edge
                    WHERE edge.projection_id = %s
                      AND edge.rag_release_id = %s
                      AND edge.predicate = ANY(%s::text[])
                      AND %s IN (edge.subject_entity_id, edge.object_entity_id)
                ), grouped AS (
                    SELECT entity.projection_id, entity.rag_release_id, entity.entity_id,
                           entity.entity_type, entity.canonical_label, entity.canonical_key,
                           entity.identity_status, entity.movie_payload_sha256,
                           entity.evidence_set_sha256, entity.payload,
                           COALESCE(alias_rows.aliases, '[]'::jsonb) AS aliases,
                           movie.payload AS movie_payload,
                           jsonb_agg(to_jsonb(adjacent_edges) ORDER BY
                                     adjacent_edges.predicate,
                                     convert_to(adjacent_edges.edge_id, 'UTF8')) AS edges,
                           CASE entity.entity_type WHEN 'movie' THEN 0
                                                   WHEN 'person' THEN 1 ELSE 2 END AS type_rank,
                           CASE WHEN entity.entity_type = 'movie'
                                      AND COALESCE(movie.payload ->> 'release_date', '')
                                          ~ '^\\d{4}-\\d{2}-\\d{2}$'
                                THEN 0 WHEN entity.entity_type = 'movie' THEN 1 ELSE 0 END
                                AS date_null_rank,
                           CASE WHEN entity.entity_type = 'movie'
                                      AND COALESCE(movie.payload ->> 'release_date', '')
                                          ~ '^\\d{4}-\\d{2}-\\d{2}$'
                                THEN -replace(movie.payload ->> 'release_date', '-', '')::integer
                                ELSE 0 END AS date_rank,
                           CASE WHEN entity.entity_type <> 'movie'
                                THEN entity.canonical_label ELSE '' END AS label_sort
                    FROM adjacent_edges
                    JOIN kg_entities AS entity
                      ON entity.projection_id = adjacent_edges.projection_id
                     AND entity.entity_id = adjacent_edges.adjacent_entity_id
                    LEFT JOIN movies AS movie
                      ON movie.release_id = entity.rag_release_id
                     AND movie.movie_id = entity.payload ->> 'movie_id'
                    LEFT JOIN LATERAL (
                        SELECT jsonb_agg(to_jsonb(alias) ORDER BY
                                         convert_to(alias.source_label, 'UTF8'),
                                         convert_to(alias.alias_id, 'UTF8')) AS aliases
                        FROM kg_aliases AS alias
                        WHERE alias.projection_id = entity.projection_id
                          AND alias.entity_id = entity.entity_id
                    ) AS alias_rows ON true
                    WHERE entity.projection_id = %s
                      AND entity.rag_release_id = %s
                    GROUP BY entity.projection_id, entity.rag_release_id, entity.entity_id,
                             entity.entity_type, entity.canonical_label, entity.canonical_key,
                             entity.identity_status, entity.movie_payload_sha256,
                             entity.evidence_set_sha256, entity.payload, alias_rows.aliases,
                             movie.payload
                )
                SELECT grouped.projection_id, grouped.rag_release_id, grouped.entity_id,
                       grouped.entity_type, grouped.canonical_label, grouped.canonical_key,
                       grouped.identity_status, grouped.movie_payload_sha256,
                       grouped.evidence_set_sha256, grouped.payload, grouped.aliases,
                       grouped.movie_payload, grouped.edges
                FROM grouped
                WHERE /* byte-stable keyset */
                      %s::integer IS NULL
                      OR ROW(
                          grouped.type_rank,
                          grouped.date_null_rank,
                          grouped.date_rank,
                          convert_to(grouped.label_sort, 'UTF8'),
                          convert_to(grouped.entity_id, 'UTF8')
                      ) > ROW(
                          %s::integer,
                          %s::integer,
                          %s::integer,
                          convert_to(%s, 'UTF8'),
                          convert_to(%s, 'UTF8')
                      )
                ORDER BY grouped.type_rank, grouped.date_null_rank, grouped.date_rank,
                         convert_to(grouped.label_sort, 'UTF8'),
                         convert_to(grouped.entity_id, 'UTF8')
                LIMIT %s
                """,
                (
                    safe_expanded_id,
                    safe_binding.projection_id,
                    safe_binding.rag_release_id,
                    list(safe_predicates),
                    safe_expanded_id,
                    safe_binding.projection_id,
                    safe_binding.rag_release_id,
                    None if safe_after is None else safe_after[0],
                    *(safe_after or (0, 0, 0, "", "")),
                    safe_page_size + 1,
                ),
            )
            raw_rows = cursor.fetchall()
        parsed: list[GraphAdjacentGroupSnapshot] = []
        seen_edges: set[str] = set()
        for raw in raw_rows:
            if len(raw) != 13:
                raise GraphValidationError("graph neighborhood row is invalid")
            entity = _entity_snapshot_from_db(raw[:12], safe_binding)
            edges = _edge_records_from_json(raw[12], safe_binding)
            if not edges or len(edges) > 120:
                raise GraphValidationError("graph neighborhood group exceeds the edge budget")
            for edge in edges:
                if safe_expanded_id not in {edge.subject_entity_id, edge.object_entity_id}:
                    raise GraphValidationError("graph neighborhood edge is not adjacent")
                adjacent = (
                    edge.object_entity_id
                    if edge.subject_entity_id == safe_expanded_id
                    else edge.subject_entity_id
                )
                if adjacent != entity.record.entity_id or edge.predicate not in safe_predicates:
                    raise GraphValidationError("graph neighborhood edge binding is invalid")
                if edge.edge_id in seen_edges:
                    raise GraphValidationError("graph neighborhood contains a duplicate edge")
                seen_edges.add(edge.edge_id)
            parsed.append(
                GraphAdjacentGroupSnapshot(
                    entity,
                    edges,
                    _neighborhood_sort_key(entity),
                )
            )
        keys = [group.sort_key for group in parsed]
        if keys != sorted(keys) or len({group.entity.record.entity_id for group in parsed}) != len(
            parsed
        ):
            raise GraphValidationError("graph neighborhood rows are not deterministic")
        if safe_after is not None and any(group.sort_key <= safe_after for group in parsed):
            raise GraphValidationError("graph neighborhood continuation was not applied")
        returned: list[GraphAdjacentGroupSnapshot] = []
        edge_count = 0
        has_more = False
        for group in parsed:
            if len(returned) >= safe_page_size or edge_count + len(group.edges) > 120:
                has_more = True
                break
            returned.append(group)
            edge_count += len(group.edges)
        if len(returned) < len(parsed):
            has_more = True
        groups = tuple(returned)
        return GraphNeighborhoodPage(
            groups,
            groups[-1].sort_key if has_more else None,
            has_more,
        )

    def _prove_query_binding(self, cursor: Any, binding: GraphBinding) -> None:
        cursor.execute(
            """
            /* kg:query_binding */
            SELECT projection.projection_id, projection.projection_digest,
                   projection.rag_release_id, projection.status, parent.status,
                   projection.expected_counts, projection.actual_counts
            FROM kg_projections AS projection
            JOIN rag_releases AS parent
              ON parent.release_id = projection.rag_release_id
            WHERE projection.projection_id = %s
              AND projection.projection_digest = %s
              AND projection.rag_release_id = %s
              AND projection.status = 'active'
              AND parent.status = 'active'
            """,
            (
                binding.projection_id,
                binding.projection_digest,
                binding.rag_release_id,
            ),
        )
        row = cursor.fetchone()
        if (
            row is None
            or len(row) != 7
            or tuple(row[:5])
            != (
                binding.projection_id,
                binding.projection_digest,
                binding.rag_release_id,
                "active",
                "active",
            )
            or not isinstance(row[5], Mapping)
            or not isinstance(row[6], Mapping)
            or dict(row[5]) != dict(row[6])
        ):
            raise GraphNotReadyError("exact active graph projection binding is not ready")
        try:
            expected_stats = _stats_from_counts(cast(Mapping[str, object], row[5]))
            actual_stats = _stats_from_counts(cast(Mapping[str, object], row[6]))
        except GraphValidationError:
            raise GraphNotReadyError("exact active graph projection binding is not ready") from None
        if expected_stats != actual_stats:
            raise GraphNotReadyError("exact active graph projection binding is not ready")

    def _assert_projection_authority(
        self, projection: VerifiedGraphProjection
    ) -> Mapping[str, object]:
        return self._fresh_verified_projection(projection).manifest

    def _fresh_verified_projection(
        self, projection: VerifiedGraphProjection
    ) -> VerifiedGraphProjection:
        try:
            fresh = verify_graph_projection(
                projection.manifest_path,
                expected_authority_path=self._authority_path,
            )
        except (GraphBundleError, OSError, TypeError, ValueError) as exc:
            raise GraphValidationError("fresh graph projection verification failed") from exc
        try:
            path_bindings_match = (
                fresh.manifest_path == projection.manifest_path.resolve(strict=True)
                and fresh.entities_path == projection.entities_path.resolve(strict=True)
                and fresh.aliases_path == projection.aliases_path.resolve(strict=True)
                and fresh.edges_path == projection.edges_path.resolve(strict=True)
            )
        except OSError as exc:
            raise GraphValidationError("verified graph projection path is unavailable") from exc
        if not path_bindings_match:
            raise GraphValidationError("verified projection path binding changed")
        if fresh.manifest_bytes != projection.manifest_bytes or dict(fresh.manifest) != dict(
            projection.manifest
        ):
            raise GraphValidationError("verified projection manifest binding changed")
        if (
            fresh.projection_id,
            fresh.rag_release_id,
            fresh.projection_digest,
            fresh.entity_count,
            fresh.alias_count,
            fresh.edge_count,
        ) != (
            projection.projection_id,
            projection.rag_release_id,
            projection.projection_digest,
            projection.entity_count,
            projection.alias_count,
            projection.edge_count,
        ):
            raise GraphValidationError("verified projection identity or count binding changed")
        _require_sha256("projection_digest", projection.projection_digest)
        return fresh

    def _activation_snapshot(self, projection: VerifiedGraphProjection) -> _ActivationSnapshot:
        fresh = self._fresh_verified_projection(projection)
        manifest = fresh.manifest
        downloaded, artifact_bytes = _load_projection_records(fresh, manifest)
        try:
            policy_root = files("hk_movie_rag.policies")
            normalization_bytes = policy_root.joinpath("kg_normalization_v1.json").read_bytes()
            recommendation_bytes = policy_root.joinpath("kg_recommendation_v1.json").read_bytes()
        except OSError as exc:
            raise GraphValidationError("packaged graph policy is unavailable") from exc
        for name, content in (
            ("normalization_policy_sha256", normalization_bytes),
            ("recommendation_policy_sha256", recommendation_bytes),
        ):
            expected = manifest.get(name)
            if not isinstance(expected, str):
                raise GraphValidationError(f"projection manifest field is invalid: {name}")
            _require_sha256(name, expected)
            if hashlib.sha256(content).hexdigest() != expected:
                raise GraphValidationError("packaged graph policy digest mismatch")
        try:
            normalization_policy = load_graph_normalization_policy_bytes(normalization_bytes)
            load_graph_recommendation_policy_bytes(recommendation_bytes)
        except (TypeError, ValueError) as exc:
            raise GraphValidationError("packaged graph policy snapshot is invalid") from exc
        return _ActivationSnapshot(
            manifest=manifest,
            downloaded=downloaded,
            normalization_policy=normalization_policy,
            artifact_bytes=MappingProxyType(artifact_bytes),
            normalization_policy_bytes=normalization_bytes,
            recommendation_policy_bytes=recommendation_bytes,
        )

    def _derive_locked_projection(
        self,
        projection: VerifiedGraphProjection,
        manifest: Mapping[str, object],
        movie_rows: Sequence[Sequence[object]],
        policy: GraphNormalizationPolicy,
    ) -> GraphProjectionRecords:
        rows: list[dict[str, object]] = []
        payload_digests: list[tuple[str, str]] = []
        for database_row in movie_rows:
            if len(database_row) != 3:
                raise GraphValidationError("locked movie row is malformed")
            movie_id, stored_digest, payload_value = database_row
            if not isinstance(movie_id, str) or not isinstance(stored_digest, str):
                raise GraphValidationError("locked movie identity is malformed")
            payload = _json_mapping(payload_value, "movie payload")
            try:
                canonical_rag_movie_payload_bytes(payload)
                observed_digest = rag_movie_payload_sha256(payload)
            except (TypeError, ValueError) as exc:
                raise GraphValidationError("locked movie payload is invalid") from exc
            if observed_digest != stored_digest:
                raise GraphValidationError("movie payload digest does not match locked payload")
            if payload.get("record_kind") != "movie" or set(payload) != {
                "record_kind",
                *MOVIE_FIELDS,
            }:
                raise GraphValidationError("locked movie payload fields are not governed")
            if payload.get("movie_id") != movie_id:
                raise GraphValidationError("locked movie ID and payload disagree")
            rows.append({name: payload[name] for name in MOVIE_FIELDS})
            payload_digests.append((movie_id, stored_digest))
        if rag_movie_set_sha256(payload_digests) != manifest.get("rag_movie_set_sha256"):
            raise GraphValidationError("parent RAG movie-set digest does not match projection")
        try:
            return derive_graph_projection(
                rows,
                projection_id=projection.projection_id,
                rag_release_id=projection.rag_release_id,
                policy=policy,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise GraphValidationError("locked movie graph re-derivation failed") from exc

    @staticmethod
    def _stage_and_compare(
        cursor: Any,
        projection: VerifiedGraphProjection,
        downloaded: tuple[
            list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]
        ],
        derived: GraphProjectionRecords,
    ) -> None:
        downloaded_entities, downloaded_aliases, downloaded_edges = downloaded
        downloaded_entities = [
            {**item, "rag_release_id": projection.rag_release_id} for item in downloaded_entities
        ]
        derived_entities = [
            {**_dataclass_mapping(item), "rag_release_id": projection.rag_release_id}
            for item in derived.entities
        ]
        derived_aliases = [_dataclass_mapping(item) for item in derived.aliases]
        derived_edges = [_dataclass_mapping(item) for item in derived.edges]
        for kind in ("entities", "aliases", "edges"):
            cursor.execute(
                f"""
                /* kg:create_temp_{kind} */
                CREATE TEMP TABLE tmp_downloaded_{kind}
                    (LIKE kg_{kind} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)
                    ON COMMIT DROP;
                CREATE TEMP TABLE tmp_derived_{kind}
                    (LIKE kg_{kind} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)
                    ON COMMIT DROP
                """
            )
        _stage_records(cursor, "downloaded_entities", _ENTITY_COLUMNS, downloaded_entities)
        _stage_records(cursor, "derived_entities", _ENTITY_COLUMNS, derived_entities)
        _stage_records(cursor, "downloaded_aliases", _ALIAS_COLUMNS, downloaded_aliases)
        _stage_records(cursor, "derived_aliases", _ALIAS_COLUMNS, derived_aliases)
        _stage_records(cursor, "downloaded_edges", _EDGE_COLUMNS, downloaded_edges)
        _stage_records(cursor, "derived_edges", _EDGE_COLUMNS, derived_edges)
        for kind, columns in (
            ("entities", _ENTITY_COLUMNS),
            ("aliases", _ALIAS_COLUMNS),
            ("edges", _EDGE_COLUMNS),
        ):
            selected = ", ".join(columns)
            for left, right in (("downloaded", "derived"), ("derived", "downloaded")):
                operation = f"compare_{kind}_{left}_minus_{right}"
                cursor.execute(
                    f"""
                    /* kg:{operation} */
                    (SELECT {selected} FROM tmp_{left}_{kind}
                     EXCEPT
                     SELECT {selected} FROM tmp_{right}_{kind})
                    LIMIT 1
                    """
                )
                if cursor.fetchone() is not None:
                    raise GraphConflictError(
                        "downloaded projection differs from independently re-derived records"
                    )

    @staticmethod
    def _insert_or_verify_permanent(
        cursor: Any,
        projection: VerifiedGraphProjection,
        downloaded: tuple[
            list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]
        ],
        *,
        allow_insert: bool,
    ) -> None:
        del downloaded
        for kind, columns, key in (
            ("entities", _ENTITY_COLUMNS, "entity_id"),
            ("aliases", _ALIAS_COLUMNS, "alias_id"),
            ("edges", _EDGE_COLUMNS, "edge_id"),
        ):
            selected = ", ".join(columns)
            distinct = ", ".join(f"stored.{name}" for name in columns)
            proposed = ", ".join(f"incoming.{name}" for name in columns)
            cursor.execute(
                f"""
                /* kg:compare_{kind}_identity_conflicts */
                SELECT 1
                FROM kg_{kind} AS stored
                JOIN tmp_downloaded_{kind} AS incoming
                  ON stored.projection_id = incoming.projection_id
                 AND stored.{key} = incoming.{key}
                WHERE ROW({distinct}) IS DISTINCT FROM ROW({proposed})
                LIMIT 1
                """
            )
            if cursor.fetchone() is not None:
                raise GraphConflictError("immutable stored graph row conflicts with replay")
            if allow_insert:
                cursor.execute(
                    f"""
                    /* kg:insert_missing_{kind} */
                    INSERT INTO kg_{kind} ({selected})
                    SELECT {", ".join(f"incoming.{name}" for name in columns)}
                    FROM tmp_downloaded_{kind} AS incoming
                    WHERE NOT EXISTS (
                        SELECT 1 FROM kg_{kind} AS stored
                        WHERE stored.projection_id = incoming.projection_id
                          AND stored.{key} = incoming.{key}
                    )
                    """
                )
            for left, right in (("downloaded", "stored"), ("stored", "downloaded")):
                if left == "downloaded":
                    left_sql = f"SELECT {selected} FROM tmp_downloaded_{kind}"
                    right_sql = f"SELECT {selected} FROM kg_{kind} WHERE projection_id = %s"
                else:
                    left_sql = f"SELECT {selected} FROM kg_{kind} WHERE projection_id = %s"
                    right_sql = f"SELECT {selected} FROM tmp_downloaded_{kind}"
                cursor.execute(
                    f"""
                    /* kg:compare_{kind}_{left}_minus_{right} */
                    ({left_sql} EXCEPT {right_sql}) LIMIT 1
                    """,
                    (projection.projection_id,),
                )
                if cursor.fetchone() is not None:
                    raise GraphConflictError("permanent graph replay differs field by field")

    @staticmethod
    def _validate_persisted_graph(
        cursor: Any,
        projection: VerifiedGraphProjection,
        actual_counts: Mapping[str, object],
    ) -> None:
        checks = (
            (
                "validate_endpoints",
                """
                SELECT 1 FROM kg_edges AS edge
                LEFT JOIN kg_entities AS subject
                  ON subject.projection_id = edge.projection_id
                 AND subject.entity_id = edge.subject_entity_id
                LEFT JOIN kg_entities AS object_entity
                  ON object_entity.projection_id = edge.projection_id
                 AND object_entity.entity_id = edge.object_entity_id
                WHERE edge.projection_id = %s
                  AND (subject.entity_id IS NULL OR object_entity.entity_id IS NULL)
                LIMIT 1
                """,
                "graph contains an orphan endpoint",
            ),
            (
                "validate_source_movies",
                """
                SELECT 1 FROM kg_edges AS edge
                LEFT JOIN movies AS movie
                  ON movie.release_id = edge.rag_release_id
                 AND movie.movie_id = edge.source_movie_id
                WHERE edge.projection_id = %s AND movie.movie_id IS NULL
                LIMIT 1
                """,
                "graph contains a foreign source movie",
            ),
            (
                "validate_source_movie_endpoint",
                """
                SELECT 1 FROM kg_edges
                WHERE projection_id = %s
                  AND 'movie:' || source_movie_id
                      NOT IN (subject_entity_id, object_entity_id)
                LIMIT 1
                """,
                "graph edge has a source-movie endpoint mismatch",
            ),
            (
                "validate_path_duplicates",
                """
                SELECT 1 FROM kg_edges
                WHERE projection_id = %s
                GROUP BY subject_entity_id, predicate, object_entity_id,
                         source_movie_id, source_field
                HAVING COUNT(*) > 1
                LIMIT 1
                """,
                "graph contains a path-affecting duplicate",
            ),
        )
        for operation, sql, message in checks:
            cursor.execute(
                f"/* kg:{operation} */\n{sql}",
                (projection.projection_id,),
            )
            if cursor.fetchone() is not None:
                raise GraphValidationError(message)
        cursor.execute(
            """
            /* kg:validate_counts */
            SELECT 1
            WHERE (SELECT COUNT(*) FROM kg_entities WHERE projection_id = %s) <> %s
               OR (SELECT COUNT(*) FROM kg_aliases WHERE projection_id = %s) <> %s
               OR (SELECT COUNT(*) FROM kg_edges WHERE projection_id = %s) <> %s
            """,
            (
                projection.projection_id,
                cast(Mapping[str, object], actual_counts["entities"])["total"],
                projection.projection_id,
                cast(Mapping[str, object], actual_counts["aliases"])["total"],
                projection.projection_id,
                cast(Mapping[str, object], actual_counts["edges"])["total"],
            ),
        )
        if cursor.fetchone() is not None:
            raise GraphValidationError("persisted graph counter mismatch")

    @staticmethod
    def _finish_run(
        cursor: Any,
        projection_id: str,
        release_id: str,
        run_id: str,
        stats: GraphProjectionStats,
        actual_counts: Mapping[str, object],
    ) -> None:
        authoritative_stats = _stats_from_counts(actual_counts)
        if stats != authoritative_stats:
            raise GraphConflictError(
                "graph ingestion run statistics differ from locked projection counts"
            )
        total = (
            authoritative_stats.entity_count
            + authoritative_stats.alias_count
            + authoritative_stats.edge_count
        )
        cursor.execute(
            """
            /* kg:finish_run */
            UPDATE ingestion_runs AS run
            SET status = 'complete', embedded_count = %s, completed_at = now()
            FROM kg_projections AS projection
            WHERE run.release_id = %s AND run.run_id = %s
              AND run.projection_id = %s
              AND run.run_kind = 'kg_projection' AND run.status = 'running'
              AND projection.projection_id = run.projection_id
              AND projection.rag_release_id = run.release_id
              AND projection.status = 'active'
              AND projection.actual_counts IS NOT NULL
              AND projection.actual_counts = projection.expected_counts
            """,
            (total, release_id, run_id, projection_id),
        )
        if cursor.rowcount != 1:
            raise GraphConflictError("graph ingestion run cannot be completed")

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        try:
            if self._pool is not None:
                with (
                    self._pool.connection(timeout=DB_POOL_CHECKOUT_TIMEOUT_SECONDS) as connection,
                    connection.transaction(),
                    connection.cursor() as cursor,
                ):
                    yield cursor
                return
            with self.connection.transaction(), self.connection.cursor() as cursor:
                yield cursor
        except GraphError:
            raise
        except Exception:  # noqa: BLE001 - database providers cross a redacted boundary
            raise GraphDatabaseError("database operation failed") from None

    @contextmanager
    def _read_cursor(self) -> Iterator[Any]:
        try:
            if self._pool is not None:
                with (
                    self._pool.connection(timeout=DB_POOL_CHECKOUT_TIMEOUT_SECONDS) as connection,
                    connection.transaction(),
                    connection.cursor() as cursor,
                ):
                    cursor.execute("/* kg:query_read_only */ SET TRANSACTION READ ONLY")
                    cursor.execute(
                        """
                        /* kg:query_timeout */
                        SELECT set_config('statement_timeout', '2000ms', true)
                        """
                    )
                    yield cursor
                return
            with self.connection.transaction(), self.connection.cursor() as cursor:
                cursor.execute("/* kg:query_read_only */ SET TRANSACTION READ ONLY")
                cursor.execute(
                    """
                    /* kg:query_timeout */
                    SELECT set_config('statement_timeout', '2000ms', true)
                    """
                )
                yield cursor
        except GraphError:
            raise
        except Exception:  # noqa: BLE001 - database providers cross a redacted boundary
            raise GraphDatabaseError("database operation failed") from None


def validate_graph_binding_values(
    projection_id: object, projection_digest: object, rag_release_id: object
) -> tuple[str, str, str]:
    """Return the one authorized graph binding, rejecting all echoable lookalikes."""

    if (
        type(projection_id) is not str
        or type(projection_digest) is not str
        or type(rag_release_id) is not str
    ):
        raise GraphValidationError("graph binding is invalid")
    if projection_id != _GRAPH_PROJECTION_ID or rag_release_id != _GRAPH_RELEASE_ID:
        raise GraphValidationError("graph binding is invalid")
    try:
        _require_sha256("projection_digest", projection_digest)
    except (TypeError, ValueError):
        raise GraphValidationError("graph binding is invalid") from None
    return (
        projection_id,
        projection_digest,
        rag_release_id,
    )


def _graph_binding(value: object) -> GraphBinding:
    if not isinstance(value, GraphBinding):
        raise GraphValidationError("graph binding is invalid")
    values = validate_graph_binding_values(
        value.projection_id, value.projection_digest, value.rag_release_id
    )
    return GraphBinding(*values)


def _safe_public_text(value: object, *, allow_empty: bool = True) -> str:
    if type(value) is not str or len(value) > 4_096:
        raise GraphValidationError("graph public text is invalid")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphValidationError("graph public text is invalid") from None
    if not allow_empty and not value:
        raise GraphValidationError("graph public text is invalid")
    lowered = value.casefold()
    if (
        any(ord(character) < 32 or ord(character) == 127 for character in value)
        or _UNSAFE_PUBLIC_SCHEME_RE.search(value) is not None
        or _OBJECT_STORAGE_URI_RE.search(value) is not None
        or _WINDOWS_ABSOLUTE_RE.search(value) is not None
        or _POSIX_ABSOLUTE_RE.search(value) is not None
        or _UNC_ABSOLUTE_RE.search(value) is not None
        or _TRAVERSAL_RE.search(value) is not None
        or lowered in {".", ".."}
        or lowered.startswith(("/", "\\", "./", ".\\", "../", "..\\"))
    ):
        raise GraphValidationError("graph public text is invalid")
    return value


def _materialize_builtin_mapping(value: object, name: str) -> dict[str, object]:
    if type(value) not in {dict, _MAPPING_PROXY_TYPE}:
        raise GraphValidationError(f"{name} is invalid")
    materialized = dict(cast(Mapping[object, object], value))
    if any(type(key) is not str for key in materialized):
        raise GraphValidationError(f"{name} is invalid")
    return cast(dict[str, object], materialized)


def _exact_text(value: object, name: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str or (not value and not allow_empty):
        raise GraphValidationError(f"{name} is invalid")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphValidationError(f"{name} is invalid") from None
    return value


@lru_cache(maxsize=1)
def _query_normalization_policy() -> GraphNormalizationPolicy:
    try:
        policy_bytes = (
            files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
        )
        policy = load_graph_normalization_policy_bytes(policy_bytes)
    except Exception:  # noqa: BLE001 - packaged authority errors stay redacted
        raise GraphValidationError("packaged graph policy is unavailable") from None
    if policy.projection_id != _GRAPH_PROJECTION_ID:
        raise GraphValidationError("packaged graph policy is unavailable")
    return policy


def validate_graph_alias_record(
    alias: object,
    *,
    projection_id: str,
    entity_id: str,
    normalization_policy: GraphNormalizationPolicy | None = None,
) -> GraphAliasRecord:
    """Reconstruct and rederive one alias after an untrusted provider boundary."""

    if type(alias) is not GraphAliasRecord:
        raise GraphValidationError("graph alias is invalid")
    try:
        alias_projection_id = _exact_text(alias.projection_id, "graph alias projection")
        alias_identifier = _exact_text(alias.alias_id, "graph alias ID")
        alias_entity_id = validate_graph_entity_id(alias.entity_id)[0]
        source_label = _safe_public_text(alias.source_label, allow_empty=False)
        normalized_exact_key = _exact_text(alias.normalized_exact_key, "graph alias exact key")
        simplified_query_key = _exact_text(alias.simplified_query_key, "graph alias simplified key")
        evidence_digest = _exact_text(alias.evidence_set_sha256, "graph alias evidence digest")
        source_fields = tuple(alias.source_fields)
        if any(type(item) is not str for item in source_fields):
            raise GraphValidationError("graph alias source fields are invalid")
        raw_occurrences = tuple(alias.source_occurrences)
        occurrences: list[GraphOccurrenceRecord] = []
        for occurrence in raw_occurrences:
            if type(occurrence) is not GraphOccurrenceRecord:
                raise GraphValidationError("graph alias occurrence is invalid")
            source_movie_id = _exact_text(occurrence.source_movie_id, "graph occurrence movie ID")
            source_field = _exact_text(occurrence.source_field, "graph occurrence source field")
            occurrence_label = _safe_public_text(occurrence.source_label, allow_empty=False)
            occurrence_digest = _exact_text(
                occurrence.source_value_sha256, "graph occurrence source digest"
            )
            if type(occurrence.source_position) is not int:
                raise GraphValidationError("graph alias occurrence is invalid")
            fresh_occurrence = GraphOccurrenceRecord(
                source_movie_id=source_movie_id,
                source_field=cast(Any, source_field),
                source_position=occurrence.source_position,
                source_label=occurrence_label,
                source_value_sha256=occurrence_digest,
            )
            validate_graph_entity_id(f"movie:{source_movie_id}")
            occurrences.append(fresh_occurrence)
        fresh = GraphAliasRecord(
            projection_id=alias_projection_id,
            alias_id=alias_identifier,
            entity_id=alias_entity_id,
            source_label=source_label,
            normalized_exact_key=normalized_exact_key,
            simplified_query_key=simplified_query_key,
            source_fields=cast(Any, source_fields),
            occurrence_count=alias.occurrence_count,
            source_occurrences=tuple(occurrences),
            evidence_set_sha256=evidence_digest,
        )
        label = normalize_source_label(fresh.source_label)
        if (
            fresh.projection_id != projection_id
            or fresh.entity_id != entity_id
            or label != fresh.source_label
            or normalize_query_key(label) != fresh.normalized_exact_key
            or canonical_alias_id(projection_id, entity_id, label) != fresh.alias_id
            or canonical_evidence_set_sha256(fresh.source_occurrences) != fresh.evidence_set_sha256
        ):
            raise GraphValidationError("graph alias canonical evidence is invalid")
        expected_simplified = (
            normalize_query_key(fresh.simplified_query_key)
            if normalization_policy is None
            else normalization_policy.simplified_query_key(label)
        )
        if fresh.simplified_query_key != expected_simplified:
            raise GraphValidationError("graph alias canonical evidence is invalid")
    except GraphValidationError:
        raise
    except (TypeError, ValueError, UnicodeError):
        raise GraphValidationError("graph alias is invalid") from None
    return fresh


def validate_graph_entity_snapshot(
    snapshot: object,
    normalization_policy: GraphNormalizationPolicy | None = None,
) -> GraphEntitySnapshot:
    """Reconstruct canonical entity, alias, identity, and evidence facts."""

    if type(snapshot) is not GraphEntitySnapshot or type(snapshot.record) is not GraphEntityRecord:
        raise GraphValidationError("graph entity is invalid")
    record = snapshot.record
    try:
        rag_release_id = _exact_text(snapshot.rag_release_id, "graph entity release")
        raw_movie_payload = snapshot.movie_payload
        raw_aliases = tuple(snapshot.aliases)
        projection_id = _exact_text(record.projection_id, "graph entity projection")
        entity_id, entity_kind = validate_graph_entity_id(record.entity_id)
        entity_type = _exact_text(record.entity_type, "graph entity type")
        canonical_label = _safe_public_text(record.canonical_label, allow_empty=False)
        canonical_key = _exact_text(record.canonical_key, "graph entity canonical key")
        identity_status = _exact_text(record.identity_status, "graph entity identity status")
        movie_digest = (
            None
            if record.movie_payload_sha256 is None
            else _exact_text(record.movie_payload_sha256, "graph movie payload digest")
        )
        evidence_digest = (
            None
            if record.evidence_set_sha256 is None
            else _exact_text(record.evidence_set_sha256, "graph entity evidence digest")
        )
        record_payload = _materialize_builtin_mapping(record.payload, "graph entity record payload")
        if any(type(item) is not str for item in record_payload.values()):
            raise GraphValidationError("graph entity record payload is invalid")
        fresh_record = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=entity_id,
            entity_type=cast(Any, entity_type),
            canonical_label=canonical_label,
            canonical_key=canonical_key,
            identity_status=cast(Any, identity_status),
            movie_payload_sha256=movie_digest,
            evidence_set_sha256=evidence_digest,
            payload=record_payload,
        )
        if entity_kind != fresh_record.entity_type:
            raise GraphValidationError("graph entity identity is invalid")
        aliases = tuple(
            validate_graph_alias_record(
                alias,
                projection_id=fresh_record.projection_id,
                entity_id=entity_id,
                normalization_policy=normalization_policy,
            )
            for alias in raw_aliases
        )
        if (
            not aliases
            or aliases
            != tuple(
                sorted(aliases, key=lambda item: (item.source_label.encode("utf-8"), item.alias_id))
            )
            or len({item.alias_id for item in aliases}) != len(aliases)
        ):
            raise GraphValidationError("graph entity aliases are invalid")

        if entity_kind == "movie":
            payload = _materialize_builtin_mapping(raw_movie_payload, "graph movie payload")
            if set(payload) != _MOVIE_PAYLOAD_KEYS or any(
                type(payload[key]) is not str for key in _MOVIE_PAYLOAD_KEYS
            ):
                raise GraphValidationError("graph movie payload is invalid")
            for item in payload.values():
                _safe_public_text(item)
            movie_id = entity_id.removeprefix("movie:")
            canonical_label = normalize_source_label(cast(str, payload["chinese_title"]))
            if (
                payload.get("record_kind") != "movie"
                or payload.get("movie_id") != movie_id
                or fresh_record.payload != {"movie_id": movie_id}
                or fresh_record.canonical_label != canonical_label
                or fresh_record.canonical_key != normalize_query_key(canonical_label)
                or rag_movie_payload_sha256(payload) != fresh_record.movie_payload_sha256
                or fresh_record.evidence_set_sha256 is not None
            ):
                raise GraphValidationError("graph movie canonical facts are invalid")
            expected_title_occurrences: list[GraphOccurrenceRecord] = []
            for source_field in ("chinese_title", "english_title"):
                raw = cast(str, payload[source_field])
                label = normalize_source_label(raw)
                if label:
                    expected_title_occurrences.append(
                        GraphOccurrenceRecord(
                            source_movie_id=movie_id,
                            source_field=cast(Any, source_field),
                            source_position=0,
                            source_label=label,
                            source_value_sha256=source_value_sha256(raw),
                        )
                    )
            expected_occurrences = tuple(
                sorted(expected_title_occurrences, key=occurrence_sort_key)
            )
            actual_occurrences = tuple(
                sorted(
                    (occurrence for alias in aliases for occurrence in alias.source_occurrences),
                    key=occurrence_sort_key,
                )
            )
            if actual_occurrences != expected_occurrences:
                raise GraphValidationError("graph movie alias evidence is incomplete")
            for alias in aliases:
                if set(alias.source_fields) - {"chinese_title", "english_title"}:
                    raise GraphValidationError("graph movie alias evidence is invalid")
                for occurrence in alias.source_occurrences:
                    raw = cast(str, payload[occurrence.source_field])
                    if (
                        occurrence.source_movie_id != movie_id
                        or occurrence.source_position != 0
                        or normalize_source_label(raw) != alias.source_label
                        or occurrence.source_value_sha256 != source_value_sha256(raw)
                    ):
                        raise GraphValidationError("graph movie alias evidence is invalid")
        else:
            payload = None
            if raw_movie_payload is not None or fresh_record.payload:
                raise GraphValidationError("graph non-movie payload is invalid")
            occurrences = tuple(
                occurrence for alias in aliases for occurrence in alias.source_occurrences
            )
            if canonical_evidence_set_sha256(occurrences) != fresh_record.evidence_set_sha256:
                raise GraphValidationError("graph entity evidence is invalid")
            labels = {alias.source_label for alias in aliases}
            if entity_kind == "person":
                if any(
                    set(alias.source_fields) - {"director", "screenwriter", "cast"}
                    for alias in aliases
                ):
                    raise GraphValidationError("graph person evidence is invalid")
                if person_entity_id(fresh_record.canonical_key) != entity_id:
                    raise GraphValidationError("graph person identity is invalid")
                if normalization_policy is not None and any(
                    normalization_policy.equivalence_key(label) != fresh_record.canonical_key
                    for label in labels
                ):
                    raise GraphValidationError("graph person identity is invalid")
                preferred = [label for label in labels if label == fresh_record.canonical_key]
                expected_label = min(preferred or labels, key=lambda item: item.encode("utf-8"))
                if fresh_record.canonical_label != expected_label:
                    raise GraphValidationError("graph person identity is invalid")
            else:
                if any(alias.source_fields != ("genre",) for alias in aliases):
                    raise GraphValidationError("graph genre evidence is invalid")
                if (
                    genre_entity_id(fresh_record.canonical_label) != entity_id
                    or labels != {fresh_record.canonical_label}
                    or fresh_record.canonical_key
                    != normalize_query_key(fresh_record.canonical_label)
                ):
                    raise GraphValidationError("graph genre identity is invalid")
    except GraphValidationError:
        raise
    except (TypeError, ValueError, UnicodeError, KeyError):
        raise GraphValidationError("graph entity is invalid") from None
    return GraphEntitySnapshot(
        fresh_record,
        aliases,
        payload,
        rag_release_id,
    )


def validate_graph_edge_record(edge: object, binding: GraphBinding) -> GraphEdgeRecord:
    """Reconstruct an edge and rederive its immutable identity and payload digest."""

    safe_binding = _graph_binding(binding)
    if type(edge) is not GraphEdgeRecord:
        raise GraphValidationError("graph edge is invalid")
    try:
        projection_id = _exact_text(edge.projection_id, "graph edge projection")
        edge_identifier = _exact_text(edge.edge_id, "graph edge ID")
        rag_release_id = _exact_text(edge.rag_release_id, "graph edge release")
        subject_entity_id = validate_graph_entity_id(edge.subject_entity_id)[0]
        predicate = _exact_text(edge.predicate, "graph edge predicate")
        object_entity_id = validate_graph_entity_id(edge.object_entity_id)[0]
        source_movie_id = _exact_text(edge.source_movie_id, "graph edge source movie")
        source_field = _exact_text(edge.source_field, "graph edge source field")
        source_digest = _exact_text(edge.source_value_sha256, "graph edge source digest")
        positions = tuple(edge.source_token_positions)
        if any(type(position) is not int for position in positions):
            raise GraphValidationError("graph edge positions are invalid")
        payload_digest = _exact_text(edge.edge_payload_sha256, "graph edge payload digest")
        fresh = GraphEdgeRecord(
            projection_id=projection_id,
            edge_id=edge_identifier,
            rag_release_id=rag_release_id,
            subject_entity_id=subject_entity_id,
            predicate=cast(Any, predicate),
            object_entity_id=object_entity_id,
            source_movie_id=source_movie_id,
            source_field=cast(Any, source_field),
            source_value_sha256=source_digest,
            source_token_positions=positions,
            occurrence_count=edge.occurrence_count,
            edge_payload_sha256=payload_digest,
        )
        validate_graph_entity_id(f"movie:{fresh.source_movie_id}")
        expected_id = canonical_edge_id(
            safe_binding.projection_id,
            safe_binding.rag_release_id,
            fresh.subject_entity_id,
            fresh.predicate,
            fresh.object_entity_id,
            fresh.source_movie_id,
            fresh.source_field,
        )
        expected_payload = canonical_edge_payload_sha256(
            expected_id,
            safe_binding.rag_release_id,
            fresh.subject_entity_id,
            fresh.predicate,
            fresh.object_entity_id,
            fresh.source_movie_id,
            fresh.source_field,
            fresh.source_value_sha256,
            fresh.source_token_positions,
            fresh.occurrence_count,
        )
        if (
            (fresh.projection_id, fresh.rag_release_id)
            != (safe_binding.projection_id, safe_binding.rag_release_id)
            or fresh.edge_id != expected_id
            or fresh.edge_payload_sha256 != expected_payload
        ):
            raise GraphValidationError("graph edge canonical evidence is invalid")
    except GraphValidationError:
        raise
    except (TypeError, ValueError, UnicodeError):
        raise GraphValidationError("graph edge is invalid") from None
    return fresh


def _bounded_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise GraphValidationError(f"{name} is invalid")
    return value


def _query_text(name: str, value: object) -> str:
    if type(value) is not str or not value or len(value) > 256:
        raise GraphValidationError(f"{name} is invalid")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphValidationError(f"{name} is invalid") from None
    return value


def _query_key(name: str, value: object) -> str:
    return _query_text(name, value)


def _query_label(value: object) -> str:
    return _query_text("query source label", value)


def _entity_types(value: Sequence[GraphEntityType]) -> tuple[GraphEntityType, ...]:
    if isinstance(value, (str, bytes)):
        raise GraphValidationError("graph entity types are invalid")
    result = tuple(value)
    allowed = {"movie", "person", "genre"}
    if not result or len(set(result)) != len(result) or any(item not in allowed for item in result):
        raise GraphValidationError("graph entity types are invalid")
    return cast(tuple[GraphEntityType, ...], result)


def _graph_predicates(value: Sequence[GraphPredicate]) -> tuple[GraphPredicate, ...]:
    if isinstance(value, (str, bytes)):
        raise GraphValidationError("graph predicates are invalid")
    result = tuple(value)
    if (
        not result
        or len(set(result)) != len(result)
        or any(item not in _PREDICATES for item in result)
    ):
        raise GraphValidationError("graph predicates are invalid")
    return cast(tuple[GraphPredicate, ...], result)


def _graph_entity_id(value: object) -> str:
    try:
        return validate_graph_entity_id(value)[0]
    except GraphCursorError:
        raise GraphValidationError("graph entity ID is invalid") from None


def _graph_edge_id(value: object) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise GraphValidationError("graph edge ID is invalid")
    return value


def _search_after(value: Sequence[object]) -> GraphSearchSortKey:
    try:
        result = validate_graph_cursor_sort_key("search", value)
    except GraphCursorError:
        raise GraphValidationError("graph search continuation is invalid") from None
    return cast(GraphSearchSortKey, result)


def _search_sort_order(value: GraphSearchSortKey) -> tuple[int, str, bytes, str]:
    return value[0], value[1], value[2].encode("utf-8"), value[3]


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise GraphValidationError(f"{name} is invalid")
    return cast(Mapping[str, object], value)


def _occurrence_from_json(value: object) -> GraphOccurrenceRecord:
    item = _mapping(value, "graph alias occurrence")
    if set(item) != {
        "source_movie_id",
        "source_field",
        "source_position",
        "source_label",
        "source_value_sha256",
    }:
        raise GraphValidationError("graph alias occurrence is invalid")
    try:
        return GraphOccurrenceRecord(
            source_movie_id=cast(str, item["source_movie_id"]),
            source_field=cast(Any, item["source_field"]),
            source_position=cast(int, item["source_position"]),
            source_label=cast(str, item["source_label"]),
            source_value_sha256=cast(str, item["source_value_sha256"]),
        )
    except (TypeError, ValueError):
        raise GraphValidationError("graph alias occurrence is invalid") from None


def _alias_from_json(value: object, projection_id: str, entity_id: str) -> GraphAliasRecord:
    item = _mapping(value, "graph alias")
    allowed = {
        "projection_id",
        "alias_id",
        "entity_id",
        "source_label",
        "normalized_exact_key",
        "simplified_query_key",
        "source_fields",
        "occurrence_count",
        "source_occurrences",
        "evidence_set_sha256",
    }
    if (
        set(item) != allowed
        or item.get("projection_id") != projection_id
        or item.get("entity_id") != entity_id
    ):
        raise GraphValidationError("graph alias binding is invalid")
    source_fields = item["source_fields"]
    occurrences = item["source_occurrences"]
    if isinstance(source_fields, (str, bytes)) or not isinstance(source_fields, Sequence):
        raise GraphValidationError("graph alias source fields are invalid")
    if isinstance(occurrences, (str, bytes)) or not isinstance(occurrences, Sequence):
        raise GraphValidationError("graph alias occurrences are invalid")
    try:
        return GraphAliasRecord(
            projection_id=projection_id,
            alias_id=cast(str, item["alias_id"]),
            entity_id=entity_id,
            source_label=cast(str, item["source_label"]),
            normalized_exact_key=cast(str, item["normalized_exact_key"]),
            simplified_query_key=cast(str, item["simplified_query_key"]),
            source_fields=cast(Any, tuple(source_fields)),
            occurrence_count=cast(int, item["occurrence_count"]),
            source_occurrences=tuple(_occurrence_from_json(value) for value in occurrences),
            evidence_set_sha256=cast(str, item["evidence_set_sha256"]),
        )
    except (TypeError, ValueError):
        raise GraphValidationError("graph alias is invalid") from None


def _aliases_from_json(
    value: object, projection_id: str, entity_id: str
) -> tuple[GraphAliasRecord, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise GraphValidationError("graph aliases are invalid")
    return tuple(_alias_from_json(item, projection_id, entity_id) for item in value)


def _entity_snapshot_from_db(row: Sequence[object], binding: GraphBinding) -> GraphEntitySnapshot:
    if len(row) != 12:
        raise GraphValidationError("graph entity row is invalid")
    if (row[0], row[1]) != (binding.projection_id, binding.rag_release_id):
        raise GraphValidationError("graph entity row binding is invalid")
    try:
        record = GraphEntityRecord(
            projection_id=cast(str, row[0]),
            entity_id=cast(str, row[2]),
            entity_type=cast(Any, row[3]),
            canonical_label=cast(str, row[4]),
            canonical_key=cast(str, row[5]),
            identity_status=cast(Any, row[6]),
            movie_payload_sha256=cast(str | None, row[7]),
            evidence_set_sha256=cast(str | None, row[8]),
            payload=_mapping(row[9], "graph entity payload"),
        )
        aliases = _aliases_from_json(row[10], binding.projection_id, record.entity_id)
        movie_payload = None if row[11] is None else _mapping(row[11], "graph movie payload")
        snapshot = GraphEntitySnapshot(record, aliases, movie_payload, cast(str, row[1]))
        return validate_graph_entity_snapshot(snapshot, _query_normalization_policy())
    except GraphValidationError:
        raise
    except (TypeError, ValueError):
        raise GraphValidationError("graph entity row is invalid") from None


def _search_row_from_db(row: Sequence[object], binding: GraphBinding) -> GraphSearchRow:
    if len(row) != 16:
        raise GraphValidationError("graph search row is invalid")
    entity = _entity_snapshot_from_db(row[:12], binding)
    matched_aliases = _aliases_from_json(row[12], binding.projection_id, entity.record.entity_id)
    if type(row[13]) is not int:
        raise GraphValidationError("graph search row is invalid")
    kind = cast(GraphSearchMatchKind, row[14])
    witness: GraphAliasRecord | None = None
    if row[15] is not None:
        witness_item = _mapping(row[15], "graph search collision witness")
        witness_entity_id = _graph_entity_id(witness_item.get("entity_id"))
        witness = _alias_from_json(row[15], binding.projection_id, witness_entity_id)
        validate_graph_alias_record(
            witness,
            projection_id=binding.projection_id,
            entity_id=witness_entity_id,
            normalization_policy=_query_normalization_policy(),
        )
    return GraphSearchRow(
        entity=entity,
        match_kind=kind,
        matched_aliases=matched_aliases,
        collision_witness=witness,
        sort_key=(
            row[13],
            entity.record.entity_type,
            entity.record.canonical_label,
            entity.record.entity_id,
        ),
    )


def _edge_from_mapping(value: Mapping[str, object], binding: GraphBinding) -> GraphEdgeRecord:
    allowed = {
        "projection_id",
        "edge_id",
        "rag_release_id",
        "subject_entity_id",
        "predicate",
        "object_entity_id",
        "source_movie_id",
        "source_field",
        "source_value_sha256",
        "source_token_positions",
        "occurrence_count",
        "edge_payload_sha256",
        "adjacent_entity_id",
    }
    if not set(value).issubset(allowed) or set(value) - {"adjacent_entity_id"} != allowed - {
        "adjacent_entity_id"
    }:
        raise GraphValidationError("graph edge row is invalid")
    positions = value["source_token_positions"]
    if isinstance(positions, (str, bytes)) or not isinstance(positions, Sequence):
        raise GraphValidationError("graph edge positions are invalid")
    try:
        edge = GraphEdgeRecord(
            projection_id=cast(str, value["projection_id"]),
            edge_id=cast(str, value["edge_id"]),
            rag_release_id=cast(str, value["rag_release_id"]),
            subject_entity_id=cast(str, value["subject_entity_id"]),
            predicate=cast(Any, value["predicate"]),
            object_entity_id=cast(str, value["object_entity_id"]),
            source_movie_id=cast(str, value["source_movie_id"]),
            source_field=cast(Any, value["source_field"]),
            source_value_sha256=cast(str, value["source_value_sha256"]),
            source_token_positions=cast(Any, tuple(positions)),
            occurrence_count=cast(int, value["occurrence_count"]),
            edge_payload_sha256=cast(str, value["edge_payload_sha256"]),
        )
    except (TypeError, ValueError):
        raise GraphValidationError("graph edge row is invalid") from None
    return validate_graph_edge_record(edge, binding)


def _edge_from_db(row: Sequence[object], binding: GraphBinding) -> GraphEdgeRecord:
    if len(row) != 12:
        raise GraphValidationError("graph edge row is invalid")
    return _edge_from_mapping(dict(zip(_EDGE_COLUMNS, row, strict=True)), binding)


def _edge_records_from_json(value: object, binding: GraphBinding) -> tuple[GraphEdgeRecord, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise GraphValidationError("graph neighborhood edges are invalid")
    return tuple(_edge_from_mapping(_mapping(item, "graph edge"), binding) for item in value)


def _neighborhood_sort_key(entity: GraphEntitySnapshot) -> GraphNeighborhoodSortKey:
    record = entity.record
    if record.entity_type == "movie":
        assert entity.movie_payload is not None
        raw_date = entity.movie_payload.get("release_date")
        if raw_date in {None, ""}:
            return 0, 1, 0, "", record.entity_id
        if not isinstance(raw_date, str):
            raise GraphValidationError("graph movie release date is invalid")
        try:
            parsed = date.fromisoformat(raw_date)
        except ValueError:
            raise GraphValidationError("graph movie release date is invalid") from None
        date_value = parsed.year * 10_000 + parsed.month * 100 + parsed.day
        return 0, 0, -date_value, "", record.entity_id
    rank = 1 if record.entity_type == "person" else 2
    return rank, 0, 0, record.canonical_label, record.entity_id


def _validate_neighborhood_sort_key(
    value: Sequence[object], entity: GraphEntitySnapshot
) -> GraphNeighborhoodSortKey:
    expected = _neighborhood_sort_key(entity)
    if tuple(value) != expected:
        raise GraphValidationError("graph neighborhood sort key is invalid")
    return expected


def _neighborhood_after(value: Sequence[object]) -> GraphNeighborhoodSortKey:
    try:
        result = validate_graph_cursor_sort_key("neighborhood", value)
    except GraphCursorError:
        raise GraphValidationError("graph neighborhood continuation is invalid") from None
    return cast(GraphNeighborhoodSortKey, result)


def _projection_insert_values(
    projection: VerifiedGraphProjection, manifest: Mapping[str, object]
) -> tuple[object, ...]:
    names = _PROJECTION_FIELDS[2:11]
    values: list[object] = [projection.projection_id, projection.rag_release_id]
    for name in names:
        value = manifest.get(name)
        if not isinstance(value, str) or not value:
            raise GraphValidationError(f"projection manifest field is invalid: {name}")
        if name.endswith("sha256") or name == "projection_digest":
            _require_sha256(name, value)
        values.append(value)
    expected = _counts_mapping(manifest.get("expected_counts"), "expected counts")
    values.append(_canonical_json_text(expected))
    return tuple(values)


def _projection_metadata_matches(row: Sequence[object], expected: Sequence[object]) -> bool:
    if len(row) < len(_PROJECTION_FIELDS):
        return False
    if tuple(row[:11]) != tuple(expected[:11]):
        return False
    try:
        return _counts_mapping(row[11], "stored expected counts") == json.loads(str(expected[11]))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


def _state_from_row(row: Sequence[object]) -> GraphProjectionState:
    if len(row) < len(_PROJECTION_FIELDS):
        raise GraphValidationError("stored projection row is incomplete")
    expected = _counts_mapping(row[11], "stored expected counts")
    actual = None if row[12] is None else _counts_mapping(row[12], "stored actual counts")
    projection_id, release_id, digest, status = row[0], row[1], row[10], row[13]
    if not all(isinstance(value, str) and value for value in (projection_id, release_id, status)):
        raise GraphValidationError("stored projection identity is invalid")
    if not isinstance(digest, str):
        raise GraphValidationError("stored projection digest is invalid")
    _require_sha256("stored projection digest", digest)
    projection_id = cast(str, projection_id)
    release_id = cast(str, release_id)
    status = cast(str, status)
    return GraphProjectionState(
        projection_id=projection_id,
        rag_release_id=release_id,
        projection_digest=digest,
        status=status,
        expected_counts=expected,
        actual_counts=actual,
    )


def _load_projection_records(
    projection: VerifiedGraphProjection,
    manifest: Mapping[str, object],
) -> tuple[
    tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]],
    dict[str, bytes],
]:
    try:
        root = projection.manifest_path.resolve(strict=True).parent
    except OSError as exc:
        raise GraphValidationError("verified graph manifest is unavailable") from exc
    artifact_items = manifest.get("artifacts")
    if not isinstance(artifact_items, list) or len(artifact_items) != 3:
        raise GraphValidationError("projection manifest artifact set is invalid")
    artifact_bindings: dict[str, Mapping[str, object]] = {}
    for item in artifact_items:
        if not isinstance(item, Mapping):
            raise GraphValidationError("projection manifest artifact entry is invalid")
        name = item.get("path")
        if not isinstance(name, str) or name in artifact_bindings:
            raise GraphValidationError("projection manifest artifact path is invalid")
        artifact_bindings[name] = item
    if tuple(artifact_bindings) != (
        "kg_aliases.jsonl",
        "kg_edges.jsonl",
        "kg_entities.jsonl",
    ):
        raise GraphValidationError("projection manifest artifact order is invalid")
    paths = (
        (projection.entities_path, "kg_entities.jsonl"),
        (projection.aliases_path, "kg_aliases.jsonl"),
        (projection.edges_path, "kg_edges.jsonl"),
    )
    results: list[list[dict[str, object]]] = []
    snapshots: dict[str, bytes] = {}
    for path, name in paths:
        try:
            resolved = path.resolve(strict=True)
            content = resolved.read_bytes()
        except OSError as exc:
            raise GraphValidationError("verified graph artifact is unavailable") from exc
        if resolved.parent != root or resolved.name != name:
            raise GraphValidationError("verified graph artifact containment changed")
        binding = artifact_bindings[name]
        size_bytes = binding.get("size_bytes")
        row_count = binding.get("row_count")
        expected_sha256 = binding.get("sha256")
        if (
            type(size_bytes) is not int
            or size_bytes < 1
            or type(row_count) is not int
            or row_count < 1
            or not isinstance(expected_sha256, str)
        ):
            raise GraphValidationError("projection manifest artifact binding is invalid")
        _require_sha256(f"{name} sha256", expected_sha256)
        if len(content) != size_bytes or hashlib.sha256(content).hexdigest() != expected_sha256:
            raise GraphValidationError("verified graph artifact bytes changed")
        records = _strict_jsonl_objects(content, name)
        if len(records) != row_count:
            raise GraphValidationError("verified graph artifact row count changed")
        results.append(records)
        snapshots[name] = content
    if tuple(map(len, results)) != (
        projection.entity_count,
        projection.alias_count,
        projection.edge_count,
    ):
        raise GraphValidationError("verified graph artifact counts changed")
    return (results[0], results[1], results[2]), snapshots


def _strict_jsonl_objects(content: bytes, label: str) -> list[dict[str, object]]:
    if not content or not content.endswith(b"\n") or b"\r" in content:
        raise GraphValidationError(f"{label} no longer has canonical JSONL boundaries")
    records: list[dict[str, object]] = []
    for line in content.splitlines(keepends=True):
        try:
            value = _strict_json_object(line[:-1], label)
        except (TypeError, ValueError) as exc:
            raise GraphValidationError(f"{label} contains invalid JSON") from exc
        if line != canonical_json_bytes(value) + b"\n":
            raise GraphValidationError(f"{label} no longer has canonical bytes")
        records.append(value)
    return records


def _strict_json_object(content: bytes, label: str) -> dict[str, object]:
    try:
        decoded = content.decode("utf-8", errors="strict")
        value = json.loads(decoded, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not strict JSON") from exc
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    return cast(dict[str, object], value)


def _unique_object(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _dataclass_mapping(value: object) -> dict[str, object]:
    return cast(dict[str, object], json.loads(canonical_json_bytes(value)))


def _stage_records(
    cursor: Any,
    table_suffix: str,
    columns: Sequence[str],
    records: Sequence[Mapping[str, object]],
) -> None:
    placeholders: list[str] = []
    if table_suffix.endswith("entities"):
        placeholders = ["%s"] * 9 + ["%s::jsonb"]
    elif table_suffix.endswith("aliases"):
        placeholders = ["%s"] * 8 + ["%s::jsonb", "%s"]
    else:
        placeholders = ["%s"] * len(columns)
    values = [_record_values(columns, record) for record in records]
    cursor.executemany(
        f"""
        /* kg:stage_{table_suffix} */
        INSERT INTO tmp_{table_suffix} ({", ".join(columns)})
        VALUES ({", ".join(placeholders)})
        """,
        values,
    )


def _record_values(columns: Sequence[str], record: Mapping[str, object]) -> tuple[object, ...]:
    if set(columns) != set(record):
        raise GraphValidationError("graph record fields do not match the persisted contract")
    result: list[object] = []
    for name in columns:
        value = record[name]
        if name in {"payload", "source_occurrences"}:
            value = _canonical_json_text(value)
        elif name in {"source_fields", "source_token_positions"}:
            if not isinstance(value, list):
                raise GraphValidationError("graph array field is malformed")
            value = tuple(value)
        result.append(value)
    return tuple(result)


def _projection_counts(
    downloaded: tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]],
) -> tuple[dict[str, object], GraphProjectionStats]:
    entities, aliases, edges = downloaded
    entity_types = {item.get("entity_id"): item.get("entity_type") for item in entities}
    entity_counts = Counter(item.get("entity_type") for item in entities)
    alias_counts = Counter(entity_types.get(item.get("entity_id")) for item in aliases)
    edge_counts = Counter(item.get("predicate") for item in edges)
    counts: dict[str, object] = {
        "aliases": {
            "genre": alias_counts["genre"],
            "movie": alias_counts["movie"],
            "person": alias_counts["person"],
            "total": len(aliases),
        },
        "edges": {**{name: edge_counts[name] for name in _PREDICATES}, "total": len(edges)},
        "entities": {
            "genre": entity_counts["genre"],
            "movie": entity_counts["movie"],
            "person": entity_counts["person"],
            "total": len(entities),
        },
    }
    stats = GraphProjectionStats(
        entity_count=len(entities),
        alias_count=len(aliases),
        edge_count=len(edges),
        predicate_counts={name: edge_counts[name] for name in _PREDICATES},
    )
    return counts, stats


def _stats_from_counts(counts: Mapping[str, object]) -> GraphProjectionStats:
    if set(counts) != {"aliases", "edges", "entities"}:
        raise GraphValidationError("stored projection count sections are invalid")

    def section(name: str, keys: set[str]) -> dict[str, int]:
        value = counts.get(name)
        if not isinstance(value, Mapping) or set(value) != keys:
            raise GraphValidationError(f"stored projection {name} counts are invalid")
        result: dict[str, int] = {}
        for key, item in value.items():
            if type(item) is not int or item < 0:
                raise GraphValidationError(f"stored projection {name} counts are invalid")
            result[str(key)] = item
        if result["total"] != sum(item for key, item in result.items() if key != "total"):
            raise GraphValidationError(f"stored projection {name} total is invalid")
        return result

    entity_counts = section("entities", {"genre", "movie", "person", "total"})
    alias_counts = section("aliases", {"genre", "movie", "person", "total"})
    edge_counts = section("edges", {*_PREDICATES, "total"})
    return GraphProjectionStats(
        entity_count=entity_counts["total"],
        alias_count=alias_counts["total"],
        edge_count=edge_counts["total"],
        predicate_counts={name: edge_counts[name] for name in _PREDICATES},
    )


def _counts_mapping(value: object, label: str) -> dict[str, object]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise GraphValidationError(f"{label} is not JSON") from exc
    if not isinstance(value, Mapping):
        raise GraphValidationError(f"{label} must be an object")
    result = json.loads(_canonical_json_text(value))
    if not isinstance(result, dict):
        raise GraphValidationError(f"{label} must be an object")
    return cast(dict[str, object], result)


def _frozen_counts(value: Mapping[str, object]) -> Mapping[str, object]:
    frozen = _freeze_json(_counts_mapping(value, "projection counts"))
    return cast(Mapping[str, object], frozen)


def _freeze_json(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _json_mapping(value: object, label: str) -> dict[str, object]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise GraphValidationError(f"{label} is not JSON") from exc
    if not isinstance(value, Mapping):
        raise GraphValidationError(f"{label} must be an object")
    return dict(value)


def _canonical_json_text(value: object) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _require_identifier(name: str, value: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise GraphValidationError(f"{name} must be bounded non-empty text")
    value.encode("utf-8", errors="strict")


def _require_sha256(name: str, value: str) -> None:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise GraphValidationError(f"{name} must be a lowercase SHA-256 digest")
