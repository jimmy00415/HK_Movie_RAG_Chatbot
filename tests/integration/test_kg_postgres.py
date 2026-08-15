"""Opt-in, destructive-only-to-its-own-database PostgreSQL 16 graph proof.

The caller must provide a freshly created loopback database whose name contains
the delimited token ``test`` or ``disposable``.  The fixture never creates,
drops, or targets a database itself and never renders the supplied URL.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from psycopg import connect
from psycopg.types.json import Jsonb

import hk_movie_rag.kg_db as kg_db_module
from hk_movie_rag.kg_bundle import (
    VerifiedGraphProjection,
    build_graph_projection,
    verify_graph_projection,
)
from hk_movie_rag.kg_canonical import (
    canonical_json_bytes,
    genre_entity_id,
    normalize_query_key,
    person_entity_id,
)
from hk_movie_rag.kg_db import (
    GraphBinding,
    GraphConflictError,
    GraphProjectionStats,
    GraphRepository,
    GraphValidationError,
)
from hk_movie_rag.kg_policy import load_graph_normalization_policy_bytes
from hk_movie_rag.kg_projection import MOVIE_FIELDS, derive_graph_projection
from hk_movie_rag.kg_types import GraphOccurrenceRecord, GraphProjectionRecords
from hk_movie_rag.rag_payload import build_rag_movie_record, rag_movie_payload_sha256

_DATABASE_URL_ENV = "HK_MOVIE_RAG_TEST_DATABASE_URL"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SAFE_DATABASE_NAME_RE = re.compile(r"[a-zA-Z0-9_]+\Z")
_DISPOSABLE_TOKEN_RE = re.compile(r"(?:^|_)(?:test|disposable)(?:_|$)", re.IGNORECASE)
_FORBIDDEN_DSN_TOKENS = (
    "cloudsql",
    "cloud_sql",
    "/cloudsql/",
    "googleapis.com",
    "unix_sock",
    "unix_socket",
    "hostaddr=",
    "service=",
    "options=",
)
_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION_ROOT = _ROOT / "src" / "hk_movie_rag" / "migrations"
_MIGRATION_NAMES = (
    "0001_rag_demo.sql",
    "0002_movie_facets.sql",
    "0003_poster_byte_ceiling.sql",
    "0004_knowledge_graph.sql",
)
_NORMALIZATION_POLICY_PATH = _ROOT / "config" / "kg" / "normalization.v1.json"
_RECOMMENDATION_POLICY_PATH = _ROOT / "config" / "kg" / "recommendation.v1.json"
_POLICY = load_graph_normalization_policy_bytes(
    files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
)
_BINDING = GraphBinding("v1.2-kg1", "a" * 64, "v1.2-demo")
_SHA_B = "b" * 64
_SHA_C = "c" * 64


class DisposableDatabaseUrlError(ValueError):
    """A supplied integration URL is not proven disposable and loopback-only."""


def _validate_disposable_database_url(raw: object) -> str:
    message = "Task 7 database URL is not an explicit loopback disposable test database"
    if type(raw) is not str or not raw or len(raw) > 2_048:
        raise DisposableDatabaseUrlError(message)
    try:
        raw.encode("ascii", errors="strict")
    except UnicodeEncodeError:
        raise DisposableDatabaseUrlError(message) from None
    lowered = raw.casefold()
    if any(token in lowered for token in _FORBIDDEN_DSN_TOKENS):
        raise DisposableDatabaseUrlError(message)
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        host = parsed.hostname
        username = parsed.username
        password = parsed.password
    except (TypeError, ValueError):
        raise DisposableDatabaseUrlError(message) from None
    if (
        parsed.scheme not in {"postgres", "postgresql"}
        or host is None
        or host.casefold() not in _LOOPBACK_HOSTS
        or port is None
        or not 1 <= port <= 65_535
        or username is None
        or not unquote(username)
        or password is None
        or not unquote(password)
        or parsed.query
        or parsed.fragment
    ):
        raise DisposableDatabaseUrlError(message)
    database_name = unquote(parsed.path.removeprefix("/"))
    if (
        not database_name
        or "/" in database_name
        or "\\" in database_name
        or _SAFE_DATABASE_NAME_RE.fullmatch(database_name) is None
        or _DISPOSABLE_TOKEN_RE.search(database_name) is None
    ):
        raise DisposableDatabaseUrlError(message)
    return raw


def _guarded_database_name(raw: str) -> str:
    guarded = _validate_disposable_database_url(raw)
    return unquote(urlsplit(guarded).path.removeprefix("/"))


@pytest.fixture(scope="module")
def disposable_database_url() -> str:
    raw = os.environ.get(_DATABASE_URL_ENV)
    if raw is None:
        pytest.skip(f"{_DATABASE_URL_ENV} is absent; disposable PostgreSQL is opt-in")
    return _validate_disposable_database_url(raw)


@pytest.mark.parametrize(
    "unsafe",
    [
        None,
        "",
        "postgresql://task7:secret@db.example.com:5432/hk_movie_rag_task7_test",
        "postgresql://task7:secret@localhost.evil:5432/hk_movie_rag_task7_test",
        "postgresql://task7:secret@localhost:5432/hk_movie_rag",
        "postgresql://task7:secret@localhost:5432/contest",
        "postgresql://task7:secret@localhost:5432/protest",
        "postgresql://task7:secret@localhost:5432/productiontest",
        "postgresql://task7:secret@localhost:5432/testproduction",
        "postgresql://task7:secret@localhost/hk_movie_rag_task7_test",
        "postgresql://task7@localhost:5432/hk_movie_rag_task7_test",
        "postgresql://localhost:5432/hk_movie_rag_task7_test",
        "postgresql://task7:secret@localhost:5432/cloudsql_test",
        "postgresql://task7:secret@localhost:5432/hk_movie_rag_task7_test?host=/cloudsql/x",
        "postgresql://task7:secret@localhost:5432/hk_movie_rag_task7_test?service=prod",
        "postgresql://task7:secret@localhost:5432/hk_movie_rag_task7_test#prod",
        "mysql://task7:secret@localhost:5432/hk_movie_rag_task7_test",
        "postgresql://task7:secret@localhost:70000/hk_movie_rag_task7_test",
    ],
)
def test_disposable_database_url_guard_rejects_unsafe_targets_without_echo(
    unsafe: object,
) -> None:
    with pytest.raises(DisposableDatabaseUrlError) as captured:
        _validate_disposable_database_url(unsafe)
    rendered = str(captured.value)
    assert "secret" not in rendered
    assert "postgresql" not in rendered
    assert "cloudsql" not in rendered.casefold()


@pytest.mark.parametrize(
    "safe",
    [
        "postgresql://task7:local-only@127.0.0.1:55432/hk_movie_rag_task7_test",
        "postgres://task7:local-only@localhost:5432/task7_disposable",
        "postgresql://task7:local-only@[::1]:5432/test_hk_movie_rag",
    ],
)
def test_disposable_database_url_guard_accepts_delimited_loopback_test_names(
    safe: str,
) -> None:
    assert _validate_disposable_database_url(safe) == safe


def test_packaged_migration_chain_is_exactly_0001_through_0004() -> None:
    assert (
        tuple(path.name for path in sorted(_MIGRATION_ROOT.glob("[0-9][0-9][0-9][0-9]_*.sql")))
        == _MIGRATION_NAMES
    )


def _movie(
    movie_id: str,
    chinese_title: str,
    release_date: str,
    *,
    director: str,
    screenwriter: str,
    cast_value: str,
    genre: str,
) -> dict[str, str]:
    return {
        "movie_id": movie_id,
        "chinese_title": chinese_title,
        "english_title": f"{chinese_title} English",
        "release_date": release_date,
        "production_region": "香港",
        "director": director,
        "screenwriter": screenwriter,
        "cast": cast_value,
        "genre": genre,
        "runtime_minutes": "100",
        "production_company": "Task 7 Test Studio",
        "data_source": "disposable canonical integration fixture",
    }


_FULL_DIRECTORS = "Director One、Director Two"
_FULL_WRITERS = "Writer One、Writer Two"
_FULL_CAST = "Cast A、Cast B、Cast C、Cast D"
_FULL_GENRES = "Action、Comedy、Drama"
_MOVIE_ROWS = (
    _movie(
        "1978_TASK7_ANCHOR",
        "錨點電影",
        "1978-01-01",
        director=_FULL_DIRECTORS,
        screenwriter=_FULL_WRITERS,
        cast_value=_FULL_CAST,
        genre=_FULL_GENRES,
    ),
    _movie(
        "1982_TASK7_GOOD",
        "完整候選甲",
        "1982-01-01",
        director=_FULL_DIRECTORS,
        screenwriter=_FULL_WRITERS,
        cast_value=_FULL_CAST,
        genre=_FULL_GENRES,
    ),
    _movie(
        "1984_TASK7_NEAR",
        "完整候選乙",
        "1984-01-01",
        director=_FULL_DIRECTORS,
        screenwriter=_FULL_WRITERS,
        cast_value=_FULL_CAST,
        genre=_FULL_GENRES,
    ),
    _movie(
        "1986_TASK7_MISSING_METADATA",
        "缺失元資料",
        "1986-01-01",
        director="Director One",
        screenwriter="Unique Missing Writer",
        cast_value="Unique Missing Cast",
        genre="UniqueMissingGenre",
    ),
    _movie(
        "1988_TASK7_DUPLICATE_METADATA",
        "重複元資料",
        "1988-01-01",
        director="Director One",
        screenwriter="Unique Duplicate Writer",
        cast_value="Unique Duplicate Cast",
        genre="UniqueDuplicateGenre",
    ),
    _movie(
        "1990_TASK7_SEMANTIC_DECOY",
        "語義誘餌",
        "1990-01-01",
        director="Unshared Director",
        screenwriter="Unshared Writer",
        cast_value="Unshared Cast",
        genre="UnsharedGenre",
    ),
)
_ANCHOR_ID = "movie:1978_TASK7_ANCHOR"
_GOOD_ID = "movie:1982_TASK7_GOOD"
_NEAR_ID = "movie:1984_TASK7_NEAR"
_MISSING_ID = "movie:1986_TASK7_MISSING_METADATA"
_DUPLICATE_ID = "movie:1988_TASK7_DUPLICATE_METADATA"
_DECOY_ID = "movie:1990_TASK7_SEMANTIC_DECOY"


def _vector(first: float, second: float) -> str:
    return "[" + ",".join((str(first), str(second), *("0.0" for _ in range(766)))) + "]"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _occurrence_payload(value: GraphOccurrenceRecord) -> dict[str, object]:
    return {
        "source_movie_id": value.source_movie_id,
        "source_field": value.source_field,
        "source_position": value.source_position,
        "source_label": value.source_label,
        "source_value_sha256": value.source_value_sha256,
    }


def _projection_counts(records: GraphProjectionRecords) -> dict[str, object]:
    entity_type = {item.entity_id: item.entity_type for item in records.entities}
    entities = Counter(item.entity_type for item in records.entities)
    aliases = Counter(entity_type[item.entity_id] for item in records.aliases)
    edges = Counter(item.predicate for item in records.edges)
    return {
        "entities": {
            "movie": entities["movie"],
            "person": entities["person"],
            "genre": entities["genre"],
            "total": len(records.entities),
        },
        "aliases": {
            "movie": aliases["movie"],
            "person": aliases["person"],
            "genre": aliases["genre"],
            "total": len(records.aliases),
        },
        "edges": {
            "ACTED_IN": edges["ACTED_IN"],
            "DIRECTED_BY": edges["DIRECTED_BY"],
            "HAS_GENRE": edges["HAS_GENRE"],
            "WRITTEN_BY": edges["WRITTEN_BY"],
            "total": len(records.edges),
        },
    }


def _apply_migrations_and_fixture(
    connection: Any, *, include_graph: bool = True
) -> GraphProjectionRecords:
    records = derive_graph_projection(
        _MOVIE_ROWS,
        projection_id=_BINDING.projection_id,
        rag_release_id=_BINDING.rag_release_id,
        policy=_POLICY,
    )
    counts = _projection_counts(records)
    payloads = {row["movie_id"]: build_rag_movie_record(row) for row in _MOVIE_ROWS}
    tiers = {
        "1978_TASK7_ANCHOR": "S",
        "1982_TASK7_GOOD": "S",
        "1984_TASK7_NEAR": "S",
        "1986_TASK7_MISSING_METADATA": "A",
        "1988_TASK7_DUPLICATE_METADATA": "B",
        "1990_TASK7_SEMANTIC_DECOY": "S",
    }
    metadata_vectors = {
        "1978_TASK7_ANCHOR": _vector(0.5, 0.5),
        "1982_TASK7_GOOD": _vector(0.0, 1.0),
        "1984_TASK7_NEAR": _vector(1.0, 0.0),
        "1988_TASK7_DUPLICATE_METADATA": _vector(0.5, 0.5),
        "1990_TASK7_SEMANTIC_DECOY": _vector(1.0, 0.0),
    }
    with connection.transaction():  # noqa: SIM117 - cursor must share this transaction
        with connection.cursor() as cursor:
            for name in _MIGRATION_NAMES:
                cursor.execute((_MIGRATION_ROOT / name).read_text(encoding="utf-8"))
            metadata_count = len(metadata_vectors) + 1
            cursor.execute(
                """
                INSERT INTO rag_releases(
                    release_id, status, expected_movies, expected_assets,
                    expected_metadata_passages, expected_documents,
                    expected_pdf_passages, embedding_model, embedding_dimension,
                    generation_model, access_mode, activated_at
                ) VALUES (%s, 'active', %s, 0, %s, 1, 1, %s, 768, %s, %s, now())
                """,
                (
                    _BINDING.rag_release_id,
                    len(payloads),
                    metadata_count,
                    "gemini-embedding-2",
                    "gemini-2.5-flash",
                    "private_demo",
                ),
            )
            for movie_id, payload in payloads.items():
                cursor.execute(
                    "INSERT INTO movies(release_id, movie_id, payload_sha256, payload) "
                    "VALUES (%s, %s, %s, %s)",
                    (
                        _BINDING.rag_release_id,
                        movie_id,
                        rag_movie_payload_sha256(payload),
                        Jsonb(payload),
                    ),
                )
                cursor.execute(
                    """
                    INSERT INTO movie_facets(
                        release_id, movie_id, content_sha256, tier, tier_reason,
                        human_review, pilot_movie, pilot_evidence
                    ) VALUES (%s, %s, %s, %s, %s, %s, false, NULL)
                    """,
                    (
                        _BINDING.rag_release_id,
                        movie_id,
                        _sha(f"facet:{movie_id}"),
                        tiers[movie_id],
                        "Task 7 disposable tier",
                        "Task 7 disposable review",
                    ),
                )
            for movie_id, embedding in metadata_vectors.items():
                body = f"metadata passage for {movie_id}"
                cursor.execute(
                    """
                    INSERT INTO document_chunks(
                        release_id, passage_id, movie_id, document_id, passage_kind,
                        page_number, body, content_sha256, embedding
                    ) VALUES (%s, %s, %s, NULL, 'metadata', 0, %s, %s, %s::vector)
                    """,
                    (
                        _BINDING.rag_release_id,
                        f"metadata:{movie_id}",
                        movie_id,
                        body,
                        _sha(body),
                        embedding,
                    ),
                )
            duplicate_body = "second metadata passage must fail closed"
            cursor.execute(
                """
                INSERT INTO document_chunks(
                    release_id, passage_id, movie_id, document_id, passage_kind,
                    page_number, body, content_sha256, embedding
                ) VALUES (%s, %s, %s, NULL, 'metadata', 0, %s, %s, %s::vector)
                """,
                (
                    _BINDING.rag_release_id,
                    "metadata:duplicate:second",
                    "1988_TASK7_DUPLICATE_METADATA",
                    duplicate_body,
                    _sha(duplicate_body),
                    _vector(0.25, 0.75),
                ),
            )
            document_body = "PDF decoy must never influence recommendation distance"
            cursor.execute(
                """
                INSERT INTO movie_documents(
                    release_id, document_id, movie_id, content_sha256,
                    source_filename, rights_status, quality_status, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    _BINDING.rag_release_id,
                    "doc:task7-pdf-decoy",
                    "1982_TASK7_GOOD",
                    _sha(document_body),
                    "task7-decoy.pdf",
                    "test_only",
                    "machine_passed",
                    Jsonb({"fixture": "pdf_decoy"}),
                ),
            )
            cursor.execute(
                """
                INSERT INTO document_chunks(
                    release_id, passage_id, movie_id, document_id, passage_kind,
                    page_number, body, content_sha256, embedding
                ) VALUES (%s, %s, %s, %s, 'pdf', 1, %s, %s, %s::vector)
                """,
                (
                    _BINDING.rag_release_id,
                    "pdf:task7-decoy:1",
                    "1982_TASK7_GOOD",
                    "doc:task7-pdf-decoy",
                    document_body,
                    _sha(document_body),
                    _vector(1.0, 0.0),
                ),
            )
            if not include_graph:
                return records
            cursor.execute(
                """
                INSERT INTO kg_projections(
                    projection_id, rag_release_id, schema_version,
                    release_manifest_file_sha256, upstream_source_manifest_sha256,
                    movies_artifact_sha256, rag_config_sha256, rag_movie_set_sha256,
                    normalization_policy_sha256, recommendation_policy_sha256,
                    projection_digest, expected_counts, actual_counts, status
                ) VALUES (%s, %s, '1.0', %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, 'loading')
                """,
                (
                    _BINDING.projection_id,
                    _BINDING.rag_release_id,
                    _SHA_B,
                    _SHA_B,
                    _SHA_B,
                    _SHA_B,
                    _SHA_B,
                    _SHA_B,
                    _SHA_B,
                    _BINDING.projection_digest,
                    Jsonb(counts),
                ),
            )
            for entity in records.entities:
                cursor.execute(
                    """
                    INSERT INTO kg_entities(
                        projection_id, rag_release_id, entity_id, entity_type,
                        canonical_label, canonical_key, identity_status,
                        movie_payload_sha256, evidence_set_sha256, payload
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        entity.projection_id,
                        _BINDING.rag_release_id,
                        entity.entity_id,
                        entity.entity_type,
                        entity.canonical_label,
                        entity.canonical_key,
                        entity.identity_status,
                        entity.movie_payload_sha256,
                        entity.evidence_set_sha256,
                        Jsonb(dict(entity.payload)),
                    ),
                )
            for alias in records.aliases:
                cursor.execute(
                    """
                    INSERT INTO kg_aliases(
                        projection_id, alias_id, entity_id, source_label,
                        normalized_exact_key, simplified_query_key, source_fields,
                        occurrence_count, source_occurrences, evidence_set_sha256
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        alias.projection_id,
                        alias.alias_id,
                        alias.entity_id,
                        alias.source_label,
                        alias.normalized_exact_key,
                        alias.simplified_query_key,
                        list(alias.source_fields),
                        alias.occurrence_count,
                        Jsonb([_occurrence_payload(item) for item in alias.source_occurrences]),
                        alias.evidence_set_sha256,
                    ),
                )
            for edge in records.edges:
                cursor.execute(
                    """
                    INSERT INTO kg_edges(
                        projection_id, edge_id, rag_release_id, subject_entity_id,
                        predicate, object_entity_id, source_movie_id, source_field,
                        source_value_sha256, source_token_positions, occurrence_count,
                        edge_payload_sha256
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        edge.projection_id,
                        edge.edge_id,
                        edge.rag_release_id,
                        edge.subject_entity_id,
                        edge.predicate,
                        edge.object_entity_id,
                        edge.source_movie_id,
                        edge.source_field,
                        edge.source_value_sha256,
                        list(edge.source_token_positions),
                        edge.occurrence_count,
                        edge.edge_payload_sha256,
                    ),
                )
            cursor.execute(
                """
                UPDATE kg_projections
                   SET status = 'active', actual_counts = %s, activated_at = now()
                 WHERE projection_id = %s
                """,
                (Jsonb(counts), _BINDING.projection_id),
            )
            cursor.execute(
                "ANALYZE movies; ANALYZE movie_facets; ANALYZE document_chunks; "
                "ANALYZE kg_projections; ANALYZE kg_entities; ANALYZE kg_aliases; ANALYZE kg_edges"
            )
    return records


def _build_dynamically_authorized_projection(
    tmp_path: Path,
) -> tuple[VerifiedGraphProjection, Path]:
    source_root = tmp_path / "source"
    release_dir = source_root / "data" / "release" / "v1.2"
    release_dir.mkdir(parents=True)
    movies_path = release_dir / "movies.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            list(_MOVIE_ROWS), schema=pa.schema([(name, pa.string()) for name in MOVIE_FIELDS])
        ),
        movies_path,
    )
    movies_bytes = movies_path.read_bytes()
    release_manifest = {
        "artifacts": [
            {
                "relative_path": "data/release/v1.2/movies.parquet",
                "row_count": len(_MOVIE_ROWS),
                "schema_path": "schemas/movie.schema.json",
                "sha256": hashlib.sha256(movies_bytes).hexdigest(),
                "size_bytes": len(movies_bytes),
            }
        ],
        "expected_counts": {
            "audit_rows": 0,
            "pilot_movies": 0,
            "quarantine_movies": 0,
            "release_movies": len(_MOVIE_ROWS),
            "tier_counts": {},
        },
        "poster_state_counts": {
            "content_conflict": 0,
            "machine_passed": 0,
            "missing": 0,
            "placeholder": 0,
        },
        "release_version": "v1.2",
        "source_generated_at": "2000-01-01T00:00:00+00:00",
        "source_manifest_sha256": "a" * 64,
    }
    release_manifest_path = release_dir / "release_manifest.json"
    release_manifest_path.write_bytes(canonical_json_bytes(release_manifest) + b"\n")
    rag_config = tmp_path / "rag_demo.yaml"
    rag_config.write_text(
        'schema_version: "1.1"\n'
        f"rag_release_id: {_BINDING.rag_release_id}\n"
        "parent_release_manifest_sha256: "
        f"{hashlib.sha256(release_manifest_path.read_bytes()).hexdigest()}\n",
        encoding="utf-8",
        newline="\n",
    )
    result = build_graph_projection(
        source_root,
        rag_config,
        _NORMALIZATION_POLICY_PATH,
        _RECOMMENDATION_POLICY_PATH,
        tmp_path / "bundle",
    )
    authority_path = tmp_path / "dynamic-authority.json"
    authority_path.write_bytes(result.manifest_bytes)
    return (
        verify_graph_projection(result.manifest_path, expected_authority_path=authority_path),
        authority_path,
    )


@dataclass(frozen=True, slots=True)
class _RecordedSql:
    marker: str
    sql: str
    params: tuple[object, ...]


class _RecordingCursor:
    def __init__(self, inner: Any, calls: list[_RecordedSql]) -> None:
        self._inner = inner
        self._calls = calls

    def execute(self, sql: object, params: Sequence[object] | None = None) -> Any:
        rendered = str(sql)
        match = re.search(r"/\*\s*(kg:query_[a-z_]+)\s*\*/", rendered)
        if match and match.group(1) not in {"kg:query_read_only", "kg:query_timeout"}:
            self._calls.append(_RecordedSql(match.group(1), rendered, tuple(params or ())))
        self._inner.execute(sql, params)
        return self

    def fetchone(self) -> object:
        return self._inner.fetchone()

    def fetchall(self) -> list[object]:
        return self._inner.fetchall()

    @property
    def rowcount(self) -> int:
        return cast(int, self._inner.rowcount)


class _RecordingConnection:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[_RecordedSql] = []

    @contextmanager
    def transaction(self) -> Iterator[_RecordingConnection]:
        with self.inner.transaction():
            yield self

    @contextmanager
    def cursor(self) -> Iterator[_RecordingCursor]:
        with self.inner.cursor() as cursor:
            yield _RecordingCursor(cursor, self.calls)


def _walk_plan(value: object) -> Iterator[Mapping[str, object]]:
    if isinstance(value, Mapping):
        yield cast(Mapping[str, object], value)
        for nested in value.values():
            yield from _walk_plan(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_plan(nested)


def _explain(connection: Any, call: _RecordedSql) -> tuple[Mapping[str, object], ...]:
    with connection.transaction():  # noqa: SIM117 - SET LOCAL and EXPLAIN share scope
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute(f"EXPLAIN (FORMAT JSON, COSTS OFF) {call.sql}", call.params)
            raw = cursor.fetchone()[0]
    if isinstance(raw, str):
        raw = json.loads(raw)
    plans = tuple(_walk_plan(raw))
    assert plans
    assert any(type(item.get("Node Type")) is str for item in plans)
    return plans


_PLAN_CONDITION_KEYS = (
    "Index Cond",
    "Recheck Cond",
    "Filter",
    "Hash Cond",
    "Join Filter",
)
_PLAN_RELATIONS = frozenset(
    {
        "document_chunks",
        "kg_aliases",
        "kg_edges",
        "kg_entities",
        "kg_projections",
        "movie_facets",
        "movies",
        "rag_releases",
    }
)


def _relation_inventory(
    plans: Sequence[Mapping[str, object]],
) -> Counter[tuple[str, str]]:
    return Counter(
        (cast(str, node["Relation Name"]), cast(str, node["Alias"]))
        for node in plans
        if type(node.get("Relation Name")) is str
        and type(node.get("Alias")) is str
        and node["Relation Name"] in _PLAN_RELATIONS
    )


def _relation_node(
    plans: Sequence[Mapping[str, object]], relation: str, alias: str
) -> Mapping[str, object]:
    matches = [
        node
        for node in plans
        if node.get("Relation Name") == relation and node.get("Alias") == alias
    ]
    assert len(matches) == 1, (
        f"expected one {relation} AS {alias} JSON plan node, found {len(matches)}"
    )
    return matches[0]


def _assert_exact_plan_condition(
    plans: Sequence[Mapping[str, object]],
    relation: str,
    alias: str,
    key: str,
    expected: str,
) -> None:
    assert key in _PLAN_CONDITION_KEYS
    node = _relation_node(plans, relation, alias)
    assert node.get(key) == expected, (
        f"{relation} AS {alias} {key} is not the exact bound expression"
    )


def _assert_plan_condition_contains(
    plans: Sequence[Mapping[str, object]],
    relation: str,
    alias: str,
    key: str,
    *required: str,
) -> None:
    assert key in _PLAN_CONDITION_KEYS
    node = _relation_node(plans, relation, alias)
    expression = node.get(key)
    assert type(expression) is str
    assert all(fragment in expression for fragment in required), (
        f"{relation} AS {alias} {key} lacks its exact bound values"
    )


def _assert_binding_plan(plans: Sequence[Mapping[str, object]]) -> None:
    assert _relation_inventory(plans) == Counter(
        {("kg_projections", "projection"): 1, ("rag_releases", "parent"): 1}
    )
    _assert_exact_plan_condition(
        plans,
        "kg_projections",
        "projection",
        "Index Cond",
        "((projection_id = 'v1.2-kg1'::text) AND (rag_release_id = 'v1.2-demo'::text))",
    )
    _assert_exact_plan_condition(
        plans,
        "kg_projections",
        "projection",
        "Filter",
        "((projection_digest = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        "aaaaaaaaaaaaaaaa'::text) AND (status = 'active'::text))",
    )
    _assert_exact_plan_condition(
        plans,
        "rag_releases",
        "parent",
        "Index Cond",
        "(release_id = 'v1.2-demo'::text)",
    )
    _assert_exact_plan_condition(
        plans,
        "rag_releases",
        "parent",
        "Filter",
        "(status = 'active'::text)",
    )


def _pg_text_array(values: Sequence[str]) -> str:
    assert values and all(type(value) is str and value for value in values)
    return "'{" + ",".join(values) + "}'::text[]"


def _assert_existing_read_plan(
    marker: str,
    plans: Sequence[Mapping[str, object]],
    *,
    exact_key: str,
    simplified_key: str,
    path_entity_ids: Sequence[str],
    path_edge_ids: Sequence[str],
) -> None:
    projection = "'v1.2-kg1'::text"
    release = "'v1.2-demo'::text"
    entity_payload_movie = "(entity.payload ->> 'movie_id'::text)"
    if marker == "kg:query_search":
        assert _relation_inventory(plans) == Counter(
            {
                ("kg_aliases", "alias"): 1,
                ("kg_entities", "entity"): 1,
                ("movies", "movie"): 1,
                ("kg_aliases", "alias_1"): 1,
                ("kg_aliases", "winning_alias"): 1,
                ("kg_aliases", "witness"): 1,
                ("kg_entities", "witness_entity"): 1,
            }
        )
        _assert_exact_plan_condition(
            plans,
            "kg_aliases",
            "alias",
            "Recheck Cond",
            f"(projection_id = {projection})",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "entity",
            "Index Cond",
            f"(projection_id = {projection})",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "entity",
            "Filter",
            f"((entity_type = ANY ('{{movie}}'::text[])) AND (rag_release_id = {release}))",
        )
        _assert_exact_plan_condition(
            plans,
            "movies",
            "movie",
            "Index Cond",
            f"((release_id = {release}) AND (movie_id = {entity_payload_movie}))",
        )
        for alias in ("alias_1", "winning_alias"):
            _assert_exact_plan_condition(
                plans,
                "kg_aliases",
                alias,
                "Index Cond",
                "((projection_id = entity.projection_id) AND (entity_id = entity.entity_id))",
            )
        _assert_exact_plan_condition(
            plans,
            "kg_aliases",
            "witness",
            "Recheck Cond",
            "(((projection_id = entity.projection_id) AND "
            f"(normalized_exact_key = '{exact_key}'::text)) OR "
            "((projection_id = entity.projection_id) AND "
            f"(simplified_query_key = '{simplified_key}'::text)))",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "witness_entity",
            "Index Cond",
            "((projection_id = entity.projection_id) AND (entity_id = witness.entity_id))",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "witness_entity",
            "Filter",
            f"((entity_type = ANY ('{{movie}}'::text[])) AND (rag_release_id = {release}))",
        )
        return

    if marker in {"kg:query_entity", "kg:query_path_entities"}:
        assert _relation_inventory(plans) == Counter(
            {
                ("kg_entities", "entity"): 1,
                ("movies", "movie"): 1,
                ("kg_aliases", "alias"): 1,
            }
        )
        entity_selector = (
            f"(entity_id = '{_ANCHOR_ID}'::text)"
            if marker == "kg:query_entity"
            else f"(entity_id = ANY ({_pg_text_array(path_entity_ids)}))"
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "entity",
            "Index Cond",
            f"((projection_id = {projection}) AND {entity_selector})",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_entities",
            "entity",
            "Filter",
            f"(rag_release_id = {release})",
        )
        _assert_exact_plan_condition(
            plans,
            "movies",
            "movie",
            "Index Cond",
            f"((release_id = {release}) AND (movie_id = {entity_payload_movie}))",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_aliases",
            "alias",
            "Index Cond",
            "((projection_id = entity.projection_id) AND (entity_id = entity.entity_id))",
        )
        return

    if marker == "kg:query_path_edges":
        assert _relation_inventory(plans) == Counter({("kg_edges", "edge"): 1})
        _assert_exact_plan_condition(
            plans,
            "kg_edges",
            "edge",
            "Recheck Cond",
            f"((projection_id = {projection}) AND "
            f"(edge_id = ANY ({_pg_text_array(path_edge_ids)})))",
        )
        _assert_exact_plan_condition(
            plans,
            "kg_edges",
            "edge",
            "Filter",
            f"(rag_release_id = {release})",
        )
        return

    assert marker == "kg:query_neighborhood"
    assert _relation_inventory(plans) == Counter(
        {
            ("kg_edges", "edge"): 1,
            ("kg_entities", "entity"): 1,
            ("movies", "movie"): 1,
            ("kg_aliases", "alias"): 1,
        }
    )
    _assert_exact_plan_condition(
        plans,
        "kg_edges",
        "edge",
        "Recheck Cond",
        f"(projection_id = {projection})",
    )
    _assert_exact_plan_condition(
        plans,
        "kg_edges",
        "edge",
        "Filter",
        f"((rag_release_id = {release}) AND "
        "(predicate = ANY ('{DIRECTED_BY,WRITTEN_BY,ACTED_IN,HAS_GENRE}'::text[])) "
        f"AND (('{_ANCHOR_ID}'::text = subject_entity_id) OR "
        f"('{_ANCHOR_ID}'::text = object_entity_id)))",
    )
    _assert_exact_plan_condition(
        plans,
        "kg_entities",
        "entity",
        "Index Cond",
        f"((projection_id = {projection}) AND "
        f"(entity_id = CASE WHEN (edge.subject_entity_id = '{_ANCHOR_ID}'::text) "
        "THEN edge.object_entity_id ELSE edge.subject_entity_id END))",
    )
    _assert_exact_plan_condition(
        plans,
        "kg_entities",
        "entity",
        "Filter",
        f"(rag_release_id = {release})",
    )
    _assert_exact_plan_condition(
        plans,
        "movies",
        "movie",
        "Index Cond",
        f"((release_id = {release}) AND (movie_id = {entity_payload_movie}))",
    )
    _assert_exact_plan_condition(
        plans,
        "kg_aliases",
        "alias",
        "Index Cond",
        "((projection_id = entity.projection_id) AND (entity_id = entity.entity_id))",
    )


@dataclass(frozen=True, slots=True)
class _AttributedPlanCondition:
    expression: str
    is_local: bool


def _bound_conditions_for_relation(
    plans: Sequence[Mapping[str, object]], node: Mapping[str, object]
) -> tuple[_AttributedPlanCondition, ...]:
    alias = node.get("Alias")
    assert type(alias) is str
    attributed: list[_AttributedPlanCondition] = []
    seen: set[tuple[str, bool]] = set()
    alias_reference = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(alias)}\.")
    for condition_node in plans:
        is_local = condition_node is node
        for key in _PLAN_CONDITION_KEYS:
            raw_expression = condition_node.get(key)
            if type(raw_expression) is not str:
                continue
            expression = cast(str, raw_expression)
            if not is_local and alias_reference.search(expression) is None:
                continue
            identity = (expression, is_local)
            if identity not in seen:
                attributed.append(_AttributedPlanCondition(expression, is_local))
                seen.add(identity)
    return tuple(attributed)


def _column_reference_pattern(alias: str, column: str, *, is_local: bool) -> str:
    qualified = (
        rf"(?<![A-Za-z0-9_]){re.escape(alias)}\.{re.escape(column)}"
        rf"(?![A-Za-z0-9_])"
    )
    if not is_local:
        return qualified
    unqualified = rf"(?<![A-Za-z0-9_.]){re.escape(column)}(?![A-Za-z0-9_])"
    return rf"(?:{qualified}|{unqualified})"


def _mandatory_binding_conjuncts(expression: str) -> tuple[str, ...]:
    unquoted = _mask_single_quoted_sql(expression)
    if re.search(r"(?<![A-Za-z0-9_])OR(?![A-Za-z0-9_])", unquoted, re.IGNORECASE):
        return ()
    return tuple(
        _strip_enclosing_parentheses(conjunct) for conjunct in _split_top_level_and(expression)
    )


def _has_literal_binding(
    conditions: Sequence[_AttributedPlanCondition],
    relation_alias: str,
    column: str,
    value: str,
) -> bool:
    literal = re.escape(f"'{value}'::text")
    return any(
        re.fullmatch(
            rf"(?:{column_pattern}\s*=\s*{literal}|"
            rf"{literal}\s*=\s*{column_pattern})",
            conjunct,
            re.IGNORECASE,
        )
        is not None
        for condition in conditions
        for conjunct in _mandatory_binding_conjuncts(condition.expression)
        for column_pattern in (
            _column_reference_pattern(
                relation_alias,
                column,
                is_local=condition.is_local,
            ),
        )
    )


def _has_bound_projection_dependency(
    conditions: Sequence[_AttributedPlanCondition],
    relation_alias: str,
    bound_aliases: set[str],
) -> bool:
    return any(
        re.fullmatch(
            rf"(?:{relation_projection}\s*=\s*{bound_projection}|"
            rf"{bound_projection}\s*=\s*{relation_projection})",
            conjunct,
            re.IGNORECASE,
        )
        is not None
        for condition in conditions
        for conjunct in _mandatory_binding_conjuncts(condition.expression)
        for bound_alias in bound_aliases
        for relation_projection in (
            _column_reference_pattern(
                relation_alias,
                "projection_id",
                is_local=condition.is_local,
            ),
        )
        for bound_projection in (
            _column_reference_pattern(
                bound_alias,
                "projection_id",
                is_local=False,
            ),
        )
    )


def _assert_every_task7_relation_is_bound(
    marker: str,
    plans: Sequence[Mapping[str, object]],
) -> None:
    relation_nodes = [
        node
        for node in plans
        if node.get("Relation Name") in _PLAN_RELATIONS and type(node.get("Alias")) is str
    ]
    assert relation_nodes, f"{marker} has no governed relation nodes"
    alias_counts = Counter(cast(str, node["Alias"]) for node in relation_nodes)
    duplicate_aliases = sorted(alias for alias, count in alias_counts.items() if count > 1)
    assert not duplicate_aliases, (
        f"{marker}: duplicate relevant plan alias: {', '.join(duplicate_aliases)}"
    )
    conditions_by_alias = {
        cast(str, node["Alias"]): _bound_conditions_for_relation(plans, node)
        for node in relation_nodes
    }
    projection_relations = {"kg_aliases", "kg_edges", "kg_entities", "kg_projections"}
    bound_projection_aliases = {
        cast(str, node["Alias"])
        for node in relation_nodes
        if node["Relation Name"] in projection_relations
        and _has_literal_binding(
            conditions_by_alias[cast(str, node["Alias"])],
            cast(str, node["Alias"]),
            "projection_id",
            _BINDING.projection_id,
        )
    }
    changed = True
    while changed:
        changed = False
        for node in relation_nodes:
            relation = cast(str, node["Relation Name"])
            alias = cast(str, node["Alias"])
            if (
                relation in projection_relations
                and alias not in bound_projection_aliases
                and _has_bound_projection_dependency(
                    conditions_by_alias[alias], alias, bound_projection_aliases
                )
            ):
                bound_projection_aliases.add(alias)
                changed = True

    for node in relation_nodes:
        relation = cast(str, node["Relation Name"])
        alias = cast(str, node["Alias"])
        expressions = conditions_by_alias[alias]
        assert expressions, f"{marker}: {relation} AS {alias} has no JSON plan condition"
        if relation in projection_relations:
            assert alias in bound_projection_aliases, (
                f"{marker}: {relation} AS {alias} is not bound to "
                f"projection {_BINDING.projection_id}"
            )
        if relation in {"kg_edges", "kg_entities", "kg_projections"}:
            assert _has_literal_binding(
                expressions,
                alias,
                "rag_release_id",
                _BINDING.rag_release_id,
            ), f"{marker}: {relation} AS {alias} lacks the exact graph release binding"
        if relation in {"document_chunks", "movie_facets", "movies", "rag_releases"}:
            assert _has_literal_binding(
                expressions,
                alias,
                "release_id",
                _BINDING.rag_release_id,
            ), f"{marker}: {relation} AS {alias} lacks the exact parent release binding"
        joined = " ".join(condition.expression for condition in expressions)
        if relation == "kg_aliases":
            assert "entity_id" in joined
        elif relation == "kg_edges":
            assert any(
                column in joined
                for column in (
                    "edge_id",
                    "object_entity_id",
                    "predicate",
                    "subject_entity_id",
                )
            )
        elif relation == "kg_entities":
            assert "entity_id" in joined
        elif relation in {"movie_facets", "movies"}:
            assert "movie_id" in joined
        elif relation == "document_chunks":
            assert "movie_id" in joined
            assert "passage_kind = 'metadata'::text" in joined
            assert "passage_kind = 'pdf'::text" not in joined


def _mask_single_quoted_sql(expression: str) -> str:
    masked = list(expression)
    in_quote = False
    index = 0
    while index < len(expression):
        if expression[index] != "'":
            if in_quote:
                masked[index] = " "
            index += 1
            continue
        masked[index] = " "
        if in_quote and index + 1 < len(expression) and expression[index + 1] == "'":
            masked[index + 1] = " "
            index += 2
            continue
        in_quote = not in_quote
        index += 1
    return "".join(masked)


def _strip_enclosing_parentheses(expression: str) -> str:
    stripped = expression.strip()
    while stripped.startswith("(") and stripped.endswith(")"):
        masked = _mask_single_quoted_sql(stripped)
        depth = 0
        closes_at_end = False
        for index, character in enumerate(masked):
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth < 0:
                    return stripped
                if depth == 0:
                    closes_at_end = index == len(masked) - 1
                    break
        if not closes_at_end:
            return stripped
        stripped = stripped[1:-1].strip()
    return stripped


def _split_top_level_and(expression: str) -> tuple[str, ...]:
    stripped = _strip_enclosing_parentheses(expression)
    masked = _mask_single_quoted_sql(stripped)
    parts: list[str] = []
    start = 0
    depth = 0
    index = 0
    while index < len(masked):
        character = masked[index]
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif depth == 0 and masked[index : index + 3].casefold() == "and":
            before = masked[index - 1] if index else " "
            after = masked[index + 3] if index + 3 < len(masked) else " "
            if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                parts.append(stripped[start:index].strip())
                start = index + 3
                index += 3
                continue
        index += 1
    parts.append(stripped[start:].strip())
    return tuple(parts)


def _is_exact_depth_atom(expression: str, max_depth: int) -> bool:
    identifier = r"[A-Za-z_][A-Za-z0-9_]*"
    edge_ids = rf"(?:{identifier}\.)?edge_ids"
    array_cast = r"(?:::[ \t]*(?:text|varchar|character varying)[ \t]*\[\])?"
    array_argument = rf"(?:{edge_ids}|\([ \t]*{edge_ids}[ \t]*\)){array_cast}"
    integer_cast = r"(?:::[ \t]*(?:smallint|integer|bigint|int2|int4|int8))?"
    limit = rf"(?:{max_depth}|\([ \t]*{max_depth}{integer_cast}[ \t]*\)){integer_cast}"
    depth_pattern = re.compile(
        rf"cardinality[ \t]*\([ \t]*{array_argument}[ \t]*\)"
        rf"[ \t]*<[ \t]*{limit}\Z",
        re.IGNORECASE,
    )
    return depth_pattern.fullmatch(_strip_enclosing_parentheses(expression)) is not None


def _has_mandatory_depth_filter(expression: str, max_depth: int) -> bool:
    unquoted = _mask_single_quoted_sql(expression)
    if re.search(r"(?<![A-Za-z0-9_])OR(?![A-Za-z0-9_])", unquoted, re.IGNORECASE):
        return False
    if _is_exact_depth_atom(expression, max_depth):
        return True
    conjuncts = _split_top_level_and(expression)
    return len(conjuncts) > 1 and any(
        _is_exact_depth_atom(conjunct, max_depth) for conjunct in conjuncts
    )


def _assert_recursive_work_table_depth(
    plans: Sequence[Mapping[str, object]], max_depth: int
) -> None:
    assert any(node.get("Node Type") == "Recursive Union" for node in plans)
    work_tables = [node for node in plans if node.get("Node Type") == "WorkTable Scan"]
    assert work_tables, "shortest-path plan has no recursive work-table node"
    assert all(
        type(node.get("Filter")) is str
        and _has_mandatory_depth_filter(cast(str, node["Filter"]), max_depth)
        for node in work_tables
    ), "every recursive work-table Filter must enforce the exact max-depth condition"


def test_task7_plan_binding_rejects_projection_literal_from_another_alias() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": "(candidate_edge.edge_id = 'edge:candidate'::text)",
        },
        {
            "Node Type": "Hash Join",
            "Hash Cond": (
                "((candidate_edge.edge_id = anchor_edge.edge_id) AND "
                "(anchor_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text))"
            ),
        },
    )

    with pytest.raises(AssertionError, match="not bound to projection"):
        _assert_every_task7_relation_is_bound("synthetic:cross-projection", plans)


def test_task7_plan_binding_rejects_release_literal_from_another_alias() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
        {
            "Node Type": "Hash Join",
            "Join Filter": (
                "((candidate_edge.edge_id <> anchor_edge.edge_id) AND "
                "(anchor_edge.rag_release_id = 'v1.2-demo'::text))"
            ),
        },
    )

    with pytest.raises(AssertionError, match="lacks the exact graph release binding"):
        _assert_every_task7_relation_is_bound("synthetic:cross-release", plans)


@pytest.mark.parametrize(
    "projection_condition",
    [
        (
            "((candidate_edge.projection_id = 'v1.2-kg1'::text) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text))"
        ),
        (
            "((candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
            "((candidate_edge.edge_id = 'edge:candidate'::text) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text)))"
        ),
    ],
)
def test_task7_plan_binding_rejects_projection_literal_in_any_or_condition(
    projection_condition: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                f"({projection_condition} AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
    )

    with pytest.raises(AssertionError, match="not bound to projection"):
        _assert_every_task7_relation_is_bound("synthetic:projection-or", plans)


@pytest.mark.parametrize(
    "projection_condition",
    [
        "NOT (candidate_edge.projection_id = 'v1.2-kg1'::text)",
        ("CASE WHEN (candidate_edge.projection_id = 'v1.2-kg1'::text) THEN true ELSE false END"),
        "COALESCE((candidate_edge.projection_id = 'v1.2-kg1'::text), false)",
        "((candidate_edge.projection_id = 'v1.2-kg1'::text) = true)",
    ],
)
def test_task7_plan_binding_rejects_projection_literal_hidden_in_larger_atom(
    projection_condition: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                f"({projection_condition} AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
    )

    with pytest.raises(AssertionError, match="not bound to projection"):
        _assert_every_task7_relation_is_bound("synthetic:projection-wrapper", plans)


@pytest.mark.parametrize(
    "release_condition",
    [
        (
            "((candidate_edge.rag_release_id = 'v1.2-demo'::text) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text))"
        ),
        (
            "((candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
            "((candidate_edge.edge_id = 'edge:candidate'::text) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text)))"
        ),
    ],
)
def test_task7_plan_binding_rejects_release_literal_in_any_or_condition(
    release_condition: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
            "Filter": release_condition,
        },
    )

    with pytest.raises(AssertionError, match="lacks the exact graph release binding"):
        _assert_every_task7_relation_is_bound("synthetic:release-or", plans)


@pytest.mark.parametrize(
    "release_condition",
    [
        ("((movie.release_id = 'v1.2-demo'::text) OR (movie.movie_id = '1984_OPTIONAL'::text))"),
        (
            "((movie.release_id = 'v1.2-demo'::text) AND "
            "((movie.movie_id = '1984_CANDIDATE'::text) OR "
            "(movie.movie_id = '1984_OPTIONAL'::text)))"
        ),
    ],
)
def test_task7_plan_binding_rejects_parent_release_literal_in_any_or_condition(
    release_condition: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "movies",
            "Alias": "movie",
            "Index Cond": release_condition,
        },
    )

    with pytest.raises(AssertionError, match="lacks the exact parent release binding"):
        _assert_every_task7_relation_is_bound("synthetic:parent-release-or", plans)


def test_task7_plan_binding_rejects_unqualified_nonlocal_projection_dependency() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_entities",
            "Alias": "anchor_entity",
            "Index Cond": (
                "((anchor_entity.projection_id = 'v1.2-kg1'::text) AND "
                "(anchor_entity.rag_release_id = 'v1.2-demo'::text) AND "
                "(anchor_entity.entity_id = 'movie:anchor'::text))"
            ),
        },
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
        {
            "Node Type": "Hash Join",
            "Hash Cond": (
                "((candidate_edge.edge_id = anchor_entity.entity_id) AND "
                "(projection_id = anchor_entity.projection_id))"
            ),
        },
    )

    with pytest.raises(AssertionError, match="not bound to projection"):
        _assert_every_task7_relation_is_bound("synthetic:cross-dependency", plans)


@pytest.mark.parametrize(
    "dependency_condition",
    [
        (
            "((candidate_edge.projection_id = anchor_entity.projection_id) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text))"
        ),
        (
            "((candidate_edge.projection_id = anchor_entity.projection_id) AND "
            "((candidate_edge.edge_id = 'edge:candidate'::text) OR "
            "(candidate_edge.edge_id = 'edge:optional'::text)))"
        ),
    ],
)
def test_task7_plan_binding_rejects_projection_dependency_in_any_or_condition(
    dependency_condition: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_entities",
            "Alias": "anchor_entity",
            "Index Cond": (
                "((anchor_entity.projection_id = 'v1.2-kg1'::text) AND "
                "(anchor_entity.rag_release_id = 'v1.2-demo'::text) AND "
                "(anchor_entity.entity_id = 'movie:anchor'::text))"
            ),
        },
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
        {
            "Node Type": "Hash Join",
            "Hash Cond": dependency_condition,
        },
    )

    with pytest.raises(AssertionError, match="not bound to projection"):
        _assert_every_task7_relation_is_bound("synthetic:dependency-or", plans)


def test_task7_plan_binding_rejects_duplicate_relevant_aliases_before_propagation() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:bound'::text))"
            ),
        },
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": "(candidate_edge.edge_id = 'edge:unbound'::text)",
        },
    )

    with pytest.raises(AssertionError, match="duplicate relevant plan alias"):
        _assert_every_task7_relation_is_bound("synthetic:duplicate-alias", plans)


def test_task7_plan_binding_accepts_exact_same_alias_projection_dependency() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_entities",
            "Alias": "anchor_entity",
            "Index Cond": (
                "((anchor_entity.projection_id = 'v1.2-kg1'::text) AND "
                "(anchor_entity.rag_release_id = 'v1.2-demo'::text) AND "
                "(anchor_entity.entity_id = 'movie:anchor'::text))"
            ),
        },
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:candidate'::text))"
            ),
        },
        {
            "Node Type": "Hash Join",
            "Hash Cond": "(candidate_edge.projection_id = anchor_entity.projection_id)",
        },
    )

    _assert_every_task7_relation_is_bound("synthetic:exact-dependency", plans)


def test_task7_plan_binding_accepts_local_unqualified_bindings() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((projection_id = 'v1.2-kg1'::text) AND "
                "(rag_release_id = 'v1.2-demo'::text) AND "
                "(edge_id = 'edge:candidate'::text))"
            ),
        },
    )

    _assert_every_task7_relation_is_bound("synthetic:local", plans)


def test_task7_plan_binding_ignores_boolean_words_inside_quoted_sql_text() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": (
                "((candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text) AND "
                "(candidate_edge.edge_id = 'edge:OR-marker'::text))"
            ),
        },
    )

    _assert_every_task7_relation_is_bound("synthetic:quoted-or", plans)


def test_task7_plan_binding_accepts_exact_same_alias_nonlocal_bindings() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {
            "Node Type": "Index Scan",
            "Relation Name": "kg_edges",
            "Alias": "candidate_edge",
            "Index Cond": "(candidate_edge.edge_id = 'edge:candidate'::text)",
        },
        {
            "Node Type": "Hash Join",
            "Hash Cond": (
                "((candidate_edge.edge_id = anchor_edge.edge_id) AND "
                "(candidate_edge.projection_id = 'v1.2-kg1'::text) AND "
                "(candidate_edge.rag_release_id = 'v1.2-demo'::text))"
            ),
        },
    )

    _assert_every_task7_relation_is_bound("synthetic:same-alias", plans)


@pytest.mark.parametrize(
    "filter_expression",
    [
        "((cardinality(edge_ids) < 3) OR (current_entity_id <> target_entity_id))",
        "((current_entity_id <> target_entity_id) OR (cardinality(edge_ids) < 3))",
        "(cardinality(edge_ids) <= 3)",
        "(cardinality(edge_ids) < 4)",
        "(current_entity_id <> target_entity_id)",
    ],
)
def test_task7_recursive_depth_rejects_nonmandatory_or_wrong_filters(
    filter_expression: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {"Node Type": "Recursive Union"},
        {"Node Type": "WorkTable Scan", "Filter": filter_expression},
    )

    with pytest.raises(AssertionError, match="max-depth"):
        _assert_recursive_work_table_depth(plans, max_depth=3)


def test_task7_recursive_depth_rejects_any_unbounded_work_table() -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {"Node Type": "Recursive Union"},
        {
            "Node Type": "WorkTable Scan",
            "Alias": "bounded_walk",
            "Filter": "(cardinality(bounded_walk.edge_ids) < 3)",
        },
        {
            "Node Type": "WorkTable Scan",
            "Alias": "unbounded_walk",
            "Filter": "(current_entity_id <> target_entity_id)",
        },
    )

    with pytest.raises(AssertionError, match="max-depth"):
        _assert_recursive_work_table_depth(plans, max_depth=3)


@pytest.mark.parametrize(
    "filter_expression",
    [
        "(cardinality(edge_ids) < 3)",
        "((current_entity_id <> target_entity_id) AND (cardinality(walk.edge_ids) < 3))",
    ],
)
def test_task7_recursive_depth_accepts_exact_or_mandatory_and_filter(
    filter_expression: str,
) -> None:
    plans: tuple[Mapping[str, object], ...] = (
        {"Node Type": "Recursive Union"},
        {"Node Type": "WorkTable Scan", "Filter": filter_expression},
    )

    _assert_recursive_work_table_depth(plans, max_depth=3)


def _edge_id(records: GraphProjectionRecords, first: str, second: str, predicate: str) -> str:
    for edge in records.edges:
        if edge.predicate == predicate and {edge.subject_entity_id, edge.object_entity_id} == {
            first,
            second,
        }:
            return cast(str, edge.edge_id)
    raise AssertionError("fixture edge is missing")


def _task7_type(name: str) -> type[Any]:
    value = getattr(kg_db_module, name, None)
    assert isinstance(value, type), f"{name} is not implemented"
    return cast(type[Any], value)


def _assert_runtime_before_migration(connection: Any, guarded_database: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT current_database(), host(inet_server_addr()),
                   current_setting('server_version_num')::integer,
                   EXISTS (
                       SELECT 1 FROM pg_available_extensions WHERE name = 'vector'
                   ),
                   to_regclass('public.rag_releases')
            """
        )
        database, server_address, version_num, vector_available, existing_schema = cursor.fetchone()
    assert database == guarded_database
    assert ipaddress.ip_address(server_address).is_loopback
    assert 160_000 <= version_num < 170_000
    assert vector_available is True
    assert existing_schema is None, "integration database must be freshly disposable"


