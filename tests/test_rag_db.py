"""Repository-boundary tests for the minimum PostgreSQL/pgvector RAG demo."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hk_movie_rag.rag_db import (
    DatabaseSettings,
    RagDatabaseError,
    RagRepository,
    connect_db,
)

EXPECTED_RELEASE = "v1.2-demo"
MIGRATION_PATH = Path(__file__).resolve().parents[1] / "migrations" / "0001_rag_demo.sql"


@pytest.fixture
def migration_statements() -> list[str]:
    """The executable DDL statements, normalized only for whitespace-insensitive inspection."""
    return [
        re.sub(r"\s+", " ", statement).strip()
        for statement in MIGRATION_PATH.read_text(encoding="utf-8").split(";")
        if statement.strip()
    ]


@pytest.fixture
def connection() -> RecordingConnection:
    return RecordingConnection()


@pytest.fixture
def repository(connection: RecordingConnection) -> RagRepository:
    return RagRepository(connection)


def test_migration_creates_vector_768_hnsw_and_all_six_tables(
    migration_statements: list[str],
) -> None:
    """Breaks if the database cannot store the declared 768-D release graph efficiently."""
    tables = {
        match.group(1)
        for statement in migration_statements
        if (match := re.match(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", statement, re.IGNORECASE))
    }
    migration = "\n".join(migration_statements)

    assert tables == {
        "rag_releases",
        "ingestion_runs",
        "movies",
        "media_assets",
        "movie_documents",
        "document_chunks",
    }
    assert "CREATE EXTENSION IF NOT EXISTS vector" in migration
    assert "embedding vector(768)" in migration
    assert "USING hnsw" in migration


def test_migration_enforces_release_bound_content_and_one_primary_poster(
    migration_statements: list[str],
) -> None:
    """Breaks if an ingestion can cross releases, mutate content, or select two posters."""
    migration = "\n".join(migration_statements)

    assert "FOREIGN KEY (release_id, movie_id)" in migration
    assert "content_sha256" in migration
    assert "WHERE is_primary AND asset_type = 'poster'" in migration


def test_settings_use_cloud_run_socket_and_do_not_echo_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Breaks if Cloud Run loses its Unix-socket route or configuration leaks a password."""
    monkeypatch.setenv("DB_NAME", "rag")
    monkeypatch.setenv("DB_USER", "rag_user")
    monkeypatch.setenv("DB_PASSWORD", "correct-horse-battery-staple")
    monkeypatch.setenv("INSTANCE_CONNECTION_NAME", "project:region:instance")
    monkeypatch.setenv("DB_HOST", "must-not-be-used")

    settings = DatabaseSettings.from_env()

    assert settings.connection_kwargs() == {
        "dbname": "rag",
        "user": "rag_user",
        "password": "correct-horse-battery-staple",
        "host": "/cloudsql/project:region:instance",
    }

    monkeypatch.delenv("DB_NAME")
    with pytest.raises(RagDatabaseError) as raised:
        DatabaseSettings.from_env()
    assert "correct-horse-battery-staple" not in str(raised.value)


