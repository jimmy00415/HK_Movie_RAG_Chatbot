from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from hk_movie_rag.kg_bundle import VerifiedGraphProjection
from hk_movie_rag.kg_canonical import canonical_json_bytes, canonical_jsonl_bytes
from hk_movie_rag.kg_db import (
    GraphConflictError,
    GraphDatabaseError,
    GraphNotReadyError,
    GraphProjectionState,
    GraphProjectionStats,
    GraphRepository,
    GraphValidationError,
)
from hk_movie_rag.kg_policy import load_graph_normalization_policy
from hk_movie_rag.kg_projection import derive_graph_projection
from hk_movie_rag.kg_types import GraphProjectionRecords
from hk_movie_rag.rag_payload import build_rag_movie_record, rag_movie_payload_sha256

ROOT = Path(__file__).resolve().parents[1]
ROOT_MIGRATION = ROOT / "migrations" / "0004_knowledge_graph.sql"
PACKAGED_MIGRATION = ROOT / "src" / "hk_movie_rag" / "migrations" / "0004_knowledge_graph.sql"
SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SHA_D = "d" * 64


@dataclass(frozen=True)
class SqlCall:
    operation: str
    sql: str
    params: object


@dataclass
class ScriptedConnection:
    parent_status: str | None = "active"
    movie_rows: list[tuple[str, str, Mapping[str, object]]] = field(default_factory=list)
    projection_row: tuple[object, ...] | None = None
    run_statuses: dict[tuple[str, str], tuple[str, str | None]] = field(default_factory=dict)
    failure_operation: str | None = None
    graph_schema_exists: bool = True
    graph_schema_ready: bool = True
    calls: list[SqlCall] = field(default_factory=list)
    transactions: int = 0
    rollbacks: int = 0
    temp_rows: dict[str, list[tuple[object, ...]]] = field(default_factory=dict)
    _snapshot: (
        tuple[tuple[object, ...] | None, dict[tuple[str, str], tuple[str, str | None]]] | None
    ) = None

    @contextmanager
    def transaction(self) -> Iterator[ScriptedConnection]:
        self.transactions += 1
        self._snapshot = (copy.deepcopy(self.projection_row), copy.deepcopy(self.run_statuses))
        try:
            yield self
        except Exception:
            assert self._snapshot is not None
            self.projection_row, self.run_statuses = self._snapshot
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
        elif self.operation == "activate_projection":
            assert self.connection.projection_row is not None
            actual_counts, projection_id, release_id, digest = self.params
            row = self.connection.projection_row
            assert (row[0], row[1], row[10]) == (projection_id, release_id, digest)
            self.connection.projection_row = (*row[:12], json.loads(str(actual_counts)), "active")
        elif self.operation == "finish_run":
            total, release_id, run_id = self.params
            del total
            key = (str(release_id), str(run_id))
            projection_id, _ = self.connection.run_statuses[key]
            self.connection.run_statuses[key] = (projection_id, "complete")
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
        if self.operation == "select_run_after_begin":
            release_id, run_id = self.params
            value = self.connection.run_statuses.get((str(release_id), str(run_id)))
            return value
        if self.operation.startswith("compare_") or self.operation.startswith("validate_"):
            return (1,) if self.connection.failure_operation == self.operation else None
        if self.operation == "readiness":
            row = self.connection.projection_row
            if row is None:
                return None
            projection_id, digest, release_id = self.params
            if (row[0], row[10], row[1], row[13]) != (
                projection_id,
                digest,
                release_id,
                "active",
            ) or self.connection.parent_status != "active":
                return None
            return (*row, self.connection.parent_status)
        return None

    def fetchall(self) -> list[tuple[object, ...]]:
        if self.operation == "lock_movies":
            return list(self.connection.movie_rows)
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