def _assert_installed_runtime_and_fixture(connection: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT current_database(), host(inet_server_addr()),
                   current_setting('server_version_num')::integer,
                   (SELECT extversion FROM pg_extension WHERE extname = 'vector'),
                   EXISTS (SELECT 1 FROM pg_am WHERE amname = 'hnsw'),
                   (SELECT indexdef FROM pg_indexes
                     WHERE schemaname = 'public'
                       AND indexname = 'document_chunks_embedding_hnsw')
            """
        )
        database, server_address, version_num, vector_version, hnsw_available, indexdef = (
            cursor.fetchone()
        )
        cursor.execute(
            """
            SELECT status, expected_counts = actual_counts, activated_at IS NOT NULL
              FROM kg_projections
             WHERE projection_id = %s AND rag_release_id = %s
            """,
            (_BINDING.projection_id, _BINDING.rag_release_id),
        )
        projection_state = cursor.fetchone()
        cursor.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE passage_kind = 'metadata'),
                COUNT(*) FILTER (WHERE passage_kind = 'pdf'),
                COUNT(*) FILTER (
                    WHERE passage_kind = 'metadata'
                      AND movie_id = '1988_TASK7_DUPLICATE_METADATA'
                ),
                COUNT(*) FILTER (
                    WHERE passage_kind = 'metadata'
                      AND movie_id = '1986_TASK7_MISSING_METADATA'
                ),
                bool_and(embedding IS NOT NULL)
            FROM document_chunks
            """
        )
        metadata_count, pdf_count, duplicate_count, missing_count, all_embedded = cursor.fetchone()
        cursor.execute(
            """
            SELECT COUNT(*), bool_and(last_analyze IS NOT NULL)
              FROM pg_stat_user_tables
             WHERE relname IN (
                 'movies', 'movie_facets', 'document_chunks', 'kg_projections',
                 'kg_entities', 'kg_aliases', 'kg_edges'
             )
            """
        )
        analyzed_table_count, all_analyzed = cursor.fetchone()
    assert database == _guarded_database_name(cast(str, os.environ[_DATABASE_URL_ENV]))
    assert ipaddress.ip_address(server_address).is_loopback
    assert 160_000 <= version_num < 170_000
    assert type(vector_version) is str and vector_version
    assert hnsw_available is True
    assert "USING hnsw" in indexdef
    assert "vector_cosine_ops" in indexdef
    assert projection_state == ("active", True, True)
    assert metadata_count == 6
    assert pdf_count == 1
    assert duplicate_count == 2
    assert missing_count == 0
    assert all_embedded is True
    assert analyzed_table_count == 7
    assert all_analyzed is True


