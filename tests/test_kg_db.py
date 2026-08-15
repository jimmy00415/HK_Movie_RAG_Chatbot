from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import hk_movie_rag.kg_db as kg_db_module
from hk_movie_rag.kg_bundle import (
    VerifiedGraphProjection,
    build_graph_projection,
    verify_graph_projection,
)
from hk_movie_rag.kg_canonical import (
    alias_id as canonical_alias_id,
)
from hk_movie_rag.kg_canonical import (
    canonical_json_bytes,
    canonical_jsonl_bytes,
    edge_payload_sha256,
    evidence_set_sha256,
    genre_entity_id,
    normalize_query_key,
    person_entity_id,
    sha256_hex,
    source_value_sha256,
    split_source_value,
)
from hk_movie_rag.kg_canonical import (
    edge_id as canonical_edge_id,
)
from hk_movie_rag.kg_db import (
    GraphBinding,
    GraphConflictError,
    GraphDatabaseError,
    GraphEntitySnapshot,
    GraphNotReadyError,
    GraphPathSnapshot,
    GraphProjectionState,
    GraphProjectionStats,
    GraphRepository,
    GraphValidationError,
)
from hk_movie_rag.kg_policy import load_graph_normalization_policy_bytes
from hk_movie_rag.kg_projection import MOVIE_FIELDS
from hk_movie_rag.kg_types import GraphOccurrenceRecord
from hk_movie_rag.rag_payload import build_rag_movie_record, rag_movie_payload_sha256

ROOT = Path(__file__).resolve().parents[1]
ROOT_MIGRATION = ROOT / "migrations" / "0004_knowledge_graph.sql"
PACKAGED_MIGRATION = ROOT / "src" / "hk_movie_rag" / "migrations" / "0004_knowledge_graph.sql"
NORMALIZATION_POLICY = ROOT / "src" / "hk_movie_rag" / "policies" / "kg_normalization_v1.json"
RECOMMENDATION_POLICY = ROOT / "src" / "hk_movie_rag" / "policies" / "kg_recommendation_v1.json"
SHA_A = "a" * 64
QUERY_NORMALIZATION_POLICY = load_graph_normalization_policy_bytes(
    NORMALIZATION_POLICY.read_bytes()
)
DIRECTOR_ID = person_entity_id(normalize_query_key("袁和平"))
CAST_ID = person_entity_id(normalize_query_key("成龍"))


@dataclass(frozen=True)
class SqlCall:
    operation: str
    sql: str
    params: tuple[object, ...]


@dataclass
class ScriptedConnection:
    parent_status: str | None = "active"
    movie_rows: list[tuple[str, str, Mapping[str, object]]] = field(default_factory=list)
    projection_row: tuple[object, ...] | None = None
    run_statuses: dict[tuple[str, str], tuple[str, str | None]] = field(default_factory=dict)
    reclaimable_runs: set[tuple[str, str]] = field(default_factory=set)
    run_receipts: dict[tuple[str, str], tuple[int, object]] = field(default_factory=dict)
    failure_operation: str | None = None
    finish_candidates: list[tuple[object, ...]] | None = None
    graph_schema_exists: bool = True
    graph_schema_ready: bool = True
    calls: list[SqlCall] = field(default_factory=list)
    transactions: int = 0
    rollbacks: int = 0
    temp_rows: dict[str, list[tuple[object, ...]]] = field(default_factory=dict)
    query_one: dict[str, tuple[object, ...] | None] = field(default_factory=dict)
    query_rows: dict[str, list[tuple[object, ...]]] = field(default_factory=dict)
    _snapshot: (
        tuple[
            tuple[object, ...] | None,
            dict[tuple[str, str], tuple[str, str | None]],
            set[tuple[str, str]],
            dict[tuple[str, str], tuple[int, object]],
        ]
        | None
    ) = None

    @contextmanager
    def transaction(self) -> Iterator[ScriptedConnection]:
        self.transactions += 1
        self._snapshot = (
            copy.deepcopy(self.projection_row),
            copy.deepcopy(self.run_statuses),
            copy.deepcopy(self.reclaimable_runs),
            copy.deepcopy(self.run_receipts),
        )
        try:
            yield self
        except Exception:
            assert self._snapshot is not None
            (
                self.projection_row,
                self.run_statuses,
                self.reclaimable_runs,
                self.run_receipts,
            ) = self._snapshot
            self.rollbacks += 1
            raise
        finally:
            self._snapshot = None

    @contextmanager
    def cursor(self) -> Iterator[ScriptedCursor]:
        yield ScriptedCursor(self)


class ScriptedCursor:
    def __init__(self, connection: ScriptedConnection) -> None:
        self.connection = connection
        self.operation = ""
        self.params: tuple[object, ...] = ()
        self.rowcount = 1

    def execute(self, sql: str, params: Sequence[object] | None = None) -> None:
        self.operation = _operation(sql)
        self.params = tuple(params or ())
        self.connection.calls.append(SqlCall(self.operation, sql, self.params))
        if self.operation == "migration" and "CREATE TABLE kg_edges" in sql:
            self.connection.graph_schema_exists = True
            self.connection.graph_schema_ready = True
        elif self.operation == "insert_projection" and self.connection.projection_row is None:
            values = self.params
            self.connection.projection_row = (*values[:12], None, "loading")
        elif self.operation == "insert_run":
            release_id, run_id, projection_id = self.params
            key = (str(release_id), str(run_id))
            existing = self.connection.run_statuses.get(key)
            wanted = (str(projection_id), "running")
            if existing is not None and existing != wanted:
                self.rowcount = 0
            else:
                self.connection.run_statuses[key] = wanted
        elif self.operation == "insert_metadata_conflict_run":
            release_id, run_id, projection_id = self.params
            key = (str(release_id), str(run_id))
            self.connection.run_statuses[key] = (
                str(projection_id),
                "failed:PROJECTION_METADATA_CONFLICT",
            )
        elif self.operation == "supersede_stale_first_load":
            release_id, run_id, projection_id = map(str, self.params)
            key = (release_id, run_id)
            if key not in self.connection.reclaimable_runs or self.connection.run_statuses.get(
                key
            ) != (projection_id, "running"):
                self.rowcount = 0
            else:
                self.connection.run_statuses[key] = (
                    projection_id,
                    "failed:STALE_FIRST_LOAD_SUPERSEDED",
                )
        elif self.operation == "activate_projection":
            assert self.connection.projection_row is not None
            actual_counts, projection_id, release_id, digest = self.params
            row = self.connection.projection_row
            assert (row[0], row[1], row[10]) == (projection_id, release_id, digest)
            self.connection.projection_row = (*row[:12], json.loads(str(actual_counts)), "active")
        elif self.operation == "finish_run":
            if len(self.params) == 3:
                total, release_id, run_id = self.params
                projection_id = self.connection.run_statuses[(str(release_id), str(run_id))][0]
                legacy_finish = True
            else:
                total, release_id, run_id, projection_id = self.params
                legacy_finish = False
            key = (str(release_id), str(run_id))
            current = self.connection.run_statuses.get(key)
            projection_row = self.connection.projection_row
            expected_counts = None
            if projection_row is not None:
                expected_counts = (
                    json.loads(projection_row[11])
                    if isinstance(projection_row[11], str)
                    else projection_row[11]
                )
            if (
                self.connection.failure_operation == "finish_run"
                or current != (str(projection_id), "running")
                or (
                    not legacy_finish
                    and (
                        projection_row is None
                        or (projection_row[0], projection_row[1], projection_row[13])
                        != (str(projection_id), str(release_id), "active")
                        or projection_row[12] != expected_counts
                    )
                )
            ):
                self.rowcount = 0
            else:
                self.connection.run_statuses[key] = (str(projection_id), "complete")
                assert type(total) is int
                self.connection.run_receipts[key] = (
                    total,
                    "2000-01-01T00:00:00+00:00",
                )
        elif self.operation == "fail_projection":
            projection_id, release_id = self.params
            projection_row = self.connection.projection_row
            if projection_row is not None and (
                projection_row[0],
                projection_row[1],
                projection_row[13],
            ) == (
                projection_id,
                release_id,
                "loading",
            ):
                self.connection.projection_row = (*projection_row[:13], "failed")
            else:
                self.rowcount = 0
        elif self.operation == "fail_run":
            error_code, release_id, run_id, projection_id = self.params
            key = (str(release_id), str(run_id))
            current = self.connection.run_statuses.get(key)
            if current == (str(projection_id), "running"):
                self.connection.run_statuses[key] = (str(projection_id), f"failed:{error_code}")
            else:
                self.rowcount = 0

    def executemany(self, sql: str, params: Sequence[Sequence[object]]) -> None:
        self.operation = _operation(sql)
        values = [tuple(row) for row in params]
        self.connection.calls.append(SqlCall(self.operation, sql, tuple(values)))
        self.connection.temp_rows[self.operation] = values

    def fetchone(self) -> tuple[object, ...] | None:
        if self.operation in self.connection.query_one:
            return self.connection.query_one[self.operation]
        if self.operation == "schema_status":
            return (
                self.connection.graph_schema_exists,
                self.connection.graph_schema_ready,
            )
        if self.operation == "lock_parent":
            return (
                (self.connection.parent_status,)
                if self.connection.parent_status is not None
                else None
            )
        if self.operation in {"lock_projection", "select_projection_after_begin"}:
            return self.connection.projection_row
        if self.operation == "check_running_first_load":
            release_id, projection_id, run_id = map(str, self.params)
            return next(
                (
                    (candidate_run_id,)
                    for (candidate_release_id, candidate_run_id), (
                        candidate_projection_id,
                        status,
                    ) in self.connection.run_statuses.items()
                    if candidate_release_id == release_id
                    and candidate_projection_id == projection_id
                    and candidate_run_id != run_id
                    and status == "running"
                ),
                None,
            )
        if self.operation == "lock_projection_run_owner":
            release_id, projection_id, run_id = map(str, self.params)
            value = self.connection.run_statuses.get((release_id, run_id))
            if value is None or value[0] != projection_id:
                return None
            status = value[1]
            return ("failed" if status and status.startswith("failed:") else status,)
        if self.operation == "select_run_after_begin":
            run_release_value, run_id_value = self.params
            value = self.connection.run_statuses.get((str(run_release_value), str(run_id_value)))
            return value
        if self.operation.startswith("compare_") or self.operation.startswith("validate_"):
            return (1,) if self.connection.failure_operation == self.operation else None
        if self.operation == "readiness":
            row = self.connection.projection_row
            if row is None:
                return None
            ready_projection_id, digest, ready_release_id = self.params
            if (row[0], row[10], row[1], row[13]) != (
                ready_projection_id,
                digest,
                ready_release_id,
                "active",
            ) or self.connection.parent_status != "active":
                return None
            return (*row, self.connection.parent_status)
        return None

    def fetchall(self) -> list[tuple[object, ...]]:
        if self.operation in self.connection.query_rows:
            return list(self.connection.query_rows[self.operation])
        if self.operation == "lock_movies":
            return list(self.connection.movie_rows)
        if self.operation == "select_running_first_load_claims":
            timeout_seconds, release_id, projection_id, run_id = self.params
            assert timeout_seconds == 1_800
            running_claims: list[tuple[object, ...]] = [
                (
                    candidate_run_id,
                    (str(candidate_release_id), str(candidate_run_id))
                    in self.connection.reclaimable_runs,
                )
                for (candidate_release_id, candidate_run_id), (
                    candidate_projection_id,
                    status,
                ) in self.connection.run_statuses.items()
                if candidate_release_id == str(release_id)
                and candidate_projection_id == str(projection_id)
                and candidate_run_id != str(run_id)
                and status == "running"
            ]
            return sorted(running_claims)
        if self.operation == "lock_completed_run_for_finish_confirmation":
            (run_id,) = map(str, self.params)
            row = self.connection.projection_row
            if row is None:
                return []
            candidates: list[tuple[object, ...]] = (
                list(self.connection.finish_candidates)
                if self.connection.finish_candidates is not None
                else [
                    (
                        release_id,
                        projection_id,
                        status,
                        row[13],
                        row[11],
                        row[12],
                        *self.connection.run_receipts.get(
                            (release_id, candidate_run_id), (0, None)
                        ),
                    )
                    for (release_id, candidate_run_id), (
                        projection_id,
                        status,
                    ) in self.connection.run_statuses.items()
                    if candidate_run_id == run_id
                ]
            )
            sql = self.connection.calls[-1].sql
            if re.search(r"\brun\.status\s*=\s*'complete'", sql):
                candidates = [candidate for candidate in candidates if candidate[2] == "complete"]
            if re.search(r"\brun\.status\s*,", sql):
                return candidates
            return [
                (
                    candidate[0],
                    candidate[1],
                    *candidate[3:],
                )
                for candidate in candidates
            ]
        return []


@dataclass
class ScriptedPool:
    connection_value: ScriptedConnection
    checkout_count: int = 0
    timeouts: list[float] = field(default_factory=list)

    @contextmanager
    def connection(self, *, timeout: float) -> Iterator[ScriptedConnection]:
        self.checkout_count += 1
        self.timeouts.append(timeout)
        yield self.connection_value


def _operation(sql: str) -> str:
    match = re.search(r"/\* kg:([a-z0-9_]+) \*/", sql)
    return match.group(1) if match else "migration"


def _movie() -> dict[str, str]:
    return {
        "movie_id": "tiny-001",
        "chinese_title": "醉拳",
        "english_title": "Drunken Master",
        "release_date": "1978-10-05",
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "",
        "cast": "成龍",
        "genre": "動作",
        "runtime_minutes": "111",
        "production_company": "思遠影業公司",
        "data_source": "governed fixture",
    }


def _build_verified_projection(
    tmp_path: Path, *, rag_release_id: str = "v1.2-demo"
) -> VerifiedGraphProjection:
    source_root = tmp_path / "source"
    release_dir = source_root / "data" / "release" / "v1.2"
    release_dir.mkdir(parents=True)
    movies_path = release_dir / "movies.parquet"
    table = pa.Table.from_pylist(
        [_movie()], schema=pa.schema([(name, pa.string()) for name in MOVIE_FIELDS])
    )
    pq.write_table(table, movies_path)
    movies_bytes = movies_path.read_bytes()
    release_manifest = {
        "artifacts": [
            {
                "relative_path": "data/release/v1.2/movies.parquet",
                "row_count": 1,
                "schema_path": "schemas/movie.schema.json",
                "sha256": hashlib.sha256(movies_bytes).hexdigest(),
                "size_bytes": len(movies_bytes),
            }
        ],
        "expected_counts": {
            "audit_rows": 0,
            "pilot_movies": 0,
            "quarantine_movies": 0,
            "release_movies": 1,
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
        "source_manifest_sha256": SHA_A,
    }
    release_manifest_path = release_dir / "release_manifest.json"
    release_manifest_path.write_bytes(canonical_json_bytes(release_manifest) + b"\n")
    rag_config = tmp_path / "rag_demo.yaml"
    rag_config.write_text(
        'schema_version: "1.1"\n'
        f"rag_release_id: {rag_release_id}\n"
        "parent_release_manifest_sha256: "
        f"{hashlib.sha256(release_manifest_path.read_bytes()).hexdigest()}\n",
        encoding="utf-8",
        newline="\n",
    )
    result = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "bundle",
    )
    return verify_graph_projection(result.manifest_path)


@pytest.fixture
def projection(tmp_path: Path) -> VerifiedGraphProjection:
    return _build_verified_projection(tmp_path)


@pytest.fixture
def authority_path(tmp_path: Path, projection: VerifiedGraphProjection) -> Path:
    path = tmp_path / "packaged-authority.json"
    path.write_bytes(projection.manifest_bytes)
    return path


def _rebind_manifest(
    projection: VerifiedGraphProjection,
    authority_path: Path,
    manifest: Mapping[str, object],
) -> VerifiedGraphProjection:
    rebound = copy.deepcopy(dict(manifest))
    digest_input = {key: value for key, value in rebound.items() if key != "projection_digest"}
    projection_digest = sha256_hex("hk-movie-kg/projection/v1", canonical_json_bytes(digest_input))
    rebound["projection_digest"] = projection_digest
    manifest_bytes = canonical_json_bytes(rebound) + b"\n"
    projection.manifest_path.write_bytes(manifest_bytes)
    authority_path.write_bytes(manifest_bytes)
    return replace(
        projection,
        manifest=rebound,
        projection_digest=projection_digest,
        manifest_bytes=manifest_bytes,
    )


def _rebind_artifact(
    projection: VerifiedGraphProjection,
    authority_path: Path,
    artifact_name: str,
) -> VerifiedGraphProjection:
    manifest = copy.deepcopy(dict(projection.manifest))
    artifacts = manifest["artifacts"]
    assert isinstance(artifacts, list)
    artifact_path = projection.manifest_path.parent / artifact_name
    artifact_bytes = artifact_path.read_bytes()
    for item in artifacts:
        assert isinstance(item, dict)
        if item.get("path") == artifact_name:
            item["sha256"] = hashlib.sha256(artifact_bytes).hexdigest()
            item["size_bytes"] = len(artifact_bytes)
            item["row_count"] = len(artifact_bytes.splitlines())
            break
    else:
        raise AssertionError(f"missing artifact binding: {artifact_name}")
    return _rebind_manifest(projection, authority_path, manifest)


@pytest.fixture
def connection(projection: VerifiedGraphProjection) -> ScriptedConnection:
    payload = build_rag_movie_record(_movie())
    return ScriptedConnection(movie_rows=[("tiny-001", rag_movie_payload_sha256(payload), payload)])


@pytest.fixture
def repository(connection: ScriptedConnection, authority_path: Path) -> GraphRepository:
    return GraphRepository(connection, authority_path=authority_path)


def _begin_and_load(
    repository: GraphRepository, projection: VerifiedGraphProjection, run_id: str = "run-1"
) -> GraphProjectionState:
    repository.begin_projection(projection, run_id)
    return repository.load_and_activate_projection(projection, run_id)


def test_root_and_packaged_graph_migration_are_identical_and_ordered() -> None:
    root = ROOT_MIGRATION.read_bytes()
    assert root == PACKAGED_MIGRATION.read_bytes()
    sql = root.decode("utf-8")
    ordered = [
        "ALTER TABLE ingestion_runs",
        "CREATE TABLE kg_projections",
        "CREATE TABLE kg_entities",
        "CREATE TABLE kg_aliases",
        "CREATE TABLE kg_edges",
        "ADD CONSTRAINT ingestion_runs_projection_release_fk",
        "CREATE FUNCTION public.reject_immutable_graph_record_change",
        "CREATE FUNCTION public.enforce_kg_projection_lifecycle",
        "CREATE FUNCTION public.reject_failed_kg_projection_retry",
    ]
    assert [sql.index(value) for value in ordered] == sorted(sql.index(value) for value in ordered)
    assert "run_kind IN ('rag_release', 'kg_projection')" in sql
    assert "run_kind <> 'kg_projection' OR projection_id IS NOT NULL" in sql
    assert "FOREIGN KEY (projection_id, rag_release_id)" in sql
    assert "FOREIGN KEY (rag_release_id, source_movie_id)" in sql
    assert "cardinality(source_token_positions) = occurrence_count" in sql
    assert "jsonb_array_length(source_occurrences) = occurrence_count" in sql
    assert sql.count("CREATE INDEX kg_aliases_") == 2
    assert sql.count("CREATE INDEX kg_edges_") == 2
    assert "BEFORE INSERT OR UPDATE OR DELETE ON public.kg_entities" in sql
    assert "BEFORE INSERT OR UPDATE OR DELETE ON public.kg_aliases" in sql
    assert "BEFORE INSERT OR UPDATE OR DELETE ON public.kg_edges" in sql


