"""Fail-closed source materialization and ingestion for graph projections."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Protocol, cast

from google.cloud import storage
from jsonschema import Draft202012Validator

from .kg_bundle import (
    GraphBundleError,
    VerifiedGraphProjection,
    verify_graph_projection,
)
from .kg_canonical import canonical_json_bytes, sha256_hex
from .kg_db import (
    GraphConflictError,
    GraphDatabaseError,
    GraphProjectionState,
    GraphProjectionStats,
    GraphRepository,
    GraphValidationError,
)
from .kg_policy import (
    load_graph_normalization_policy_bytes,
    load_graph_recommendation_policy_bytes,
)

PACKAGED_GRAPH_AUTHORITY = (
    Path(__file__).resolve().parent / "authorities" / "kg_projection_v1_2_kg1.json"
)
_MANIFEST_OBJECT = "graph/v1.2-kg1/kg_projection_manifest.json"
_ARTIFACT_NAMES = ("kg_aliases.jsonl", "kg_edges.jsonl", "kg_entities.jsonl")
_PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
_SHA256_CHARACTERS = frozenset("0123456789abcdef")
_GCS_BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]\Z")


class GraphIngestionError(RuntimeError):
    """Raised when graph source verification or ingestion fails closed."""


class StorageBlob(Protocol):
    generation: int | None
    size: int | None

    def reload(self) -> None: ...

    def download_to_filename(self, filename: str, *, if_generation_match: int) -> None: ...


class StorageBucket(Protocol):
    def blob(self, name: str) -> StorageBlob: ...


class StorageClient(Protocol):
    def bucket(self, name: str) -> StorageBucket: ...


class GraphIngestionRepository(Protocol):
    def ensure_schema(self) -> None: ...

    def begin_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState: ...

    def load_and_activate_projection(
        self, projection: VerifiedGraphProjection, run_id: str
    ) -> GraphProjectionState: ...

    def finish_projection_run(self, run_id: str, stats: GraphProjectionStats) -> None: ...

    def fail_projection_ingestion(
        self,
        projection_id: str,
        rag_release_id: str,
        run_id: str,
        error_code: str,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class PackagedGraphAuthority:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    manifest_bytes: bytes
    manifest: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "manifest", _freeze_mapping(self.manifest))


@dataclass(frozen=True, slots=True)
class GraphIngestionSummary:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    run_id: str
    active: bool
    entity_count: int
    alias_count: int
    edge_count: int
    predicate_counts: Mapping[str, int]

    def __post_init__(self) -> None:
        for name, text_value in (
            ("projection_id", self.projection_id),
            ("rag_release_id", self.rag_release_id),
            ("run_id", self.run_id),
        ):
            _require_identifier(name, text_value)
        _require_sha256("projection_digest", self.projection_digest)
        if self.active is not True:
            raise GraphIngestionError("graph ingestion summary is not active")
        for name, count_value in (
            ("entity_count", self.entity_count),
            ("alias_count", self.alias_count),
            ("edge_count", self.edge_count),
        ):
            if type(count_value) is not int or count_value < 0:
                raise GraphIngestionError(f"{name} is not a non-negative integer")
        predicates = dict(self.predicate_counts)
        if set(predicates) != set(_PREDICATES) or any(
            type(predicate_value) is not int or predicate_value < 0
            for predicate_value in predicates.values()
        ):
            raise GraphIngestionError("predicate counts do not match the governed contract")
        if sum(predicates.values()) != self.edge_count:
            raise GraphIngestionError("predicate counts do not equal edge_count")
        object.__setattr__(self, "predicate_counts", MappingProxyType(predicates))

    def to_dict(self) -> dict[str, object]:
        return {
            "active": self.active,
            "alias_count": self.alias_count,
            "edge_count": self.edge_count,
            "entity_count": self.entity_count,
            "predicate_counts": dict(self.predicate_counts),
            "projection_digest": self.projection_digest,
            "projection_id": self.projection_id,
            "rag_release_id": self.rag_release_id,
            "run_id": self.run_id,
        }


def load_packaged_graph_authority(path: Path) -> PackagedGraphAuthority:
    """Load canonical projection identity and complete count/artifact authority."""
    try:
        manifest_bytes = path.read_bytes()
        manifest = _canonical_object(manifest_bytes)
        _projection_manifest_validator().validate(manifest)
        projection_id = _required_text(manifest, "projection_id")
        projection_digest = _required_sha256(manifest, "projection_digest")
        rag_release_id = _required_text(manifest, "rag_release_id")
        if projection_id != "v1.2-kg1":
            raise GraphIngestionError("packaged graph projection ID is not authorized")
        normalization_bytes = (
            files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
        )
        recommendation_bytes = (
            files("hk_movie_rag.policies").joinpath("kg_recommendation_v1.json").read_bytes()
        )
        if (
            _required_sha256(manifest, "normalization_policy_sha256")
            != hashlib.sha256(normalization_bytes).hexdigest()
            or _required_sha256(manifest, "recommendation_policy_sha256")
            != hashlib.sha256(recommendation_bytes).hexdigest()
        ):
            raise GraphIngestionError("packaged graph policy binding is invalid")
        normalization_policy = load_graph_normalization_policy_bytes(normalization_bytes)
        load_graph_recommendation_policy_bytes(recommendation_bytes)
        if normalization_policy.projection_id != projection_id:
            raise GraphIngestionError("packaged graph normalization policy is not authorized")
        digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
        if projection_digest != sha256_hex(
            "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
        ):
            raise GraphIngestionError("packaged graph projection digest is invalid")
        bindings = _artifact_bindings(manifest)
        stats = _stats_from_counts(_mapping(manifest, "expected_counts"))
        if (
            _required_int(bindings["kg_entities.jsonl"], "row_count") != stats.entity_count
            or _required_int(bindings["kg_aliases.jsonl"], "row_count") != stats.alias_count
            or _required_int(bindings["kg_edges.jsonl"], "row_count") != stats.edge_count
        ):
            raise GraphIngestionError("packaged graph artifact row counts are inconsistent")
    except Exception:  # noqa: BLE001 - redact every malformed packaged resource failure
        raise GraphIngestionError("packaged graph authority is invalid") from None
    return PackagedGraphAuthority(
        projection_id,
        projection_digest,
        rag_release_id,
        manifest_bytes,
        manifest,
    )


@contextmanager
def verified_graph_projection_source(
    source: str | Path,
    *,
    project_id: str,
    storage_client: StorageClient | None = None,
) -> Iterator[VerifiedGraphProjection]:
    """Verify one exact local or generation-pinned private GCS projection."""
    source_text = str(source)
    if not source_text.startswith("gs://"):
        try:
            verified = verify_graph_projection(
                Path(source_text), expected_authority_path=PACKAGED_GRAPH_AUTHORITY
            )
        except Exception:  # noqa: BLE001 - local paths are untrusted public inputs
            raise GraphIngestionError("local graph projection verification failed") from None
        yield verified
        return

    bucket_name = os.environ.get("RAG_RELEASE_BUCKET")
    if not bucket_name:
        raise GraphIngestionError("configured graph release bucket is required")
    _require_canonical_bucket_name(bucket_name)
    expected_uri = f"gs://{bucket_name}/{_MANIFEST_OBJECT}"
    if source_text != expected_uri:
        raise GraphIngestionError("graph projection GCS URI is not canonical")
    authority = load_packaged_graph_authority(PACKAGED_GRAPH_AUTHORITY)
    try:
        client: StorageClient
        if storage_client is None:
            client = cast(StorageClient, storage.Client(project=project_id))
        else:
            client = storage_client
        bucket = client.bucket(bucket_name)
    except Exception:  # noqa: BLE001 - provider failures must cross a redacted boundary
        raise GraphIngestionError("remote graph storage is unavailable") from None

    with TemporaryDirectory(prefix="hk-movie-kg-projection-") as temporary:
        root = Path(temporary)
        manifest_path = root / "kg_projection_manifest.json"
        try:
            _download_bound_object(
                bucket,
                _MANIFEST_OBJECT,
                manifest_path,
                expected_size=len(authority.manifest_bytes),
                expected_sha256=hashlib.sha256(authority.manifest_bytes).hexdigest(),
            )
            if manifest_path.read_bytes() != authority.manifest_bytes:
                raise GraphIngestionError("remote graph manifest differs from packaged authority")
            bindings = _artifact_bindings(authority.manifest)
            for name in _ARTIFACT_NAMES:
                binding = bindings[name]
                _download_bound_object(
                    bucket,
                    f"graph/v1.2-kg1/{name}",
                    root / name,
                    expected_size=_required_int(binding, "size_bytes"),
                    expected_sha256=_required_sha256(binding, "sha256"),
                )
            verified = verify_graph_projection(
                manifest_path, expected_authority_path=PACKAGED_GRAPH_AUTHORITY
            )
        except GraphIngestionError:
            raise
        except Exception:  # noqa: BLE001 - downloaded content and providers are untrusted
            raise GraphIngestionError("remote graph projection verification failed") from None
        yield verified


def assert_projection_matches_authority(
    projection: VerifiedGraphProjection, authority: PackagedGraphAuthority
) -> None:
    """Reject a yielded projection that is not the captured authority snapshot."""
    try:
        matches = (
            projection.projection_id == authority.projection_id
            and projection.projection_digest == authority.projection_digest
            and projection.rag_release_id == authority.rag_release_id
            and projection.manifest_bytes == authority.manifest_bytes
            and canonical_json_bytes(projection.manifest)
            == canonical_json_bytes(authority.manifest)
        )
    except Exception:  # noqa: BLE001 - injected projection fields are untrusted
        raise GraphIngestionError("graph projection differs from captured authority") from None
    if not matches:
        raise GraphIngestionError("graph projection differs from captured authority")


def ingest_graph_projection(
    projection: VerifiedGraphProjection,
    repository: GraphIngestionRepository | GraphRepository,
    *,
    packaged_authority: Path,
    run_id: str,
) -> GraphIngestionSummary:
    """Verify, fully load/replay, activate, and confirm one graph projection run."""
    try:
        fresh = verify_graph_projection(
            projection.manifest_path, expected_authority_path=packaged_authority
        )
    except Exception:  # noqa: BLE001 - verification failures cross a public boundary
        raise GraphIngestionError("graph projection verification failed") from None
    try:
        binding_matches = _same_projection_binding(projection, fresh)
    except Exception:  # noqa: BLE001 - supplied path-like and mapping fields are untrusted
        raise GraphIngestionError("supplied graph projection binding is inconsistent") from None
    if not binding_matches:
        raise GraphIngestionError("supplied graph projection binding is inconsistent")
    _require_identifier("run_id", run_id)

    try:
        repository.ensure_schema()
        repository.begin_projection(fresh, run_id)
    except Exception:  # noqa: BLE001 - repository failures cross a public boundary
        raise GraphIngestionError("graph projection ingestion could not begin") from None

    try:
        state = repository.load_and_activate_projection(fresh, run_id)
    except Exception as exc:  # noqa: BLE001 - record every repository load failure
        error_code = graph_error_code(exc)
        try:
            repository.fail_projection_ingestion(
                fresh.projection_id,
                fresh.rag_release_id,
                run_id,
                error_code,
            )
        except Exception:  # noqa: BLE001 - preserve the primary failure
            exc.add_note("graph ingestion failure recording was unavailable")
        raise GraphIngestionError("graph projection ingestion failed") from None

    try:
        stats = _validated_active_stats(fresh, state)
    except GraphIngestionError:
        raise
    except Exception:  # noqa: BLE001 - repository-returned state may be untrusted
        raise GraphIngestionError("graph projection activation validation failed") from None
    try:
        repository.finish_projection_run(run_id, stats)
    except Exception:  # noqa: BLE001 - receipt failures cross a public boundary
        raise GraphIngestionError("graph projection completion receipt is invalid") from None
    return GraphIngestionSummary(
        projection_id=fresh.projection_id,
        projection_digest=fresh.projection_digest,
        rag_release_id=fresh.rag_release_id,
        run_id=run_id,
        active=True,
        entity_count=stats.entity_count,
        alias_count=stats.alias_count,
        edge_count=stats.edge_count,
        predicate_counts=stats.predicate_counts,
    )


def graph_error_code(exc: Exception) -> str:
    """Map an exception class to a bounded non-sensitive database error code."""
    if isinstance(exc, GraphConflictError):
        return "GRAPH_CONFLICT"
    if isinstance(exc, GraphDatabaseError):
        return "GRAPH_DATABASE_ERROR"
    if isinstance(exc, (GraphValidationError, GraphBundleError, TypeError, ValueError)):
        return "GRAPH_VALIDATION_FAILED"
    if isinstance(exc, OSError):
        return "GRAPH_SOURCE_UNAVAILABLE"
    return "UNEXPECTED_RUNTIME_ERROR"


def _require_canonical_bucket_name(value: str) -> None:
    if _GCS_BUCKET_PATTERN.fullmatch(value) is None or ".." in value:
        raise GraphIngestionError("configured graph release bucket is not canonical")


@cache
def _projection_manifest_validator() -> Draft202012Validator:
    schema = json.loads(
        files("hk_movie_rag.schemas")
        .joinpath("kg_projection_manifest.schema.json")
        .read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema)


def _download_bound_object(
    bucket: StorageBucket,
    object_name: str,
    destination: Path,
    *,
    expected_size: int,
    expected_sha256: str,
) -> None:
    blob = bucket.blob(object_name)
    blob.reload()
    generation = blob.generation
    size = blob.size
    if type(generation) is not int or generation <= 0:
        raise GraphIngestionError("graph object generation is unavailable")
    if type(size) is not int or size != expected_size:
        raise GraphIngestionError("graph object metadata size differs from authority")
    blob.download_to_filename(str(destination), if_generation_match=generation)
    content = destination.read_bytes()
    if len(content) != expected_size or hashlib.sha256(content).hexdigest() != expected_sha256:
        raise GraphIngestionError("downloaded graph object differs from authority")


def _same_projection_binding(
    supplied: VerifiedGraphProjection, fresh: VerifiedGraphProjection
) -> bool:
    return (
        supplied.manifest_path.resolve(strict=True) == fresh.manifest_path
        and supplied.entities_path.resolve(strict=True) == fresh.entities_path
        and supplied.aliases_path.resolve(strict=True) == fresh.aliases_path
        and supplied.edges_path.resolve(strict=True) == fresh.edges_path
        and supplied.manifest_bytes == fresh.manifest_bytes
        and dict(supplied.manifest) == dict(fresh.manifest)
        and supplied.projection_id == fresh.projection_id
        and supplied.rag_release_id == fresh.rag_release_id
        and supplied.projection_digest == fresh.projection_digest
        and supplied.entity_count == fresh.entity_count
        and supplied.alias_count == fresh.alias_count
        and supplied.edge_count == fresh.edge_count
    )


def _validated_active_stats(
    projection: VerifiedGraphProjection, state: GraphProjectionState
) -> GraphProjectionStats:
    projection_id = state.projection_id
    rag_release_id = state.rag_release_id
    projection_digest = state.projection_digest
    status = state.status
    expected_counts = _freeze_mapping(state.expected_counts)
    returned_actual_counts = state.actual_counts
    actual_counts = (
        None if returned_actual_counts is None else _freeze_mapping(returned_actual_counts)
    )
    if (
        projection_id != projection.projection_id
        or rag_release_id != projection.rag_release_id
        or projection_digest != projection.projection_digest
        or status != "active"
        or actual_counts is None
    ):
        raise GraphIngestionError("activated graph projection identity is inconsistent")
    expected = _mapping(projection.manifest, "expected_counts")
    if dict(expected_counts) != dict(expected) or dict(actual_counts) != dict(expected):
        raise GraphIngestionError("activated graph projection counts are inconsistent")
    stats = _stats_from_counts(actual_counts)
    if (
        stats.entity_count != projection.entity_count
        or stats.alias_count != projection.alias_count
        or stats.edge_count != projection.edge_count
    ):
        raise GraphIngestionError("activated graph projection totals are inconsistent")
    return stats


def _stats_from_counts(counts: Mapping[str, object]) -> GraphProjectionStats:
    if set(counts) != {"aliases", "edges", "entities"}:
        raise GraphIngestionError("graph count sections are invalid")

    def section(name: str, keys: set[str]) -> dict[str, int]:
        value = counts.get(name)
        if not isinstance(value, Mapping) or set(value) != keys:
            raise GraphIngestionError(f"graph {name} counts are invalid")
        result: dict[str, int] = {}
        for key, item in value.items():
            if type(item) is not int or item < 0:
                raise GraphIngestionError(f"graph {name} counts are invalid")
            result[str(key)] = item
        if result["total"] != sum(item for key, item in result.items() if key != "total"):
            raise GraphIngestionError(f"graph {name} total is invalid")
        return result

    entities = section("entities", {"genre", "movie", "person", "total"})
    aliases = section("aliases", {"genre", "movie", "person", "total"})
    edges = section("edges", {*_PREDICATES, "total"})
    return GraphProjectionStats(
        entities["total"],
        aliases["total"],
        edges["total"],
        {name: edges[name] for name in _PREDICATES},
    )


def _artifact_bindings(
    manifest: Mapping[str, object],
) -> dict[str, Mapping[str, object]]:
    value = manifest.get("artifacts")
    if not isinstance(value, (list, tuple)) or len(value) != len(_ARTIFACT_NAMES):
        raise GraphIngestionError("graph authority artifact set is invalid")
    result: dict[str, Mapping[str, object]] = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise GraphIngestionError("graph authority artifact entry is invalid")
        name = _required_text(item, "path")
        if name not in _ARTIFACT_NAMES or name in result:
            raise GraphIngestionError("graph authority artifact path is invalid")
        _required_int(item, "row_count")
        _required_int(item, "size_bytes")
        _required_sha256(item, "sha256")
        result[name] = item
    if tuple(result) != _ARTIFACT_NAMES:
        raise GraphIngestionError("graph authority artifacts are unordered")
    return result


def _canonical_object(content: bytes) -> dict[str, object]:
    if not content.endswith(b"\n") or content.startswith(b"\xef\xbb\xbf"):
        raise GraphIngestionError("graph authority bytes are not canonical")
    try:
        value = json.loads(
            content.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GraphIngestionError("graph authority is not strict JSON") from exc
    if not isinstance(value, dict) or content != canonical_json_bytes(value) + b"\n":
        raise GraphIngestionError("graph authority bytes are not canonical")
    return cast(dict[str, object], value)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise GraphIngestionError("graph authority contains a duplicate key")
        result[key] = value
    return result


def _mapping(value: Mapping[str, object], key: str) -> Mapping[str, object]:
    observed = value.get(key)
    if not isinstance(observed, Mapping):
        raise GraphIngestionError(f"graph authority field is not an object: {key}")
    return observed


def _required_text(value: Mapping[str, object], key: str) -> str:
    observed = value.get(key)
    if not isinstance(observed, str) or not observed:
        raise GraphIngestionError(f"graph authority field is not text: {key}")
    observed.encode("utf-8", errors="strict")
    return observed


def _required_sha256(value: Mapping[str, object], key: str) -> str:
    observed = _required_text(value, key)
    if len(observed) != 64 or not set(observed).issubset(_SHA256_CHARACTERS):
        raise GraphIngestionError(f"graph authority field is not SHA-256: {key}")
    return observed


def _required_int(value: Mapping[str, object], key: str) -> int:
    observed = value.get(key)
    if type(observed) is not int or observed < 0:
        raise GraphIngestionError(f"graph authority field is not a non-negative integer: {key}")
    return observed


def _require_identifier(name: str, value: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise GraphIngestionError(f"{name} must be bounded non-empty text")
    value.encode("utf-8", errors="strict")


def _require_sha256(name: str, value: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or not set(value).issubset(_SHA256_CHARACTERS)
    ):
        raise GraphIngestionError(f"{name} must be a lowercase SHA-256 digest")


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return cast(Mapping[str, object], _freeze_json(value))


def _freeze_json(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value