def _assert_existing_reads_and_explains(
    recording: _RecordingConnection, records: GraphProjectionRecords
) -> GraphRepository:
    repository = GraphRepository(recording)
    exact_key = normalize_query_key("錨點電影")
    page = repository.search_entities(
        _BINDING,
        source_label="錨點電影",
        exact_key=exact_key,
        simplified_key=_POLICY.simplified_query_key("錨點電影"),
        entity_types=("movie",),
        limit=5,
        after=None,
    )
    assert [row.entity.record.entity_id for row in page.items] == [_ANCHOR_ID]
    entity = repository.get_entity(_BINDING, _ANCHOR_ID)
    assert entity is not None and entity.record.canonical_label == "錨點電影"
    director_one = person_entity_id(_POLICY.equivalence_key("Director One"))
    first_edge = _edge_id(records, _ANCHOR_ID, director_one, "DIRECTED_BY")
    second_edge = _edge_id(records, _GOOD_ID, director_one, "DIRECTED_BY")
    path_entity_ids = (_ANCHOR_ID, director_one, _GOOD_ID)
    path_edge_ids = (first_edge, second_edge)
    path = repository.load_path(
        _BINDING,
        path_entity_ids,
        path_edge_ids,
    )
    assert len(path.entities) == 3 and len(path.edges) == 2
    neighborhood = repository.neighborhood(
        _BINDING,
        _ANCHOR_ID,
        predicates=("DIRECTED_BY", "WRITTEN_BY", "ACTED_IN", "HAS_GENRE"),
        page_size=30,
        after=None,
    )
    assert neighborhood.groups
    expected = {
        "kg:query_search",
        "kg:query_entity",
        "kg:query_path_entities",
        "kg:query_path_edges",
        "kg:query_neighborhood",
    }
    data_calls = [call for call in recording.calls if call.marker in expected]
    assert {call.marker for call in data_calls} == expected
    binding_calls = [call for call in recording.calls if call.marker == "kg:query_binding"]
    assert len(binding_calls) == 4
    for call in binding_calls:
        _assert_binding_plan(_explain(recording.inner, call))
    for call in data_calls:
        plans = _explain(recording.inner, call)
        _assert_existing_read_plan(
            call.marker,
            plans,
            exact_key=exact_key,
            simplified_key=_POLICY.simplified_query_key("錨點電影"),
            path_entity_ids=path_entity_ids,
            path_edge_ids=path_edge_ids,
        )
    return repository


