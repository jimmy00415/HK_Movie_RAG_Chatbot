"""Immutable PostgreSQL persistence boundary for verified graph projections."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from psycopg_pool import ConnectionPool

from .kg_bundle import VerifiedGraphProjection
from .kg_canonical import canonical_json_bytes, rag_movie_set_sha256
from .kg_policy import load_graph_normalization_policy_bytes
from .kg_projection import MOVIE_FIELDS, derive_graph_projection
from .kg_types import GraphProjectionRecords
from .rag_db import DB_POOL_CHECKOUT_TIMEOUT_SECONDS
from .rag_payload import canonical_rag_movie_payload_bytes, rag_movie_payload_sha256

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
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
        self._run_bindings: dict[str, tuple[str, str]] = {}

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
                          AND (database_trigger.tgtype & 4) = 0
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
                WHERE projection_id = %s AND rag_release_id = %s
                FOR UPDATE
                """,
                (projection.projection_id, projection.rag_release_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise GraphConflictError("projection ID is bound to a different parent release")
            state = _state_from_row(row)
            if state.status == "failed":
                raise GraphConflictError("failed projection ID cannot be retried")
            if not _projection_metadata_matches(row, values):
                raise GraphConflictError("stored projection metadata conflicts with verified input")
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
        self._run_bindings[run_id] = (projection.rag_release_id, projection.projection_id)
        return state

    def load_and_activate_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState:
        manifest = self._assert_projection_authority(projection)
        _require_identifier("run_id", run_id)
        downloaded = _load_projection_records(projection)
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
            derived = self._derive_locked_projection(projection, manifest, movie_rows)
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
                projection.rag_release_id,
                run_id,
                stats,
            )
        self._run_bindings[run_id] = (projection.rag_release_id, projection.projection_id)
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
        binding = self._run_bindings.get(run_id)
        if binding is None:
            raise GraphValidationError("graph ingestion run binding is unavailable")
        release_id, _projection_id = binding
        with self._cursor() as cursor:
            self._finish_run(cursor, release_id, run_id, stats)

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
        with self._cursor() as cursor:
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
                FOR SHARE OF projection, parent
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

    def _assert_projection_authority(
        self, projection: VerifiedGraphProjection
    ) -> Mapping[str, object]:
        try:
            authority_bytes = self._authority_path.read_bytes()
            manifest_bytes = projection.manifest_path.read_bytes()
        except OSError as exc:
            raise GraphValidationError("graph projection authority is unavailable") from exc
        if (
            authority_bytes != projection.manifest_bytes
            or manifest_bytes != projection.manifest_bytes
        ):
            raise GraphValidationError("graph projection does not match packaged authority")
        try:
            manifest = _strict_json_object(projection.manifest_bytes, "projection manifest")
        except (TypeError, ValueError) as exc:
            raise GraphValidationError("graph projection manifest is invalid") from exc
        if manifest != dict(projection.manifest):
            raise GraphValidationError("verified projection manifest binding changed")
        for name, value in (
            ("projection_id", projection.projection_id),
            ("rag_release_id", projection.rag_release_id),
        ):
            if manifest.get(name) != value:
                raise GraphValidationError(f"verified projection {name} binding changed")
        if manifest.get("projection_digest") != projection.projection_digest:
            raise GraphValidationError("verified projection digest binding changed")
        _require_sha256("projection_digest", projection.projection_digest)
        return manifest

    def _derive_locked_projection(
        self,
        projection: VerifiedGraphProjection,
        manifest: Mapping[str, object],
        movie_rows: Sequence[Sequence[object]],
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
            policy_bytes = (
                files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
            )
            policy = load_graph_normalization_policy_bytes(policy_bytes)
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
        release_id: str,
        run_id: str,
        stats: GraphProjectionStats,
    ) -> None:
        total = stats.entity_count + stats.alias_count + stats.edge_count
        cursor.execute(
            """
            /* kg:finish_run */
            UPDATE ingestion_runs
            SET status = 'complete', embedded_count = %s, completed_at = now()
            WHERE release_id = %s AND run_id = %s
              AND run_kind = 'kg_projection' AND status = 'running'
            """,
            (total, release_id, run_id),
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
        except Exception as exc:
            raise GraphDatabaseError("database operation failed") from exc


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
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    root = projection.manifest_path.resolve().parent
    paths = (
        (projection.entities_path, "kg_entities.jsonl"),
        (projection.aliases_path, "kg_aliases.jsonl"),
        (projection.edges_path, "kg_edges.jsonl"),
    )
    results: list[list[dict[str, object]]] = []
    for path, name in paths:
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise GraphValidationError("verified graph artifact is unavailable") from exc
        if resolved.parent != root or resolved.name != name:
            raise GraphValidationError("verified graph artifact containment changed")
        results.append(_strict_jsonl_objects(resolved.read_bytes(), name))
    if tuple(map(len, results)) != (
        projection.entity_count,
        projection.alias_count,
        projection.edge_count,
    ):
        raise GraphValidationError("verified graph artifact counts changed")
    return results[0], results[1], results[2]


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
    if set(columns) - set(record):
        raise GraphValidationError("graph record is missing a persisted field")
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
