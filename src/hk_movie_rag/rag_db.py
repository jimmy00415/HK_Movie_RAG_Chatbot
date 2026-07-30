"""PostgreSQL/pgvector boundary for the minimum verifiable RAG release."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, Protocol

import psycopg
from pgvector import Vector

_REQUIRED_COUNTS = (4658, 4658, 4658, 2, 6)
_COUNT_LABELS = ("movies", "assets", "metadata passages", "documents", "pdf passages")
_REQUIRED_POSTER_SEMANTICS = (4658, 4545, 113)
_POSTER_SEMANTIC_LABELS = (
    "primary poster rows",
    "approved poster objects",
    "unavailable poster rows",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_APPROVED_POSTER_STATES = frozenset({"machine_passed", "manual_approved"})
_UNAVAILABLE_POSTER_STATES = frozenset({"content_conflict", "missing", "placeholder"})


class RagDatabaseError(RuntimeError):
    """Raised when the repository cannot safely complete a database operation."""


class RagReleaseBundle(Protocol):
    @property
    def rag_release_id(self) -> str: ...

    @property
    def movie_count(self) -> int: ...

    @property
    def poster_row_count(self) -> int: ...

    @property
    def primary_poster_row_count(self) -> int: ...

    @property
    def approved_poster_object_count(self) -> int: ...

    @property
    def unavailable_poster_row_count(self) -> int: ...

    @property
    def metadata_passage_count(self) -> int: ...

    @property
    def document_count(self) -> int: ...

    @property
    def pdf_passage_count(self) -> int: ...

    @property
    def embedding_model(self) -> str: ...

    @property
    def embedding_dimension(self) -> int: ...

    @property
    def generation_model(self) -> str: ...

    @property
    def access_mode(self) -> str: ...


@dataclass(frozen=True)
class DatabaseSettings:
    """Connection parameters kept separate from printable DSNs and logs."""

    dbname: str
    user: str
    password: str
    host: str | None = None
    port: int | None = None
    instance_connection_name: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> DatabaseSettings:
        values = os.environ if environ is None else environ
        missing = [key for key in ("DB_NAME", "DB_USER", "DB_PASSWORD") if not values.get(key)]
        if missing:
            raise RagDatabaseError(f"missing required database settings: {', '.join(missing)}")
        instance = values.get("INSTANCE_CONNECTION_NAME")
        if instance:
            return cls(
                dbname=values["DB_NAME"],
                user=values["DB_USER"],
                password=values["DB_PASSWORD"],
                instance_connection_name=instance,
            )
        host = values.get("DB_HOST")
        raw_port = values.get("DB_PORT")
        if not host or not raw_port:
            raise RagDatabaseError("local database requires explicit DB_HOST and DB_PORT")
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise RagDatabaseError("DB_PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise RagDatabaseError("DB_PORT must be between 1 and 65535")
        return cls(values["DB_NAME"], values["DB_USER"], values["DB_PASSWORD"], host, port)

    def connection_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "dbname": self.dbname,
            "user": self.user,
            "password": self.password,
        }
        if self.instance_connection_name:
            kwargs["host"] = f"/cloudsql/{self.instance_connection_name}"
        elif self.host is not None and self.port is not None:
            kwargs.update(host=self.host, port=self.port)
        else:
            raise RagDatabaseError("database endpoint is incomplete")
        return kwargs


def connect_db(settings: DatabaseSettings) -> psycopg.Connection[Any]:
    """Connect without serialising connection details into an error message."""
    try:
        return psycopg.connect(**settings.connection_kwargs())
    except psycopg.Error as exc:
        raise RagDatabaseError("database connection failed") from exc


@dataclass(frozen=True)
class ReleaseStats:
    movies: int
    assets: int
    metadata_passages: int
    documents: int
    pdf_passages: int
    embeddings: int


@dataclass(frozen=True)
class ReleaseState:
    status: str
    embedding_model: str
    embedding_dimension: int
    embeddings: int


class RagRepository:
    """Release-scoped SQL boundary; callers cannot read or write across releases."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def migrate(self) -> None:
        migration = files("hk_movie_rag.migrations").joinpath("0001_rag_demo.sql")
        with self._cursor() as cursor:
            cursor.execute(migration.read_text(encoding="utf-8"))

    def ensure_schema(self) -> None:
        """Apply a fresh schema once and fail closed on an obsolete partial contract."""
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    to_regclass('public.rag_releases') IS NOT NULL AS schema_exists,
                    to_regclass('public.rag_releases') IS NOT NULL
                    AND (
                        SELECT COUNT(*) = 3
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'media_assets'
                          AND column_name IN (
                              'derived_content_sha256',
                              'derived_byte_length',
                              'derived_mime_type'
                          )
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_trigger AS database_trigger
                        JOIN pg_proc AS trigger_function
                          ON trigger_function.oid = database_trigger.tgfoid
                        WHERE database_trigger.tgname = 'media_assets_immutable'
                          AND NOT database_trigger.tgisinternal
                          AND trigger_function.proname = 'reject_media_asset_change'
                    ) AS schema_ready
                """
            )
            row = cursor.fetchone()
        if row is None or len(row) != 2:
            raise RagDatabaseError("database schema status is unavailable")
        if not bool(row[0]):
            self.migrate()
        elif not bool(row[1]):
            raise RagDatabaseError("database schema contract is outdated")

    def begin_release(self, bundle: RagReleaseBundle) -> str:
        if bundle.embedding_dimension != 768:
            raise RagDatabaseError("embedding dimension must be 768")
        self._assert_literal_counts(
            (
                bundle.movie_count,
                bundle.poster_row_count,
                bundle.metadata_passage_count,
                bundle.document_count,
                bundle.pdf_passage_count,
            )
        )
        self._assert_bundle_poster_semantics(
            (
                bundle.primary_poster_row_count,
                bundle.approved_poster_object_count,
                bundle.unavailable_poster_row_count,
            )
        )
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO rag_releases (
                    release_id, status, expected_movies, expected_assets,
                    expected_metadata_passages, expected_documents, expected_pdf_passages,
                    embedding_model, embedding_dimension, generation_model, access_mode
                ) VALUES (%s, 'loading', %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (release_id) DO NOTHING
                """,
                (
                    bundle.rag_release_id,
                    *_REQUIRED_COUNTS,
                    bundle.embedding_model,
                    bundle.embedding_dimension,
                    bundle.generation_model,
                    bundle.access_mode,
                ),
            )
            cursor.execute(
                """
                SELECT release.status, release.embedding_model, release.embedding_dimension,
                       (SELECT COUNT(*) FROM document_chunks AS chunk
                        WHERE chunk.release_id = release.release_id
                          AND chunk.embedding IS NOT NULL) AS embeddings
                FROM rag_releases AS release
                WHERE release.release_id = %s
                FOR UPDATE
                """,
                (bundle.rag_release_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise RagDatabaseError("release state is unavailable")
            state = self._state_from_row(row)
            if state.embedding_dimension != bundle.embedding_dimension:
                raise RagDatabaseError("embedding dimension is immutable")
            if state.embedding_model != bundle.embedding_model:
                if state.status != "loading" or state.embeddings:
                    raise RagDatabaseError(
                        "embedding model is immutable after first stored embedding"
                    )
                cursor.execute(
                    """
                    UPDATE rag_releases
                    SET embedding_model = %s
                    WHERE release_id = %s AND status = 'loading'
                    """,
                    (bundle.embedding_model, bundle.rag_release_id),
                )
        return bundle.rag_release_id

    def release_state(self, release_id: str) -> ReleaseState:
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT release.status, release.embedding_model, release.embedding_dimension,
                       (SELECT COUNT(*) FROM document_chunks AS chunk
                        WHERE chunk.release_id = release.release_id
                          AND chunk.embedding IS NOT NULL) AS embeddings
                FROM rag_releases AS release
                WHERE release.release_id = %s
                """,
                (release_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise RagDatabaseError("release state is unavailable")
        return self._state_from_row(row)

    def start_ingestion_run(self, release_id: str, run_id: str) -> None:
        if not run_id:
            raise RagDatabaseError("ingestion run ID must be non-empty")
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO ingestion_runs (release_id, run_id, status)
                VALUES (%s, %s, 'running')
                """,
                (release_id, run_id),
            )

    def finish_ingestion_run(
        self,
        release_id: str,
        run_id: str,
        *,
        status: str,
        embedded_count: int,
        skipped_count: int,
        error_summary: str | None,
    ) -> None:
        if status not in {"complete", "failed"}:
            raise RagDatabaseError("ingestion run status must be complete or failed")
        if embedded_count < 0 or skipped_count < 0:
            raise RagDatabaseError("ingestion run counts must be non-negative")
        if status == "complete" and error_summary is not None:
            raise RagDatabaseError("complete ingestion run cannot contain an error summary")
        if status == "failed" and not error_summary:
            raise RagDatabaseError("failed ingestion run requires an error summary")
        if error_summary is not None and len(error_summary) > 512:
            raise RagDatabaseError("ingestion error summary is too long")
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE ingestion_runs
                SET status = %s, embedded_count = %s, skipped_count = %s,
                    error_summary = %s, completed_at = now()
                WHERE release_id = %s AND run_id = %s AND status = 'running'
                """,
                (
                    status,
                    embedded_count,
                    skipped_count,
                    error_summary,
                    release_id,
                    run_id,
                ),
            )
            if hasattr(cursor, "rowcount") and cursor.rowcount != 1:
                raise RagDatabaseError("ingestion run is not running")

    def upsert_bundle_records(
        self, release_id: str, records: Iterable[Mapping[str, object]]
    ) -> None:
        with self._cursor() as cursor:
            self._lock_loading_release(cursor, release_id)
            for record in records:
                self._upsert_record(cursor, release_id, record)

    def pending_passages(self, release_id: str, limit: int = 100) -> list[dict[str, object]]:
        if limit < 1:
            raise RagDatabaseError("limit must be positive")
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT chunk.passage_id, chunk.movie_id, chunk.passage_kind,
                       COALESCE(NULLIF(movie.payload ->> 'chinese_title', ''),
                                NULLIF(movie.payload ->> 'english_title', ''),
                                chunk.movie_id) AS title,
                       chunk.body, chunk.content_sha256
                FROM document_chunks AS chunk
                JOIN movies AS movie
                  ON movie.release_id = chunk.release_id AND movie.movie_id = chunk.movie_id
                WHERE chunk.release_id = %s AND chunk.embedding IS NULL
                ORDER BY chunk.passage_id
                LIMIT %s
                """,
                (release_id, limit),
            )
            rows = cursor.fetchall()
        return [
            {
                "passage_id": row[0],
                "movie_id": row[1],
                "passage_kind": row[2],
                "title": row[3],
                "body": row[4],
                "content_sha256": row[5],
            }
            for row in rows
        ]

    def store_embedding(
        self,
        release_id: str,
        passage_id: str,
        content_sha256: str,
        embedding: Sequence[float],
        *,
        embedding_model: str,
        embedding_dimension: int,
    ) -> None:
        if len(embedding) != 768:
            raise RagDatabaseError("embedding must contain 768 values")
        with self._cursor() as cursor:
            self._lock_loading_embedding_contract(
                cursor,
                release_id,
                embedding_model,
                embedding_dimension,
            )
            cursor.execute(
                """
                UPDATE document_chunks
                SET embedding = %s::vector
                WHERE release_id = %s AND passage_id = %s AND content_sha256 = %s
                      AND embedding IS NULL
                """,
                (self._vector(embedding), release_id, passage_id, content_sha256),
            )
            if hasattr(cursor, "rowcount") and cursor.rowcount != 1:
                raise RagDatabaseError("passage content changed before embedding persistence")

    def activate_release(
        self,
        release_id: str,
        *,
        embedding_model: str,
        embedding_dimension: int,
    ) -> None:
        with self._cursor() as cursor:
            self._lock_loading_embedding_contract(
                cursor,
                release_id,
                embedding_model,
                embedding_dimension,
            )
            actual = self._release_stats(cursor, release_id)
            self._assert_literal_counts(
                (
                    actual.movies,
                    actual.assets,
                    actual.metadata_passages,
                    actual.documents,
                    actual.pdf_passages,
                )
            )
            approved_posters, unavailable_posters = self._poster_semantic_counts(
                cursor, release_id
            )
            self._assert_bundle_poster_semantics(
                (actual.assets, approved_posters, unavailable_posters)
            )
            expected_embeddings = _REQUIRED_COUNTS[2] + _REQUIRED_COUNTS[4]
            if actual.embeddings != expected_embeddings:
                raise RagDatabaseError(
                    f"embeddings: expected {expected_embeddings}, got {actual.embeddings}"
                )
            cursor.execute(
                """
                UPDATE rag_releases
                SET status = 'active', activated_at = now()
                WHERE release_id = %s AND status = 'loading'
                """,
                (release_id,),
            )

    def search(
        self,
        release_id: str,
        embedding: Sequence[float],
        limit: int = 5,
        *,
        question: str | None = None,
        embedding_model: str | None = None,
        embedding_dimension: int | None = None,
    ) -> list[dict[str, object]]:
        if len(embedding) != 768:
            raise RagDatabaseError("embedding must contain 768 values")
        if limit < 1:
            raise RagDatabaseError("limit must be positive")
        if question is not None:
            if not question.strip():
                raise RagDatabaseError("search question must be non-empty")
            if (
                not isinstance(embedding_model, str)
                or not embedding_model
                or embedding_dimension != 768
            ):
                raise RagDatabaseError("query embedding contract is invalid")
            return self._search_for_question(
                release_id,
                embedding,
                question,
                limit,
                embedding_model,
                embedding_dimension,
            )
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT chunk.passage_id, chunk.movie_id, chunk.passage_kind, chunk.body,
                       chunk.embedding <=> %s::vector AS distance
                FROM document_chunks AS chunk
                JOIN rag_releases AS release ON release.release_id = chunk.release_id
                WHERE chunk.release_id = %s AND release.status = 'active'
                      AND chunk.embedding IS NOT NULL
                ORDER BY chunk.embedding <=> %s::vector, chunk.passage_id
                LIMIT %s
                """,
                (self._vector(embedding), release_id, self._vector(embedding), limit),
            )
            rows = cursor.fetchall()
        return [
            {
                "passage_id": row[0],
                "movie_id": row[1],
                "passage_kind": row[2],
                "body": row[3],
                "distance": row[4],
            }
            for row in rows
        ]

    def _search_for_question(
        self,
        release_id: str,
        embedding: Sequence[float],
        question: str,
        limit: int,
        embedding_model: str,
        embedding_dimension: int,
    ) -> list[dict[str, object]]:
        """Rank exact ID/title movies before vector distance and return grounding records."""
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT release_id
                FROM rag_releases
                WHERE release_id = %s AND status = 'active'
                      AND embedding_model = %s AND embedding_dimension = %s
                FOR SHARE
                """,
                (release_id, embedding_model, embedding_dimension),
            )
            if cursor.fetchone() is None:
                raise RagDatabaseError("active release query embedding contract changed")
            cursor.execute(
                """
                WITH query_input AS (
                    SELECT %s::text AS question, %s::vector AS query_embedding
                ), scored AS (
                    SELECT chunk.passage_id, chunk.movie_id, chunk.passage_kind, chunk.body,
                           chunk.page_number, chunk.document_id, document.source_filename,
                           movie.payload,
                           EXISTS (
                               SELECT 1
                               FROM media_assets AS asset
                               WHERE asset.release_id = chunk.release_id
                                 AND asset.movie_id = chunk.movie_id
                                 AND asset.asset_type = 'poster'
                                 AND asset.is_primary
                                 AND asset.derived_object_uri =
                                     'assets/posters/derived/' || asset.movie_id || '.webp'
                                 AND asset.derived_content_sha256 ~ '^[0-9a-f]{64}$'
                                 AND asset.derived_byte_length > 0
                                 AND asset.derived_mime_type = 'image/webp'
                                 AND asset.payload ->> 'quality_status'
                                     IN ('machine_passed', 'manual_approved')
                           ) AS poster_available,
                           exact_match.exact_position,
                           chunk.embedding <=> query_input.query_embedding AS distance
                    FROM document_chunks AS chunk
                    JOIN rag_releases AS release
                      ON release.release_id = chunk.release_id AND release.status = 'active'
                     AND release.embedding_model = %s AND release.embedding_dimension = %s
                    JOIN movies AS movie
                      ON movie.release_id = chunk.release_id AND movie.movie_id = chunk.movie_id
                    LEFT JOIN movie_documents AS document
                      ON document.release_id = chunk.release_id
                     AND document.document_id = chunk.document_id
                    CROSS JOIN query_input
                    CROSS JOIN LATERAL (
                        SELECT MIN(term.position) AS exact_position
                        FROM (VALUES
                            (NULLIF(strpos(lower(query_input.question),
                                           lower(movie.movie_id)), 0)),
                            (CASE
                                WHEN COALESCE(movie.payload ->> 'chinese_title', '') <> ''
                                THEN NULLIF(strpos(lower(query_input.question),
                                                   lower(movie.payload ->> 'chinese_title')), 0)
                             END),
                            (CASE
                                WHEN COALESCE(movie.payload ->> 'english_title', '') <> ''
                                THEN NULLIF(strpos(lower(query_input.question),
                                                   lower(movie.payload ->> 'english_title')), 0)
                             END)
                        ) AS term(position)
                    ) AS exact_match
                    WHERE chunk.release_id = %s AND chunk.embedding IS NOT NULL
                )
                SELECT passage_id, movie_id, passage_kind, body, page_number, document_id,
                       source_filename, payload, poster_available, distance
                FROM scored
                ORDER BY CASE WHEN exact_position IS NULL THEN 1 ELSE 0 END,
                         exact_position NULLS LAST,
                         CASE WHEN exact_position IS NOT NULL AND passage_kind = 'metadata'
                              THEN 0 ELSE 1 END,
                         distance,
                         passage_id
                LIMIT %s
                """,
                (
                    question,
                    self._vector(embedding),
                    embedding_model,
                    embedding_dimension,
                    release_id,
                    limit,
                ),
            )
            rows = cursor.fetchall()
        results: list[dict[str, object]] = []
        for row in rows:
            if len(row) != 10 or not isinstance(row[7], Mapping):
                raise RagDatabaseError("search result is invalid")
            results.append(
                {
                    "passage_id": row[0],
                    "movie_id": row[1],
                    "passage_kind": row[2],
                    "body": row[3],
                    "page_number": row[4],
                    "document_id": row[5],
                    "source_filename": row[6],
                    "movie": dict(row[7]),
                    "poster_available": row[8],
                    "distance": row[9],
                }
            )
        return results

    def get_poster_asset(self, release_id: str, movie_id: str) -> dict[str, object] | None:
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT asset_id, movie_id, derived_object_uri, content_sha256,
                       derived_content_sha256, derived_byte_length, derived_mime_type,
                       payload ->> 'quality_status' AS quality_status,
                       COALESCE(NULLIF(payload ->> 'rights_status', ''), 'unknown')
                           AS rights_status
                FROM media_assets
                WHERE release_id = %s AND movie_id = %s
                      AND asset_type = 'poster' AND is_primary
                      AND derived_object_uri =
                          'assets/posters/derived/' || movie_id || '.webp'
                      AND derived_content_sha256 ~ '^[0-9a-f]{64}$'
                      AND derived_byte_length > 0
                      AND derived_mime_type = 'image/webp'
                      AND payload ->> 'quality_status'
                          IN ('machine_passed', 'manual_approved')
                """,
                (release_id, movie_id),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        if len(row) != 9:
            raise RagDatabaseError("poster asset record is invalid")
        return {
            "asset_id": row[0],
            "movie_id": row[1],
            "derived_object_uri": row[2],
            "content_sha256": row[3],
            "derived_content_sha256": row[4],
            "derived_byte_length": row[5],
            "derived_mime_type": row[6],
            "quality_status": row[7],
            "rights_status": row[8],
        }

    def release_stats(self, release_id: str) -> ReleaseStats:
        with self._cursor() as cursor:
            return self._release_stats(cursor, release_id)

    def _release_stats(self, cursor: Any, release_id: str) -> ReleaseStats:
        cursor.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM movies WHERE release_id = %s) AS movies,
                (SELECT COUNT(*) FROM media_assets WHERE release_id = %s) AS assets,
                (SELECT COUNT(*) FROM document_chunks WHERE release_id = %s
                    AND passage_kind = 'metadata') AS metadata_passages,
                (SELECT COUNT(*) FROM movie_documents WHERE release_id = %s) AS documents,
                (SELECT COUNT(*) FROM document_chunks WHERE release_id = %s
                    AND passage_kind = 'pdf') AS pdf_passages,
                (SELECT COUNT(*) FROM document_chunks WHERE release_id = %s
                    AND embedding IS NOT NULL) AS embeddings
            """,
            (release_id, release_id, release_id, release_id, release_id, release_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise RagDatabaseError("release statistics are unavailable")
        return ReleaseStats(*(int(value) for value in row))

    @staticmethod
    def _poster_semantic_counts(cursor: Any, release_id: str) -> tuple[int, int]:
        cursor.execute(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE asset_type = 'poster' AND is_primary
                      AND payload ->> 'quality_status'
                          IN ('machine_passed', 'manual_approved')
                      AND payload ->> 'source_is_primary' = 'false'
                      AND payload ->> 'rag_primary_policy' = 'one_state_row_per_movie'
                      AND content_sha256 ~ '^[0-9a-f]{64}$'
                      AND derived_object_uri =
                          'assets/posters/derived/' || movie_id || '.webp'
                      AND derived_content_sha256 ~ '^[0-9a-f]{64}$'
                      AND derived_byte_length > 0
                      AND derived_mime_type = 'image/webp'
                ) AS approved_poster_objects,
                COUNT(*) FILTER (
                    WHERE asset_type = 'poster' AND is_primary
                      AND payload ->> 'quality_status'
                          IN ('content_conflict', 'missing', 'placeholder')
                      AND payload ->> 'source_is_primary' = 'false'
                      AND payload ->> 'rag_primary_policy' = 'one_state_row_per_movie'
                      AND derived_object_uri = ''
                      AND derived_content_sha256 = ''
                      AND derived_byte_length IS NULL
                      AND derived_mime_type = ''
                ) AS unavailable_poster_rows
            FROM media_assets
            WHERE release_id = %s
            """,
            (release_id,),
        )
        row = cursor.fetchone()
        if row is None or len(row) != 2:
            raise RagDatabaseError("poster semantic counts are unavailable")
        return int(row[0]), int(row[1])

    @staticmethod
    def _assert_literal_counts(counts: tuple[int, int, int, int, int]) -> None:
        for label, expected, observed in zip(_COUNT_LABELS, _REQUIRED_COUNTS, counts, strict=True):
            if observed != expected:
                raise RagDatabaseError(f"{label}: expected {expected}, got {observed}")

    @staticmethod
    def _assert_bundle_poster_semantics(counts: tuple[int, int, int]) -> None:
        for label, expected, observed in zip(
            _POSTER_SEMANTIC_LABELS, _REQUIRED_POSTER_SEMANTICS, counts, strict=True
        ):
            if observed != expected:
                raise RagDatabaseError(f"{label}: expected {expected}, got {observed}")

    @staticmethod
    def _lock_loading_release(cursor: Any, release_id: str) -> None:
        cursor.execute(
            """
            SELECT release_id
            FROM rag_releases
            WHERE release_id = %s AND status = 'loading'
            FOR UPDATE
            """,
            (release_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise RagDatabaseError("release is not loading")

    @staticmethod
    def _lock_loading_embedding_contract(
        cursor: Any,
        release_id: str,
        embedding_model: str,
        embedding_dimension: int,
    ) -> None:
        if not embedding_model or embedding_dimension != 768:
            raise RagDatabaseError("release embedding contract is invalid")
        cursor.execute(
            """
            SELECT release_id
            FROM rag_releases
            WHERE release_id = %s AND embedding_model = %s
                  AND embedding_dimension = %s AND status = 'loading'
            FOR UPDATE
            """,
            (release_id, embedding_model, embedding_dimension),
        )
        row = cursor.fetchone()
        if row is None:
            raise RagDatabaseError("release is not loading or embedding contract changed")

    def _upsert_record(self, cursor: Any, release_id: str, record: Mapping[str, object]) -> None:
        kind = record.get("record_kind")
        payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if kind == "movie":
            payload_sha256 = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            cursor.execute(
                """
                INSERT INTO movies (release_id, movie_id, payload_sha256, payload)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (release_id, movie_id) DO UPDATE SET
                    payload_sha256 = EXCLUDED.payload_sha256,
                    payload = EXCLUDED.payload
                """,
                (release_id, self._text(record, "movie_id"), payload_sha256, payload),
            )
        elif kind == "poster":
            poster = self._poster_values(record)
            cursor.execute(
                """
                INSERT INTO media_assets (
                    release_id, asset_id, movie_id, asset_type, content_sha256,
                    original_object_uri, derived_object_uri, derived_content_sha256,
                    derived_byte_length, derived_mime_type, is_primary, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (release_id, asset_id) DO UPDATE SET
                    original_object_uri = EXCLUDED.original_object_uri,
                    derived_object_uri = EXCLUDED.derived_object_uri,
                    derived_content_sha256 = EXCLUDED.derived_content_sha256,
                    derived_byte_length = EXCLUDED.derived_byte_length,
                    derived_mime_type = EXCLUDED.derived_mime_type,
                    is_primary = EXCLUDED.is_primary,
                    payload = EXCLUDED.payload,
                    content_sha256 = EXCLUDED.content_sha256
                """,
                (
                    release_id,
                    self._text(record, "asset_id"),
                    *poster,
                    payload,
                ),
            )
        elif kind == "document":
            cursor.execute(
                """
                INSERT INTO movie_documents (
                    release_id, document_id, movie_id, content_sha256, source_filename,
                    rights_status, quality_status, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (release_id, document_id) DO UPDATE SET
                    source_filename = EXCLUDED.source_filename,
                    rights_status = EXCLUDED.rights_status,
                    quality_status = EXCLUDED.quality_status,
                    payload = EXCLUDED.payload,
                    content_sha256 = EXCLUDED.content_sha256
                """,
                (
                    release_id,
                    self._text(record, "document_id"),
                    self._text(record, "movie_id"),
                    self._text(record, "source_sha256"),
                    self._text(record, "source_filename"),
                    self._text(record, "rights_status"),
                    self._text(record, "quality_status"),
                    payload,
                ),
            )
        elif kind == "passage":
            document_id = str(record.get("document_id", "")) or None
            cursor.execute(
                """
                INSERT INTO document_chunks (
                    release_id, passage_id, movie_id, document_id, passage_kind,
                    page_number, body, content_sha256
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (release_id, passage_id) DO UPDATE SET
                    body = EXCLUDED.body,
                    content_sha256 = EXCLUDED.content_sha256
                """,
                (
                    release_id,
                    self._text(record, "passage_id"),
                    self._text(record, "movie_id"),
                    document_id,
                    self._text(record, "passage_kind"),
                    self._integer(record, "page_number"),
                    self._text(record, "body"),
                    self._text(record, "content_sha256"),
                ),
            )
        else:
            raise RagDatabaseError("unsupported bundle record kind")

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        try:
            with self.connection.transaction(), self.connection.cursor() as cursor:
                yield cursor
        except RagDatabaseError:
            raise
        except Exception as exc:
            raise RagDatabaseError("database operation failed") from exc

    @staticmethod
    def _text(record: Mapping[str, object], key: str) -> str:
        value = record.get(key)
        if not isinstance(value, str) or not value:
            raise RagDatabaseError(f"bundle record field must be non-empty text: {key}")
        return value

    @staticmethod
    def _integer(record: Mapping[str, object], key: str) -> int:
        value = record.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise RagDatabaseError(f"bundle record field must be a non-negative integer: {key}")
        return value

    @classmethod
    def _poster_values(cls, record: Mapping[str, object]) -> tuple[object, ...]:
        movie_id = cls._text(record, "movie_id")
        if record.get("asset_type", "poster") != "poster":
            raise RagDatabaseError("bundle poster asset type is invalid")
        if record.get("is_primary") is not True:
            raise RagDatabaseError("bundle poster primary state is invalid")
        quality_status = cls._text(record, "quality_status")
        content_sha256 = record.get("content_sha256")
        original_object_uri = record.get("original_object_uri", "")
        derived_object_uri = record.get("derived_object_uri", "")
        if not isinstance(content_sha256, str) or (
            content_sha256 == "" and quality_status != "missing"
        ):
            raise RagDatabaseError("bundle poster original hash is invalid")
        if content_sha256 and _SHA256.fullmatch(content_sha256) is None:
            raise RagDatabaseError("bundle poster original hash is invalid")
        if not isinstance(original_object_uri, str) or not isinstance(derived_object_uri, str):
            raise RagDatabaseError("bundle poster object identity is invalid")
        if quality_status in _APPROVED_POSTER_STATES:
            derived_content_sha256 = record.get("derived_content_sha256")
            derived_byte_length = record.get("derived_byte_length")
            derived_mime_type = record.get("derived_mime_type")
            if (
                derived_object_uri != f"assets/posters/derived/{movie_id}.webp"
                or not isinstance(derived_content_sha256, str)
                or _SHA256.fullmatch(derived_content_sha256) is None
                or not isinstance(derived_byte_length, int)
                or isinstance(derived_byte_length, bool)
                or derived_byte_length < 1
                or derived_mime_type != "image/webp"
            ):
                raise RagDatabaseError("bundle poster derivative identity is invalid")
        elif quality_status in _UNAVAILABLE_POSTER_STATES:
            if derived_object_uri != "" or any(
                field in record
                for field in (
                    "derived_content_sha256",
                    "derived_byte_length",
                    "derived_mime_type",
                )
            ):
                raise RagDatabaseError("unavailable poster has derived identity")
            derived_content_sha256 = ""
            derived_byte_length = None
            derived_mime_type = ""
        else:
            raise RagDatabaseError("bundle poster quality state is invalid")
        return (
            movie_id,
            "poster",
            content_sha256,
            original_object_uri,
            derived_object_uri,
            derived_content_sha256,
            derived_byte_length,
            derived_mime_type,
            True,
        )

    @staticmethod
    def _vector(embedding: Sequence[float]) -> str:
        try:
            values = [float(value) for value in embedding if not isinstance(value, bool)]
        except (TypeError, ValueError) as exc:
            raise RagDatabaseError("embedding values must be numeric") from exc
        if len(values) != len(embedding) or not all(math.isfinite(value) for value in values):
            raise RagDatabaseError("embedding values must be finite numbers")
        return Vector(values).to_text()

    @staticmethod
    def _state_from_row(row: Sequence[object]) -> ReleaseState:
        if len(row) != 4:
            raise RagDatabaseError("release state is invalid")
        status, model, dimension, embeddings = row
        if status not in {"loading", "active", "failed"}:
            raise RagDatabaseError("release status is invalid")
        if not isinstance(model, str) or not model:
            raise RagDatabaseError("release embedding model is invalid")
        if (
            not isinstance(dimension, int)
            or isinstance(dimension, bool)
            or not isinstance(embeddings, int)
            or isinstance(embeddings, bool)
            or embeddings < 0
        ):
            raise RagDatabaseError("release embedding state is invalid")
        return ReleaseState(status, model, dimension, embeddings)