def _expected_counts(records: GraphProjectionRecords) -> dict[str, object]:
    entities = records.entities
    aliases = records.aliases
    edges = records.edges
    entity_types = {item.entity_id: item.entity_type for item in entities}
    return {
        "aliases": {
            "genre": sum(entity_types[item.entity_id] == "genre" for item in aliases),
            "movie": sum(entity_types[item.entity_id] == "movie" for item in aliases),
            "person": sum(entity_types[item.entity_id] == "person" for item in aliases),
            "total": len(aliases),
        },
        "edges": {
            "ACTED_IN": sum(item.predicate == "ACTED_IN" for item in edges),
            "DIRECTED_BY": sum(item.predicate == "DIRECTED_BY" for item in edges),
            "HAS_GENRE": sum(item.predicate == "HAS_GENRE" for item in edges),
            "WRITTEN_BY": sum(item.predicate == "WRITTEN_BY" for item in edges),
            "total": len(edges),
        },
        "entities": {
            "genre": sum(item.entity_type == "genre" for item in entities),
            "movie": sum(item.entity_type == "movie" for item in entities),
            "person": sum(item.entity_type == "person" for item in entities),
            "total": len(entities),
        },
    }


@pytest.fixture
def projection(tmp_path: Path) -> VerifiedGraphProjection:
    policy_path = ROOT / "src" / "hk_movie_rag" / "policies" / "kg_normalization_v1.json"
    records = derive_graph_projection(
        [_movie()],
        projection_id="v1.2-kg1",
        rag_release_id="v1.2-demo",
        policy=load_graph_normalization_policy(policy_path),
    )
    entities_path = tmp_path / "kg_entities.jsonl"
    aliases_path = tmp_path / "kg_aliases.jsonl"
    edges_path = tmp_path / "kg_edges.jsonl"
    entities_path.write_bytes(canonical_jsonl_bytes(records.entities))
    aliases_path.write_bytes(canonical_jsonl_bytes(records.aliases))
    edges_path.write_bytes(canonical_jsonl_bytes(records.edges))
    movie_payload = build_rag_movie_record(_movie())
    manifest: dict[str, object] = {
        "artifacts": [],
        "expected_counts": _expected_counts(records),
        "movies_artifact_sha256": SHA_A,
        "normalization_policy_sha256": SHA_B,
        "projection_digest": SHA_D,
        "projection_id": "v1.2-kg1",
        "rag_config_sha256": SHA_C,
        "rag_movie_set_sha256": __import__(
            "hk_movie_rag.kg_canonical", fromlist=["rag_movie_set_sha256"]
        ).rag_movie_set_sha256([("tiny-001", rag_movie_payload_sha256(movie_payload))]),
        "rag_release_id": "v1.2-demo",
        "recommendation_policy_sha256": SHA_C,
        "release_manifest_file_sha256": SHA_A,
        "schema_version": "1.0",
        "upstream_source_manifest_sha256": SHA_B,
    }
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"
    manifest_path = tmp_path / "kg_projection_manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    return VerifiedGraphProjection(
        manifest_path=manifest_path,
        manifest=manifest,
        entities_path=entities_path,
        aliases_path=aliases_path,
        edges_path=edges_path,
        projection_id="v1.2-kg1",
        rag_release_id="v1.2-demo",
        projection_digest=SHA_D,
        entity_count=len(records.entities),
        alias_count=len(records.aliases),
        edge_count=len(records.edges),
        manifest_bytes=manifest_bytes,
    )


@pytest.fixture
def authority_path(tmp_path: Path, projection: VerifiedGraphProjection) -> Path:
    path = tmp_path / "packaged-authority.json"
    path.write_bytes(projection.manifest_bytes)
    return path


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
        "CREATE FUNCTION reject_immutable_graph_record_change",
        "CREATE FUNCTION enforce_kg_projection_lifecycle",
        "CREATE FUNCTION reject_failed_kg_projection_retry",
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
    assert "BEFORE INSERT OR UPDATE OR DELETE ON kg_entities" in sql
    assert "BEFORE INSERT OR UPDATE OR DELETE ON kg_aliases" in sql
    assert "BEFORE INSERT OR UPDATE OR DELETE ON kg_edges" in sql


def test_child_insert_triggers_allow_only_loading_projection_rows(
    repository: GraphRepository, connection: ScriptedConnection
) -> None:
    sql = ROOT_MIGRATION.read_text(encoding="utf-8")
    assert "IF TG_OP = 'INSERT'" in sql
    assert "FROM kg_projections" in sql
    assert "status = 'loading'" in sql
    assert "graph records may be inserted only while the projection is loading" in sql
    repository.ensure_schema()
    status_sql = connection.calls[0].sql
    assert "(database_trigger.tgtype & 4) = 4" in status_sql
    assert "(database_trigger.tgtype & 8) = 8" in status_sql
    assert "(database_trigger.tgtype & 16) = 16" in status_sql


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