def _assert_task7_reads_and_explains(
    recording: _RecordingConnection,
    repository: GraphRepository,
    records: GraphProjectionRecords,
) -> None:
    for name in (
        "GraphRecommendationPathSnapshot",
        "GraphShortestPathSnapshot",
        "GraphShortestPathsResult",
        "GraphRecommendationContributorSnapshot",
        "GraphRecommendationReasonSnapshot",
        "GraphRecommendationRow",
        "GraphRecommendationResult",
    ):
        _task7_type(name)
    recommendation_loader = getattr(repository, "load_recommendation_path", None)
    shortest_paths = getattr(repository, "shortest_paths", None)
    recommend_movies = getattr(repository, "recommend_movies", None)
    assert callable(recommendation_loader), (
        "GraphRepository.load_recommendation_path is not implemented"
    )
    assert callable(shortest_paths), "GraphRepository.shortest_paths is not implemented"
    assert callable(recommend_movies), "GraphRepository.recommend_movies is not implemented"
    binding_count_before = sum(call.marker == "kg:query_binding" for call in recording.calls)

    director_one = person_entity_id(_POLICY.equivalence_key("Director One"))
    writer_one = person_entity_id(_POLICY.equivalence_key("Writer One"))
    comedy = genre_entity_id("Comedy")
    recommendation_edge_ids = (
        _edge_id(records, _ANCHOR_ID, writer_one, "WRITTEN_BY"),
        _edge_id(records, _GOOD_ID, writer_one, "WRITTEN_BY"),
        _edge_id(records, _GOOD_ID, director_one, "DIRECTED_BY"),
    )
    reloaded = recommendation_loader(
        _BINDING,
        (_ANCHOR_ID, writer_one, _GOOD_ID, director_one),
        recommendation_edge_ids,
    )
    assert len(reloaded.entities) == 4
    assert len(reloaded.edges) == 3

    shortest = shortest_paths(
        _BINDING,
        _ANCHOR_ID,
        director_one,
        max_depth=3,
        max_paths=20,
    )
    assert shortest.source_exists is True and shortest.target_exists is True
    assert len(shortest.paths) == 1
    assert len(shortest.paths[0].edges) == 1

    and_only = recommend_movies(
        _BINDING,
        _ANCHOR_ID,
        required_entity_ids=(director_one, comedy),
        release_year_min=None,
        release_year_max=None,
        data_tiers=(),
        excluded_movie_entity_ids=(_ANCHOR_ID,),
        semantic_embedding=None,
        limit=8,
    )
    assert tuple(item.candidate.record.entity_id for item in and_only.items) == (
        _GOOD_ID,
        _NEAR_ID,
    )

    tier_s_only = recommend_movies(
        _BINDING,
        _ANCHOR_ID,
        required_entity_ids=(),
        release_year_min=None,
        release_year_max=None,
        data_tiers=("S",),
        excluded_movie_entity_ids=(_ANCHOR_ID,),
        semantic_embedding=None,
        limit=8,
    )
    assert tuple(item.candidate.record.entity_id for item in tier_s_only.items) == (
        _GOOD_ID,
        _NEAR_ID,
    )
    expected_totals = {
        "shared_director": 2,
        "shared_screenwriter": 2,
        "shared_cast": 4,
        "shared_genre": 3,
    }
    for item in and_only.items:
        assert {reason.component: reason.total_shared_count for reason in item.reasons} == (
            expected_totals
        )

    query_embedding = (1.0, 0.0, *([0.0] * 766))
    semantic = recommend_movies(
        _BINDING,
        _ANCHOR_ID,
        required_entity_ids=(director_one, comedy),
        release_year_min=None,
        release_year_max=None,
        data_tiers=(),
        excluded_movie_entity_ids=(_ANCHOR_ID,),
        semantic_embedding=query_embedding,
        limit=8,
    )
    assert tuple(item.candidate.record.entity_id for item in semantic.items) == (
        _NEAR_ID,
        _GOOD_ID,
    )

    filtered = recommend_movies(
        _BINDING,
        _ANCHOR_ID,
        required_entity_ids=(director_one, comedy),
        release_year_min=1983,
        release_year_max=1985,
        data_tiers=(),
        excluded_movie_entity_ids=(_ANCHOR_ID,),
        semantic_embedding=None,
        limit=8,
    )
    assert [item.candidate.record.entity_id for item in filtered.items] == [_NEAR_ID]
    excluded = recommend_movies(
        _BINDING,
        _ANCHOR_ID,
        required_entity_ids=(director_one, comedy),
        release_year_min=None,
        release_year_max=None,
        data_tiers=(),
        excluded_movie_entity_ids=(_ANCHOR_ID, _NEAR_ID),
        semantic_embedding=None,
        limit=8,
    )
    assert [item.candidate.record.entity_id for item in excluded.items] == [_GOOD_ID]

    corrupt_metadata_filters = (
        person_entity_id(_POLICY.equivalence_key("Unique Missing Writer")),
        person_entity_id(_POLICY.equivalence_key("Unique Duplicate Writer")),
    )
    for required_id in corrupt_metadata_filters:
        with pytest.raises(GraphValidationError, match="metadata|semantic|recommendation"):
            recommend_movies(
                _BINDING,
                _ANCHOR_ID,
                required_entity_ids=(required_id,),
                release_year_min=None,
                release_year_max=None,
                data_tiers=(),
                excluded_movie_entity_ids=(_ANCHOR_ID,),
                semantic_embedding=query_embedding,
                limit=8,
            )

    with pytest.raises(GraphValidationError, match="metadata|semantic|recommendation"):
        recommend_movies(
            _BINDING,
            _ANCHOR_ID,
            required_entity_ids=(),
            release_year_min=None,
            release_year_max=None,
            data_tiers=(),
            excluded_movie_entity_ids=(_ANCHOR_ID,),
            semantic_embedding=query_embedding,
            limit=1,
        )

    task7_markers = {
        "kg:query_recommendation_path_entities",
        "kg:query_recommendation_path_edges",
        "kg:query_shortest_paths",
        "kg:query_recommendations",
    }
    calls = [call for call in recording.calls if call.marker in task7_markers]
    assert {call.marker for call in calls} == task7_markers
    saw_metadata_plan = False
    for call in calls:
        plans = _explain(recording.inner, call)
        _assert_every_task7_relation_is_bound(call.marker, plans)
        relation_names = {
            cast(str, node["Relation Name"])
            for node in plans
            if type(node.get("Relation Name")) is str
        }
        if call.marker == "kg:query_recommendation_path_entities":
            assert {"kg_aliases", "kg_entities", "movies"} <= relation_names
        elif call.marker == "kg:query_recommendation_path_edges":
            assert "kg_edges" in relation_names
        if call.marker == "kg:query_shortest_paths":
            assert {"kg_edges", "kg_entities"} <= relation_names
            _assert_recursive_work_table_depth(plans, max_depth=3)
        if call.marker == "kg:query_recommendations":
            assert {
                "kg_aliases",
                "kg_edges",
                "kg_entities",
                "movie_facets",
                "movies",
            } <= relation_names
            saw_metadata_plan = saw_metadata_plan or "document_chunks" in relation_names
            lowered = call.sql.casefold()
            assert "passage_kind = 'metadata'" in lowered
            assert "passage_kind = 'pdf'" not in lowered
            assert lowered.index("graph_qualified_candidates") < lowered.index("metadata_tiebreak")
    assert saw_metadata_plan
    task7_binding_calls = [call for call in recording.calls if call.marker == "kg:query_binding"][
        binding_count_before:
    ]
    assert len(task7_binding_calls) == 10
    for call in task7_binding_calls:
        _assert_binding_plan(_explain(recording.inner, call))


