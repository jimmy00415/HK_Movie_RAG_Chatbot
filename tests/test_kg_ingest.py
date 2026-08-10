"""Verified graph projection source and orchestration contracts."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import subprocess
import sys
import traceback
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hk_movie_rag.kg_bundle import (
    VerifiedGraphProjection,
    build_graph_projection,
    verify_graph_projection,
)
from hk_movie_rag.kg_canonical import canonical_json_bytes, sha256_hex
from hk_movie_rag.kg_db import (
    GraphConflictError,
    GraphProjectionState,
    GraphProjectionStats,
)
from hk_movie_rag.kg_ingest import (
    GraphIngestionError,
    GraphIngestionSummary,
    graph_error_code,
    ingest_graph_projection,
    load_packaged_graph_authority,
    verified_graph_projection_source,
)
from hk_movie_rag.kg_projection import MOVIE_FIELDS

ROOT = Path(__file__).resolve().parents[1]
NORMALIZATION_POLICY = ROOT / "src" / "hk_movie_rag" / "policies" / "kg_normalization_v1.json"
RECOMMENDATION_POLICY = ROOT / "src" / "hk_movie_rag" / "policies" / "kg_recommendation_v1.json"
MANIFEST_OBJECT = "graph/v1.2-kg1/kg_projection_manifest.json"
ARTIFACT_NAMES = ("kg_aliases.jsonl", "kg_edges.jsonl", "kg_entities.jsonl")
SHA_A = "a" * 64


def _movie() -> dict[str, str]:
    return {
        "movie_id": "tiny-001",
        "chinese_title": "醉拳",
        "english_title": "Drunken Master",
        "release_date": "1978-10-05",
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "吳思遠、蕭龍",
        "cast": "成龍、袁小田",
        "genre": "動作、喜劇",
        "runtime_minutes": "111",
        "production_company": "思遠影業公司",
        "data_source": "governed fixture",
    }


@pytest.fixture(scope="module")
def projection(tmp_path_factory: pytest.TempPathFactory) -> VerifiedGraphProjection:
    root = tmp_path_factory.mktemp("kg-ingest")
    source_root = root / "source"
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
    rag_config = root / "rag_demo.yaml"
    rag_config.write_text(
        'schema_version: "1.1"\n'
        "rag_release_id: v1.2-demo\n"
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
        root / "bundle",
    )
    return verify_graph_projection(result.manifest_path)


@pytest.fixture
def authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
) -> Path:
    path = tmp_path / "kg_projection_v1_2_kg1.json"
    path.write_bytes(projection.manifest_bytes)
    monkeypatch.setattr("hk_movie_rag.kg_ingest.PACKAGED_GRAPH_AUTHORITY", path)
    return path


@dataclass
class FakeBlob:
    name: str
    content: bytes
    destinations: list[Path]
    generation: int | None = 7
    size: int | None = None
    fail_download: bool = False
    reloads: int = 0
    preconditions: list[int] = field(default_factory=list)

    def reload(self) -> None:
        self.reloads += 1
        if self.size is None:
            self.size = len(self.content)

    def download_to_filename(self, filename: str, *, if_generation_match: int) -> None:
        self.preconditions.append(if_generation_match)
        destination = Path(filename)
        self.destinations.append(destination)
        if self.fail_download:
            raise RuntimeError("precondition failed for gs://secret/object?token=raw")
        destination.write_bytes(self.content)


@dataclass
class FakeStorage:
    objects: Mapping[str, bytes]
    bucket_name: str = "release-bucket"
    requested: list[str] = field(default_factory=list)
    destinations: list[Path] = field(default_factory=list)
    blob_overrides: dict[str, FakeBlob] = field(default_factory=dict)
    project: str | None = None

    def bucket(self, name: str) -> FakeBucket:
        assert name == self.bucket_name
        return FakeBucket(self)


@dataclass
class FakeBucket:
    storage: FakeStorage

    def blob(self, name: str) -> FakeBlob:
        self.storage.requested.append(name)
        if name in self.storage.blob_overrides:
            return self.storage.blob_overrides[name]
        blob = FakeBlob(name, self.storage.objects[name], self.storage.destinations)
        self.storage.blob_overrides[name] = blob
        return blob


def _remote_objects(projection: VerifiedGraphProjection) -> dict[str, bytes]:
    root = projection.manifest_path.parent
    return {
        MANIFEST_OBJECT: projection.manifest_bytes,
        **{f"graph/v1.2-kg1/{name}": (root / name).read_bytes() for name in ARTIFACT_NAMES},
    }


def _set_release_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_RELEASE_BUCKET", "release-bucket")


def _rebound_authority_bytes(
    projection: VerifiedGraphProjection, updates: Mapping[str, object]
) -> bytes:
    manifest = copy.deepcopy(dict(projection.manifest))
    manifest.update(updates)
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    manifest["projection_digest"] = sha256_hex(
        "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
    )
    return canonical_json_bytes(manifest) + b"\n"


def _rendered_exception(raised: pytest.ExceptionInfo[BaseException]) -> str:
    return "".join(traceback.format_exception(raised.type, raised.value, raised.tb))


def test_local_source_is_authority_verified_and_independent_of_bucket_env(
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    monkeypatch.delenv("RAG_RELEASE_BUCKET", raising=False)

    with verified_graph_projection_source(
        projection.manifest_path, project_id="motionexpaiweb"
    ) as verified:
        assert verified.projection_id == projection.projection_id
        assert verified.projection_digest == projection.projection_digest
        assert verified.manifest_path == projection.manifest_path


@pytest.mark.parametrize("damage", ["projection_id", "projection_digest"])
def test_packaged_authority_rejects_identity_or_aggregate_digest_drift(
    damage: str,
    tmp_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    manifest = copy.deepcopy(dict(projection.manifest))
    manifest[damage] = "other" if damage == "projection_id" else "0" * 64
    path = tmp_path / "authority.json"
    path.write_bytes(canonical_json_bytes(manifest) + b"\n")

    with pytest.raises(GraphIngestionError):
        load_packaged_graph_authority(path)


@pytest.mark.parametrize(
    "updates",
    [
        {"schema_version": "9.9"},
        {"unexpected_authority_field": True},
    ],
)
def test_packaged_authority_rejects_schema_drift_even_with_rebound_digest(
    updates: Mapping[str, object],
    tmp_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    path = tmp_path / "authority.json"
    path.write_bytes(_rebound_authority_bytes(projection, updates))

    with pytest.raises(GraphIngestionError):
        load_packaged_graph_authority(path)


@pytest.mark.parametrize(
    "field",
    ["normalization_policy_sha256", "recommendation_policy_sha256"],
)
def test_packaged_authority_rejects_packaged_policy_hash_drift(
    field: str,
    tmp_path: Path,
    projection: VerifiedGraphProjection,
) -> None:
    path = tmp_path / "authority.json"
    path.write_bytes(_rebound_authority_bytes(projection, {field: "0" * 64}))

    with pytest.raises(GraphIngestionError):
        load_packaged_graph_authority(path)


@pytest.mark.parametrize(
    "loader_name",
    ["load_graph_normalization_policy_bytes", "load_graph_recommendation_policy_bytes"],
)
def test_packaged_authority_requires_packaged_policy_semantic_validation(
    loader_name: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
) -> None:
    import hk_movie_rag.kg_ingest as module

    def reject_semantics(raw: bytes) -> None:
        assert raw
        raise ValueError("C:\\secret\\invalid-policy.json")

    monkeypatch.setattr(module, loader_name, reject_semantics, raising=False)

    with pytest.raises(GraphIngestionError) as raised:
        load_packaged_graph_authority(projection.manifest_path)

    assert "secret" not in _rendered_exception(raised)


def test_local_source_rejects_authority_drift_missing_artifact_and_symlink_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    authority.write_bytes(
        projection.manifest_bytes.replace(b'"schema_version":"1.0"', b'"schema_version":"9.9"')
    )
    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(projection.manifest_path, project_id="motionexpaiweb"),
    ):
        pass

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name in (*ARTIFACT_NAMES, "kg_projection_manifest.json"):
        source = projection.manifest_path.parent / name
        (bundle / name).write_bytes(source.read_bytes())
    authority.write_bytes(projection.manifest_bytes)
    (bundle / "kg_edges.jsonl").unlink()
    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            bundle / "kg_projection_manifest.json", project_id="motionexpaiweb"
        ),
    ):
        pass

    try:
        (bundle / "kg_edges.jsonl").symlink_to(projection.edges_path)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("Windows symlink privilege is unavailable")
    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            bundle / "kg_projection_manifest.json", project_id="motionexpaiweb"
        ),
    ):
        pass


def test_remote_source_uses_exact_manifest_then_declared_order_and_cleans_temp(
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    storage = FakeStorage(_remote_objects(projection))

    with verified_graph_projection_source(
        "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
        project_id="motionexpaiweb",
        storage_client=storage,
    ) as verified:
        assert verified.projection_digest == projection.projection_digest
        temporary_root = verified.manifest_path.parent
        assert temporary_root.is_dir()

    assert storage.requested == [
        MANIFEST_OBJECT,
        "graph/v1.2-kg1/kg_aliases.jsonl",
        "graph/v1.2-kg1/kg_edges.jsonl",
        "graph/v1.2-kg1/kg_entities.jsonl",
    ]
    assert all(blob.reloads == 1 for blob in storage.blob_overrides.values())
    assert all(blob.preconditions == [7] for blob in storage.blob_overrides.values())
    assert not temporary_root.exists()
    assert all(not path.exists() for path in storage.destinations)


@pytest.mark.parametrize(
    "source",
    [
        "gs://wrong/graph/v1.2-kg1/kg_projection_manifest.json",
        "gs://release-bucket/graph/v1.2-kg2/kg_projection_manifest.json",
        "gs://release-bucket/graph/v1.2-kg1/other.json",
        "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json?generation=7",
        "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json#fragment",
        "gs://user@release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
        "gs://release-bucket:443/graph/v1.2-kg1/kg_projection_manifest.json",
        "gs://release-bucket/graph/%2e%2e/v1.2-kg1/kg_projection_manifest.json",
        "gs://release-bucket/graph/v1.2-kg1%2fkg_projection_manifest.json",
        "gs://release-bucket/graph/v1.2-kg1%5ckg_projection_manifest.json",
        "gs://release-bucket/graph//v1.2-kg1/kg_projection_manifest.json",
        "gs://release-bucket/graph\\v1.2-kg1\\kg_projection_manifest.json",
        "GS://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
        "gs:///graph/v1.2-kg1/kg_projection_manifest.json",
    ],
)
def test_remote_source_rejects_every_noncanonical_uri_before_storage(
    source: str,
    monkeypatch: pytest.MonkeyPatch,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    storage = FakeStorage({})

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            source, project_id="motionexpaiweb", storage_client=storage
        ),
    ):
        pass

    assert storage.requested == []


@pytest.mark.parametrize(
    "configured_bucket",
    [
        "user@release-bucket",
        "release-bucket:443",
        "release-bucket?query",
        "release-bucket#fragment",
        "release%2Fbucket",
        "release/bucket",
        "release\\bucket",
        "release-bucket/",
        "release-bucket//",
        "/release-bucket",
        "release-bucket\\",
        "release..bucket",
        "release-bucket-",
    ],
)
def test_remote_source_rejects_noncanonical_configured_bucket_before_storage(
    configured_bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    authority: Path,
) -> None:
    calls: list[str] = []

    class RecordingStorage:
        def bucket(self, name: str) -> FakeBucket:
            calls.append(name)
            raise RuntimeError("storage must not be reached")

    monkeypatch.setenv("RAG_RELEASE_BUCKET", configured_bucket)
    source = f"gs://{configured_bucket}/{MANIFEST_OBJECT}"

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            source, project_id="motionexpaiweb", storage_client=RecordingStorage()
        ),
    ):
        pass

    assert calls == []


@pytest.mark.parametrize(
    "configured_bucket",
    [
        "release-bucket",
        "release--bucket",
        "motionexpaiweb-880586285913-hk-movie-rag-release",
    ],
)
def test_remote_source_preserves_canonical_configured_buckets(
    configured_bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    monkeypatch.setenv("RAG_RELEASE_BUCKET", configured_bucket)
    storage = FakeStorage(_remote_objects(projection), bucket_name=configured_bucket)

    with verified_graph_projection_source(
        f"gs://{configured_bucket}/{MANIFEST_OBJECT}",
        project_id="motionexpaiweb",
        storage_client=storage,
    ) as verified:
        assert verified.projection_digest == projection.projection_digest


def test_remote_source_requires_configured_bucket_but_local_does_not(
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    monkeypatch.delenv("RAG_RELEASE_BUCKET", raising=False)
    storage = FakeStorage(_remote_objects(projection))

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass
    assert storage.requested == []


def test_remote_storage_client_failure_is_bounded_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)

    class FailingStorage:
        def bucket(self, name: str) -> FakeBucket:
            del name
            raise RuntimeError("gs://secret-bucket/object?credential=raw")

    with (
        pytest.raises(GraphIngestionError) as raised,
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=FailingStorage(),
        ),
    ):
        pass

    assert str(raised.value) == "remote graph storage is unavailable"
    assert "secret" not in str(raised.value)
    assert "credential=raw" not in _rendered_exception(raised)
    assert raised.value.__cause__ is None


def test_remote_manifest_authority_is_compared_before_artifacts(
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    objects = _remote_objects(projection)
    objects[MANIFEST_OBJECT] = objects[MANIFEST_OBJECT].replace(
        b'"rag_release_id":"v1.2-demo"', b'"rag_release_id":"secret-x"'
    )
    storage = FakeStorage(objects)

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    assert storage.requested == [MANIFEST_OBJECT]
    assert all(not path.exists() for path in storage.destinations)


@pytest.mark.parametrize("unsafe_path", ["../secret", "kg_entities.jsonl/extra", "extra.jsonl"])
def test_remote_manifest_rejects_unsafe_or_extra_artifact_before_download(
    unsafe_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    manifest = copy.deepcopy(dict(projection.manifest))
    artifacts = copy.deepcopy(manifest["artifacts"])
    assert isinstance(artifacts, list)
    assert isinstance(artifacts[0], dict)
    artifacts[0]["path"] = unsafe_path
    manifest["artifacts"] = artifacts
    mutated = canonical_json_bytes(manifest) + b"\n"
    authority.write_bytes(mutated)
    objects = _remote_objects(projection)
    objects[MANIFEST_OBJECT] = mutated
    storage = FakeStorage(objects)

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    assert all(name == MANIFEST_OBJECT for name in storage.requested)


@pytest.mark.parametrize("metadata_change", ["missing_generation", "wrong_size", "precondition"])
def test_remote_source_rejects_metadata_and_generation_drift_and_cleans_temp(
    metadata_change: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    storage = FakeStorage(_remote_objects(projection))
    blob = FakeBlob(MANIFEST_OBJECT, projection.manifest_bytes, storage.destinations)
    if metadata_change == "missing_generation":
        blob.generation = None
    elif metadata_change == "wrong_size":
        blob.size = len(projection.manifest_bytes) + 1
    else:
        blob.fail_download = True
    storage.blob_overrides[MANIFEST_OBJECT] = blob

    with (
        pytest.raises(GraphIngestionError) as raised,
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    assert "gs://" not in str(raised.value)
    assert all(not path.exists() for path in storage.destinations)


def _rebound_remote(
    projection: VerifiedGraphProjection,
    *,
    artifact_name: str | None = None,
    artifact_bytes: bytes | None = None,
    manifest_mutator: Any | None = None,
) -> tuple[bytes, dict[str, bytes]]:
    manifest = copy.deepcopy(dict(projection.manifest))
    objects = _remote_objects(projection)
    if artifact_name is not None and artifact_bytes is not None:
        objects[f"graph/v1.2-kg1/{artifact_name}"] = artifact_bytes
        artifacts = manifest["artifacts"]
        assert isinstance(artifacts, list)
        binding = next(
            item
            for item in artifacts
            if isinstance(item, dict) and item.get("path") == artifact_name
        )
        binding["sha256"] = hashlib.sha256(artifact_bytes).hexdigest()
        binding["size_bytes"] = len(artifact_bytes)
        binding["row_count"] = len(artifact_bytes.splitlines())
    if manifest_mutator is not None:
        manifest_mutator(manifest)
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    manifest["projection_digest"] = sha256_hex(
        "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
    )
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"
    objects[MANIFEST_OBJECT] = manifest_bytes
    return manifest_bytes, objects


@pytest.mark.parametrize("artifact_name", ARTIFACT_NAMES)
def test_each_remote_artifact_rejects_metadata_size_before_download(
    artifact_name: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    _set_release_bucket(monkeypatch)
    objects = _remote_objects(projection)
    storage = FakeStorage(objects)
    object_name = f"graph/v1.2-kg1/{artifact_name}"
    blob = FakeBlob(
        object_name,
        objects[object_name],
        storage.destinations,
        size=len(objects[object_name]) + 1,
    )
    storage.blob_overrides[object_name] = blob

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    expected_order = [MANIFEST_OBJECT, *(f"graph/v1.2-kg1/{name}" for name in ARTIFACT_NAMES)]
    assert storage.requested == expected_order[: expected_order.index(object_name) + 1]
    assert blob.preconditions == []
    assert all(not path.exists() for path in storage.destinations)


@pytest.mark.parametrize("artifact_name", ARTIFACT_NAMES)
def test_each_remote_artifact_rejects_content_hash_before_final_verification(
    artifact_name: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    import hk_movie_rag.kg_ingest as module

    _set_release_bucket(monkeypatch)
    objects = _remote_objects(projection)
    object_name = f"graph/v1.2-kg1/{artifact_name}"
    original = objects[object_name]
    objects[object_name] = b"X" + original[1:]
    storage = FakeStorage(objects)
    verifier_calls = 0

    def forbidden_verifier(*args: object, **kwargs: object) -> VerifiedGraphProjection:
        nonlocal verifier_calls
        del args, kwargs
        verifier_calls += 1
        raise AssertionError("final verifier must not run after a hash failure")

    monkeypatch.setattr(module, "verify_graph_projection", forbidden_verifier)

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    target_blob = storage.blob_overrides[object_name]
    assert target_blob.preconditions == [7]
    assert verifier_calls == 0
    assert all(not path.exists() for path in storage.destinations)


@pytest.mark.parametrize("artifact_name", ARTIFACT_NAMES)
@pytest.mark.parametrize("damage", ["row_count", "counts", "order", "field"])
def test_each_remote_artifact_reaches_final_verifier_for_governed_damage(
    artifact_name: str,
    damage: str,
    monkeypatch: pytest.MonkeyPatch,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    import hk_movie_rag.kg_ingest as module

    _set_release_bucket(monkeypatch)
    section_name = {
        "kg_aliases.jsonl": "aliases",
        "kg_edges.jsonl": "edges",
        "kg_entities.jsonl": "entities",
    }[artifact_name]

    if damage in {"row_count", "counts"}:

        def mutate_manifest(manifest: dict[str, object]) -> None:
            counts = manifest["expected_counts"]
            artifacts = manifest["artifacts"]
            assert isinstance(counts, dict) and isinstance(artifacts, list)
            section = counts[section_name]
            binding = next(
                item
                for item in artifacts
                if isinstance(item, dict) and item.get("path") == artifact_name
            )
            assert isinstance(section, dict)
            detail_keys = [key for key in section if key != "total"]
            if damage == "row_count":
                detail = detail_keys[0]
                section[detail] = int(section[detail]) + 1
                section["total"] = int(section["total"]) + 1
                binding["row_count"] = int(binding["row_count"]) + 1
            else:
                donor = next(key for key in detail_keys if int(section[key]) > 0)
                recipient = next(key for key in detail_keys if key != donor)
                section[donor] = int(section[donor]) - 1
                section[recipient] = int(section[recipient]) + 1

        manifest_bytes, objects = _rebound_remote(projection, manifest_mutator=mutate_manifest)
    else:
        original = (projection.manifest_path.parent / artifact_name).read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        if damage == "order":
            records.reverse()
        else:
            identity_field = {
                "kg_aliases.jsonl": "alias_id",
                "kg_edges.jsonl": "edge_id",
                "kg_entities.jsonl": "entity_id",
            }[artifact_name]
            records[0].pop(identity_field)
        damaged_bytes = b"".join(canonical_json_bytes(record) + b"\n" for record in records)
        manifest_bytes, objects = _rebound_remote(
            projection, artifact_name=artifact_name, artifact_bytes=damaged_bytes
        )

    authority.write_bytes(manifest_bytes)
    storage = FakeStorage(objects)
    verifier_calls: list[Path] = []

    def recording_verifier(
        manifest_path: Path, *, expected_authority_path: Path
    ) -> VerifiedGraphProjection:
        verifier_calls.append(manifest_path)
        return verify_graph_projection(
            manifest_path, expected_authority_path=expected_authority_path
        )

    monkeypatch.setattr(module, "verify_graph_projection", recording_verifier)

    with (
        pytest.raises(GraphIngestionError),
        verified_graph_projection_source(
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            project_id="motionexpaiweb",
            storage_client=storage,
        ),
    ):
        pass

    assert len(verifier_calls) == 1
    assert storage.requested == [
        MANIFEST_OBJECT,
        *(f"graph/v1.2-kg1/{name}" for name in ARTIFACT_NAMES),
    ]
    assert all(not path.exists() for path in storage.destinations)


@dataclass
class FakeRepository:
    projection: VerifiedGraphProjection
    load_failure: Exception | None = None
    begin_failure: Exception | None = None
    fail_failure: Exception | None = None
    returned_state: GraphProjectionState | None = None
    calls: list[str] = field(default_factory=list)
    failure_codes: list[str] = field(default_factory=list)

    def ensure_schema(self) -> None:
        self.calls.append("ensure_schema")

    def begin_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState:
        self.calls.append("begin_projection")
        if self.begin_failure is not None:
            raise self.begin_failure
        return _active_state(projection, status="loading")

    def load_and_activate_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState:
        self.calls.append("load_and_activate_projection")
        if self.load_failure is not None:
            raise self.load_failure
        return self.returned_state or _active_state(projection)

    def finish_projection_run(self, run_id: str, stats: GraphProjectionStats) -> None:
        self.calls.append("finish_projection_run")

    def fail_projection_ingestion(
        self,
        projection_id: str,
        rag_release_id: str,
        run_id: str,
        error_code: str,
    ) -> None:
        self.calls.append("fail_projection_ingestion")
        self.failure_codes.append(error_code)
        if self.fail_failure is not None:
            raise self.fail_failure


def _active_state(
    projection: VerifiedGraphProjection, *, status: str = "active"
) -> GraphProjectionState:
    counts = projection.manifest["expected_counts"]
    assert isinstance(counts, Mapping)
    return GraphProjectionState(
        projection.projection_id,
        projection.rag_release_id,
        projection.projection_digest,
        status,
        counts,
        counts if status == "active" else None,
    )


def test_first_load_order_and_summary_are_exact_and_deeply_frozen(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(projection)

    summary = ingest_graph_projection(
        projection, repository, packaged_authority=authority, run_id="run-1"
    )

    assert repository.calls == [
        "ensure_schema",
        "begin_projection",
        "load_and_activate_projection",
        "finish_projection_run",
    ]
    assert summary.to_dict() == {
        "active": True,
        "alias_count": projection.alias_count,
        "edge_count": projection.edge_count,
        "entity_count": projection.entity_count,
        "predicate_counts": {"ACTED_IN": 2, "DIRECTED_BY": 1, "HAS_GENRE": 2, "WRITTEN_BY": 2},
        "projection_digest": projection.projection_digest,
        "projection_id": projection.projection_id,
        "rag_release_id": projection.rag_release_id,
        "run_id": "run-1",
    }
    with pytest.raises(TypeError):
        summary.predicate_counts["ACTED_IN"] = 0  # type: ignore[index]


def test_summary_rejects_incomplete_or_inconsistent_count_shape(
    projection: VerifiedGraphProjection,
) -> None:
    with pytest.raises(GraphIngestionError):
        GraphIngestionSummary(
            projection.projection_id,
            projection.projection_digest,
            projection.rag_release_id,
            "run-1",
            True,
            1,
            1,
            1,
            {"ACTED_IN": 1},
        )


def test_supplied_projection_binding_mismatch_rejected_before_database(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(projection)
    mismatched = replace(projection, projection_id="other")

    with pytest.raises(GraphIngestionError):
        ingest_graph_projection(
            mismatched, repository, packaged_authority=authority, run_id="run-1"
        )

    assert repository.calls == []


def test_missing_supplied_artifact_binding_is_controlled_before_database(
    tmp_path: Path,
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(projection)
    missing = replace(projection, entities_path=tmp_path / "secret-missing-entities.jsonl")

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(missing, repository, packaged_authority=authority, run_id="run-1")

    assert str(raised.value) == "supplied graph projection binding is inconsistent"
    assert "secret-missing" not in str(raised.value)
    assert repository.calls == []


def test_arbitrary_supplied_binding_exception_is_controlled_without_path_traceback(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    class ExplodingPath:
        def resolve(self, *, strict: bool) -> Path:
            assert strict is True
            raise RuntimeError("C:\\secret\\binding\\kg_entities.jsonl")

    repository = FakeRepository(projection)
    forged = replace(projection, entities_path=ExplodingPath())  # type: ignore[arg-type]

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(forged, repository, packaged_authority=authority, run_id="run-1")

    rendered = _rendered_exception(raised)
    assert str(raised.value) == "supplied graph projection binding is inconsistent"
    assert "secret" not in rendered
    assert "kg_entities.jsonl" not in rendered
    assert raised.value.__cause__ is None
    assert repository.calls == []


def test_active_identical_replay_still_uses_full_load_and_receipt_confirmation(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(projection, returned_state=_active_state(projection))

    result = ingest_graph_projection(
        projection, repository, packaged_authority=authority, run_id="replay-1"
    )

    assert result.active is True
    assert repository.calls[-2:] == ["load_and_activate_projection", "finish_projection_run"]


def test_load_failure_is_recorded_once_with_bounded_code_and_primary_error_is_redacted(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(
        projection,
        load_failure=RuntimeError(
            "postgresql://user:password@host/db gs://bucket/secret C:\\secret\\credential.json"
        ),
    )

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(
            projection, repository, packaged_authority=authority, run_id="run-1"
        )

    assert repository.calls == [
        "ensure_schema",
        "begin_projection",
        "load_and_activate_projection",
        "fail_projection_ingestion",
    ]
    assert repository.failure_codes == ["UNEXPECTED_RUNTIME_ERROR"]
    assert str(raised.value) == "graph projection ingestion failed"
    rendered = _rendered_exception(raised)
    assert "postgresql://" not in rendered
    assert "password" not in rendered
    assert "credential.json" not in rendered
    assert raised.value.__cause__ is None


def test_begin_conflict_is_preserved_without_double_failure(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    repository = FakeRepository(
        projection, begin_failure=GraphConflictError("active metadata conflict")
    )

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(
            projection, repository, packaged_authority=authority, run_id="run-1"
        )

    assert str(raised.value) == "graph projection ingestion could not begin"
    assert "active metadata conflict" not in _rendered_exception(raised)
    assert raised.value.__cause__ is None
    assert repository.calls == ["ensure_schema", "begin_projection"]


def test_failure_recording_error_does_not_replace_controlled_primary_failure(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    primary = RuntimeError("postgresql://user:password@host/db")
    recording_error_type = type("UNBOUNDED_SECRET_" * 32, (RuntimeError,), {})
    repository = FakeRepository(
        projection,
        load_failure=primary,
        fail_failure=recording_error_type("C:\\secret\\recording.json"),
    )

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(
            projection, repository, packaged_authority=authority, run_id="run-1"
        )

    assert str(raised.value) == "graph projection ingestion failed"
    assert raised.value.__cause__ is None
    assert "password" not in _rendered_exception(raised)
    assert getattr(primary, "__notes__", []) == [
        "graph ingestion failure recording was unavailable"
    ]


def test_unexpected_active_state_validation_failure_is_bounded_and_redacted(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    class ExplodingState:
        @property
        def projection_id(self) -> str:
            raise RuntimeError("postgresql://user:password@host/db C:\\secret\\state.json")

    repository = FakeRepository(
        projection,
        returned_state=ExplodingState(),  # type: ignore[arg-type]
    )

    with pytest.raises(GraphIngestionError) as raised:
        ingest_graph_projection(
            projection, repository, packaged_authority=authority, run_id="run-1"
        )

    rendered = _rendered_exception(raised)
    assert str(raised.value) == "graph projection activation validation failed"
    assert "postgresql://" not in rendered
    assert "password" not in rendered
    assert "state.json" not in rendered
    assert raised.value.__cause__ is None
    assert repository.calls == [
        "ensure_schema",
        "begin_projection",
        "load_and_activate_projection",
    ]


def test_summary_does_not_reread_repository_identity_after_validation(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    counts = projection.manifest["expected_counts"]
    assert isinstance(counts, Mapping)

    class OneShotIdentityState:
        status = "active"
        expected_counts = counts
        actual_counts = counts

        def __init__(self) -> None:
            self.reads: dict[str, int] = {}

        def _once(self, name: str, value: str) -> str:
            self.reads[name] = self.reads.get(name, 0) + 1
            if self.reads[name] != 1:
                raise RuntimeError("postgresql://user:password@host/db")
            return value

        @property
        def projection_id(self) -> str:
            return self._once("projection_id", projection.projection_id)

        @property
        def projection_digest(self) -> str:
            return self._once("projection_digest", projection.projection_digest)

        @property
        def rag_release_id(self) -> str:
            return self._once("rag_release_id", projection.rag_release_id)

    state = OneShotIdentityState()
    repository = FakeRepository(
        projection,
        returned_state=state,  # type: ignore[arg-type]
    )

    summary = ingest_graph_projection(
        projection, repository, packaged_authority=authority, run_id="run-1"
    )

    assert summary.projection_id == projection.projection_id
    assert summary.projection_digest == projection.projection_digest
    assert summary.rag_release_id == projection.rag_release_id
    assert state.reads == {
        "projection_id": 1,
        "projection_digest": 1,
        "rag_release_id": 1,
    }


def test_activation_validation_reads_each_returned_count_document_once(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    counts = projection.manifest["expected_counts"]
    assert isinstance(counts, Mapping)
    governed_counts: Mapping[str, object] = counts

    class OneShotCountState:
        projection_id = projection.projection_id
        projection_digest = projection.projection_digest
        rag_release_id = projection.rag_release_id
        status = "active"

        def __init__(self) -> None:
            self.reads = {"actual_counts": 0, "expected_counts": 0}

        def _once(self, name: str) -> Mapping[str, object]:
            self.reads[name] += 1
            if self.reads[name] != 1:
                raise RuntimeError("postgresql://user:password@host/db")
            return governed_counts

        @property
        def expected_counts(self) -> Mapping[str, object]:
            return self._once("expected_counts")

        @property
        def actual_counts(self) -> Mapping[str, object]:
            return self._once("actual_counts")

    state = OneShotCountState()
    repository = FakeRepository(
        projection,
        returned_state=state,  # type: ignore[arg-type]
    )

    summary = ingest_graph_projection(
        projection, repository, packaged_authority=authority, run_id="run-1"
    )

    assert summary.predicate_counts == {
        "ACTED_IN": 2,
        "DIRECTED_BY": 1,
        "HAS_GENRE": 2,
        "WRITTEN_BY": 2,
    }
    assert state.reads == {"actual_counts": 1, "expected_counts": 1}
    assert repository.calls[-1] == "finish_projection_run"


def test_activation_summary_uses_the_same_count_snapshot_that_was_validated(
    projection: VerifiedGraphProjection,
    authority: Path,
) -> None:
    counts = projection.manifest["expected_counts"]
    assert isinstance(counts, Mapping)
    governed_counts: Mapping[str, object] = counts
    changed_counts = copy.deepcopy(dict(governed_counts))
    changed_edges = changed_counts["edges"]
    assert isinstance(changed_edges, dict)
    changed_edges["ACTED_IN"] = int(changed_edges["ACTED_IN"]) - 1
    changed_edges["DIRECTED_BY"] = int(changed_edges["DIRECTED_BY"]) + 1

    class ChangingCountState:
        projection_id = projection.projection_id
        projection_digest = projection.projection_digest
        rag_release_id = projection.rag_release_id
        status = "active"
        expected_counts = governed_counts

        def __init__(self) -> None:
            self.actual_count_reads = 0

        @property
        def actual_counts(self) -> Mapping[str, object]:
            self.actual_count_reads += 1
            if self.actual_count_reads <= 2:
                return governed_counts
            return changed_counts

    state = ChangingCountState()
    repository = FakeRepository(
        projection,
        returned_state=state,  # type: ignore[arg-type]
    )

    summary = ingest_graph_projection(
        projection, repository, packaged_authority=authority, run_id="run-1"
    )

    assert summary.predicate_counts == {
        "ACTED_IN": 2,
        "DIRECTED_BY": 1,
        "HAS_GENRE": 2,
        "WRITTEN_BY": 2,
    }
    assert state.actual_count_reads == 1
    assert repository.calls[-1] == "finish_projection_run"


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (GraphConflictError("raw"), "GRAPH_CONFLICT"),
        (ValueError("raw"), "GRAPH_VALIDATION_FAILED"),
        (OSError("raw"), "GRAPH_SOURCE_UNAVAILABLE"),
        (RuntimeError("raw"), "UNEXPECTED_RUNTIME_ERROR"),
    ],
)
def test_graph_error_code_is_bounded_and_never_uses_exception_text(
    exc: Exception, expected: str
) -> None:
    assert graph_error_code(exc) == expected
    assert len(graph_error_code(exc)) <= 64


def test_ingestion_module_has_no_vertex_dependency() -> None:
    import hk_movie_rag.kg_ingest as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    vertex_nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call))
        and "vertex" in ast.unparse(node).lower()
    ]
    assert vertex_nodes == []


def test_importing_cli_does_not_import_vertex_runtime() -> None:
    script = (
        "import sys\n"
        "from hk_movie_rag import cli\n"
        "del cli\n"
        "raise SystemExit(int('hk_movie_rag.vertex_clients' in sys.modules))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_graph_repository_context_uses_settings_connection_repository_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hk_movie_rag import cli

    events: list[object] = []
    settings = object()
    repository = object()

    class FakeConnection:
        closed = False

        def close(self) -> None:
            self.closed = True
            events.append("close")

    connection = FakeConnection()

    def fake_from_env(cls: type[object]) -> object:
        del cls
        events.append("from_env")
        return settings

    def fake_connect(observed_settings: object) -> FakeConnection:
        events.append(("connect_db", observed_settings))
        return connection

    def fake_repository(observed_connection: object) -> object:
        events.append(("GraphRepository", observed_connection))
        return repository

    monkeypatch.setattr(cli.DatabaseSettings, "from_env", classmethod(fake_from_env))
    monkeypatch.setattr(cli, "connect_db", fake_connect)
    monkeypatch.setattr(cli, "GraphRepository", fake_repository)

    with cli._graph_repository_from_env() as yielded:
        assert yielded is repository
        assert connection.closed is False
        events.append("yield")

    assert connection.closed is True
    assert events == [
        "from_env",
        ("connect_db", settings),
        ("GraphRepository", connection),
        "yield",
        "close",
    ]


def test_cli_exact_argv_authority_validation_repository_path_and_success_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    projection: VerifiedGraphProjection,
) -> None:
    from hk_movie_rag import cli

    observed: dict[str, object] = {}
    repository = object()

    class ForbiddenVertex:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            raise AssertionError("graph ingestion must not construct a Vertex client")

    @contextmanager
    def fake_source(
        source: str, *, project_id: str, storage_client: object | None = None
    ) -> Iterator[VerifiedGraphProjection]:
        observed.update(source=source, project_id=project_id, storage_client=storage_client)
        yield projection

    @contextmanager
    def fake_graph_repository() -> Iterator[object]:
        observed["repository_opened"] = True
        yield repository

    def fake_ingest(
        projection_arg: VerifiedGraphProjection,
        repository_arg: object,
        *,
        packaged_authority: Path,
        run_id: str,
    ) -> GraphIngestionSummary:
        observed.update(
            projection=projection_arg,
            repository=repository_arg,
            packaged_authority=packaged_authority,
            run_id=run_id,
        )
        return GraphIngestionSummary(
            projection.projection_id,
            projection.projection_digest,
            projection.rag_release_id,
            run_id,
            True,
            projection.entity_count,
            projection.alias_count,
            projection.edge_count,
            {"ACTED_IN": 2, "DIRECTED_BY": 1, "HAS_GENRE": 2, "WRITTEN_BY": 2},
        )

    monkeypatch.setattr(cli, "PACKAGED_GRAPH_AUTHORITY", projection.manifest_path)
    monkeypatch.setattr(cli, "verified_graph_projection_source", fake_source, raising=False)
    monkeypatch.setattr(cli, "_graph_repository_from_env", fake_graph_repository, raising=False)
    monkeypatch.setattr(cli, "ingest_graph_projection", fake_ingest, raising=False)
    monkeypatch.setattr(cli, "VertexEmbeddingClient", ForbiddenVertex, raising=False)
    monkeypatch.setenv("RAG_GCP_PROJECT_ID", "motionexpaiweb")
    monkeypatch.setenv("RAG_RELEASE_BUCKET", "release-bucket")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-kg-projection",
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            "--require-projection-id",
            projection.projection_id,
            "--require-projection-sha256",
            projection.projection_digest,
        ],
    )

    cli.main()

    assert observed["source"] == "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json"
    assert observed["repository"] is repository
    assert observed["packaged_authority"] == projection.manifest_path
    assert observed["repository_opened"] is True
    output = json.loads(capsys.readouterr().out)
    assert output["projection_id"] == projection.projection_id
    assert output["projection_digest"] == projection.projection_digest
    assert output["run_id"] == observed["run_id"]
    assert "manifest" not in output


@pytest.mark.parametrize(
    "changed_field",
    ["projection_id", "projection_digest", "rag_release_id", "manifest_bytes"],
)
def test_cli_rebinds_yielded_projection_to_authority_snapshot_before_repository(
    changed_field: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    projection: VerifiedGraphProjection,
) -> None:
    from hk_movie_rag import cli

    if changed_field == "projection_id":
        yielded = replace(projection, projection_id="authority-b")
    elif changed_field == "projection_digest":
        yielded = replace(projection, projection_digest="0" * 64)
    elif changed_field == "rag_release_id":
        yielded = replace(projection, rag_release_id="authority-b")
    else:
        yielded = replace(projection, manifest_bytes=b'{"secret":"authority-b"}\n')
    repository_opened = False

    @contextmanager
    def changed_source(*args: object, **kwargs: object) -> Iterator[VerifiedGraphProjection]:
        del args, kwargs
        yield yielded

    @contextmanager
    def forbidden_repository() -> Iterator[object]:
        nonlocal repository_opened
        repository_opened = True
        yield object()

    monkeypatch.setattr(cli, "PACKAGED_GRAPH_AUTHORITY", projection.manifest_path)
    monkeypatch.setattr(cli, "verified_graph_projection_source", changed_source, raising=False)
    monkeypatch.setattr(cli, "_graph_repository_from_env", forbidden_repository, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-kg-projection",
            "gs://release-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            "--require-projection-id",
            projection.projection_id,
            "--require-projection-sha256",
            projection.projection_digest,
        ],
    )

    with pytest.raises(SystemExit):
        cli.main()

    assert repository_opened is False
    assert capsys.readouterr().err == '{"error":"graph_ingestion_failed","ok":false}\n'


@pytest.mark.parametrize("failure", ["argument", "runtime"])
def test_cli_rejects_required_mismatch_before_repository_and_redacts_stderr_json(
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    projection: VerifiedGraphProjection,
) -> None:
    from hk_movie_rag import cli

    opened = False
    source_entered = False

    @contextmanager
    def fake_graph_repository() -> Iterator[object]:
        nonlocal opened
        opened = True
        yield object()

    @contextmanager
    def failing_source(*args: object, **kwargs: object) -> Iterator[VerifiedGraphProjection]:
        nonlocal source_entered
        del args, kwargs
        source_entered = True
        raise RuntimeError("gs://secret/path postgresql://u:p@host/db C:\\credential.json")
        yield projection

    monkeypatch.setattr(cli, "PACKAGED_GRAPH_AUTHORITY", projection.manifest_path)
    monkeypatch.setattr(cli, "_graph_repository_from_env", fake_graph_repository, raising=False)
    monkeypatch.setattr(cli, "verified_graph_projection_source", failing_source, raising=False)
    digest = "0" * 64 if failure == "argument" else projection.projection_digest
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-kg-projection",
            "gs://secret-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
            "--require-projection-id",
            projection.projection_id,
            "--require-projection-sha256",
            digest,
        ],
    )

    with pytest.raises(SystemExit):
        cli.main()

    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert captured.out == ""
    assert error == {"error": "graph_ingestion_failed", "ok": False}
    assert "secret" not in captured.err
    assert "gs://" not in captured.err
    assert opened is False
    assert source_entered is (failure == "runtime")


def test_cli_parser_failure_is_one_redacted_stderr_json_object(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hk_movie_rag import cli

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-kg-projection",
            "gs://secret-bucket/graph/v1.2-kg1/kg_projection_manifest.json",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert captured.out == ""
    assert json.loads(captured.err) == {"error": "graph_ingestion_failed", "ok": False}
    assert "secret" not in captured.err