def test_connect_uses_explicit_local_host_and_port_only_without_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the local-test connection omits the explicitly configured endpoint."""
    received: dict[str, object] = {}
    sentinel = object()

    def record_connect(**kwargs: object) -> object:
        received.update(kwargs)
        return sentinel

    monkeypatch.setattr("hk_movie_rag.rag_db.psycopg.connect", record_connect)
    settings = DatabaseSettings(
        dbname="rag", user="rag_user", password="secret", host="127.0.0.1", port=5433
    )

    assert connect_db(settings) is sentinel
    assert received == {
        "dbname": "rag",
        "user": "rag_user",
        "password": "secret",
        "host": "127.0.0.1",
        "port": 5433,
    }


def test_migrate_submits_the_full_ddl_as_one_transactional_operation(
    repository: RagRepository, connection: RecordingConnection
) -> None:
    """Breaks if deploying the repository skips the versioned schema migration."""
    repository.migrate()

    assert len(connection.calls) == 1
    assert "CREATE TABLE document_chunks" in connection.calls[0].sql


def test_begin_release_and_upsert_records_use_bound_parameterized_rows(
    repository: RagRepository, connection: RecordingConnection
) -> None:
    """Breaks if bundle records are interpolated, skipped, or written outside their release."""
    repository.begin_release(_bundle())
    repository.upsert_bundle_records(
        EXPECTED_RELEASE,
        [
            {"record_kind": "movie", "movie_id": "1978_ZQ_001", "chinese_title": "醉拳"},
            {
                "record_kind": "poster",
                "asset_id": "poster:1978_ZQ_001:v1",
                "movie_id": "1978_ZQ_001",
                "content_sha256": "a" * 64,
                "original_object_uri": "gs://demo/poster.jpg",
                "derived_object_uri": "gs://demo/poster.webp",
                "is_primary": True,
            },
            {
                "record_kind": "document",
                "document_id": "drunken-master",
                "movie_id": "1978_ZQ_001",
                "source_sha256": "b" * 64,
                "source_filename": "drunken.pdf",
                "rights_status": "restricted",
                "quality_status": "manual_approved",
            },
            {
                "record_kind": "passage",
                "passage_id": "metadata:1978_ZQ_001",
                "passage_kind": "metadata",
                "movie_id": "1978_ZQ_001",
                "document_id": "",
                "page_number": 0,
                "body": "chinese_title: 醉拳",
                "content_sha256": "c" * 64,
            },
        ],
    )

    writes = [call for call in connection.calls if call.params]
    assert len(writes) == 5
    assert all("醉拳" not in call.sql for call in writes)
    assert {call.params[0] for call in writes} == {EXPECTED_RELEASE}
    assert any("INSERT INTO document_chunks" in call.sql for call in writes)


def test_activate_release_requires_exact_counts(repository: RagRepository) -> None:
    """Breaks if a partial metadata ingest can become an active searchable release."""
    repository.connection.expected_counts = (4658, 4658, 4658, 2, 6)
    repository.connection.actual_counts = (4658, 4658, 4657, 2, 6, 4663)

    with pytest.raises(RagDatabaseError, match="metadata passages: expected 4658, got 4657"):
        repository.activate_release(EXPECTED_RELEASE)


def test_activate_release_requires_one_embedding_per_passage(repository: RagRepository) -> None:
    """Breaks if a release becomes active while any bundle passage lacks an embedding."""
    repository.connection.expected_counts = (2, 2, 2, 1, 3)
    repository.connection.actual_counts = (2, 2, 2, 1, 3, 4)

    with pytest.raises(RagDatabaseError, match="embeddings: expected 5, got 4"):
        repository.activate_release(EXPECTED_RELEASE)


def test_sql_failure_rolls_back_and_never_exposes_connection_details(
    repository: RagRepository,
) -> None:
    """Breaks if a database exception can leave a partial write or leak its connection string."""
    repository.connection.fail_next_execute = True

    with pytest.raises(RagDatabaseError) as raised:
        repository.begin_release(_bundle())

    assert repository.connection.rolled_back
    assert "postgresql://rag_user:secret@localhost/rag" not in str(raised.value)


def test_passages_embeddings_search_and_poster_reads_share_release_boundary(
    repository: RagRepository,
) -> None:
    """Breaks if reads or embedding writes can escape the requested release."""
    repository.connection.pending_rows = [
        ("metadata:1978_ZQ_001", "1978_ZQ_001", "metadata", "text", "d" * 64)
    ]
    repository.connection.search_rows = [
        ("metadata:1978_ZQ_001", "1978_ZQ_001", "metadata", "text", 0.25)
    ]
    repository.connection.poster_row = ("poster:1978_ZQ_001:v1", "gs://demo/poster.webp")

    assert repository.pending_passages(EXPECTED_RELEASE) == [
        {
            "passage_id": "metadata:1978_ZQ_001",
            "movie_id": "1978_ZQ_001",
            "passage_kind": "metadata",
            "body": "text",
            "content_sha256": "d" * 64,
        }
    ]
    repository.store_embedding(EXPECTED_RELEASE, "metadata:1978_ZQ_001", "d" * 64, [0.1] * 768)
    assert repository.search(EXPECTED_RELEASE, [0.1] * 768, limit=1) == [
        {
            "passage_id": "metadata:1978_ZQ_001",
            "movie_id": "1978_ZQ_001",
            "passage_kind": "metadata",
            "body": "text",
            "distance": 0.25,
        }
    ]
    assert repository.get_poster_asset(EXPECTED_RELEASE, "1978_ZQ_001") == {
        "asset_id": "poster:1978_ZQ_001:v1",
        "derived_object_uri": "gs://demo/poster.webp",
    }

    scoped = [call.params for call in repository.connection.calls if call.params]
    assert scoped and all(EXPECTED_RELEASE in params for params in scoped)


@dataclass(frozen=True)
class _Bundle:
    rag_release_id: str = EXPECTED_RELEASE
    movie_count: int = 4658
    poster_row_count: int = 4658
    metadata_passage_count: int = 4658
    document_count: int = 2
    pdf_passage_count: int = 6
    embedding_model: str = "gemini-embedding-2"
    embedding_dimension: int = 768
    generation_model: str = "gemini-3.5-flash-lite"
    access_mode: str = "restricted_demo"


def _bundle() -> _Bundle:
    return _Bundle()


@dataclass(frozen=True)
class SqlCall:
    sql: str
    params: tuple[object, ...]


@dataclass
class RecordingConnection:
    """Small psycopg-shaped boundary double; each query receives real SQL and parameters."""

    calls: list[SqlCall] = field(default_factory=list)
    expected_counts: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    actual_counts: tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)
    pending_rows: list[tuple[object, ...]] = field(default_factory=list)
    search_rows: list[tuple[object, ...]] = field(default_factory=list)
    poster_row: tuple[object, ...] | None = None
    rolled_back: bool = False
    fail_next_execute: bool = False

    @contextmanager
    def transaction(self) -> Iterator[RecordingConnection]:
        try:
            yield self
        except Exception:
            self.rollback()
            raise

    @contextmanager
    def cursor(self) -> Iterator[RecordingCursor]:
        yield RecordingCursor(self)

    def rollback(self) -> None:
        self.rolled_back = True


class RecordingCursor:
    def __init__(self, connection: RecordingConnection) -> None:
        self.connection = connection
        self.sql = ""

    def execute(self, sql: str, params: tuple[object, ...] | None = None) -> None:
        if self.connection.fail_next_execute:
            self.connection.fail_next_execute = False
            raise RuntimeError("postgresql://rag_user:secret@localhost/rag")
        self.sql = sql
        self.connection.calls.append(SqlCall(sql, params or ()))

    def fetchone(self) -> tuple[object, ...] | None:
        if "expected_movies" in self.sql:
            return self.connection.expected_counts
        if "metadata_passages" in self.sql:
            return self.connection.actual_counts
        return self.connection.poster_row

    def fetchall(self) -> list[tuple[object, ...]]:
        if "embedding IS NULL" in self.sql:
            return self.connection.pending_rows
        if "ORDER BY chunk.embedding" in self.sql:
            return self.connection.search_rows
        return []