def test_child_insert_triggers_allow_only_loading_projection_rows(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    sql = ROOT_MIGRATION.read_text(encoding="utf-8")
    assert "IF TG_OP = 'INSERT'" in sql
    assert "FROM public.kg_projections" in sql
    assert "status = 'loading'" in sql
    assert "graph records may be inserted only while the projection is loading" in sql
    repository.ensure_schema()
    status_sql = connection.calls[0].sql
    assert "(database_trigger.tgtype & 4) = 4" in status_sql
    assert "(database_trigger.tgtype & 8) = 8" in status_sql
    assert "(database_trigger.tgtype & 16) = 16" in status_sql


@pytest.mark.parametrize("terminal_status", ["active", "failed"])
def test_projection_insert_trigger_rejects_direct_terminal_state_definitions(
    repository: GraphRepository,
    connection: ScriptedConnection,
    terminal_status: str,
) -> None:
    migration = ROOT_MIGRATION.read_text(encoding="utf-8")
    lifecycle_start = migration.index("CREATE FUNCTION public.enforce_kg_projection_lifecycle")
    lifecycle_end = migration.index("$$;", lifecycle_start)
    lifecycle = migration[lifecycle_start:lifecycle_end]
    assert terminal_status in {"active", "failed"}
    assert "IF TG_OP = 'INSERT'" in lifecycle
    assert "NEW.status IS DISTINCT FROM 'loading'" in lifecycle
    assert "NEW.actual_counts IS NOT NULL" in lifecycle
    assert "NEW.activated_at IS NOT NULL" in lifecycle
    assert "initial graph projections must be loading" in lifecycle
    assert "BEFORE INSERT OR UPDATE OR DELETE ON public.kg_projections" in migration
    assert "failed graph projection IDs cannot be retried" in migration

    repository.ensure_schema()
    status_sql = connection.calls[0].sql
    assert "kg_projections_lifecycle" in status_sql
    assert "(database_trigger.tgtype & 4) = 4" in status_sql
    assert "(database_trigger.tgtype & 8) = 8" in status_sql
    assert "(database_trigger.tgtype & 16) = 16" in status_sql
    assert "trigger_namespace.nspname = 'public'" in status_sql
    assert "trigger_function.prosrc" in status_sql


def test_ensure_schema_migrates_an_absent_schema_then_rechecks_it(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    connection.graph_schema_exists = False
    connection.graph_schema_ready = False
    repository.ensure_schema()
    assert [call.operation for call in connection.calls] == [
        "schema_status",
        "migration",
        "schema_status",
    ]
    assert connection.calls[1].sql.encode("utf-8") == PACKAGED_MIGRATION.read_bytes()


def test_ensure_schema_does_not_replay_migration_when_contract_is_complete(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    repository.ensure_schema()
    assert [call.operation for call in connection.calls] == ["schema_status"]


def test_ensure_schema_rejects_a_partial_or_outdated_contract(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    connection.graph_schema_ready = False
    with pytest.raises(GraphDatabaseError, match="graph schema contract is outdated"):
        repository.ensure_schema()
    assert [call.operation for call in connection.calls] == ["schema_status"]


def test_schema_status_binds_exact_columns_constraints_indexes_and_triggers(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    repository.ensure_schema()
    sql = connection.calls[0].sql
    for exact_columns in (
        "ARRAY['projection_id', 'rag_release_id', 'schema_version'",
        "ARRAY['projection_id', 'rag_release_id', 'entity_id', 'entity_type'",
        "ARRAY['projection_id', 'alias_id', 'entity_id', 'source_label'",
        "ARRAY['projection_id', 'edge_id', 'rag_release_id'",
    ):
        assert exact_columns in sql
    assert "array_agg(column_name::text ORDER BY ordinal_position)" in sql
    assert "COUNT(*) FILTER (WHERE contype = 'f') = 4" in sql
    assert "COUNT(*) FILTER (WHERE contype = 'c') = 10" in sql
    assert "ingestion_runs_projection_release_fk" in sql
    assert "ingestion_runs_graph_projection_required" in sql
    assert "FOREIGN KEY (projection_id, subject_entity_id)" in sql
    assert "FOREIGN KEY (projection_id, object_entity_id)" in sql
    assert "FOREIGN KEY (rag_release_id, source_movie_id)" in sql
    assert "pg_get_constraintdef" in sql
    assert "indexdef LIKE" in sql
    assert "tablename = 'kg_aliases'" in sql
    assert "tablename = 'kg_edges'" in sql
    assert "database_trigger.tgrelid" in sql
    assert "trigger_function.proname" in sql


def test_schema_status_binds_full_postgresql_16_graph_contract(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    migration = ROOT_MIGRATION.read_text(encoding="utf-8")
    repository.ensure_schema()
    sql = connection.calls[0].sql
    assert "PostgreSQL 16" in sql
    for attribute in (
        "ordinal_position",
        "data_type",
        "udt_name",
        "is_nullable",
        "column_default",
    ):
        assert attribute in sql
    assert "expected_graph_columns" in sql
    assert sql.count("EXCEPT") >= 8
    assert "expected_graph_constraints" in sql
    assert "pg_get_constraintdef" in sql
    assert "obj_description" not in sql
    assert "kg-graph-pg16-v1:" not in migration
    assert "confupdtype" in sql
    assert "confdeltype" in sql
    assert "expected_graph_indexes" in sql
    assert "index_namespace.nspname" in sql
    assert "access_method.amname" in sql
    assert "expected_graph_triggers" in sql
    assert "trigger_namespace.nspname" in sql
    assert "function_namespace.nspname" in sql
    assert "trigger_function.prosrc" in sql
    for table in ("kg_projections", "kg_entities", "kg_aliases", "kg_edges"):
        assert table in sql


def test_schema_status_hardcodes_every_named_constraint_definition_and_action(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    migration = ROOT_MIGRATION.read_text(encoding="utf-8")
    constraint_names = re.findall(r"\bCONSTRAINT ([a-z0-9_]+)", migration)
    assert len(constraint_names) == len(set(constraint_names)) == 52

    repository.ensure_schema()
    sql = connection.calls[0].sql
    for constraint_name in constraint_names:
        assert f"'{constraint_name}'" in sql
    for catalog_binding in (
        "database_constraint.conkey",
        "database_constraint.confkey",
        "database_constraint.confrelid",
        "database_constraint.confmatchtype",
        "database_constraint.confupdtype",
        "database_constraint.confdeltype",
        "database_constraint.convalidated",
        "database_constraint.condeferrable",
        "database_constraint.condeferred",
        "database_constraint.conislocal",
        "database_constraint.coninhcount",
        "database_constraint.connoinherit",
        "database_constraint.conparentid",
        "database_constraint.contypid",
        "database_constraint.confdelsetcols",
        "database_constraint.conexclop",
        "pg_get_expr(database_constraint.conbin",
    ):
        assert catalog_binding in sql


def test_schema_status_binds_trigger_when_clause_and_function_execution_flags(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    repository.ensure_schema()
    sql = connection.calls[0].sql
    for catalog_binding in (
        "database_trigger.tgqual",
        "database_trigger.tgtype::integer",
        "database_trigger.tgattr",
        "database_trigger.tgparentid",
        "database_trigger.tgconstraint",
        "database_trigger.tgnargs",
        "database_trigger.tgargs",
        "database_trigger.tgoldtable",
        "database_trigger.tgnewtable",
        "trigger_function.proconfig",
        "trigger_function.prosecdef",
        "trigger_function.provolatile",
        "trigger_function.proparallel",
        "trigger_function.proisstrict",
        "trigger_function.proleakproof",
        "trigger_function.prokind",
        "trigger_function.proretset",
        "trigger_function.pronargs",
        "trigger_function.pronargdefaults",
    ):
        assert catalog_binding in sql


def test_schema_status_binds_full_postgresql_16_index_definitions(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    repository.ensure_schema()
    sql = connection.calls[0].sql
    for catalog_binding in (
        "pg_get_indexdef",
        "database_index.indcollation",
        "database_index.indclass",
        "database_index.indoption",
        "database_index.indnkeyatts",
        "database_index.indnatts",
        "database_index.indnullsnotdistinct",
        "database_index.indcheckxmin",
        "collation_namespace.nspname",
        "operator_namespace.nspname",
        "operator_class.opcname",
        "index_class.reloptions",
        "index_class.relkind",
        "index_class.relpersistence",
    ):
        assert catalog_binding in sql
    for index_definition in (
        "CREATE INDEX kg_aliases_normalized_exact_lookup ON public.kg_aliases USING btree",
        "CREATE INDEX kg_aliases_simplified_query_lookup ON public.kg_aliases USING btree",
        "CREATE INDEX kg_edges_forward_lookup ON public.kg_edges USING btree",
        "CREATE INDEX kg_edges_reverse_lookup ON public.kg_edges USING btree",
    ):
        assert index_definition in sql
    assert "index_class.reltablespace" not in sql
    assert "expected_constraint_indexes" in sql
    assert "actual_constraint_indexes" in sql
    assert "actual_constraint_index_support" in sql


def test_schema_status_rejects_extra_graph_indexes_and_user_triggers(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    repository.ensure_schema()
    sql = connection.calls[0].sql
    index_catalog = sql[
        sql.index("actual_index_catalog AS (") : sql.index("actual_constraint_indexes AS (")
    ]
    assert "index_class.relname IN" not in index_catalog
    graph_indexes = sql[
        sql.index("actual_graph_indexes AS (") : sql.index("expected_graph_triggers(")
    ]
    assert "catalog.index_name NOT IN" in graph_indexes
    graph_triggers = sql[
        sql.index("actual_graph_triggers AS (") : sql.index(
            "SELECT\n                    to_regclass"
        )
    ]
    assert "NOT database_trigger.tgisinternal" in graph_triggers
    assert "table_class.relname IN" in graph_triggers
    assert "database_trigger.tgname IN" not in graph_triggers


def test_schema_status_constraint_counts_are_derived_from_the_migration(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    migration = ROOT_MIGRATION.read_text(encoding="utf-8")
    table_order = ("kg_projections", "kg_entities", "kg_aliases", "kg_edges")
    expected = {
        "kg_projections": (14, 1, 1, 2, 10),
        "kg_entities": (9, 1, 1, 0, 7),
        "kg_aliases": (11, 1, 1, 0, 9),
        "kg_edges": (15, 1, 4, 0, 10),
    }
    for index, table in enumerate(table_order):
        start = migration.index(f"CREATE TABLE {table}")
        end = (
            migration.index(f"CREATE TABLE {table_order[index + 1]}")
            if index + 1 < len(table_order)
            else migration.index("ALTER TABLE ingestion_runs", start)
        )
        block = migration[start:end]
        assert block.count("CHECK (") == expected[table][4]

    repository.ensure_schema()
    status_sql = connection.calls[0].sql
    for table, (total, primary, foreign, unique, checks) in expected.items():
        marker = f"WHERE conrelid = to_regclass('public.{table}')"
        marker_position = status_sql.index(marker)
        section = status_sql[max(0, marker_position - 700) : marker_position]
        assert f"COUNT(*) = {total}" in section
        assert f"COUNT(*) FILTER (WHERE contype = 'p') = {primary}" in section
        assert f"COUNT(*) FILTER (WHERE contype = 'f') = {foreign}" in section
        if unique:
            assert f"COUNT(*) FILTER (WHERE contype = 'u') = {unique}" in section
        assert f"COUNT(*) FILTER (WHERE contype = 'c') = {checks}" in section


def test_activation_reverifies_changed_artifact_bytes_through_public_path(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-changed-bytes")
    entities = [
        json.loads(line)
        for line in projection.entities_path.read_text(encoding="utf-8").splitlines()
    ]
    entities[0]["canonical_label"] = f"{entities[0]['canonical_label']} drift"
    projection.entities_path.write_bytes(canonical_jsonl_bytes(entities))
    with pytest.raises(GraphValidationError, match="verification|authority|artifact"):
        repository.load_and_activate_projection(projection, "run-changed-bytes")


def test_activation_rejects_reordered_artifact_even_when_manifest_is_rebound(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
    authority_path: Path,
) -> None:
    repository.begin_projection(projection, "run-reordered")
    entities = [
        json.loads(line)
        for line in projection.entities_path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(entities) > 1
    projection.entities_path.write_bytes(canonical_jsonl_bytes(list(reversed(entities))))
    rebound = _rebind_artifact(projection, authority_path, "kg_entities.jsonl")
    with pytest.raises(GraphValidationError, match="verification|order"):
        repository.load_and_activate_projection(rebound, "run-reordered")


def test_activation_rejects_extra_artifact_field_even_when_manifest_is_rebound(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
    authority_path: Path,
) -> None:
    repository.begin_projection(projection, "run-extra-field")
    entities = [
        json.loads(line)
        for line in projection.entities_path.read_text(encoding="utf-8").splitlines()
    ]
    entities[0]["unpersisted_authority"] = "drift"
    projection.entities_path.write_bytes(canonical_jsonl_bytes(entities))
    rebound = _rebind_artifact(projection, authority_path, "kg_entities.jsonl")
    with pytest.raises(GraphValidationError, match="verification|schema|field"):
        repository.load_and_activate_projection(rebound, "run-extra-field")


def test_activation_rejects_supplied_artifact_path_drift(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
    tmp_path: Path,
) -> None:
    alternate = tmp_path / "alternate-entities.jsonl"
    alternate.write_bytes(projection.entities_path.read_bytes())
    drifted = replace(projection, entities_path=alternate)
    with pytest.raises(GraphValidationError, match="binding|containment|verification"):
        repository.begin_projection(drifted, "run-path-drift")


@pytest.mark.parametrize(
    "policy_field",
    ["normalization_policy_sha256", "recommendation_policy_sha256"],
)
def test_public_begin_rejects_each_packaged_policy_digest_mismatch(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
    authority_path: Path,
    policy_field: str,
) -> None:
    manifest = copy.deepcopy(dict(projection.manifest))
    manifest[policy_field] = "0" * 64
    rebound = _rebind_manifest(projection, authority_path, manifest)
    with pytest.raises(GraphValidationError, match="policy|verification|authority"):
        repository.begin_projection(rebound, f"run-{policy_field}")


def test_activation_orders_timeout_advisory_and_exact_locks(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-order")
    connection.calls.clear()
    repository.load_and_activate_projection(projection, "run-order")
    assert [call.operation for call in connection.calls[:6]] == [
        "set_timeout",
        "advisory_lock",
        "lock_parent",
        "lock_projection",
        "lock_projection_run_owner",
        "lock_movies",
    ]
    assert connection.calls[0].params == ()
    assert "'600000ms'" in connection.calls[0].sql
    assert connection.calls[1].params == ("v1.2-kg1",)
    assert connection.calls[2].params == ("v1.2-demo",)
    assert connection.calls[3].params == ("v1.2-kg1", "v1.2-demo")
    assert connection.calls[4].params == ("v1.2-demo", "v1.2-kg1", "run-order")


def test_staged_postgresql_array_parameters_remain_lists_at_the_cursor_boundary(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-array-parameters")

    for operation, column_index in (
        ("stage_downloaded_aliases", 6),
        ("stage_derived_aliases", 6),
        ("stage_downloaded_edges", 9),
        ("stage_derived_edges", 9),
    ):
        rows = connection.temp_rows[operation]
        assert rows
        assert all(type(row[column_index]) is list for row in rows)


def test_successful_activation_drops_exact_staging_tables_after_their_last_use(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-drop-staging")

    operations = [call.operation for call in connection.calls]
    drop_calls = [
        call for call in connection.calls if call.operation == "drop_temp_projection_tables"
    ]
    assert len(drop_calls) == 1
    drop_sql = drop_calls[0].sql
    assert set(
        re.findall(r"\btmp_(?:downloaded|derived)_(?:entities|aliases|edges)\b", drop_sql)
    ) == {
        "tmp_downloaded_entities",
        "tmp_derived_entities",
        "tmp_downloaded_aliases",
        "tmp_derived_aliases",
        "tmp_downloaded_edges",
        "tmp_derived_edges",
    }
    drop_index = operations.index("drop_temp_projection_tables")
    assert operations.index("compare_edges_stored_minus_downloaded") < drop_index
    assert drop_index < operations.index("validate_endpoints")


@pytest.mark.parametrize(
    ("operation", "columns"),
    [
        (
            "compare_entities_downloaded_minus_derived",
            (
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
            ),
        ),
        (
            "compare_aliases_downloaded_minus_derived",
            (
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
            ),
        ),
        (
            "compare_edges_downloaded_minus_derived",
            (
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
            ),
        ),
    ],
)
def test_replay_comparisons_cover_every_field_in_both_directions(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    operation: str,
    columns: tuple[str, ...],
) -> None:
    _begin_and_load(repository, projection)
    call = next(item for item in connection.calls if item.operation == operation)
    reverse = next(
        item
        for item in connection.calls
        if item.operation
        == operation.replace("downloaded_minus_derived", "derived_minus_downloaded")
    )
    assert re.search(r"\bEXCEPT\b", call.sql)
    assert re.search(r"\bEXCEPT\b", reverse.sql)
    for column in columns:
        pattern = rf"\b{re.escape(column)}\b"
        assert len(re.findall(pattern, call.sql)) == 2
        assert len(re.findall(pattern, reverse.sql)) == 2


def test_first_load_activates_exact_counts_and_finishes_run(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    state = _begin_and_load(repository, projection, "run-success")
    assert state.status == "active"
    assert state.actual_counts == state.expected_counts == projection.manifest["expected_counts"]
    assert connection.run_statuses[("v1.2-demo", "run-success")] == (
        "v1.2-kg1",
        "complete",
    )
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "active"


def test_projection_state_deeply_freezes_expected_and_actual_counts(
    repository: GraphRepository,
    projection: VerifiedGraphProjection,
) -> None:
    state = _begin_and_load(repository, projection)
    for counts in (state.expected_counts, state.actual_counts):
        assert counts is not None
        entities = counts["entities"]
        assert isinstance(entities, Mapping)
        with pytest.raises(TypeError):
            cast(Any, entities)["total"] = 0


@pytest.mark.parametrize(
    "failure_operation",
    [
        "compare_entities_downloaded_minus_derived",
        "compare_entities_derived_minus_downloaded",
    ],
)
def test_failed_first_load_rolls_back_then_separate_failure_marking_is_terminal(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    failure_operation: str,
) -> None:
    repository.begin_projection(projection, "run-fail")
    connection.failure_operation = failure_operation
    with pytest.raises(GraphConflictError, match="re-derived"):
        repository.load_and_activate_projection(projection, "run-fail")
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "loading"
    assert connection.run_statuses[("v1.2-demo", "run-fail")][1] == "running"

    repository.fail_projection_ingestion("v1.2-kg1", "v1.2-demo", "run-fail", "REPLAY_MISMATCH")
    assert connection.projection_row[13] == "failed"
    assert connection.run_statuses[("v1.2-demo", "run-fail")][1] == ("failed:REPLAY_MISMATCH")
    with pytest.raises(GraphConflictError, match="failed.*cannot be retried"):
        repository.begin_projection(projection, "run-retry")


def test_active_identical_replay_checks_all_rows_without_mutating_projection(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    original = _begin_and_load(repository, projection, "run-first")
    before = copy.deepcopy(connection.projection_row)
    replay = _begin_and_load(repository, projection, "run-replay")
    assert replay == original
    assert connection.projection_row == before
    assert connection.run_statuses[("v1.2-demo", "run-replay")][1] == "complete"
    assert sum(call.operation == "drop_temp_projection_tables" for call in connection.calls) == 2


def test_loading_projection_allows_only_one_distinct_running_first_attempt(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-first-load")
    with pytest.raises(GraphConflictError, match="first-load.*running|already running"):
        repository.begin_projection(projection, "run-second-load")
    assert ("v1.2-demo", "run-second-load") not in connection.run_statuses

    repository.load_and_activate_projection(projection, "run-first-load")
    replay = repository.begin_projection(projection, "run-second-load")
    assert replay.status == "active"
    assert connection.run_statuses[("v1.2-demo", "run-second-load")][1] == "running"


def test_stale_loading_claim_is_atomically_superseded_by_a_new_owner(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-stranded")
    connection.reclaimable_runs.add(("v1.2-demo", "run-stranded"))

    recovered = repository.begin_projection(projection, "run-recovery")

    assert recovered.status == "loading"
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "loading"
    assert connection.run_statuses[("v1.2-demo", "run-stranded")] == (
        "v1.2-kg1",
        "failed:STALE_FIRST_LOAD_SUPERSEDED",
    )
    assert connection.run_statuses[("v1.2-demo", "run-recovery")] == (
        "v1.2-kg1",
        "running",
    )
    claim = next(
        call
        for call in connection.calls
        if call.operation == "select_running_first_load_claims"
        and call.params[-1] == "run-recovery"
    )
    assert "created_at <= now() - (%s * interval '1 second')" in claim.sql
    assert claim.params == (1_800, "v1.2-demo", "v1.2-kg1", "run-recovery")
    supersede = next(
        call for call in connection.calls if call.operation == "supersede_stale_first_load"
    )
    assert "STALE_FIRST_LOAD_SUPERSEDED" in supersede.sql


def test_superseded_first_load_run_cannot_load_or_fail_the_recovery_owner(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-stranded")
    connection.reclaimable_runs.add(("v1.2-demo", "run-stranded"))
    repository.begin_projection(projection, "run-recovery")

    connection.calls.clear()
    with pytest.raises(GraphConflictError, match="owner|running"):
        repository.load_and_activate_projection(projection, "run-stranded")
    assert not any(call.operation == "lock_movies" for call in connection.calls)

    with pytest.raises(GraphConflictError, match="cannot be marked failed"):
        repository.fail_projection_ingestion(
            "v1.2-kg1", "v1.2-demo", "run-stranded", "STALE_WORKER_FAILURE"
        )
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "loading"
    assert connection.run_statuses[("v1.2-demo", "run-recovery")] == (
        "v1.2-kg1",
        "running",
    )

    activated = repository.load_and_activate_projection(projection, "run-recovery")
    assert activated.status == "active"


def test_active_projection_missing_a_stored_row_conflicts_before_any_insert(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-first")
    repository.begin_projection(projection, "run-incomplete-replay")
    connection.calls.clear()
    connection.failure_operation = "compare_entities_downloaded_minus_stored"
    with pytest.raises(GraphConflictError, match="permanent graph replay"):
        repository.load_and_activate_projection(projection, "run-incomplete-replay")
    assert not any(call.operation.startswith("insert_missing_") for call in connection.calls)
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "active"


def test_active_projection_conflict_preserves_content_and_commits_failed_audit_run(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection)
    before = copy.deepcopy(connection.projection_row)
    assert before is not None
    connection.projection_row = (*before[:8], SHA_A, *before[9:])
    with pytest.raises(GraphConflictError, match="stored projection metadata"):
        repository.begin_projection(projection, "run-conflict")
    assert connection.projection_row == (*before[:8], SHA_A, *before[9:])
    assert connection.run_statuses[("v1.2-demo", "run-conflict")] == (
        "v1.2-kg1",
        "failed:PROJECTION_METADATA_CONFLICT",
    )
    assert connection.rollbacks == 0
    conflict_call = next(
        call for call in connection.calls if call.operation == "insert_metadata_conflict_run"
    )
    assert "PROJECTION_METADATA_CONFLICT" in conflict_call.sql


def test_cross_release_active_projection_id_conflict_uses_stored_fk_binding_for_audit(
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    authority_path: Path,
    tmp_path: Path,
) -> None:
    original_repository = GraphRepository(connection, authority_path=authority_path)
    _begin_and_load(original_repository, projection, "run-original")
    before = copy.deepcopy(connection.projection_row)
    assert before is not None

    conflicting = _build_verified_projection(
        tmp_path / "cross-release", rag_release_id="v1.2-other"
    )
    conflicting_authority = tmp_path / "cross-release-authority.json"
    conflicting_authority.write_bytes(conflicting.manifest_bytes)
    conflicting_repository = GraphRepository(connection, authority_path=conflicting_authority)
    with pytest.raises(GraphConflictError, match="parent release|stored projection metadata"):
        conflicting_repository.begin_projection(conflicting, "run-cross-release-conflict")

    assert connection.projection_row == before
    assert connection.run_statuses[("v1.2-demo", "run-cross-release-conflict")] == (
        "v1.2-kg1",
        "failed:PROJECTION_METADATA_CONFLICT",
    )
    assert ("v1.2-other", "run-cross-release-conflict") not in connection.run_statuses
    select_call = next(
        call
        for call in connection.calls
        if call.operation == "select_projection_after_begin" and call.params == ("v1.2-kg1",)
    )
    assert re.search(r"WHERE projection_id = %s\s+FOR UPDATE", select_call.sql)


@pytest.mark.parametrize("parent_status", [None, "loading", "failed"])
def test_activation_rejects_a_missing_or_inactive_parent_release(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    parent_status: str | None,
) -> None:
    repository.begin_projection(projection, "run-parent")
    connection.parent_status = parent_status
    with pytest.raises(GraphValidationError, match="parent RAG release is not active"):
        repository.load_and_activate_projection(projection, "run-parent")
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "loading"


def test_activation_rejects_wrong_parent_movie_payload_digest(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-payload")
    movie_id, _digest, payload = connection.movie_rows[0]
    connection.movie_rows = [(movie_id, SHA_A, payload)]
    with pytest.raises(GraphValidationError, match="movie payload digest"):
        repository.load_and_activate_projection(projection, "run-payload")


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ("validate_endpoints", "orphan endpoint"),
        ("validate_source_movies", "source movie"),
        ("validate_path_duplicates", "path-affecting duplicate"),
    ],
)
def test_activation_rejects_database_relationship_invariant_failures(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    operation: str,
    message: str,
) -> None:
    repository.begin_projection(projection, "run-invariant")
    connection.failure_operation = operation
    with pytest.raises(GraphValidationError, match=message):
        repository.load_and_activate_projection(projection, "run-invariant")
    assert connection.projection_row is not None
    assert connection.projection_row[13] == "loading"


def test_source_movie_endpoint_mismatch_is_rejected_before_activation(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-source-endpoint")
    connection.failure_operation = "validate_source_movie_endpoint"
    with pytest.raises(GraphValidationError, match="source-movie endpoint"):
        repository.load_and_activate_projection(projection, "run-source-endpoint")


def test_counter_mismatch_is_rejected_by_fresh_public_verification(
    connection: ScriptedConnection,
    authority_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    counts = copy.deepcopy(projection.manifest["expected_counts"])
    assert isinstance(counts, dict)
    assert isinstance(counts["entities"], dict)
    counts["entities"]["total"] += 1
    manifest = {**projection.manifest, "expected_counts": counts}
    drifted = _rebind_manifest(projection, authority_path, manifest)
    repository = GraphRepository(connection, authority_path=authority_path)
    with pytest.raises(GraphValidationError, match="verification"):
        repository.begin_projection(drifted, "run-count")


def test_readiness_requires_exact_id_digest_parent_status_and_counts(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    expected = _begin_and_load(repository, projection)
    assert (
        repository.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")
        == expected
    )
    for args in [
        ("v1.2-kg2", projection.projection_digest, "v1.2-demo"),
        ("v1.2-kg1", SHA_A, "v1.2-demo"),
        ("v1.2-kg1", projection.projection_digest, "v1.2-other"),
    ]:
        with pytest.raises(GraphNotReadyError):
            repository.assert_projection_ready(*args)
    connection.parent_status = "failed"
    with pytest.raises(GraphNotReadyError):
        repository.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")
    connection.parent_status = "active"
    assert connection.projection_row is not None
    row = connection.projection_row
    connection.projection_row = (*row[:12], {"entities": {"total": 0}}, row[13])
    with pytest.raises(GraphNotReadyError, match="counts"):
        repository.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")


def test_failure_marking_accepts_only_bounded_redacted_error_codes(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-redaction")
    for raw in [
        "postgresql://rag:secret@example/db",
        "contains spaces",
        "x" * 65,
        "lowercase",
        "LINE\nBREAK",
    ]:
        before = len(connection.calls)
        with pytest.raises(GraphValidationError, match="error code"):
            repository.fail_projection_ingestion("v1.2-kg1", "v1.2-demo", "run-redaction", raw)
        assert len(connection.calls) == before
    repository.fail_projection_ingestion(
        "v1.2-kg1", "v1.2-demo", "run-redaction", "PAYLOAD_DIGEST_MISMATCH"
    )
    fail_call = next(call for call in connection.calls if call.operation == "fail_run")
    assert fail_call.params == (
        "PAYLOAD_DIGEST_MISMATCH",
        "v1.2-demo",
        "run-redaction",
        "v1.2-kg1",
    )


def test_public_finish_rejects_unverified_active_replay_and_only_confirms_verified_run(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-initial")
    repository.begin_projection(projection, "run-finish")
    exact_stats = GraphProjectionStats(
        entity_count=4,
        alias_count=5,
        edge_count=3,
        predicate_counts={
            "ACTED_IN": 1,
            "DIRECTED_BY": 1,
            "HAS_GENRE": 1,
            "WRITTEN_BY": 0,
        },
    )

    before_direct_finish = len(connection.calls)
    with pytest.raises(GraphConflictError, match="complete|verified|replay"):
        repository.finish_projection_run("run-finish", exact_stats)
    assert [call.operation for call in connection.calls[before_direct_finish:]] == [
        "lock_completed_run_for_finish_confirmation"
    ]
    assert connection.run_statuses[("v1.2-demo", "run-finish")] == (
        "v1.2-kg1",
        "running",
    )

    repository.load_and_activate_projection(projection, "run-finish")
    assert connection.run_statuses[("v1.2-demo", "run-finish")] == (
        "v1.2-kg1",
        "complete",
    )
    before_confirmation = len(connection.calls)
    repository.finish_projection_run("run-finish", exact_stats)
    assert [call.operation for call in connection.calls[before_confirmation:]] == [
        "lock_completed_run_for_finish_confirmation"
    ]
    assert not hasattr(repository, "_run_bindings")


def test_finish_projection_run_rejects_caller_stats_that_differ_from_locked_counts(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-false-stats")
    before_receipt = connection.run_receipts[("v1.2-demo", "run-false-stats")]
    before_finish_writes = sum(call.operation == "finish_run" for call in connection.calls)
    with pytest.raises(GraphConflictError, match="statistics|counts"):
        repository.finish_projection_run(
            "run-false-stats",
            GraphProjectionStats(
                entity_count=4,
                alias_count=5,
                edge_count=6,
                predicate_counts={
                    "ACTED_IN": 1,
                    "DIRECTED_BY": 2,
                    "HAS_GENRE": 3,
                    "WRITTEN_BY": 0,
                },
            ),
        )
    assert connection.run_statuses[("v1.2-demo", "run-false-stats")][1] == "complete"
    assert connection.run_receipts[("v1.2-demo", "run-false-stats")] == before_receipt
    assert sum(call.operation == "finish_run" for call in connection.calls) == before_finish_writes


@pytest.mark.parametrize(
    "receipt",
    [
        (11, "2000-01-01T00:00:00+00:00"),
        (12, None),
    ],
)
def test_public_finish_rejects_incomplete_or_wrong_aggregate_completion_receipt(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
    receipt: tuple[int, object | None],
) -> None:
    _begin_and_load(repository, projection, "run-bad-receipt")
    connection.run_receipts[("v1.2-demo", "run-bad-receipt")] = receipt

    with pytest.raises(GraphConflictError, match="completion receipt|verified counts"):
        repository.finish_projection_run(
            "run-bad-receipt",
            GraphProjectionStats(
                entity_count=4,
                alias_count=5,
                edge_count=3,
                predicate_counts={
                    "ACTED_IN": 1,
                    "DIRECTED_BY": 1,
                    "HAS_GENRE": 1,
                    "WRITTEN_BY": 0,
                },
            ),
        )


def test_finish_projection_run_rejects_loading_projection_and_rolls_back(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-loading-finish")
    before_rollbacks = connection.rollbacks
    with pytest.raises(GraphConflictError, match="active|completed"):
        repository.finish_projection_run(
            "run-loading-finish",
            GraphProjectionStats(
                entity_count=4,
                alias_count=5,
                edge_count=3,
                predicate_counts={
                    "ACTED_IN": 1,
                    "DIRECTED_BY": 1,
                    "HAS_GENRE": 1,
                    "WRITTEN_BY": 0,
                },
            ),
        )
    assert connection.rollbacks == before_rollbacks + 1
    assert connection.run_statuses[("v1.2-demo", "run-loading-finish")][1] == "running"


def test_finish_projection_run_rejects_duplicate_run_id_across_releases(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    state = _begin_and_load(repository, projection, "run-initial")
    repository.begin_projection(projection, "shared-run")
    repository.load_and_activate_projection(projection, "shared-run")
    connection.run_statuses[("another-release", "shared-run")] = (
        "another-projection",
        "running",
    )
    connection.finish_candidates = [
        (
            "v1.2-demo",
            "v1.2-kg1",
            "complete",
            "active",
            dict(state.expected_counts),
            dict(state.actual_counts or {}),
            12,
            "2000-01-01T00:00:00+00:00",
        ),
        (
            "another-release",
            "another-projection",
            "running",
            "active",
            dict(state.expected_counts),
            dict(state.actual_counts or {}),
            12,
            "2000-01-01T00:00:00+00:00",
        ),
    ]
    before_finish_writes = sum(call.operation == "finish_run" for call in connection.calls)
    with pytest.raises(GraphConflictError, match="unique|ambiguous|completed"):
        repository.finish_projection_run(
            "shared-run",
            GraphProjectionStats(
                entity_count=4,
                alias_count=5,
                edge_count=3,
                predicate_counts={
                    "ACTED_IN": 1,
                    "DIRECTED_BY": 1,
                    "HAS_GENRE": 1,
                    "WRITTEN_BY": 0,
                },
            ),
        )
    assert sum(call.operation == "finish_run" for call in connection.calls) == before_finish_writes


def test_verified_active_replay_rolls_back_when_internal_finish_rowcount_is_not_one(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    _begin_and_load(repository, projection, "run-initial")
    repository.begin_projection(projection, "run-rowcount")
    connection.failure_operation = "finish_run"
    with pytest.raises(GraphConflictError, match="cannot be completed"):
        repository.load_and_activate_projection(projection, "run-rowcount")
    assert connection.run_statuses[("v1.2-demo", "run-rowcount")][1] == "running"


def test_direct_and_pool_paths_each_own_one_transactional_checkout(
    connection: ScriptedConnection,
    authority_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    direct = GraphRepository(connection, authority_path=authority_path)
    _begin_and_load(direct, projection)
    before_transactions = connection.transactions
    direct.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")
    assert connection.transactions == before_transactions + 1

    pooled_connection = copy.deepcopy(connection)
    pool = ScriptedPool(pooled_connection)
    pooled = GraphRepository.from_pool(pool, authority_path=authority_path)
    pooled.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")
    assert pool.checkout_count == 1
    assert pool.timeouts == [10.0]


def test_readiness_public_read_is_read_only_timed_and_lock_free_for_direct_and_pool(
    connection: ScriptedConnection,
    authority_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    direct = GraphRepository(connection, authority_path=authority_path)
    _begin_and_load(direct, projection)
    direct_start = len(connection.calls)

    direct.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")

    direct_calls = connection.calls[direct_start:]
    assert [call.operation for call in direct_calls] == [
        "query_read_only",
        "query_timeout",
        "readiness",
    ]
    assert "SET TRANSACTION READ ONLY" in direct_calls[0].sql
    assert "2000ms" in direct_calls[1].sql
    assert "FOR SHARE" not in direct_calls[2].sql.upper()

    pooled_connection = copy.deepcopy(connection)
    pool = ScriptedPool(pooled_connection)
    pooled = GraphRepository.from_pool(pool, authority_path=authority_path)
    pool_start = len(pooled_connection.calls)

    pooled.assert_projection_ready("v1.2-kg1", projection.projection_digest, "v1.2-demo")

    pool_calls = pooled_connection.calls[pool_start:]
    assert [call.operation for call in pool_calls] == [
        "query_read_only",
        "query_timeout",
        "readiness",
    ]
    assert "SET TRANSACTION READ ONLY" in pool_calls[0].sql
    assert "2000ms" in pool_calls[1].sql
    assert "FOR SHARE" not in pool_calls[2].sql.upper()
    assert pool.checkout_count == 1
    assert pool.timeouts == [10.0]


def test_database_failures_are_redacted_for_direct_and_pool_connections(
    authority_path: Path,
) -> None:
    class BrokenConnection:
        @contextmanager
        def transaction(self) -> Iterator[BrokenConnection]:
            raise RuntimeError("postgresql://rag:secret@example/db")
            yield self

    direct = GraphRepository(BrokenConnection(), authority_path=authority_path)
    with pytest.raises(GraphDatabaseError, match="database operation failed") as exc_info:
        direct.ensure_schema()
    assert "secret" not in str(exc_info.value)

    class BrokenPool:
        @contextmanager
        def connection(self, *, timeout: float) -> Iterator[BrokenConnection]:
            del timeout
            raise RuntimeError("postgresql://rag:secret@example/db")
            yield BrokenConnection()

    pooled = GraphRepository.from_pool(BrokenPool(), authority_path=authority_path)
    with pytest.raises(GraphDatabaseError, match="database operation failed") as exc_info:
        pooled.ensure_schema()
    assert "secret" not in str(exc_info.value)


QUERY_BINDING = GraphBinding("v1.2-kg1", "f" * 64, "v1.2-demo")


def _query_binding_row(binding: GraphBinding = QUERY_BINDING) -> tuple[object, ...]:
    counts = {
        "entities": {"total": 1, "movie": 1, "person": 0, "genre": 0},
        "aliases": {"total": 0, "movie": 0, "person": 0, "genre": 0},
        "edges": {
            "total": 0,
            "ACTED_IN": 0,
            "DIRECTED_BY": 0,
            "HAS_GENRE": 0,
            "WRITTEN_BY": 0,
        },
    }
    return (
        binding.projection_id,
        binding.projection_digest,
        binding.rag_release_id,
        "active",
        "active",
        counts,
        counts,
    )


def _query_movie_row(
    movie_id: str = "1978_ZQ_001",
    label: str = "醉拳",
    *,
    rank: int = 0,
    movie_overrides: Mapping[str, str] | None = None,
) -> tuple[object, ...]:
    payload = build_rag_movie_record(
        {
            **_movie(),
            **dict(movie_overrides or {}),
            "movie_id": movie_id,
            "chinese_title": label,
        }
    )
    aliases = _query_movie_alias_values(payload)
    primary_alias = next(alias for alias in aliases if alias["source_label"] == label)
    return (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        f"movie:{movie_id}",
        "movie",
        label,
        label.casefold(),
        "authoritative",
        rag_movie_payload_sha256(payload),
        None,
        {"movie_id": movie_id},
        aliases,
        payload,
        [primary_alias],
        rank,
        ("exact_source_label", "query_key", "prefix", "contained")[rank],
        None,
    )


def _query_edge_row(
    edge_id: str | None = None,
    *,
    subject: str = "movie:1978_ZQ_001",
    predicate: str = "DIRECTED_BY",
    object_: str = DIRECTOR_ID,
    source_value: str | None = None,
    source_positions: tuple[int, ...] = (0,),
) -> tuple[object, ...]:
    del edge_id
    source_field = {
        "ACTED_IN": "cast",
        "DIRECTED_BY": "director",
        "HAS_GENRE": "genre",
        "WRITTEN_BY": "screenwriter",
    }[predicate]
    source_movie_id = (subject if subject.startswith("movie:") else object_).removeprefix("movie:")
    raw_source = (
        {**_movie(), "movie_id": source_movie_id}[source_field]
        if source_value is None
        else source_value
    )
    digest = source_value_sha256(raw_source)
    identifier = canonical_edge_id(
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        subject,
        cast(Any, predicate),
        object_,
        source_movie_id,
        cast(Any, source_field),
    )
    return (
        QUERY_BINDING.projection_id,
        identifier,
        QUERY_BINDING.rag_release_id,
        subject,
        predicate,
        object_,
        source_movie_id,
        source_field,
        digest,
        list(source_positions),
        len(source_positions),
        edge_payload_sha256(
            identifier,
            QUERY_BINDING.rag_release_id,
            subject,
            cast(Any, predicate),
            object_,
            source_movie_id,
            cast(Any, source_field),
            digest,
            source_positions,
            len(source_positions),
        ),
    )


@pytest.mark.parametrize(
    "values",
    [
        ("", "f" * 64, "v1.2-demo"),
        ("v1.2-kg1", "F" * 64, "v1.2-demo"),
        ("v1.2-kg1", "f" * 64, ""),
        ("v1.2-kg2", "f" * 64, "v1.2-demo"),
        ("v1.2-kg1", "f" * 64, "v1.2-other"),
        ("postgresql://user:secret@host/db", "f" * 64, "v1.2-demo"),
        ("gs://private-bucket/graph", "f" * 64, "v1.2-demo"),
        ("C:\\private\\projection", "f" * 64, "v1.2-demo"),
        ("../projection", "f" * 64, "v1.2-demo"),
        ("v1.2-kg1", "f" * 64, "postgresql://user:secret@host/db"),
        ("v1.2-kg1", "f" * 64, "gs://private-bucket/release"),
        ("v1.2-kg1", "f" * 64, "C:\\private\\release"),
        ("v1.2-kg1", "f" * 64, "../release"),
    ],
)
def test_graph_binding_rejects_invalid_fields(values: tuple[str, str, str]) -> None:
    with pytest.raises(GraphValidationError):
        GraphBinding(*values)


@pytest.mark.parametrize("field_name", ["projection_id", "projection_digest", "rag_release_id"])
def test_graph_binding_rejects_equal_lookalikes_before_equality_or_repr(
    field_name: str,
) -> None:
    class HostileEqualLookalike:
        equality_touches = 0
        repr_touches = 0

        def __eq__(self, _other: object) -> bool:
            type(self).equality_touches += 1
            return True

        def __repr__(self) -> str:
            type(self).repr_touches += 1
            return "LEAK_SENTINEL gs://private-bucket/object"

    hostile = HostileEqualLookalike()
    values: list[object] = ["v1.2-kg1", "f" * 64, "v1.2-demo"]
    values[("projection_id", "projection_digest", "rag_release_id").index(field_name)] = hostile

    with pytest.raises(GraphValidationError) as captured:
        GraphBinding(*cast(Any, values))

    assert str(captured.value) == "graph binding is invalid"
    assert "LEAK_SENTINEL" not in str(captured.value)
    assert "LEAK_SENTINEL" not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None
    assert HostileEqualLookalike.equality_touches == 0
    assert HostileEqualLookalike.repr_touches == 0


def test_query_repository_revalidates_compromised_binding_before_transaction() -> None:
    binding = GraphBinding("v1.2-kg1", "f" * 64, "v1.2-demo")
    object.__setattr__(binding, "rag_release_id", "gs://private-bucket/release")
    connection = ScriptedConnection()

    with pytest.raises(GraphValidationError, match="binding"):
        GraphRepository(connection).get_entity(binding, "movie:1978_ZQ_001")

    assert connection.transactions == 0
    assert connection.calls == []


def test_search_read_owns_read_only_timeout_binding_and_parameterized_data_transaction() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_search"] = [_query_movie_row()]
    repository = GraphRepository(connection)
    hostile = "%' ; DROP TABLE kg_entities; -- \\ _\r\n"

    page = repository.search_entities(
        QUERY_BINDING,
        exact_key=hostile,
        simplified_key=hostile,
        entity_types=("movie", "person", "genre"),
        limit=20,
        after=None,
    )

    assert len(page.items) == 1
    assert page.next_after is None
    assert connection.transactions == 1
    query_calls = connection.calls[-4:]
    assert [call.operation for call in query_calls] == [
        "query_read_only",
        "query_timeout",
        "query_binding",
        "query_search",
    ]
    assert query_calls[1].params == ()
    assert "2000ms" in query_calls[1].sql
    assert query_calls[2].params == (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.projection_digest,
        QUERY_BINDING.rag_release_id,
    )
    data_call = query_calls[3]
    assert hostile not in data_call.sql
    assert hostile in cast(tuple[object, ...], data_call.params)
    assert "LIKE" not in data_call.sql.upper()
    assert "strpos" in data_call.sql
    assert "collision_witness" in data_call.sql
    assert "witness.entity_id <> entity.entity_id" in data_call.sql
    assert "witness.source_label <> %s" not in data_call.sql
    assert "witness_entity.rag_release_id = %s" in data_call.sql
    assert "witness_entity.entity_type = ANY(%s::text[])" in data_call.sql
    assert "entity.projection_id = %s" in data_call.sql
    assert "convert_to(entity.entity_id, 'UTF8')" in data_call.sql
    assert data_call.sql.count("%s") == len(data_call.params)


@pytest.mark.parametrize(
    "entity_id",
    [
        "movie:..",
        "movie:.",
        "movie:../private",
        "genre:%41ction",
        "genre:%2F",
        "genre:%5C",
        "genre:%FF",
        "genre:%EF%BC%8F",
    ],
)
def test_query_repository_rejects_noncanonical_entity_ids_before_transaction(
    entity_id: str,
) -> None:
    connection = ScriptedConnection()

    with pytest.raises(GraphValidationError, match="entity ID"):
        GraphRepository(connection).get_entity(QUERY_BINDING, entity_id)

    assert connection.transactions == 0
    assert connection.calls == []


def test_search_uses_one_extra_distinct_entity_and_stable_next_after() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    first = _query_movie_row("1978_ZQ_001", "醉拳")
    duplicate = _query_movie_row("1978_ZQ_001", "醉拳")
    second = _query_movie_row("1982_ZJPD_001", "最佳拍檔", rank=1)
    connection.query_rows["query_search"] = [first, duplicate, second]
    repository = GraphRepository(connection)

    page = repository.search_entities(
        QUERY_BINDING,
        exact_key="醉拳",
        simplified_key="醉拳",
        entity_types=("movie",),
        limit=1,
        after=None,
    )

    assert [item.entity.record.entity_id for item in page.items] == ["movie:1978_ZQ_001"]
    assert page.next_after == (0, "movie", "醉拳", "movie:1978_ZQ_001")
    assert connection.calls[-1].params[-1] == 2


def _query_alias_value(
    label: str,
    alias_id: str,
    *,
    entity_id: str = "movie:1978_ZQ_001",
    source_movie_id: str = "1978_ZQ_001",
    source_field: str = "english_title",
    source_value: str | None = None,
    source_position: int = 0,
) -> dict[str, object]:
    del alias_id
    occurrence = GraphOccurrenceRecord(
        source_movie_id=source_movie_id,
        source_field=cast(Any, source_field),
        source_position=source_position,
        source_label=label,
        source_value_sha256=source_value_sha256(label if source_value is None else source_value),
    )
    return {
        "projection_id": QUERY_BINDING.projection_id,
        "alias_id": canonical_alias_id(QUERY_BINDING.projection_id, entity_id, label),
        "entity_id": entity_id,
        "source_label": label,
        "normalized_exact_key": normalize_query_key(label),
        "simplified_query_key": QUERY_NORMALIZATION_POLICY.simplified_query_key(label),
        "source_fields": [source_field],
        "occurrence_count": 1,
        "source_occurrences": [
            {
                "source_movie_id": source_movie_id,
                "source_field": source_field,
                "source_position": source_position,
                "source_label": label,
                "source_value_sha256": occurrence.source_value_sha256,
            }
        ],
        "evidence_set_sha256": evidence_set_sha256((occurrence,)),
    }


def _query_person_row(
    label: str = "袁和平",
    *,
    entity_id: str = DIRECTOR_ID,
    source_field: str = "director",
    source_movie_id: str = "1978_ZQ_001",
    source_value: str | None = None,
    source_position: int = 0,
) -> tuple[object, ...]:
    alias = _query_alias_value(
        label,
        "",
        entity_id=entity_id,
        source_movie_id=source_movie_id,
        source_field=source_field,
        source_value=source_value,
        source_position=source_position,
    )
    return (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        entity_id,
        "person",
        label,
        normalize_query_key(label),
        "name_only",
        None,
        alias["evidence_set_sha256"],
        {},
        [alias],
        None,
    )


def _query_movie_alias_values(payload: Mapping[str, object]) -> list[dict[str, object]]:
    movie_id = cast(str, payload["movie_id"])
    entity_id = f"movie:{movie_id}"
    grouped: dict[str, list[GraphOccurrenceRecord]] = {}
    for source_field in ("chinese_title", "english_title"):
        raw = cast(str, payload[source_field])
        label = raw.strip()
        if not label:
            continue
        grouped.setdefault(label, []).append(
            GraphOccurrenceRecord(
                source_movie_id=movie_id,
                source_field=cast(Any, source_field),
                source_position=0,
                source_label=label,
                source_value_sha256=source_value_sha256(raw),
            )
        )
    result: list[dict[str, object]] = []
    for label, raw_occurrences in grouped.items():
        occurrences = tuple(
            sorted(
                raw_occurrences,
                key=lambda item: (
                    item.source_movie_id,
                    item.source_field,
                    item.source_position,
                    item.source_label.encode("utf-8"),
                    item.source_value_sha256,
                ),
            )
        )
        result.append(
            {
                "projection_id": QUERY_BINDING.projection_id,
                "alias_id": canonical_alias_id(QUERY_BINDING.projection_id, entity_id, label),
                "entity_id": entity_id,
                "source_label": label,
                "normalized_exact_key": normalize_query_key(label),
                "simplified_query_key": QUERY_NORMALIZATION_POLICY.simplified_query_key(label),
                "source_fields": sorted(
                    {item.source_field for item in occurrences},
                    key=lambda item: item.encode("utf-8"),
                ),
                "occurrence_count": len(occurrences),
                "source_occurrences": [
                    {
                        "source_movie_id": item.source_movie_id,
                        "source_field": item.source_field,
                        "source_position": item.source_position,
                        "source_label": item.source_label,
                        "source_value_sha256": item.source_value_sha256,
                    }
                    for item in occurrences
                ],
                "evidence_set_sha256": evidence_set_sha256(occurrences),
            }
        )
    return sorted(
        result,
        key=lambda item: (
            cast(str, item["source_label"]).encode("utf-8"),
            cast(str, item["alias_id"]),
        ),
    )


def test_search_keeps_all_detail_aliases_but_marks_only_winning_match_aliases() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    row = list(_query_movie_row())
    first = _query_alias_value("Drunken Master", "1" * 64)
    second = _query_alias_value("醉拳", "2" * 64, source_field="chinese_title")
    row[10] = [first, second]
    row[12] = [first]
    connection.query_rows["query_search"] = [tuple(row)]

    page = GraphRepository(connection).search_entities(
        QUERY_BINDING,
        source_label="Drunken Master",
        exact_key="drunken master",
        simplified_key="drunken master",
        entity_types=("movie",),
        limit=20,
        after=None,
    )

    assert [item.source_label for item in page.items[0].entity.aliases] == [
        "Drunken Master",
        "醉拳",
    ]
    assert [item.source_label for item in page.items[0].matched_aliases] == ["Drunken Master"]
    sql = connection.calls[-1].sql
    assert "winning_alias_rows" in sql


def test_search_reconstructs_a_bounded_distinct_collision_alias_witness() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    row = list(_query_movie_row(label="Movie", rank=1))
    primary = next(
        alias
        for alias in cast(list[dict[str, object]], row[10])
        if alias["source_label"] == "Movie"
    )
    witness = _query_alias_value(
        "movie",
        "2" * 64,
        entity_id="movie:1982_ZJPD_001",
        source_movie_id="1982_ZJPD_001",
    )
    row[12] = [primary]
    row[15] = witness
    connection.query_rows["query_search"] = [tuple(row)]

    page = GraphRepository(connection).search_entities(
        QUERY_BINDING,
        source_label="MOVIE",
        exact_key="movie",
        simplified_key="movie",
        entity_types=("movie",),
        limit=1,
        after=None,
    )

    assert page.items[0].simplified_collision is True
    assert page.items[0].collision_witness is not None  # type: ignore[attr-defined]
    assert page.items[0].collision_witness.entity_id == "movie:1982_ZJPD_001"  # type: ignore[attr-defined]


def test_neighborhood_continuation_is_applied_in_byte_stable_sql_keyset() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_neighborhood"] = []
    repository = GraphRepository(connection)
    after = (1, 0, 0, "Aaron", f"person-name:{'1' * 64}")

    page = repository.neighborhood(
        QUERY_BINDING,
        "movie:1978_ZQ_001",
        predicates=("DIRECTED_BY",),
        page_size=30,
        after=after,
    )

    assert page.groups == ()
    call = connection.calls[-1]
    assert call.operation == "query_neighborhood"
    assert "/* byte-stable keyset */" in call.sql
    assert "convert_to(grouped.label_sort, 'UTF8')" in call.sql
    assert "convert_to(grouped.entity_id, 'UTF8')" in call.sql
    assert after[3] in call.params
    assert after[4] in call.params
    assert call.sql.count("%s") == len(call.params)


@pytest.mark.parametrize(
    "after",
    [
        (2, 1, -999, "", "movie:1978_ZQ_001"),
        (0, 0, 0, "", "movie:1978_ZQ_001"),
        (1, 0, 0, "袁和平", "genre:Action"),
        (0, 1, 0, "movie label", "movie:1978_ZQ_001"),
        (2, 0, 0, " Action ", "genre:Action"),
    ],
)
def test_neighborhood_rejects_impossible_continuation_before_transaction(
    after: tuple[object, ...],
) -> None:
    connection = ScriptedConnection()
    repository = GraphRepository(connection)

    with pytest.raises(GraphValidationError, match="continuation"):
        repository.neighborhood(
            QUERY_BINDING,
            "movie:1978_ZQ_001",
            predicates=("DIRECTED_BY",),
            page_size=30,
            after=after,
        )

    assert connection.transactions == 0
    assert connection.calls == []


def _query_edge_mapping(row: tuple[object, ...]) -> dict[str, object]:
    names = (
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
    return dict(zip(names, row, strict=True))


def _parallel_edge_values(count: int, *, movie_id: str, domain: str) -> list[dict[str, object]]:
    person_id = CAST_ID
    rows = [
        _query_edge_mapping(
            _query_edge_row(
                hashlib.sha256(f"{domain}:{index}".encode()).hexdigest(),
                subject=person_id,
                predicate="ACTED_IN",
                object_=f"movie:{movie_id}",
            )
        )
        for index in range(count)
    ]
    return sorted(rows, key=lambda item: (str(item["predicate"]), str(item["edge_id"])))


def test_neighborhood_rejects_an_oversized_first_complete_group() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_neighborhood"] = [
        (
            *_query_movie_row()[:12],
            _parallel_edge_values(121, movie_id="1978_ZQ_001", domain="oversized"),
        )
    ]
    repository = GraphRepository(connection)

    with pytest.raises(GraphValidationError, match="exceeds the edge budget"):
        repository.neighborhood(
            QUERY_BINDING,
            CAST_ID,
            predicates=("ACTED_IN",),
            page_size=30,
            after=None,
        )


def test_neighborhood_rejects_impossible_duplicate_edges_before_pagination() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    first = (
        *_query_movie_row("1978_ZQ_001", "醉拳")[:12],
        _parallel_edge_values(119, movie_id="1978_ZQ_001", domain="first"),
    )
    second = (
        *_query_movie_row("1982_ZJPD_001", "最佳拍檔")[:12],
        _parallel_edge_values(2, movie_id="1982_ZJPD_001", domain="second"),
    )
    connection.query_rows["query_neighborhood"] = [first, second]
    repository = GraphRepository(connection)

    with pytest.raises(GraphValidationError, match="duplicate edge"):
        repository.neighborhood(
            QUERY_BINDING,
            CAST_ID,
            predicates=("ACTED_IN",),
            page_size=30,
            after=None,
        )


def test_query_binding_rejects_equal_but_malformed_count_shapes() -> None:
    connection = ScriptedConnection()
    malformed = {"anything": 1}
    connection.query_one["query_binding"] = (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.projection_digest,
        QUERY_BINDING.rag_release_id,
        "active",
        "active",
        malformed,
        malformed,
    )
    repository = GraphRepository(connection)

    with pytest.raises(GraphNotReadyError, match="binding"):
        repository.get_entity(QUERY_BINDING, "movie:1978_ZQ_001")


def test_get_entity_pool_path_uses_one_checkout_and_rejects_cross_binding_row() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_entity"] = [_query_movie_row()[:12]]
    pool = ScriptedPool(connection)
    repository = GraphRepository.from_pool(pool)

    result = repository.get_entity(QUERY_BINDING, "movie:1978_ZQ_001")

    assert isinstance(result, GraphEntitySnapshot)
    assert pool.checkout_count == 1
    assert connection.transactions == 1
    assert [call.operation for call in connection.calls[-4:]] == [
        "query_read_only",
        "query_timeout",
        "query_binding",
        "query_entity",
    ]

    connection.query_rows["query_entity"] = [("other-projection", *_query_movie_row()[1:12])]
    with pytest.raises(GraphValidationError, match="binding|projection"):
        repository.get_entity(QUERY_BINDING, "movie:1978_ZQ_001")


def test_query_repository_rejects_jointly_forged_movie_payload_and_digest() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    row = list(_query_movie_row()[:12])
    payload = dict(cast(Mapping[str, object], row[11]))
    payload["data_source"] = "gs://private-bucket/object"
    payload["production_company"] = "C:\\private\\movie.json"
    row[7] = rag_movie_payload_sha256(payload)
    row[11] = payload
    connection.query_rows["query_entity"] = [tuple(row)]

    with pytest.raises(GraphValidationError, match="entity|payload|public"):
        GraphRepository(connection).get_entity(QUERY_BINDING, "movie:1978_ZQ_001")


def test_query_repository_rederives_alias_identity_keys_and_evidence() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    row = list(_query_movie_row()[:12])
    forged = _query_alias_value("醉拳", "1" * 64)
    forged["simplified_query_key"] = "unrelated"
    forged["evidence_set_sha256"] = "2" * 64
    row[10] = [forged]
    connection.query_rows["query_entity"] = [tuple(row)]

    with pytest.raises(GraphValidationError, match="alias|entity"):
        GraphRepository(connection).get_entity(QUERY_BINDING, "movie:1978_ZQ_001")


def test_load_path_reconstructs_exact_input_order_and_accepts_reverse_traversal() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    person_id = DIRECTOR_ID
    person_row = _query_person_row(entity_id=person_id)
    connection.query_rows["query_path_entities"] = [person_row, _query_movie_row()[:12]]
    edge_row = _query_edge_row()
    connection.query_rows["query_path_edges"] = [edge_row]
    repository = GraphRepository(connection)

    path = repository.load_path(
        QUERY_BINDING,
        (person_id, "movie:1978_ZQ_001"),
        (cast(str, edge_row[1]),),
    )

    assert [item.record.entity_id for item in path.entities] == [
        person_id,
        "movie:1978_ZQ_001",
    ]
    assert path.edges[0].subject_entity_id == "movie:1978_ZQ_001"
    assert path.edges[0].object_entity_id == person_id


def test_query_repository_rederives_edge_identity_source_and_payload_digests() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    person_id = DIRECTOR_ID
    person_row = _query_person_row(entity_id=person_id)
    connection.query_rows["query_path_entities"] = [person_row, _query_movie_row()[:12]]
    forged_edge = list(_query_edge_row())
    forged_edge[1] = "3" * 64
    forged_edge[8] = "4" * 64
    forged_edge[11] = "5" * 64
    connection.query_rows["query_path_edges"] = [tuple(forged_edge)]

    with pytest.raises(GraphValidationError, match="edge|digest"):
        GraphRepository(connection).load_path(
            QUERY_BINDING,
            (person_id, "movie:1978_ZQ_001"),
            ("3" * 64,),
        )


def test_query_database_failure_drops_raw_provider_cause_for_direct_and_pool() -> None:
    class BrokenReadConnection:
        @contextmanager
        def transaction(self) -> Iterator[BrokenReadConnection]:
            raise RuntimeError(
                "postgresql://rag:secret@example/db C:\\private gs://private-bucket/object"
            )
            yield self

    for repository in (
        GraphRepository(BrokenReadConnection()),
        GraphRepository.from_pool(ScriptedPool(cast(ScriptedConnection, BrokenReadConnection()))),
    ):
        with pytest.raises(GraphDatabaseError) as captured:
            repository.get_entity(QUERY_BINDING, "movie:1978_ZQ_001")
        assert str(captured.value) == "database operation failed"
        assert captured.value.__cause__ is None
        assert getattr(captured.value, "__notes__", None) is None


# Task 7 repository contracts deliberately resolve new symbols at test execution time.  This
# keeps the RED suite collectable before the production dataclasses and methods exist.
_TASK7_ENTITY_COLUMNS = (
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
    "aliases",
    "movie_payload",
)
_TASK7_ANCHOR_MOVIE_ID = "1978_ANCHOR_001"
_TASK7_CANDIDATE_MOVIE_ID = "1982_CANDIDATE_001"
_TASK7_ANCHOR_ENTITY_ID = f"movie:{_TASK7_ANCHOR_MOVIE_ID}"
_TASK7_CANDIDATE_ENTITY_ID = f"movie:{_TASK7_CANDIDATE_MOVIE_ID}"
_TASK7_GENRE_ID = genre_entity_id("動作")
_TASK7_CREDIT_VALUES: dict[str, str] = {
    "director": "Ann Director、Zed Director",
    "screenwriter": "Bob Writer、Zed Writer",
    "cast": "A Cast、B Cast、C Cast、D Cast",
    "genre": "Action、Comedy、Drama",
}
_TASK7_COMPONENTS: dict[str, tuple[str, str, tuple[str, ...], int]] = {
    "shared_director": ("DIRECTED_BY", "director", ("Ann Director",), 5),
    "shared_screenwriter": ("WRITTEN_BY", "screenwriter", ("Bob Writer",), 4),
    "shared_cast": ("ACTED_IN", "cast", ("A Cast", "B Cast", "C Cast"), 2),
    "shared_genre": ("HAS_GENRE", "genre", ("Action", "Comedy"), 1),
}


class _Task7String(str):
    pass


class _Task7List(list[object]):
    pass


def _task7_type(name: str) -> type[Any]:
    value = getattr(kg_db_module, name, None)
    assert isinstance(value, type), f"{name} is not implemented"
    return value


def _task7_entity_mapping(row: Sequence[object]) -> dict[str, object]:
    assert len(row) == 12
    return dict(zip(_TASK7_ENTITY_COLUMNS, row, strict=True))


def _task7_genre_row(
    label: str = "動作",
    *,
    entity_id: str = _TASK7_GENRE_ID,
    source_movie_id: str = _TASK7_ANCHOR_MOVIE_ID,
    source_value: str | None = None,
    source_position: int = 0,
) -> tuple[object, ...]:
    alias = _query_alias_value(
        label,
        "",
        entity_id=entity_id,
        source_movie_id=source_movie_id,
        source_field="genre",
        source_value=source_value,
        source_position=source_position,
    )
    return (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        entity_id,
        "genre",
        label,
        normalize_query_key(label),
        "authoritative",
        None,
        alias["evidence_set_sha256"],
        {},
        [alias],
        None,
    )


def _task7_path_fixture(
    edge_count: int,
) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    anchor = _query_movie_row(_TASK7_ANCHOR_MOVIE_ID, "錨點電影")[:12]
    director = _query_person_row(
        source_movie_id=_TASK7_ANCHOR_MOVIE_ID,
        source_value="袁和平",
    )
    candidate = _query_movie_row(_TASK7_CANDIDATE_MOVIE_ID, "候選電影")[:12]
    genre = _task7_genre_row(
        source_movie_id=_TASK7_CANDIDATE_MOVIE_ID,
        source_value="動作",
    )
    edges = [
        _query_edge_row(
            subject=_TASK7_ANCHOR_ENTITY_ID,
            predicate="DIRECTED_BY",
            object_=DIRECTOR_ID,
            source_value="袁和平",
        ),
        _query_edge_row(
            subject=_TASK7_CANDIDATE_ENTITY_ID,
            predicate="DIRECTED_BY",
            object_=DIRECTOR_ID,
            source_value="袁和平",
        ),
        _query_edge_row(
            subject=_TASK7_CANDIDATE_ENTITY_ID,
            predicate="HAS_GENRE",
            object_=_TASK7_GENRE_ID,
            source_value="動作",
        ),
    ]
    return [anchor, director, candidate, genre][: edge_count + 1], edges[:edge_count]


def _task7_shortest_row(
    entity_rows: Sequence[Sequence[object]] | None,
    edge_rows: Sequence[Sequence[object]] | None,
    *,
    source_exists: bool = True,
    target_exists: bool = True,
) -> tuple[object, ...]:
    return (
        source_exists,
        target_exists,
        None if entity_rows is None else [_task7_entity_mapping(entity) for entity in entity_rows],
        None if edge_rows is None else [_query_edge_mapping(tuple(edge)) for edge in edge_rows],
    )


def _task7_shortest_paths(
    repository: GraphRepository,
    source_entity_id: str,
    target_entity_id: str,
    *,
    max_depth: int = 3,
    max_paths: int = 20,
) -> Any:
    method_name = "shortest_paths"
    method = getattr(repository, method_name)
    return method(
        QUERY_BINDING,
        source_entity_id,
        target_entity_id,
        max_depth=max_depth,
        max_paths=max_paths,
    )


def _task7_load_recommendation_path(
    repository: GraphRepository,
    entity_ids: Sequence[str],
    edge_ids: Sequence[str],
) -> Any:
    method_name = "load_recommendation_path"
    method = getattr(repository, method_name)
    return method(QUERY_BINDING, entity_ids, edge_ids)


def _task7_recommendation_contributor(
    component: str,
    label: str,
    *,
    position: int = 0,
    candidate_movie_id: str = _TASK7_CANDIDATE_MOVIE_ID,
) -> dict[str, object]:
    predicate, source_field, _, _ = _TASK7_COMPONENTS[component]
    raw_source = _TASK7_CREDIT_VALUES[source_field]
    if source_field == "genre":
        shared_entity_id = genre_entity_id(label)
        shared_row = _task7_genre_row(
            label,
            entity_id=shared_entity_id,
            source_movie_id=_TASK7_ANCHOR_MOVIE_ID,
            source_value=raw_source,
            source_position=position,
        )
    else:
        shared_entity_id = person_entity_id(normalize_query_key(label))
        shared_row = _query_person_row(
            label,
            entity_id=shared_entity_id,
            source_field=source_field,
            source_movie_id=_TASK7_ANCHOR_MOVIE_ID,
            source_value=raw_source,
            source_position=position,
        )
    anchor_entity_id = _TASK7_ANCHOR_ENTITY_ID
    candidate_entity_id = f"movie:{candidate_movie_id}"
    if predicate == "ACTED_IN":
        anchor_subject, anchor_object = shared_entity_id, anchor_entity_id
        candidate_subject, candidate_object = shared_entity_id, candidate_entity_id
    else:
        anchor_subject, anchor_object = anchor_entity_id, shared_entity_id
        candidate_subject, candidate_object = candidate_entity_id, shared_entity_id
    anchor_edge = _query_edge_row(
        subject=anchor_subject,
        predicate=predicate,
        object_=anchor_object,
        source_value=raw_source,
        source_positions=(position,),
    )
    candidate_edge = _query_edge_row(
        subject=candidate_subject,
        predicate=predicate,
        object_=candidate_object,
        source_value=raw_source,
        source_positions=(position,),
    )
    return {
        "shared_entity": _task7_entity_mapping(shared_row),
        "anchor_edge": _query_edge_mapping(anchor_edge),
        "candidate_edge": _query_edge_mapping(candidate_edge),
    }


def _task7_canonical_cross_role_contributor() -> dict[str, object]:
    label = "Ann Director"
    shared_entity_id = person_entity_id(normalize_query_key(label))
    anchor_source = _TASK7_CREDIT_VALUES["director"]
    candidate_source = label
    occurrences = tuple(
        sorted(
            (
                GraphOccurrenceRecord(
                    source_movie_id=_TASK7_ANCHOR_MOVIE_ID,
                    source_field="director",
                    source_position=0,
                    source_label=label,
                    source_value_sha256=source_value_sha256(anchor_source),
                ),
                GraphOccurrenceRecord(
                    source_movie_id=_TASK7_CANDIDATE_MOVIE_ID,
                    source_field="screenwriter",
                    source_position=0,
                    source_label=label,
                    source_value_sha256=source_value_sha256(candidate_source),
                ),
            ),
            key=lambda item: (
                item.source_movie_id,
                item.source_field,
                item.source_position,
                item.source_label.encode("utf-8"),
                item.source_value_sha256,
            ),
        )
    )
    alias = {
        "projection_id": QUERY_BINDING.projection_id,
        "alias_id": canonical_alias_id(
            QUERY_BINDING.projection_id,
            shared_entity_id,
            label,
        ),
        "entity_id": shared_entity_id,
        "source_label": label,
        "normalized_exact_key": normalize_query_key(label),
        "simplified_query_key": QUERY_NORMALIZATION_POLICY.simplified_query_key(label),
        "source_fields": sorted({item.source_field for item in occurrences}),
        "occurrence_count": len(occurrences),
        "source_occurrences": [
            {
                "source_movie_id": item.source_movie_id,
                "source_field": item.source_field,
                "source_position": item.source_position,
                "source_label": item.source_label,
                "source_value_sha256": item.source_value_sha256,
            }
            for item in occurrences
        ],
        "evidence_set_sha256": evidence_set_sha256(occurrences),
    }
    shared_row: tuple[object, ...] = (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        shared_entity_id,
        "person",
        label,
        normalize_query_key(label),
        "name_only",
        None,
        evidence_set_sha256(occurrences),
        {},
        [alias],
        None,
    )
    return {
        "shared_entity": _task7_entity_mapping(shared_row),
        "anchor_edge": _query_edge_mapping(
            _query_edge_row(
                subject=_TASK7_ANCHOR_ENTITY_ID,
                predicate="DIRECTED_BY",
                object_=shared_entity_id,
                source_value=anchor_source,
                source_positions=(0,),
            )
        ),
        "candidate_edge": _query_edge_mapping(
            _query_edge_row(
                subject=_TASK7_CANDIDATE_ENTITY_ID,
                predicate="WRITTEN_BY",
                object_=shared_entity_id,
                source_value=candidate_source,
                source_positions=(0,),
            )
        ),
    }


def _task7_recommendation_reason(
    component: str,
    *,
    labels: Sequence[str] | None = None,
    total_shared_count: int | None = None,
    candidate_movie_id: str = _TASK7_CANDIDATE_MOVIE_ID,
) -> dict[str, object]:
    chosen_labels = _TASK7_COMPONENTS[component][2] if labels is None else tuple(labels)
    default_totals = {
        "shared_director": 2,
        "shared_screenwriter": 2,
        "shared_cast": 4,
        "shared_genre": 3,
    }
    source_field = _TASK7_COMPONENTS[component][1]
    ordered_shared_evidence = [
        _task7_recommendation_contributor(
            component,
            label,
            position=position,
            candidate_movie_id=candidate_movie_id,
        )
        for position, label in split_source_value(_TASK7_CREDIT_VALUES[source_field])
    ]
    ordered_shared_evidence.sort(
        key=lambda item: (
            cast(
                str,
                cast(dict[str, object], item["shared_entity"])["canonical_label"],
            ).encode("utf-8"),
            cast(dict[str, object], item["shared_entity"])["entity_id"],
        )
    )
    return {
        "component": component,
        "anchor_entity": _task7_entity_mapping(
            _query_movie_row(
                _TASK7_ANCHOR_MOVIE_ID,
                "錨點電影",
                movie_overrides=_TASK7_CREDIT_VALUES,
            )[:12]
        ),
        "contributors": [
            _task7_recommendation_contributor(
                component,
                label,
                position=index,
                candidate_movie_id=candidate_movie_id,
            )
            for index, label in enumerate(chosen_labels)
        ],
        "total_shared_count": (
            default_totals[component] if total_shared_count is None else total_shared_count
        ),
        "ordered_shared_evidence": ordered_shared_evidence,
    }


def _task7_default_reasons(
    *, candidate_movie_id: str = _TASK7_CANDIDATE_MOVIE_ID
) -> list[dict[str, object]]:
    return [
        _task7_recommendation_reason("shared_director", candidate_movie_id=candidate_movie_id),
        _task7_recommendation_reason("shared_screenwriter", candidate_movie_id=candidate_movie_id),
        _task7_recommendation_reason(
            "shared_cast",
            candidate_movie_id=candidate_movie_id,
        ),
        _task7_recommendation_reason(
            "shared_genre",
            candidate_movie_id=candidate_movie_id,
        ),
    ]


def _task7_recommendation_row(
    candidate_movie_id: str = _TASK7_CANDIDATE_MOVIE_ID,
    label: str = "候選電影",
    *,
    graph_score: int = 17,
    reasons: Sequence[Mapping[str, object]] | object | None = None,
    semantic_distance: float | None = None,
    data_tier: str = "A",
    metadata_row_count: int | None = None,
    metadata_embedding_dimension: int | None = None,
    movie_overrides: Mapping[str, str] | None = None,
) -> tuple[object, ...]:
    candidate = _query_movie_row(
        candidate_movie_id,
        label,
        movie_overrides=(_TASK7_CREDIT_VALUES if movie_overrides is None else movie_overrides),
    )[:12]
    return (
        *candidate,
        data_tier,
        graph_score,
        _task7_default_reasons(candidate_movie_id=candidate_movie_id)
        if reasons is None
        else reasons,
        semantic_distance,
        (1 if semantic_distance is not None else 0)
        if metadata_row_count is None
        else metadata_row_count,
        (768 if semantic_distance is not None else None)
        if metadata_embedding_dimension is None
        else metadata_embedding_dimension,
    )


def _task7_recommend_movies(
    repository: GraphRepository,
    *,
    anchor_entity_id: str = _TASK7_ANCHOR_ENTITY_ID,
    required_entity_ids: Sequence[str] = (),
    release_year_min: int | None = None,
    release_year_max: int | None = None,
    data_tiers: Sequence[str] = (),
    excluded_movie_entity_ids: Sequence[str] = (),
    semantic_embedding: Sequence[float] | None = None,
    limit: int = 8,
) -> Any:
    method_name = "recommend_movies"
    method = getattr(repository, method_name)
    return method(
        QUERY_BINDING,
        anchor_entity_id,
        required_entity_ids=required_entity_ids,
        release_year_min=release_year_min,
        release_year_max=release_year_max,
        data_tiers=data_tiers,
        excluded_movie_entity_ids=excluded_movie_entity_ids,
        semantic_embedding=semantic_embedding,
        limit=limit,
    )


def test_task7_repository_result_types_have_the_exact_immutable_shapes() -> None:
    expected_fields = {
        "GraphRecommendationPathSnapshot": ("entities", "edges"),
        "GraphShortestPathSnapshot": ("entities", "edges"),
        "GraphShortestPathsResult": (
            "source_exists",
            "target_exists",
            "paths",
            "incomplete",
        ),
        "GraphRecommendationContributorSnapshot": (
            "shared_entity",
            "anchor_edge",
            "candidate_edge",
        ),
        "GraphRecommendationReasonSnapshot": (
            "component",
            "contributors",
            "total_shared_count",
            "ordered_shared_entities",
        ),
        "GraphRecommendationRow": (
            "candidate",
            "graph_score",
            "reasons",
            "semantic_distance",
            "data_tier",
        ),
        "GraphRecommendationResult": ("items",),
    }

    for name, expected in expected_fields.items():
        result_type = _task7_type(name)
        assert is_dataclass(result_type)
        assert tuple(item.name for item in fields(result_type)) == expected
        assert vars(result_type)["__dataclass_params__"].frozen is True
        assert "__slots__" in vars(result_type)


@pytest.mark.parametrize("use_pool", [False, True])
def test_recommendation_path_reload_uses_a_separate_four_entity_shape(
    use_pool: bool,
) -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    entities, edges = _task7_path_fixture(3)
    connection.query_rows["query_recommendation_path_entities"] = list(entities)
    connection.query_rows["query_recommendation_path_edges"] = list(edges)
    pool = ScriptedPool(connection)
    repository = GraphRepository.from_pool(pool) if use_pool else GraphRepository(connection)

    result = _task7_load_recommendation_path(
        repository,
        tuple(cast(str, row[2]) for row in entities),
        tuple(cast(str, row[1]) for row in edges),
    )

    assert type(result) is _task7_type("GraphRecommendationPathSnapshot")
    assert type(result.entities) is tuple
    assert type(result.edges) is tuple
    assert len(result.entities) == 4
    assert len(result.edges) == 3
    assert [call.operation for call in connection.calls] == [
        "query_read_only",
        "query_timeout",
        "query_binding",
        "query_recommendation_path_entities",
        "query_recommendation_path_edges",
    ]
    assert "2000ms" in connection.calls[1].sql
    for call in connection.calls[-2:]:
        assert "projection_id = %s" in call.sql
        assert "rag_release_id = %s" in call.sql
        assert QUERY_BINDING.projection_id in call.params
        assert QUERY_BINDING.rag_release_id in call.params
    if use_pool:
        assert pool.checkout_count == 1


def test_recommendation_path_reload_does_not_widen_task6_path_snapshot() -> None:
    task6_fields = tuple(item.name for item in fields(GraphPathSnapshot))
    assert task6_fields == ("entities", "edges")
    entities, edges = _task7_path_fixture(3)
    connection = ScriptedConnection()
    with pytest.raises(GraphValidationError, match="path"):
        GraphRepository(connection).load_path(
            QUERY_BINDING,
            tuple(cast(str, row[2]) for row in entities),
            tuple(cast(str, row[1]) for row in edges),
        )
    assert connection.calls == []


@pytest.mark.parametrize("edge_count", [1, 2, 3])
def test_shortest_paths_materializes_the_separate_two_to_four_entity_shape(
    edge_count: int,
) -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    entity_rows, edge_rows = _task7_path_fixture(edge_count)
    raw_row = _task7_shortest_row(entity_rows, edge_rows)
    connection.query_rows["query_shortest_paths"] = [raw_row]

    result = _task7_shortest_paths(
        GraphRepository(connection),
        cast(str, entity_rows[0][2]),
        cast(str, entity_rows[-1][2]),
    )

    assert type(result) is _task7_type("GraphShortestPathsResult")
    assert result.source_exists is True
    assert result.target_exists is True
    assert result.incomplete is False
    assert len(result.paths) == 1
    path = result.paths[0]
    assert type(path) is _task7_type("GraphShortestPathSnapshot")
    assert len(path.entities) == edge_count + 1
    assert len(path.edges) == edge_count
    assert [entity.record.entity_id for entity in path.entities] == [
        cast(str, row[2]) for row in entity_rows
    ]
    assert [edge.edge_id for edge in path.edges] == [cast(str, row[1]) for row in edge_rows]
    cast(list[dict[str, object]], raw_row[2])[0]["canonical_label"] = "mutated later"
    assert path.entities[0].record.canonical_label == "錨點電影"


def test_shortest_paths_direct_and_pool_reads_own_exact_query_transactions() -> None:
    for use_pool in (False, True):
        connection = ScriptedConnection()
        connection.query_one["query_binding"] = _query_binding_row()
        entities, edges = _task7_path_fixture(2)
        connection.query_rows["query_shortest_paths"] = [_task7_shortest_row(entities, edges)]
        pool = ScriptedPool(connection)
        repository = GraphRepository.from_pool(pool) if use_pool else GraphRepository(connection)

        result = _task7_shortest_paths(
            repository,
            _TASK7_ANCHOR_ENTITY_ID,
            _TASK7_CANDIDATE_ENTITY_ID,
            max_depth=3,
            max_paths=7,
        )

        assert len(result.paths) == 1
        assert connection.transactions == 1
        assert [call.operation for call in connection.calls] == [
            "query_read_only",
            "query_timeout",
            "query_binding",
            "query_shortest_paths",
        ]
        assert connection.calls[1].params == ()
        assert "2000ms" in connection.calls[1].sql
        assert connection.calls[2].params == (
            QUERY_BINDING.projection_id,
            QUERY_BINDING.projection_digest,
            QUERY_BINDING.rag_release_id,
        )
        if use_pool:
            assert pool.checkout_count == 1
            assert pool.timeouts == [10.0]


def test_shortest_paths_sql_is_one_fixed_bounded_parameterized_recursive_read() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [_task7_shortest_row(None, None)]

    result = _task7_shortest_paths(
        GraphRepository(connection),
        _TASK7_ANCHOR_ENTITY_ID,
        _TASK7_GENRE_ID,
        max_depth=3,
        max_paths=7,
    )

    assert result.paths == ()
    call = connection.calls[-1]
    sql = call.sql
    compact = " ".join(sql.split())
    assert call.operation == "query_shortest_paths"
    assert "WITH RECURSIVE" in sql.upper()
    assert "visited_entity_ids" in sql
    assert re.search(
        r"(?:NOT\s+[^ ]+\s*=\s*ANY\([^)]*visited_entity_ids[^)]*\)|"
        r"[^ ]+\s*<>\s*ALL\([^)]*visited_entity_ids[^)]*\))",
        compact,
        re.IGNORECASE,
    )
    assert re.search(r"cardinality\([^)]*edge_ids[^)]*\)\s*<\s*%s", sql)
    assert "target_entity_id" in sql
    assert re.search(r"current_entity_id\s*(?:<>|!=)\s*target_entity_id", compact)
    assert "global_minimum_depth" in sql
    assert re.search(r"ORDER BY\s+cardinality\([^)]*edge_ids[^)]*\),\s*edge_ids", compact)
    assert "LIMIT %s" in sql
    assert call.params[-1] == 8
    assert _TASK7_ANCHOR_ENTITY_ID in call.params
    assert _TASK7_GENRE_ID in call.params
    assert _TASK7_ANCHOR_ENTITY_ID not in call.sql
    assert _TASK7_GENRE_ID not in call.sql
    assert 3 in call.params
    assert call.sql.count("%s") == len(call.params)
    assert "edge.projection_id = %s" in compact
    assert "edge.rag_release_id = %s" in compact
    assert "entity.projection_id = %s" in compact
    assert "entity.rag_release_id = %s" in compact
    for predicate in ("DIRECTED_BY", "WRITTEN_BY", "ACTED_IN", "HAS_GENRE"):
        assert predicate in sql


@pytest.mark.parametrize(
    "values",
    [
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "max_depth": 3,
            "max_paths": 20,
        },
        {
            "source_entity_id": "movie:..",
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": "genre:%2F",
            "max_depth": 3,
            "max_paths": 20,
        },
        {
            "source_entity_id": _Task7String(_TASK7_ANCHOR_ENTITY_ID),
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": False,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 0,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 4,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 1.0,
            "max_paths": 20,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": True,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": 0,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": 21,
        },
        {
            "source_entity_id": _TASK7_ANCHOR_ENTITY_ID,
            "target_entity_id": DIRECTOR_ID,
            "max_depth": 3,
            "max_paths": 1.0,
        },
    ],
)
def test_shortest_paths_rejects_invalid_exact_inputs_before_transaction(
    values: Mapping[str, object],
) -> None:
    connection = ScriptedConnection()
    repository = GraphRepository(connection)

    with pytest.raises(GraphValidationError, match="path|entity|depth|max|distinct"):
        method_name = "shortest_paths"
        getattr(repository, method_name)(QUERY_BINDING, **values)

    assert connection.transactions == 0
    assert connection.calls == []


@pytest.mark.parametrize(
    ("source_exists", "target_exists"),
    [(False, True), (True, False), (False, False)],
)
def test_shortest_paths_returns_endpoint_sentinel_without_a_second_data_query(
    source_exists: bool, target_exists: bool
) -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [
        _task7_shortest_row(
            None,
            None,
            source_exists=source_exists,
            target_exists=target_exists,
        )
    ]

    result = _task7_shortest_paths(
        GraphRepository(connection), _TASK7_ANCHOR_ENTITY_ID, DIRECTOR_ID
    )

    assert (result.source_exists, result.target_exists) == (
        source_exists,
        target_exists,
    )
    assert result.paths == ()
    assert result.incomplete is False
    assert [call.operation for call in connection.calls].count("query_shortest_paths") == 1


def test_shortest_paths_accepts_reverse_traversal_without_reorienting_evidence_edges() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    entities, edges = _task7_path_fixture(1)
    reverse_entities = list(reversed(entities))
    connection.query_rows["query_shortest_paths"] = [_task7_shortest_row(reverse_entities, edges)]

    result = _task7_shortest_paths(
        GraphRepository(connection), DIRECTOR_ID, _TASK7_ANCHOR_ENTITY_ID
    )

    path = result.paths[0]
    assert [entity.record.entity_id for entity in path.entities] == [
        DIRECTOR_ID,
        _TASK7_ANCHOR_ENTITY_ID,
    ]
    assert path.edges[0].subject_entity_id == _TASK7_ANCHOR_ENTITY_ID
    assert path.edges[0].object_entity_id == DIRECTOR_ID


def _task7_parallel_direct_path_rows() -> list[tuple[object, ...]]:
    anchor = _query_movie_row(
        _TASK7_ANCHOR_MOVIE_ID,
        "錨點電影",
        movie_overrides={"screenwriter": "袁和平", "cast": "袁和平"},
    )[:12]
    person = _task7_multi_role_person_row()
    edges = [
        _query_edge_row(
            subject=_TASK7_ANCHOR_ENTITY_ID,
            predicate="DIRECTED_BY",
            object_=DIRECTOR_ID,
            source_value="袁和平",
        ),
        _query_edge_row(
            subject=_TASK7_ANCHOR_ENTITY_ID,
            predicate="WRITTEN_BY",
            object_=DIRECTOR_ID,
            source_value="袁和平",
        ),
        _query_edge_row(
            subject=DIRECTOR_ID,
            predicate="ACTED_IN",
            object_=_TASK7_ANCHOR_ENTITY_ID,
            source_value="袁和平",
        ),
    ]
    return sorted(
        [_task7_shortest_row([anchor, person], [edge]) for edge in edges],
        key=lambda row: cast(str, cast(list[dict[str, object]], row[3])[0]["edge_id"]),
    )


def _task7_multi_role_person_row() -> tuple[object, ...]:
    label = "袁和平"
    occurrences = tuple(
        sorted(
            (
                GraphOccurrenceRecord(
                    source_movie_id=_TASK7_ANCHOR_MOVIE_ID,
                    source_field=cast(Any, source_field),
                    source_position=0,
                    source_label=label,
                    source_value_sha256=source_value_sha256(label),
                )
                for source_field in ("director", "screenwriter", "cast")
            ),
            key=lambda item: (
                item.source_movie_id,
                item.source_field,
                item.source_position,
                item.source_label.encode("utf-8"),
                item.source_value_sha256,
            ),
        )
    )
    alias = {
        "projection_id": QUERY_BINDING.projection_id,
        "alias_id": canonical_alias_id(QUERY_BINDING.projection_id, DIRECTOR_ID, label),
        "entity_id": DIRECTOR_ID,
        "source_label": label,
        "normalized_exact_key": normalize_query_key(label),
        "simplified_query_key": QUERY_NORMALIZATION_POLICY.simplified_query_key(label),
        "source_fields": sorted({item.source_field for item in occurrences}),
        "occurrence_count": len(occurrences),
        "source_occurrences": [
            {
                "source_movie_id": item.source_movie_id,
                "source_field": item.source_field,
                "source_position": item.source_position,
                "source_label": item.source_label,
                "source_value_sha256": item.source_value_sha256,
            }
            for item in occurrences
        ],
        "evidence_set_sha256": evidence_set_sha256(occurrences),
    }
    return (
        QUERY_BINDING.projection_id,
        QUERY_BINDING.rag_release_id,
        DIRECTOR_ID,
        "person",
        label,
        normalize_query_key(label),
        "name_only",
        None,
        evidence_set_sha256(occurrences),
        {},
        [alias],
        None,
    )


def _task7_longer_same_endpoint_row() -> tuple[object, ...]:
    anchor = _query_movie_row(_TASK7_ANCHOR_MOVIE_ID, "錨點電影")[:12]
    genre = _task7_genre_row(source_movie_id=_TASK7_ANCHOR_MOVIE_ID)
    candidate = _query_movie_row(_TASK7_CANDIDATE_MOVIE_ID, "候選電影")[:12]
    director = _query_person_row(source_movie_id=_TASK7_CANDIDATE_MOVIE_ID)
    edges = [
        _query_edge_row(
            subject=_TASK7_ANCHOR_ENTITY_ID,
            predicate="HAS_GENRE",
            object_=_TASK7_GENRE_ID,
            source_value="動作",
        ),
        _query_edge_row(
            subject=_TASK7_CANDIDATE_ENTITY_ID,
            predicate="HAS_GENRE",
            object_=_TASK7_GENRE_ID,
            source_value="動作",
        ),
        _query_edge_row(
            subject=_TASK7_CANDIDATE_ENTITY_ID,
            predicate="DIRECTED_BY",
            object_=DIRECTOR_ID,
            source_value="袁和平",
        ),
    ]
    return _task7_shortest_row([anchor, genre, candidate, director], edges)


def test_shortest_paths_uses_edge_id_sequence_order_and_max_paths_plus_one() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    rows = _task7_parallel_direct_path_rows()
    connection.query_rows["query_shortest_paths"] = rows

    result = _task7_shortest_paths(
        GraphRepository(connection),
        _TASK7_ANCHOR_ENTITY_ID,
        DIRECTOR_ID,
        max_paths=2,
    )

    assert result.incomplete is True
    assert len(result.paths) == 2
    expected_edge_ids = [
        cast(str, cast(list[dict[str, object]], row[3])[0]["edge_id"]) for row in rows[:2]
    ]
    assert [path.edges[0].edge_id for path in result.paths] == expected_edge_ids
    assert connection.calls[-1].params[-1] == 3


@pytest.mark.parametrize("raw_count", [0, 2])
def test_shortest_paths_requires_exactly_one_endpoint_sentinel_when_no_path_exists(
    raw_count: int,
) -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [
        _task7_shortest_row(None, None) for _ in range(raw_count)
    ]

    with pytest.raises(GraphValidationError, match="endpoint|sentinel|path|row"):
        _task7_shortest_paths(GraphRepository(connection), _TASK7_ANCHOR_ENTITY_ID, DIRECTOR_ID)


def test_shortest_paths_rejects_more_than_the_single_truncation_probe_row() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    rows = _task7_parallel_direct_path_rows()
    connection.query_rows["query_shortest_paths"] = rows

    with pytest.raises(GraphValidationError, match="path|limit|row|probe"):
        _task7_shortest_paths(
            GraphRepository(connection),
            _TASK7_ANCHOR_ENTITY_ID,
            DIRECTOR_ID,
            max_paths=1,
        )


def test_shortest_paths_rejects_an_endpoint_sentinel_mixed_with_a_path() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    path = _task7_parallel_direct_path_rows()[0]
    connection.query_rows["query_shortest_paths"] = [
        _task7_shortest_row(None, None),
        path,
    ]

    with pytest.raises(GraphValidationError, match="endpoint|sentinel|path|row"):
        _task7_shortest_paths(
            GraphRepository(connection),
            _TASK7_ANCHOR_ENTITY_ID,
            DIRECTOR_ID,
        )


@pytest.mark.parametrize(
    "corruption",
    ["cross_binding", "row_arity", "duplicate", "non_minimal", "misordered"],
)
def test_shortest_paths_validates_the_third_probe_before_truncation(
    corruption: str,
) -> None:
    rows = copy.deepcopy(_task7_parallel_direct_path_rows())
    if corruption == "cross_binding":
        cast(list[dict[str, object]], rows[2][2])[0]["projection_id"] = "other-projection"
    elif corruption == "row_arity":
        rows[2] = (*rows[2], "extra")
    elif corruption == "duplicate":
        rows[2] = copy.deepcopy(rows[0])
    elif corruption == "non_minimal":
        rows[2] = _task7_longer_same_endpoint_row()
    else:
        rows[1], rows[2] = rows[2], rows[1]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = rows

    with pytest.raises(
        GraphValidationError,
        match="path|row|binding|duplicate|shortest|depth|order|probe",
    ):
        _task7_shortest_paths(
            GraphRepository(connection),
            _TASK7_ANCHOR_ENTITY_ID,
            DIRECTOR_ID,
            max_paths=2,
        )


def test_shortest_paths_rejects_nondeterministic_or_duplicate_path_rows() -> None:
    for rows in (
        list(reversed(_task7_parallel_direct_path_rows()[:2])),
        [_task7_parallel_direct_path_rows()[0]] * 2,
    ):
        connection = ScriptedConnection()
        connection.query_one["query_binding"] = _query_binding_row()
        connection.query_rows["query_shortest_paths"] = rows

        with pytest.raises(GraphValidationError, match="path|order|duplicate"):
            _task7_shortest_paths(GraphRepository(connection), _TASK7_ANCHOR_ENTITY_ID, DIRECTOR_ID)


def test_shortest_paths_rejects_a_non_global_minimum_path() -> None:
    direct_rows = _task7_parallel_direct_path_rows()
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [
        direct_rows[0],
        _task7_longer_same_endpoint_row(),
    ]

    with pytest.raises(GraphValidationError, match="shortest|depth|path"):
        _task7_shortest_paths(GraphRepository(connection), _TASK7_ANCHOR_ENTITY_ID, DIRECTOR_ID)


@pytest.mark.parametrize("failure", ["cycle", "discontinuous"])
def test_shortest_paths_rejects_cycles_and_discontinuous_paths(failure: str) -> None:
    entities, edges = _task7_path_fixture(2)
    if failure == "cycle":
        anchor = _query_movie_row(
            _TASK7_ANCHOR_MOVIE_ID,
            "錨點電影",
            movie_overrides={
                "director": "袁和平",
                "screenwriter": "袁和平",
                "cast": "袁和平",
            },
        )[:12]
        person = _task7_multi_role_person_row()
        bad_entities = [anchor, person, anchor, person]
        bad_edges = [
            _query_edge_row(
                subject=_TASK7_ANCHOR_ENTITY_ID,
                predicate="DIRECTED_BY",
                object_=DIRECTOR_ID,
                source_value="袁和平",
            ),
            _query_edge_row(
                subject=_TASK7_ANCHOR_ENTITY_ID,
                predicate="WRITTEN_BY",
                object_=DIRECTOR_ID,
                source_value="袁和平",
            ),
            _query_edge_row(
                subject=DIRECTOR_ID,
                predicate="ACTED_IN",
                object_=_TASK7_ANCHOR_ENTITY_ID,
                source_value="袁和平",
            ),
        ]
    else:
        bad_entities = entities
        bad_edges = [edges[0], _task7_path_fixture(3)[1][2]]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [_task7_shortest_row(bad_entities, bad_edges)]

    with pytest.raises(GraphValidationError, match="simple|continuous|path|duplicate"):
        _task7_shortest_paths(
            GraphRepository(connection),
            cast(str, bad_entities[0][2]),
            cast(str, bad_entities[-1][2]),
        )


def test_shortest_paths_rejects_a_fourth_edge_even_if_the_row_is_otherwise_continuous() -> None:
    entities, edges = _task7_path_fixture(3)
    final_movie_id = "1990_FINAL_001"
    final_entity_id = f"movie:{final_movie_id}"
    entities.append(_query_movie_row(final_movie_id, "終點電影")[:12])
    edges.append(
        _query_edge_row(
            subject=final_entity_id,
            predicate="HAS_GENRE",
            object_=_TASK7_GENRE_ID,
            source_value="動作",
        )
    )
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [_task7_shortest_row(entities, edges)]

    with pytest.raises(GraphValidationError, match="depth|cardinality|path"):
        _task7_shortest_paths(GraphRepository(connection), _TASK7_ANCHOR_ENTITY_ID, final_entity_id)


@pytest.mark.parametrize(
    "malformation",
    [
        "row_arity",
        "cross_binding",
        "false_with_path",
        "sentinel_int",
        "entities_string",
        "edges_list_subclass",
        "endpoint_mismatch",
    ],
)
def test_shortest_paths_rejects_malformed_or_cross_bound_provider_rows(
    malformation: str,
) -> None:
    entities, edges = _task7_path_fixture(1)
    if malformation == "row_arity":
        row: tuple[object, ...] = (True, True, [], [], "extra")
    elif malformation == "sentinel_int":
        row = (1, True, None, None)
    elif malformation == "entities_string":
        row = (True, True, "not-entities", [])
    else:
        row = _task7_shortest_row(
            entities,
            edges,
            source_exists=malformation != "false_with_path",
        )
        if malformation == "cross_binding":
            cast(list[dict[str, object]], row[2])[0]["projection_id"] = "other-projection"
        elif malformation == "edges_list_subclass":
            row = (*row[:3], _Task7List(cast(list[object], row[3])))
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_shortest_paths"] = [row]

    with pytest.raises(GraphValidationError, match="path|row|binding|endpoint"):
        _task7_shortest_paths(
            GraphRepository(connection),
            _TASK7_ANCHOR_ENTITY_ID,
            _TASK7_GENRE_ID if malformation == "endpoint_mismatch" else DIRECTOR_ID,
        )


def test_shortest_paths_redacts_provider_failures_for_direct_and_pool_connections() -> None:
    class BrokenReadConnection:
        @contextmanager
        def transaction(self) -> Iterator[BrokenReadConnection]:
            raise TimeoutError("postgresql://rag:secret@example/private shortest path")
            yield self

    for repository in (
        GraphRepository(BrokenReadConnection()),
        GraphRepository.from_pool(ScriptedPool(cast(ScriptedConnection, BrokenReadConnection()))),
    ):
        with pytest.raises(GraphDatabaseError) as captured:
            _task7_shortest_paths(repository, _TASK7_ANCHOR_ENTITY_ID, DIRECTOR_ID)
        assert str(captured.value) == "database operation failed"
        assert captured.value.__cause__ is None
        assert "secret" not in repr(captured.value)


def test_recommend_movies_materializes_exact_score_reasons_contributors_and_edges() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    raw_row = _task7_recommendation_row()
    connection.query_rows["query_recommendations"] = [raw_row]

    result = _task7_recommend_movies(GraphRepository(connection))

    assert type(result) is _task7_type("GraphRecommendationResult")
    assert len(result.items) == 1
    item = result.items[0]
    assert type(item) is _task7_type("GraphRecommendationRow")
    assert item.candidate.record.entity_id == _TASK7_CANDIDATE_ENTITY_ID
    assert item.graph_score == 5 + 4 + 2 * 3 + 2
    assert item.semantic_distance is None
    assert [reason.component for reason in item.reasons] == [
        "shared_director",
        "shared_screenwriter",
        "shared_cast",
        "shared_genre",
    ]
    assert [len(reason.contributors) for reason in item.reasons] == [1, 1, 3, 2]
    assert [reason.total_shared_count for reason in item.reasons] == [2, 2, 4, 3]
    assert type(result.items) is tuple
    assert type(item.reasons) is tuple
    assert all(type(reason.contributors) is tuple for reason in item.reasons)
    assert all(
        type(contributor.shared_entity.aliases) is tuple
        and type(contributor.anchor_edge.source_token_positions) is tuple
        and type(contributor.candidate_edge.source_token_positions) is tuple
        for reason in item.reasons
        for contributor in reason.contributors
    )
    assert all(
        type(reason) is _task7_type("GraphRecommendationReasonSnapshot") for reason in item.reasons
    )
    assert all(
        type(contributor) is _task7_type("GraphRecommendationContributorSnapshot")
        and contributor.anchor_edge.edge_id
        and contributor.candidate_edge.edge_id
        for reason in item.reasons
        for contributor in reason.contributors
    )
    assert [
        contributor.shared_entity.record.canonical_label
        for contributor in item.reasons[2].contributors
    ] == ["A Cast", "B Cast", "C Cast"]
    candidate_payload = dict(cast(Mapping[str, object], item.candidate.movie_payload))
    candidate_alias_state = tuple(
        (
            alias.source_label,
            alias.source_fields,
            tuple(
                (occurrence.source_label, occurrence.source_position)
                for occurrence in alias.source_occurrences
            ),
        )
        for alias in item.candidate.aliases
    )
    first_contributor = item.reasons[0].contributors[0]
    shared_alias_state = tuple(
        (
            alias.source_label,
            alias.source_fields,
            tuple(
                (occurrence.source_label, occurrence.source_position)
                for occurrence in alias.source_occurrences
            ),
        )
        for alias in first_contributor.shared_entity.aliases
    )
    anchor_positions = first_contributor.anchor_edge.source_token_positions
    candidate_positions = first_contributor.candidate_edge.source_token_positions

    cast(dict[str, object], raw_row[11])["chinese_title"] = "mutated later"
    for raw_alias in cast(list[dict[str, object]], raw_row[10]):
        cast(list[object], raw_alias["source_fields"]).append("director")
        cast(list[dict[str, object]], raw_alias["source_occurrences"])[0]["source_label"] = (
            "mutated later"
        )
    raw_reasons = cast(list[dict[str, object]], raw_row[14])
    raw_reasons[0]["total_shared_count"] = 99
    raw_contributors = cast(list[dict[str, object]], raw_reasons[0]["contributors"])
    raw_first = raw_contributors[0]
    raw_shared = cast(dict[str, object], raw_first["shared_entity"])
    raw_shared_alias = cast(list[dict[str, object]], raw_shared["aliases"])[0]
    cast(list[object], raw_shared_alias["source_fields"]).append("cast")
    cast(list[dict[str, object]], raw_shared_alias["source_occurrences"])[0]["source_label"] = (
        "mutated later"
    )
    cast(
        list[object], cast(dict[str, object], raw_first["anchor_edge"])["source_token_positions"]
    ).append(99)
    cast(
        list[object], cast(dict[str, object], raw_first["candidate_edge"])["source_token_positions"]
    ).append(99)
    raw_contributors.append(copy.deepcopy(raw_first))
    raw_reasons.append(copy.deepcopy(raw_reasons[0]))

    assert item.reasons[0].total_shared_count == 2
    assert len(item.reasons) == 4
    assert len(item.reasons[0].contributors) == 1
    assert dict(cast(Mapping[str, object], item.candidate.movie_payload)) == candidate_payload
    assert (
        tuple(
            (
                alias.source_label,
                alias.source_fields,
                tuple(
                    (occurrence.source_label, occurrence.source_position)
                    for occurrence in alias.source_occurrences
                ),
            )
            for alias in item.candidate.aliases
        )
        == candidate_alias_state
    )
    assert (
        tuple(
            (
                alias.source_label,
                alias.source_fields,
                tuple(
                    (occurrence.source_label, occurrence.source_position)
                    for occurrence in alias.source_occurrences
                ),
            )
            for alias in first_contributor.shared_entity.aliases
        )
        == shared_alias_state
    )
    assert first_contributor.anchor_edge.source_token_positions == anchor_positions
    assert first_contributor.candidate_edge.source_token_positions == candidate_positions


def test_recommend_movies_rejects_candidate_only_same_role_entity_beyond_public_cap() -> None:
    candidate_only_label = "Z Candidate Only"
    candidate_cast = "A Cast、B Cast、C Cast、Z Candidate Only"
    candidate_only_id = person_entity_id(normalize_query_key(candidate_only_label))
    reason = _task7_recommendation_reason("shared_cast")
    ordered_evidence = cast(list[dict[str, object]], reason["ordered_shared_evidence"])
    candidate_only_evidence = _task7_recommendation_contributor(
        "shared_cast",
        candidate_only_label,
        position=3,
    )
    candidate_only_evidence["shared_entity"] = _task7_entity_mapping(
        _query_person_row(
            candidate_only_label,
            entity_id=candidate_only_id,
            source_field="cast",
            source_movie_id=_TASK7_CANDIDATE_MOVIE_ID,
            source_value=candidate_cast,
            source_position=3,
        )
    )
    candidate_only_evidence["candidate_edge"] = _query_edge_mapping(
        _query_edge_row(
            subject=candidate_only_id,
            predicate="ACTED_IN",
            object_=_TASK7_CANDIDATE_ENTITY_ID,
            source_value=candidate_cast,
            source_positions=(3,),
        )
    )
    ordered_evidence[-1] = candidate_only_evidence
    ordered_evidence.sort(
        key=lambda item: (
            cast(
                str,
                cast(dict[str, object], item["shared_entity"])["canonical_label"],
            ).encode("utf-8"),
            cast(dict[str, object], item["shared_entity"])["entity_id"],
        )
    )
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(
            graph_score=6,
            reasons=[reason],
            movie_overrides={**_TASK7_CREDIT_VALUES, "cast": candidate_cast},
        )
    ]

    with pytest.raises(GraphValidationError, match="same-role evidence"):
        _task7_recommend_movies(GraphRepository(connection))


def test_recommend_movies_rejects_omitted_real_shared_entity_beyond_public_cap() -> None:
    reason = _task7_recommendation_reason("shared_cast")
    ordered_evidence = cast(list[dict[str, object]], reason["ordered_shared_evidence"])
    omitted = ordered_evidence.pop()
    omitted_entity = cast(dict[str, object], omitted["shared_entity"])
    assert omitted_entity["canonical_label"] == "D Cast"
    reason["total_shared_count"] = 3
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(
            graph_score=6,
            reasons=[reason],
        )
    ]

    with pytest.raises(GraphValidationError, match="total|ordered|same-role evidence"):
        _task7_recommend_movies(GraphRepository(connection))


def test_recommend_movies_direct_and_pool_reads_own_exact_query_transactions() -> None:
    for use_pool in (False, True):
        connection = ScriptedConnection()
        connection.query_one["query_binding"] = _query_binding_row()
        connection.query_rows["query_recommendations"] = [_task7_recommendation_row()]
        pool = ScriptedPool(connection)
        repository = GraphRepository.from_pool(pool) if use_pool else GraphRepository(connection)

        result = _task7_recommend_movies(repository, limit=4)

        assert len(result.items) == 1
        assert connection.transactions == 1
        assert [call.operation for call in connection.calls] == [
            "query_read_only",
            "query_timeout",
            "query_binding",
            "query_recommendations",
        ]
        assert connection.calls[1].params == ()
        assert "2000ms" in connection.calls[1].sql
        assert connection.calls[2].params == (
            QUERY_BINDING.projection_id,
            QUERY_BINDING.projection_digest,
            QUERY_BINDING.rag_release_id,
        )
        if use_pool:
            assert pool.checkout_count == 1
            assert pool.timeouts == [10.0]


def test_recommend_movies_returns_an_empty_bounded_result_when_no_candidate_qualifies() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = []

    result = _task7_recommend_movies(GraphRepository(connection), limit=8)

    assert type(result) is _task7_type("GraphRecommendationResult")
    assert result.items == ()


def test_recommend_movies_accepts_the_normalized_internal_exclusion_cap_of_36() -> None:
    exclusions = tuple(f"movie:EXCLUDED_{index:03d}" for index in range(36))
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = []

    result = _task7_recommend_movies(
        GraphRepository(connection),
        excluded_movie_entity_ids=exclusions,
    )

    assert result.items == ()
    call = connection.calls[-1]
    assert call.operation == "query_recommendations"
    assert exclusions in call.params or list(exclusions) in call.params


def test_recommend_movies_validates_limit_plus_one_before_truncating() -> None:
    rows = [
        _task7_recommendation_row(f"1990_RESULT_{index:03d}", f"結果{index}") for index in range(5)
    ]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = rows

    result = _task7_recommend_movies(GraphRepository(connection), limit=4)

    assert [item.candidate.record.entity_id for item in result.items] == [
        f"movie:1990_RESULT_{index:03d}" for index in range(4)
    ]
    assert connection.calls[-1].params[-1] == 5


def test_recommend_movies_rejects_a_corrupt_limit_plus_one_probe() -> None:
    rows = [
        _task7_recommendation_row(f"1990_RESULT_{index:03d}", f"結果{index}") for index in range(5)
    ]
    corrupt_probe = list(rows[-1])
    corrupt_probe[0] = "other-projection"
    rows[-1] = tuple(corrupt_probe)
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = rows

    with pytest.raises(GraphValidationError, match="recommendation|binding|probe|row"):
        _task7_recommend_movies(GraphRepository(connection), limit=4)


def test_recommend_movies_sql_qualifies_graph_before_one_optional_metadata_vector_join() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(semantic_distance=0.25)
    ]
    required = (
        person_entity_id(normalize_query_key("Ann Director")),
        genre_entity_id("Action"),
    )
    excluded = ("movie:1990_EXCLUDED_001",)
    embedding = [0.125] * 768

    result = _task7_recommend_movies(
        GraphRepository(connection),
        required_entity_ids=required,
        release_year_min=1970,
        release_year_max=1999,
        data_tiers=("S", "A"),
        excluded_movie_entity_ids=excluded,
        semantic_embedding=embedding,
        limit=4,
    )

    assert result.items[0].semantic_distance == 0.25
    call = connection.calls[-1]
    sql = call.sql
    compact = " ".join(sql.split())
    assert call.operation == "query_recommendations"
    assert "same_role_contributors" in sql
    assert "anchor_edge.predicate = candidate_edge.predicate" in compact
    assert "anchor_edge.projection_id = %s" in compact
    assert "candidate_edge.projection_id = %s" in compact
    assert "anchor_edge.rag_release_id = %s" in compact
    assert "candidate_edge.rag_release_id = %s" in compact
    assert "anchor.projection_id = %s" in compact
    assert "anchor.rag_release_id = %s" in compact
    assert "candidate.projection_id = %s" in compact
    assert "candidate.rag_release_id = %s" in compact
    assert "shared_entity.projection_id = %s" in compact
    assert "shared_entity.rag_release_id = %s" in compact
    assert "required.projection_id = %s" in compact
    assert "required.rag_release_id = %s" in compact
    assert "convert_to(shared_entity.canonical_label, 'UTF8')" in compact
    assert "shared_entity.entity_id" in compact
    assert "contributor_rank" in compact
    assert "component_rank" in compact
    assert "total_shared_count" in compact
    assert re.search(
        r"COUNT\s*\(\s*DISTINCT\s+shared_entity\.entity_id\s*\)",
        compact,
        re.IGNORECASE,
    )
    assert "graph_qualified_candidates" in sql
    assert "metadata_tiebreak" in sql
    assert sql.index("graph_qualified_candidates") < sql.index("metadata_tiebreak")
    assert re.search(
        r"metadata_tiebreak.*FROM\s+graph_qualified_candidates",
        compact,
        re.IGNORECASE,
    )
    assert "movie_metadata" in sql
    assert "metadata.passage_kind = 'metadata'" in compact
    assert "passage_kind = 'pdf'" not in compact
    assert "pdf_page" not in sql
    assert "metadata.release_id = %s" in compact
    assert re.search(
        r"metadata\.movie_id\s*=\s*candidate(?:\.movie_id|\.payload\s*->>\s*'movie_id')",
        compact,
        re.IGNORECASE,
    )
    assert "metadata_row_count" in sql
    assert "metadata_embedding_dimension" in sql
    assert "vector_dims" in sql
    assert re.search(r"5\s*\*\s*[^+]*shared_director", compact)
    assert re.search(r"4\s*\*\s*[^+]*shared_screenwriter", compact)
    assert re.search(r"2\s*\*\s*LEAST\([^,]*shared_cast[^,]*,\s*3\)", compact, re.IGNORECASE)
    assert re.search(r"LEAST\([^,]*shared_genre[^,]*,\s*2\)", compact, re.IGNORECASE)
    assert "COUNT(DISTINCT required.entity_id) = cardinality(%s::text[])" in compact
    assert "facet.tier = ANY(%s::text[])" in compact
    assert "release_year >= %s::integer" in compact
    assert "release_year <= %s::integer" in compact
    assert "candidate.entity_id <> %s" in compact
    assert "candidate.entity_id <> ALL(%s::text[])" in compact
    assert "graph_score > 0" in compact
    assert "ORDER BY graph_score DESC, semantic_distance ASC" in compact
    assert "convert_to(candidate_entity_id, 'UTF8')" in compact
    assert call.sql.count("%s") == len(call.params)
    for caller_id in (
        _TASK7_ANCHOR_ENTITY_ID,
        *required,
        *excluded,
    ):
        assert caller_id not in sql
    assert required in call.params or list(required) in call.params
    assert excluded in call.params or list(excluded) in call.params
    assert 1970 in call.params
    assert 1999 in call.params
    assert ("S", "A") in call.params or ["S", "A"] in call.params
    assert any(
        param == embedding
        or param == tuple(embedding)
        or (type(param) is str and param.count("0.125") == 768)
        for param in call.params
    )
    assert "0.125" not in sql
    assert call.params[-1] == 5


@pytest.mark.parametrize(
    "overrides",
    [
        {"anchor_entity_id": DIRECTOR_ID},
        {"anchor_entity_id": "movie:.."},
        {"anchor_entity_id": _Task7String(_TASK7_ANCHOR_ENTITY_ID)},
        {"required_entity_ids": DIRECTOR_ID},
        {"required_entity_ids": (DIRECTOR_ID, DIRECTOR_ID)},
        {"required_entity_ids": tuple(person_entity_id(str(index)) for index in range(9))},
        {"required_entity_ids": (_TASK7_CANDIDATE_ENTITY_ID,)},
        {"required_entity_ids": (_Task7String(DIRECTOR_ID),)},
        {"release_year_min": True},
        {"release_year_max": "1999"},
        {"release_year_min": 2000, "release_year_max": 1999},
        {"data_tiers": "S"},
        {"data_tiers": ("S", "S")},
        {"data_tiers": ("X",)},
        {"data_tiers": (_Task7String("S"),)},
        {"excluded_movie_entity_ids": _TASK7_CANDIDATE_ENTITY_ID},
        {
            "excluded_movie_entity_ids": (
                _TASK7_CANDIDATE_ENTITY_ID,
                _TASK7_CANDIDATE_ENTITY_ID,
            )
        },
        {"excluded_movie_entity_ids": tuple(f"movie:EXCLUDED_{index:03d}" for index in range(37))},
        {"excluded_movie_entity_ids": (DIRECTOR_ID,)},
        {"semantic_embedding": [0.0] * 767},
        {"semantic_embedding": [0.0] * 767 + [float("nan")]},
        {"semantic_embedding": [0.0] * 767 + [float("inf")]},
        {"semantic_embedding": [0.0] * 767 + ["0.0"]},
        {"semantic_embedding": [0] * 768},
        {"limit": False},
        {"limit": 0},
        {"limit": 9},
    ],
)
def test_recommend_movies_rejects_invalid_exact_inputs_before_transaction(
    overrides: Mapping[str, object],
) -> None:
    connection = ScriptedConnection()
    repository = GraphRepository(connection)

    with pytest.raises(
        GraphValidationError,
        match="anchor|required|year|tier|excluded|embedding|limit|movie|entity",
    ):
        _task7_recommend_movies(repository, **cast(Any, dict(overrides)))

    assert connection.transactions == 0
    assert connection.calls == []


@pytest.mark.parametrize(
    "malformation",
    [
        "wrong_score",
        "component_order",
        "contributor_order",
        "over_cap",
        "director_over_cap",
        "duplicate_contributor",
        "duplicate_component",
        "negative_total",
        "bool_total",
        "total_below_contributors",
        "wrong_positive_total_at_cap",
        "unknown_component",
        "cross_role",
        "wrong_candidate_endpoint",
        "zero_score",
        "score_bool",
        "component_subclass",
    ],
)
def test_recommend_movies_rejects_wrong_scores_caps_orders_and_roles(
    malformation: str,
) -> None:
    reasons = _task7_default_reasons()
    graph_score = 17
    movie_overrides: Mapping[str, str] | None = None
    if malformation == "wrong_score":
        graph_score = 16
    elif malformation == "component_order":
        reasons[0], reasons[1] = reasons[1], reasons[0]
    elif malformation == "contributor_order":
        contributors = cast(list[dict[str, object]], reasons[2]["contributors"])
        contributors[0], contributors[1] = contributors[1], contributors[0]
    elif malformation == "over_cap":
        cast(list[dict[str, object]], reasons[2]["contributors"]).append(
            _task7_recommendation_contributor("shared_cast", "D Cast", position=3)
        )
    elif malformation == "director_over_cap":
        cast(list[dict[str, object]], reasons[0]["contributors"]).append(
            _task7_recommendation_contributor("shared_director", "Zed Director", position=1)
        )
    elif malformation == "duplicate_contributor":
        contributors = cast(list[dict[str, object]], reasons[2]["contributors"])
        contributors[1] = copy.deepcopy(contributors[0])
    elif malformation == "duplicate_component":
        reasons[1] = copy.deepcopy(reasons[0])
    elif malformation == "negative_total":
        reasons[2]["total_shared_count"] = -1
    elif malformation == "bool_total":
        reasons[2]["total_shared_count"] = True
    elif malformation == "total_below_contributors":
        reasons[2]["total_shared_count"] = 2
    elif malformation == "wrong_positive_total_at_cap":
        reasons[2]["total_shared_count"] = 5
    elif malformation == "unknown_component":
        reasons[0]["component"] = "shared_producer"
    elif malformation == "cross_role":
        cross_role_contributor = _task7_canonical_cross_role_contributor()
        reasons = [
            {
                "component": "shared_director",
                "anchor_entity": _task7_entity_mapping(
                    _query_movie_row(
                        _TASK7_ANCHOR_MOVIE_ID,
                        "錨點電影",
                        movie_overrides=_TASK7_CREDIT_VALUES,
                    )[:12]
                ),
                "contributors": [cross_role_contributor],
                "total_shared_count": 1,
                "ordered_shared_evidence": [copy.deepcopy(cross_role_contributor)],
            }
        ]
        graph_score = 5
        movie_overrides = {
            "director": "Ann Director",
            "screenwriter": "Ann Director",
            "cast": "Unique Candidate Cast",
            "genre": "UniqueCandidateGenre",
        }
    elif malformation == "wrong_candidate_endpoint":
        contributor = cast(list[dict[str, object]], reasons[0]["contributors"])[0]
        shared_entity = cast(dict[str, object], contributor["shared_entity"])
        shared_entity_id = cast(str, shared_entity["entity_id"])
        contributor["candidate_edge"] = _query_edge_mapping(
            _query_edge_row(
                subject="movie:1999_OTHER_001",
                predicate="DIRECTED_BY",
                object_=shared_entity_id,
                source_value="Ann Director",
            )
        )
    elif malformation == "score_bool":
        graph_score = cast(Any, True)
    elif malformation == "component_subclass":
        reasons[0]["component"] = _Task7String("shared_director")
    else:
        graph_score = 0
        reasons = []
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(
            graph_score=graph_score,
            reasons=reasons,
            movie_overrides=movie_overrides,
        )
    ]

    with pytest.raises(
        GraphValidationError,
        match="recommendation|score|reason|component|contributor|order|role|positive",
    ) as captured:
        _task7_recommend_movies(GraphRepository(connection))
    if malformation == "cross_role":
        assert str(captured.value) == "graph recommendation same-role evidence is invalid"


def test_recommend_movies_accepts_only_deterministic_final_ranking_order() -> None:
    rows = [
        _task7_recommendation_row(
            "1980_SCORE_001",
            "最高分",
            graph_score=17,
            semantic_distance=0.9,
        ),
        _task7_recommendation_row(
            "1980_DISTANCE_001",
            "近距離",
            graph_score=5,
            reasons=[
                _task7_recommendation_reason(
                    "shared_director", candidate_movie_id="1980_DISTANCE_001"
                )
            ],
            semantic_distance=0.1,
        ),
        _task7_recommendation_row(
            "1980_DISTANCE_002",
            "遠距離",
            graph_score=5,
            reasons=[
                _task7_recommendation_reason(
                    "shared_director", candidate_movie_id="1980_DISTANCE_002"
                )
            ],
            semantic_distance=0.2,
        ),
    ]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = rows

    result = _task7_recommend_movies(GraphRepository(connection), semantic_embedding=[0.125] * 768)

    assert [item.candidate.record.entity_id for item in result.items] == [
        "movie:1980_SCORE_001",
        "movie:1980_DISTANCE_001",
        "movie:1980_DISTANCE_002",
    ]


@pytest.mark.parametrize("ranking", ["graph_score", "semantic_distance", "movie_id"])
def test_recommend_movies_rejects_each_ranking_failure_independently(
    ranking: str,
) -> None:
    embedding: list[float] | None = None
    if ranking == "graph_score":
        rows = [
            _task7_recommendation_row(
                "1980_LOW_SCORE_001",
                "低分",
                graph_score=5,
                reasons=[
                    _task7_recommendation_reason(
                        "shared_director", candidate_movie_id="1980_LOW_SCORE_001"
                    )
                ],
            ),
            _task7_recommendation_row("1980_HIGH_SCORE_001", "高分"),
        ]
    elif ranking == "semantic_distance":
        rows = [
            _task7_recommendation_row(
                "1980_DISTANCE_002",
                "遠距離",
                graph_score=5,
                reasons=[
                    _task7_recommendation_reason(
                        "shared_director", candidate_movie_id="1980_DISTANCE_002"
                    )
                ],
                semantic_distance=0.2,
            ),
            _task7_recommendation_row(
                "1980_DISTANCE_001",
                "近距離",
                graph_score=5,
                reasons=[
                    _task7_recommendation_reason(
                        "shared_director", candidate_movie_id="1980_DISTANCE_001"
                    )
                ],
                semantic_distance=0.1,
            ),
        ]
        embedding = [0.125] * 768
    else:
        rows = [
            _task7_recommendation_row("1980_BETA_001", "乙"),
            _task7_recommendation_row("1980_ALPHA_001", "甲"),
        ]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = rows

    with pytest.raises(GraphValidationError, match="order|ranking|recommendation"):
        _task7_recommend_movies(
            GraphRepository(connection),
            semantic_embedding=embedding,
        )


@pytest.mark.parametrize("semantic_distance", [None, 0.25])
def test_recommend_movies_uses_movie_id_order_when_graph_and_distance_tie(
    semantic_distance: float | None,
) -> None:
    first = _task7_recommendation_row("1980_ALPHA_001", "甲", semantic_distance=semantic_distance)
    second = _task7_recommendation_row("1980_BETA_001", "乙", semantic_distance=semantic_distance)
    embedding = None if semantic_distance is None else [0.125] * 768
    for rows, accepted in (([first, second], True), ([second, first], False)):
        connection = ScriptedConnection()
        connection.query_one["query_binding"] = _query_binding_row()
        connection.query_rows["query_recommendations"] = rows
        if accepted:
            result = _task7_recommend_movies(
                GraphRepository(connection), semantic_embedding=embedding
            )
            assert len(result.items) == 2
        else:
            with pytest.raises(GraphValidationError, match="order|ranking|recommendation"):
                _task7_recommend_movies(GraphRepository(connection), semantic_embedding=embedding)


@pytest.mark.parametrize(
    ("distance", "metadata_count", "dimension", "semantic"),
    [
        (None, 0, None, True),
        (0.2, 0, 768, True),
        (0.2, 2, 768, True),
        (0.2, 1, 767, True),
        (float("nan"), 1, 768, True),
        (float("inf"), 1, 768, True),
        (-0.01, 1, 768, True),
        (2.01, 1, 768, True),
        (cast(Any, 1), 1, 768, True),
    ],
)
def test_recommend_movies_rejects_missing_duplicate_or_invalid_semantic_rows(
    distance: float | None,
    metadata_count: int,
    dimension: int | None,
    semantic: bool,
) -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(
            semantic_distance=distance,
            metadata_row_count=metadata_count,
            metadata_embedding_dimension=dimension,
        )
    ]

    with pytest.raises(
        GraphValidationError,
        match="semantic|metadata|distance|dimension|recommendation",
    ):
        _task7_recommend_movies(
            GraphRepository(connection),
            semantic_embedding=[0.125] * 768 if semantic else None,
        )


def test_recommend_movies_rejects_semantic_distance_without_a_preference() -> None:
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [
        _task7_recommendation_row(
            semantic_distance=0.2,
            metadata_row_count=1,
            metadata_embedding_dimension=768,
        )
    ]

    with pytest.raises(GraphValidationError, match="semantic|distance|preference"):
        _task7_recommend_movies(GraphRepository(connection), semantic_embedding=None)


@pytest.mark.parametrize(
    "malformation",
    [
        "row_short",
        "row_long",
        "candidate_binding",
        "shared_binding",
        "edge_binding",
        "reasons_string",
        "reasons_list_subclass",
        "contributors_string",
        "extra_reason_field",
        "tier_subclass",
        "metadata_count_bool",
        "dimension_bool",
        "candidate_duplicate",
        "duplicate_pair_edge",
        "too_many_rows",
    ],
)
def test_recommend_movies_rejects_malformed_duplicate_or_cross_bound_rows(
    malformation: str,
) -> None:
    row = list(_task7_recommendation_row())
    rows: list[tuple[object, ...]]
    if malformation == "row_short":
        rows = [tuple(row[:-1])]
    elif malformation == "row_long":
        rows = [(*row, "extra")]
    elif malformation == "candidate_binding":
        row[0] = "other-projection"
        rows = [tuple(row)]
    elif malformation == "reasons_string":
        row[14] = "not-a-reason-sequence"
        rows = [tuple(row)]
    elif malformation == "reasons_list_subclass":
        row[14] = _Task7List(cast(list[object], row[14]))
        rows = [tuple(row)]
    elif malformation == "tier_subclass":
        row[12] = _Task7String("A")
        rows = [tuple(row)]
    elif malformation == "metadata_count_bool":
        row[16] = True
        rows = [tuple(row)]
    elif malformation == "dimension_bool":
        row[17] = True
        rows = [tuple(row)]
    elif malformation == "candidate_duplicate":
        rows = [tuple(row), tuple(copy.deepcopy(row))]
    elif malformation == "duplicate_pair_edge":
        reasons = cast(list[dict[str, object]], row[14])
        contributor = cast(list[dict[str, object]], reasons[0]["contributors"])[0]
        contributor["candidate_edge"] = copy.deepcopy(contributor["anchor_edge"])
        rows = [tuple(row)]
    elif malformation == "too_many_rows":
        rows = [
            _task7_recommendation_row(f"1990_RESULT_{index:03d}", f"結果{index}")
            for index in range(10)
        ]
    else:
        reasons = cast(list[dict[str, object]], row[14])
        if malformation == "extra_reason_field":
            reasons[0]["extra"] = "forged"
        else:
            contributor = cast(list[dict[str, object]], reasons[0]["contributors"])[0]
            if malformation == "contributors_string":
                reasons[0]["contributors"] = "not-contributors"
            elif malformation == "shared_binding":
                cast(dict[str, object], contributor["shared_entity"])["projection_id"] = (
                    "other-projection"
                )
            else:
                cast(dict[str, object], contributor["anchor_edge"])["rag_release_id"] = (
                    "other-release"
                )
        rows = [tuple(row)]
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = rows

    with pytest.raises(
        GraphValidationError,
        match=(
            "recommendation|row|binding|reason|contributor|duplicate|limit|tier|"
            "metadata|dimension|edge|endpoint"
        ),
    ):
        _task7_recommend_movies(GraphRepository(connection))


@pytest.mark.parametrize(
    "violation",
    ["anchor", "explicit_exclusion", "year_min", "year_max", "tier", "required"],
)
def test_recommend_movies_rechecks_candidate_filters_against_materialized_rows(
    violation: str,
) -> None:
    candidate_id = _TASK7_CANDIDATE_MOVIE_ID
    label = "候選電影"
    year_min = 1970
    year_max = 1999
    tiers = ("A",)
    excluded = ("movie:1990_EXCLUDED_001",)
    required: tuple[str, ...] = ()
    tier = "A"
    movie_overrides: Mapping[str, str] | None = None
    if violation == "anchor":
        candidate_id = _TASK7_ANCHOR_MOVIE_ID
    elif violation == "explicit_exclusion":
        candidate_id = "1990_EXCLUDED_001"
    elif violation == "year_min":
        movie_overrides = {"release_date": "1969-12-31"}
    elif violation == "year_max":
        movie_overrides = {"release_date": "2000-01-01"}
    elif violation == "tier":
        tier = "B"
    else:
        required = (person_entity_id(normalize_query_key("Missing Required Person")),)
    row = list(
        _task7_recommendation_row(
            candidate_id,
            label,
            data_tier=tier,
        )
    )
    if movie_overrides is not None:
        replacement = _query_movie_row(
            candidate_id,
            label,
            movie_overrides={**_TASK7_CREDIT_VALUES, **movie_overrides},
        )[:12]
        row[:12] = replacement
    connection = ScriptedConnection()
    connection.query_one["query_binding"] = _query_binding_row()
    connection.query_rows["query_recommendations"] = [tuple(row)]

    with pytest.raises(
        GraphValidationError,
        match="candidate|filter|year|tier|excluded|anchor|required",
    ):
        _task7_recommend_movies(
            GraphRepository(connection),
            required_entity_ids=required,
            release_year_min=year_min,
            release_year_max=year_max,
            data_tiers=tiers,
            excluded_movie_entity_ids=excluded,
        )


def test_recommend_movies_redacts_provider_failures_for_direct_and_pool_connections() -> None:
    class BrokenReadConnection:
        @contextmanager
        def transaction(self) -> Iterator[BrokenReadConnection]:
            raise TimeoutError("postgresql://rag:secret@example/private recommendations")
            yield self

    for repository in (
        GraphRepository(BrokenReadConnection()),
        GraphRepository.from_pool(ScriptedPool(cast(ScriptedConnection, BrokenReadConnection()))),
    ):
        with pytest.raises(GraphDatabaseError) as captured:
            _task7_recommend_movies(repository)
        assert str(captured.value) == "database operation failed"
        assert captured.value.__cause__ is None
        assert "secret" not in repr(captured.value)