class _RollbackLifecycleProof(Exception):
    pass


class _MismatchedDownloadedSnapshotRepository(GraphRepository):
    def _activation_snapshot(self, projection: VerifiedGraphProjection) -> Any:
        snapshot = super()._activation_snapshot(projection)
        entities, aliases, edges = snapshot.downloaded
        mismatched_entities = [dict(item) for item in entities]
        canonical_label = mismatched_entities[0]["canonical_label"]
        assert isinstance(canonical_label, str)
        mismatched_entities[0]["canonical_label"] = f"{canonical_label} test-only mismatch"
        return replace(
            snapshot,
            downloaded=(mismatched_entities, aliases, edges),
        )


def test_real_postgresql_16_projection_lifecycle_recovers_a_stale_first_load(
    disposable_database_url: str,
    tmp_path: Path,
) -> None:
    guarded_database = _guarded_database_name(disposable_database_url)
    projection, authority_path = _build_dynamically_authorized_projection(tmp_path)
    records = derive_graph_projection(
        _MOVIE_ROWS,
        projection_id=projection.projection_id,
        rag_release_id=projection.rag_release_id,
        policy=_POLICY,
    )
    predicate_counts: Counter[str] = Counter(item.predicate for item in records.edges)
    stats = GraphProjectionStats(
        entity_count=len(records.entities),
        alias_count=len(records.aliases),
        edge_count=len(records.edges),
        predicate_counts={
            predicate: predicate_counts[predicate]
            for predicate in ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
        },
    )

    with connect(disposable_database_url) as connection:
        _assert_runtime_before_migration(connection, guarded_database)
        try:
            with connection.transaction():
                _apply_migrations_and_fixture(connection, include_graph=False)
                with connection.cursor() as cursor:
                    cursor.execute("SAVEPOINT kg_lifecycle_baseline")

                failure_repository = _MismatchedDownloadedSnapshotRepository(
                    connection, authority_path=authority_path
                )
                failure_repository.begin_projection(projection, "run-failure")
                with pytest.raises(GraphConflictError, match="downloaded.*re-derived"):
                    failure_repository.load_and_activate_projection(projection, "run-failure")
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT status, actual_counts FROM kg_projections WHERE projection_id = %s",
                        (projection.projection_id,),
                    )
                    assert cursor.fetchone() == ("loading", None)
                    cursor.execute(
                        "SELECT (SELECT count(*) FROM kg_entities), "
                        "(SELECT count(*) FROM kg_aliases), "
                        "(SELECT count(*) FROM kg_edges)"
                    )
                    assert cursor.fetchone() == (0, 0, 0)
                    cursor.execute(
                        "SELECT movie_id, payload_sha256 FROM movies "
                        "WHERE release_id = %s ORDER BY movie_id",
                        (projection.rag_release_id,),
                    )
                    assert cursor.fetchall() == sorted(
                        (
                            row["movie_id"],
                            rag_movie_payload_sha256(build_rag_movie_record(row)),
                        )
                        for row in _MOVIE_ROWS
                    )

                failure_repository.fail_projection_ingestion(
                    projection.projection_id,
                    projection.rag_release_id,
                    "run-failure",
                    "DOWNLOADED_REDERIVATION_MISMATCH",
                )
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT projection.status, run.status, run.error_summary "
                        "FROM kg_projections AS projection "
                        "JOIN ingestion_runs AS run "
                        "ON run.projection_id = projection.projection_id "
                        "AND run.release_id = projection.rag_release_id "
                        "WHERE projection.projection_id = %s AND run.run_id = %s",
                        (projection.projection_id, "run-failure"),
                    )
                    assert cursor.fetchone() == (
                        "failed",
                        "failed",
                        "DOWNLOADED_REDERIVATION_MISMATCH",
                    )
                    cursor.execute("ROLLBACK TO SAVEPOINT kg_lifecycle_baseline")
                    cursor.execute("RELEASE SAVEPOINT kg_lifecycle_baseline")

                repository = GraphRepository(connection, authority_path=authority_path)
                repository.begin_projection(projection, "run-stranded")
                with pytest.raises(GraphConflictError, match="first-load.*running|already running"):
                    repository.begin_projection(projection, "run-fresh-rejected")
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE ingestion_runs "
                        "SET created_at = now() - interval '1801 seconds' "
                        "WHERE release_id = %s AND run_id = %s",
                        (projection.rag_release_id, "run-stranded"),
                    )

                recovered = repository.begin_projection(projection, "run-recovery")
                assert recovered.status == "loading"
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT run_id, status, error_summary "
                        "FROM ingestion_runs WHERE release_id = %s "
                        "AND run_id IN (%s, %s) ORDER BY run_id",
                        (projection.rag_release_id, "run-stranded", "run-recovery"),
                    )
                    assert cursor.fetchall() == [
                        ("run-recovery", "running", None),
                        ("run-stranded", "failed", "STALE_FIRST_LOAD_SUPERSEDED"),
                    ]

                with pytest.raises(GraphConflictError, match="owner|running"):
                    repository.load_and_activate_projection(projection, "run-stranded")
                with pytest.raises(GraphConflictError, match="cannot be marked failed"):
                    repository.fail_projection_ingestion(
                        projection.projection_id,
                        projection.rag_release_id,
                        "run-stranded",
                        "STALE_WORKER_FAILURE",
                    )
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT status FROM kg_projections WHERE projection_id = %s",
                        (projection.projection_id,),
                    )
                    assert cursor.fetchone() == ("loading",)

                activated = repository.load_and_activate_projection(projection, "run-recovery")
                assert activated.status == "active"
                repository.finish_projection_run("run-recovery", stats)
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT activated_at, "
                        "(SELECT count(*) FROM kg_entities), "
                        "(SELECT count(*) FROM kg_aliases), "
                        "(SELECT count(*) FROM kg_edges) "
                        "FROM kg_projections WHERE projection_id = %s",
                        (projection.projection_id,),
                    )
                    first_receipt = cursor.fetchone()
                assert first_receipt is not None
                assert first_receipt[1:] == (
                    len(records.entities),
                    len(records.aliases),
                    len(records.edges),
                )

                replay_begin = repository.begin_projection(projection, "run-replay")
                assert replay_begin.status == "active"
                replayed = repository.load_and_activate_projection(projection, "run-replay")
                assert replayed == activated
                repository.finish_projection_run("run-replay", stats)
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT activated_at, "
                        "(SELECT count(*) FROM kg_entities), "
                        "(SELECT count(*) FROM kg_aliases), "
                        "(SELECT count(*) FROM kg_edges) "
                        "FROM kg_projections WHERE projection_id = %s",
                        (projection.projection_id,),
                    )
                    assert cursor.fetchone() == first_receipt
                    cursor.execute(
                        "SELECT run_id, status FROM ingestion_runs "
                        "WHERE release_id = %s AND run_id IN (%s, %s, %s) ORDER BY run_id",
                        (
                            projection.rag_release_id,
                            "run-stranded",
                            "run-recovery",
                            "run-replay",
                        ),
                    )
                    assert cursor.fetchall() == [
                        ("run-recovery", "complete"),
                        ("run-replay", "complete"),
                        ("run-stranded", "failed"),
                    ]
                raise _RollbackLifecycleProof
        except _RollbackLifecycleProof:
            pass

        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('public.rag_releases')")
            assert cursor.fetchone() == (None,)


def test_real_postgresql_16_pgvector_graph_reads_and_plans(
    disposable_database_url: str,
) -> None:
    guarded_database = _guarded_database_name(disposable_database_url)
    with connect(disposable_database_url) as connection:
        _assert_runtime_before_migration(connection, guarded_database)
        records = _apply_migrations_and_fixture(connection)
        _assert_installed_runtime_and_fixture(connection)
        recording = _RecordingConnection(connection)
        repository = _assert_existing_reads_and_explains(recording, records)
        _assert_task7_reads_and_explains(recording, repository, records)