def test_activation_orders_timeout_advisory_and_exact_locks(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-order")
    connection.calls.clear()
    repository.load_and_activate_projection(projection, "run-order")
    assert [call.operation for call in connection.calls[:5]] == [
        "set_timeout",
        "advisory_lock",
        "lock_parent",
        "lock_projection",
        "lock_movies",
    ]
    assert connection.calls[0].params == ()
    assert "'600000ms'" in connection.calls[0].sql
    assert connection.calls[1].params == ("v1.2-kg1",)
    assert connection.calls[2].params == ("v1.2-demo",)
    assert connection.calls[3].params == ("v1.2-kg1", "v1.2-demo")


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


def test_active_projection_conflict_is_rejected_without_mutation(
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
    assert ("v1.2-demo", "run-conflict") not in connection.run_statuses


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


def test_counter_mismatch_rejects_activation(
    connection: ScriptedConnection,
    authority_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    counts = copy.deepcopy(projection.manifest["expected_counts"])
    assert isinstance(counts, dict)
    assert isinstance(counts["entities"], dict)
    counts["entities"]["total"] += 1
    manifest = {**projection.manifest, "expected_counts": counts}
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"
    projection.manifest_path.write_bytes(manifest_bytes)
    authority_path.write_bytes(manifest_bytes)
    drifted = replace(projection, manifest=manifest, manifest_bytes=manifest_bytes)
    repository = GraphRepository(connection, authority_path=authority_path)
    repository.begin_projection(drifted, "run-count")
    with pytest.raises(GraphValidationError, match="expected counts"):
        repository.load_and_activate_projection(drifted, "run-count")


def test_readiness_requires_exact_id_digest_parent_status_and_counts(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    expected = _begin_and_load(repository, projection)
    assert repository.assert_projection_ready("v1.2-kg1", SHA_D, "v1.2-demo") == expected
    for args in [
        ("v1.2-kg2", SHA_D, "v1.2-demo"),
        ("v1.2-kg1", SHA_A, "v1.2-demo"),
        ("v1.2-kg1", SHA_D, "v1.2-other"),
    ]:
        with pytest.raises(GraphNotReadyError):
            repository.assert_projection_ready(*args)
    connection.parent_status = "failed"
    with pytest.raises(GraphNotReadyError):
        repository.assert_projection_ready("v1.2-kg1", SHA_D, "v1.2-demo")
    connection.parent_status = "active"
    assert connection.projection_row is not None
    row = connection.projection_row
    connection.projection_row = (*row[:12], {"entities": {"total": 0}}, row[13])
    with pytest.raises(GraphNotReadyError, match="counts"):
        repository.assert_projection_ready("v1.2-kg1", SHA_D, "v1.2-demo")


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


def test_finish_projection_run_persists_only_aggregate_graph_count(
    repository: GraphRepository,
    connection: ScriptedConnection,
    projection: VerifiedGraphProjection,
) -> None:
    repository.begin_projection(projection, "run-finish")
    repository.finish_projection_run(
        "run-finish",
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
    call = next(item for item in connection.calls if item.operation == "finish_run")
    assert call.params == (15, "v1.2-demo", "run-finish")


def test_direct_and_pool_paths_each_own_one_transactional_checkout(
    connection: ScriptedConnection,
    authority_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    direct = GraphRepository(connection, authority_path=authority_path)
    _begin_and_load(direct, projection)
    before_transactions = connection.transactions
    direct.assert_projection_ready("v1.2-kg1", SHA_D, "v1.2-demo")
    assert connection.transactions == before_transactions + 1

    pooled_connection = copy.deepcopy(connection)
    pool = ScriptedPool(pooled_connection)
    pooled = GraphRepository.from_pool(pool, authority_path=authority_path)
    pooled.assert_projection_ready("v1.2-kg1", SHA_D, "v1.2-demo")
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
