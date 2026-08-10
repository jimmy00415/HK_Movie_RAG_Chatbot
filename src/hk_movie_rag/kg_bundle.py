"""Filesystem packaging and verification for deterministic graph projections."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from jsonschema import Draft202012Validator
from opencc import OpenCC

from .kg_canonical import (
    alias_id,
    alias_sort_key,
    canonical_json_bytes,
    canonical_jsonl_bytes,
    edge_id,
    edge_payload_sha256,
    edge_sort_key,
    entity_sort_key,
    evidence_set_sha256,
    genre_entity_id,
    normalize_query_key,
    person_entity_id,
    rag_movie_set_sha256,
    sha256_hex,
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
    GraphNormalizationPolicy,
    GraphOccurrenceRecord,
)
from .rag_payload import build_rag_movie_record, rag_movie_payload_sha256

GRAPH_ARTIFACT_NAMES = (
    "kg_entities.jsonl",
    "kg_aliases.jsonl",
    "kg_edges.jsonl",
    "kg_projection_manifest.json",
)
_JSONL_ARTIFACT_NAMES = (
    "kg_aliases.jsonl",
    "kg_edges.jsonl",
    "kg_entities.jsonl",
)
_RELEASE_MANIFEST_RELATIVE_PATH = Path("data/release/v1.2/release_manifest.json")
_MOVIES_RELATIVE_PATH = "data/release/v1.2/movies.parquet"


class GraphBundleError(ValueError):
    """Raised when graph projection inputs or artifacts fail closed."""


@dataclass(frozen=True, slots=True)
class GraphProjectionResult:
    output_dir: Path
    manifest_path: Path
    entities_path: Path
    aliases_path: Path
    edges_path: Path
    projection_id: str
    rag_release_id: str
    projection_digest: str
    entity_count: int
    alias_count: int
    edge_count: int
    manifest_bytes: bytes


@dataclass(frozen=True, slots=True)
class VerifiedGraphProjection:
    manifest_path: Path
    manifest: Mapping[str, object]
    entities_path: Path
    aliases_path: Path
    edges_path: Path
    projection_id: str
    rag_release_id: str
    projection_digest: str
    entity_count: int
    alias_count: int
    edge_count: int
    manifest_bytes: bytes


def build_graph_projection(
    source_root: Path,
    rag_config_path: Path,
    normalization_policy_path: Path,
    recommendation_policy_path: Path,
    output_dir: Path,
) -> GraphProjectionResult:
    """Build the exact four-file projection bundle from the five authorized inputs."""
    output_path = output_dir.absolute()
    if os.path.lexists(output_path):
        raise GraphBundleError("projection output already exists")
    try:
        root = source_root.resolve(strict=True)
    except OSError as exc:
        raise GraphBundleError("source root is missing") from exc
    release_manifest_path = _contained_input(root, root / _RELEASE_MANIFEST_RELATIVE_PATH)
    movies_path = _contained_input(root, root / _MOVIES_RELATIVE_PATH)
    release_manifest_bytes = release_manifest_path.read_bytes()
    movies_bytes = movies_path.read_bytes()
    rag_config_bytes = rag_config_path.read_bytes()
    normalization_policy_bytes = normalization_policy_path.read_bytes()
    recommendation_policy_bytes = recommendation_policy_path.read_bytes()

    release_manifest = _load_strict_object(release_manifest_bytes, "release manifest")
    release_manifest_sha256 = _sha256_bytes(release_manifest_bytes)

    rag_config = _load_yaml_mapping(rag_config_bytes, "RAG config")
    rag_release_id = _required_text(rag_config, "rag_release_id")
    configured_parent = _required_sha256(rag_config, "parent_release_manifest_sha256")
    if configured_parent != release_manifest_sha256:
        raise GraphBundleError("RAG config parent release manifest SHA-256 mismatch")

    source_manifest_sha256 = _required_sha256(release_manifest, "source_manifest_sha256")
    release_version = _required_text(release_manifest, "release_version")
    if release_version != "v1.2":
        raise GraphBundleError("release manifest version is not v1.2")
    movies_binding = _declared_movies_binding(release_manifest)
    movies_sha256 = _sha256_bytes(movies_bytes)
    if len(movies_bytes) != _required_int(
        movies_binding, "size_bytes", minimum=0
    ) or movies_sha256 != _required_sha256(movies_binding, "sha256"):
        raise GraphBundleError("movies artifact size or SHA-256 mismatch")
    rows = _read_movie_rows(movies_bytes)
    if len(rows) != _required_int(movies_binding, "row_count", minimum=1):
        raise GraphBundleError("movies artifact row count mismatch")
    expected_counts = _mapping(release_manifest, "expected_counts")
    if len(rows) != _required_int(expected_counts, "release_movies", minimum=1):
        raise GraphBundleError("release manifest movie count mismatch")

    normalization_policy = load_graph_normalization_policy_bytes(normalization_policy_bytes)
    load_graph_recommendation_policy_bytes(recommendation_policy_bytes)
    records = derive_graph_projection(
        rows,
        projection_id=normalization_policy.projection_id,
        rag_release_id=rag_release_id,
        policy=normalization_policy,
    )
    movie_payloads = [
        (
            cast(str, row["movie_id"]),
            rag_movie_payload_sha256(build_rag_movie_record(row)),
        )
        for row in rows
    ]

    artifact_bytes = {
        "kg_aliases.jsonl": canonical_jsonl_bytes(records.aliases),
        "kg_edges.jsonl": canonical_jsonl_bytes(records.edges),
        "kg_entities.jsonl": canonical_jsonl_bytes(records.entities),
    }
    counts = _projection_counts(records.entities, records.aliases, records.edges)
    artifacts = [
        {
            "path": name,
            "row_count": len(
                records.aliases
                if name == "kg_aliases.jsonl"
                else records.edges
                if name == "kg_edges.jsonl"
                else records.entities
            ),
            "sha256": _sha256_bytes(artifact_bytes[name]),
            "size_bytes": len(artifact_bytes[name]),
        }
        for name in _JSONL_ARTIFACT_NAMES
    ]
    digest_input: dict[str, object] = {
        "schema_version": "1.0",
        "projection_id": normalization_policy.projection_id,
        "rag_release_id": rag_release_id,
        "release_manifest_file_sha256": release_manifest_sha256,
        "upstream_source_manifest_sha256": source_manifest_sha256,
        "movies_artifact_sha256": movies_sha256,
        "rag_config_sha256": _sha256_bytes(rag_config_bytes),
        "rag_movie_set_sha256": rag_movie_set_sha256(movie_payloads),
        "normalization_policy_sha256": _sha256_bytes(normalization_policy_bytes),
        "recommendation_policy_sha256": _sha256_bytes(recommendation_policy_bytes),
        "expected_counts": counts,
        "artifacts": artifacts,
    }
    projection_digest = sha256_hex("hk-movie-kg/projection/v1", canonical_json_bytes(digest_input))
    manifest = {**digest_input, "projection_digest": projection_digest}
    _validate_schema(manifest, "kg_projection_manifest.schema.json", "projection manifest")
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = Path(
        tempfile.mkdtemp(prefix=f".{output_path.name}.staging-", dir=output_path.parent)
    )
    try:
        for name, content in artifact_bytes.items():
            with (staging_path / name).open("xb") as stream:
                stream.write(content)
        staging_manifest_path = staging_path / "kg_projection_manifest.json"
        with staging_manifest_path.open("xb") as stream:
            stream.write(manifest_bytes)
        verified = verify_graph_projection(staging_manifest_path)
        try:
            os.rename(staging_path, output_path)
        except OSError as exc:
            raise GraphBundleError("projection output publication failed closed") from exc
    finally:
        if staging_path.exists():
            shutil.rmtree(staging_path)

    manifest_path = output_path / "kg_projection_manifest.json"
    return GraphProjectionResult(
        output_dir=output_path,
        manifest_path=manifest_path,
        entities_path=output_path / "kg_entities.jsonl",
        aliases_path=output_path / "kg_aliases.jsonl",
        edges_path=output_path / "kg_edges.jsonl",
        projection_id=verified.projection_id,
        rag_release_id=verified.rag_release_id,
        projection_digest=verified.projection_digest,
        entity_count=verified.entity_count,
        alias_count=verified.alias_count,
        edge_count=verified.edge_count,
        manifest_bytes=manifest_bytes,
    )


def verify_graph_projection(
    manifest_path: Path, *, expected_authority_path: Path | None = None
) -> VerifiedGraphProjection:
    """Verify canonical containment, bytes, records, counts, and aggregate authority."""
    try:
        resolved_manifest = manifest_path.resolve(strict=True)
    except OSError as exc:
        raise GraphBundleError("projection manifest is missing") from exc
    manifest_bytes = resolved_manifest.read_bytes()
    manifest = _load_canonical_object(
        manifest_bytes, "projection manifest", require_final_newline=True
    )
    _validate_schema(manifest, "kg_projection_manifest.schema.json", "projection manifest")
    if resolved_manifest.name != "kg_projection_manifest.json":
        raise GraphBundleError("projection manifest filename is not canonical")
    bundle_root = resolved_manifest.parent.resolve(strict=True)
    observed_names = {item.name for item in bundle_root.iterdir()}
    if observed_names != set(GRAPH_ARTIFACT_NAMES):
        raise GraphBundleError("projection bundle has extra or missing artifacts")

    artifact_items = manifest.get("artifacts")
    if not isinstance(artifact_items, list) or len(artifact_items) != 3:
        raise GraphBundleError("projection manifest artifact set is invalid")
    artifacts: dict[str, Mapping[str, object]] = {}
    for item in artifact_items:
        if not isinstance(item, dict):
            raise GraphBundleError("projection manifest artifact entry is invalid")
        name = _required_text(item, "path")
        _require_canonical_artifact_path(name)
        if name in artifacts:
            raise GraphBundleError("projection manifest has duplicate artifacts")
        artifacts[name] = item
    if tuple(artifacts) != _JSONL_ARTIFACT_NAMES:
        raise GraphBundleError("projection manifest artifacts are missing, extra, or unordered")

    record_sets: dict[str, list[dict[str, object]]] = {}
    contained_paths: dict[str, Path] = {}
    schema_names = {
        "kg_aliases.jsonl": "kg_alias.schema.json",
        "kg_edges.jsonl": "kg_edge.schema.json",
        "kg_entities.jsonl": "kg_entity.schema.json",
    }
    for name in _JSONL_ARTIFACT_NAMES:
        path = _contained_artifact(bundle_root, name)
        content = path.read_bytes()
        binding = artifacts[name]
        if len(content) != _required_int(binding, "size_bytes", minimum=1) or _sha256_bytes(
            content
        ) != _required_sha256(binding, "sha256"):
            raise GraphBundleError(f"artifact size or SHA-256 mismatch: {name}")
        records = _load_canonical_jsonl(content, name, schema_names[name])
        if len(records) != _required_int(binding, "row_count", minimum=1):
            raise GraphBundleError(f"artifact row count mismatch: {name}")
        record_sets[name] = records
        contained_paths[name] = path

    entities = tuple(_entity_record(item) for item in record_sets["kg_entities.jsonl"])
    aliases = tuple(_alias_record(item) for item in record_sets["kg_aliases.jsonl"])
    edges = tuple(_edge_record(item) for item in record_sets["kg_edges.jsonl"])
    if list(entities) != sorted(entities, key=entity_sort_key):
        raise GraphBundleError("entity artifact order is not canonical")
    if list(aliases) != sorted(aliases, key=alias_sort_key):
        raise GraphBundleError("alias artifact order is not canonical")
    if list(edges) != sorted(edges, key=edge_sort_key):
        raise GraphBundleError("edge artifact order is not canonical")

    projection_id = _required_text(manifest, "projection_id")
    rag_release_id = _required_text(manifest, "rag_release_id")
    normalization_policy = _verify_packaged_policy_bindings(manifest)
    _verify_record_bindings(
        entities,
        aliases,
        edges,
        projection_id,
        rag_release_id,
        normalization_policy,
    )
    movie_payloads = [
        (cast(str, entity.payload["movie_id"]), cast(str, entity.movie_payload_sha256))
        for entity in entities
        if entity.entity_type == "movie"
    ]
    if _required_sha256(manifest, "rag_movie_set_sha256") != rag_movie_set_sha256(movie_payloads):
        raise GraphBundleError("RAG movie-set digest does not match movie entities")
    observed_counts = _projection_counts(entities, aliases, edges)
    if observed_counts != _mapping(manifest, "expected_counts"):
        raise GraphBundleError("projection record counts do not match the manifest")

    projection_digest = _required_sha256(manifest, "projection_digest")
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    if projection_digest != sha256_hex(
        "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
    ):
        raise GraphBundleError("projection aggregate digest mismatch")
    if expected_authority_path is not None:
        try:
            authority_bytes = expected_authority_path.read_bytes()
        except OSError as exc:
            raise GraphBundleError("projection authority is missing") from exc
        _load_canonical_object(authority_bytes, "projection authority", require_final_newline=True)
        if authority_bytes != manifest_bytes:
            raise GraphBundleError("projection authority does not match the verified manifest")

    return VerifiedGraphProjection(
        manifest_path=resolved_manifest,
        manifest=MappingProxyType(dict(manifest)),
        entities_path=contained_paths["kg_entities.jsonl"],
        aliases_path=contained_paths["kg_aliases.jsonl"],
        edges_path=contained_paths["kg_edges.jsonl"],
        projection_id=projection_id,
        rag_release_id=rag_release_id,
        projection_digest=projection_digest,
        entity_count=len(entities),
        alias_count=len(aliases),
        edge_count=len(edges),
        manifest_bytes=manifest_bytes,
    )


def bind_graph_projection_authority(
    manifest_path: Path, authority_path: Path, *, check: bool = False
) -> None:
    """Copy exact verified manifest bytes, or fail when an authority copy drifts."""
    verified = verify_graph_projection(manifest_path)
    if check:
        try:
            current = authority_path.read_bytes()
        except OSError as exc:
            raise GraphBundleError("projection authority drift: authority is missing") from exc
        if current != verified.manifest_bytes:
            raise GraphBundleError("projection authority drift")
        return
    authority_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{authority_path.name}.binding-", dir=authority_path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(verified.manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, authority_path)
    except OSError as exc:
        raise GraphBundleError("projection authority publication failed closed") from exc
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _verify_packaged_policy_bindings(
    manifest: Mapping[str, object],
) -> GraphNormalizationPolicy:
    normalization_bytes = (
        files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
    )
    recommendation_bytes = (
        files("hk_movie_rag.policies").joinpath("kg_recommendation_v1.json").read_bytes()
    )
    if _required_sha256(manifest, "normalization_policy_sha256") != _sha256_bytes(
        normalization_bytes
    ):
        raise GraphBundleError("normalization policy hash does not match packaged authority")
    if _required_sha256(manifest, "recommendation_policy_sha256") != _sha256_bytes(
        recommendation_bytes
    ):
        raise GraphBundleError("recommendation policy hash does not match packaged authority")
    try:
        normalization_policy = load_graph_normalization_policy_bytes(normalization_bytes)
        load_graph_recommendation_policy_bytes(recommendation_bytes)
    except (TypeError, ValueError) as exc:
        raise GraphBundleError("packaged graph policy is invalid") from exc
    return normalization_policy


def _verify_record_bindings(
    entities: Sequence[GraphEntityRecord],
    aliases: Sequence[GraphAliasRecord],
    edges: Sequence[GraphEdgeRecord],
    projection_id: str,
    rag_release_id: str,
    normalization_policy: GraphNormalizationPolicy,
) -> None:
    entity_by_id: dict[str, GraphEntityRecord] = {}
    for entity in entities:
        if entity.projection_id != projection_id or entity.entity_id in entity_by_id:
            raise GraphBundleError("entity projection binding or identity is invalid")
        entity_by_id[entity.entity_id] = entity

    occurrences_by_entity: dict[str, list[GraphOccurrenceRecord]] = defaultdict(list)
    occurrence_keys_by_entity: dict[str, set[tuple[str, str, int, str]]] = defaultdict(set)
    aliases_by_entity: dict[str, list[GraphAliasRecord]] = defaultdict(list)
    movie_ids = {
        cast(str, entity.payload["movie_id"])
        for entity in entities
        if entity.entity_type == "movie"
    }
    simplified_converter = OpenCC(normalization_policy.simplified_query_config)
    seen_alias_ids: set[str] = set()
    seen_source_slots: set[tuple[str, str, int]] = set()
    for alias in aliases:
        bound_entity = entity_by_id.get(alias.entity_id)
        source_slots = [
            (
                occurrence.source_movie_id,
                occurrence.source_field,
                occurrence.source_position,
            )
            for occurrence in alias.source_occurrences
        ]
        if (
            alias.projection_id != projection_id
            or bound_entity is None
            or alias.alias_id in seen_alias_ids
            or alias.alias_id != alias_id(projection_id, alias.entity_id, alias.source_label)
            or alias.evidence_set_sha256 != evidence_set_sha256(alias.source_occurrences)
            or alias.simplified_query_key
            != normalize_query_key(simplified_converter.convert(alias.source_label))
            or any(
                occurrence.source_movie_id not in movie_ids
                for occurrence in alias.source_occurrences
            )
            or len(source_slots) != len(set(source_slots))
            or any(source_slot in seen_source_slots for source_slot in source_slots)
        ):
            raise GraphBundleError(
                "alias identity, endpoint, evidence, source slot, or simplified semantics are invalid"
            )
        if bound_entity is None:
            raise AssertionError("alias endpoint validation did not fail closed")
        allowed_fields = (
            {"chinese_title", "english_title"}
            if bound_entity.entity_type == "movie"
            else {"director", "screenwriter", "cast"}
            if bound_entity.entity_type == "person"
            else {"genre"}
        )
        if not set(alias.source_fields).issubset(allowed_fields):
            raise GraphBundleError("alias source-field semantics are invalid")
        seen_alias_ids.add(alias.alias_id)
        seen_source_slots.update(source_slots)
        aliases_by_entity[alias.entity_id].append(alias)
        occurrences_by_entity[alias.entity_id].extend(alias.source_occurrences)
        occurrence_keys_by_entity[alias.entity_id].update(
            (
                occurrence.source_movie_id,
                occurrence.source_field,
                occurrence.source_position,
                occurrence.source_value_sha256,
            )
            for occurrence in alias.source_occurrences
        )

    for entity in entities:
        if entity.entity_type in {"person", "genre"}:
            occurrences = occurrences_by_entity[entity.entity_id]
            if not occurrences or entity.evidence_set_sha256 != evidence_set_sha256(occurrences):
                raise GraphBundleError("entity evidence set is invalid")
            labels = {item.source_label for item in occurrences}
            if entity.canonical_label not in labels:
                raise GraphBundleError("entity canonical label is absent from source evidence")

    _verify_entity_semantics(entities, aliases_by_entity, normalization_policy)

    seen_edge_ids: set[str] = set()
    for edge in edges:
        if (
            edge.projection_id != projection_id
            or edge.rag_release_id != rag_release_id
            or edge.subject_entity_id not in entity_by_id
            or edge.object_entity_id not in entity_by_id
            or edge.edge_id in seen_edge_ids
        ):
            raise GraphBundleError("edge binding, endpoint, or identity is invalid")
        expected_id = edge_id(
            projection_id,
            rag_release_id,
            edge.subject_entity_id,
            edge.predicate,
            edge.object_entity_id,
            edge.source_movie_id,
            edge.source_field,
        )
        expected_payload = edge_payload_sha256(
            edge.edge_id,
            rag_release_id,
            edge.subject_entity_id,
            edge.predicate,
            edge.object_entity_id,
            edge.source_movie_id,
            edge.source_field,
            edge.source_value_sha256,
            edge.source_token_positions,
            edge.occurrence_count,
        )
        related_entity_id = (
            edge.subject_entity_id if edge.predicate == "ACTED_IN" else edge.object_entity_id
        )
        expected_movie_entity_id = f"movie:{edge.source_movie_id}"
        bound_movie_entity_id = (
            edge.object_entity_id if edge.predicate == "ACTED_IN" else edge.subject_entity_id
        )
        evidence_keys = occurrence_keys_by_entity[related_entity_id]
        if (
            edge.edge_id != expected_id
            or edge.edge_payload_sha256 != expected_payload
            or bound_movie_entity_id != expected_movie_entity_id
            or any(
                (
                    edge.source_movie_id,
                    edge.source_field,
                    position,
                    edge.source_value_sha256,
                )
                not in evidence_keys
                for position in edge.source_token_positions
            )
        ):
            raise GraphBundleError("edge identity or occurrence evidence is invalid")
        seen_edge_ids.add(edge.edge_id)


def _verify_entity_semantics(
    entities: Sequence[GraphEntityRecord],
    aliases_by_entity: Mapping[str, Sequence[GraphAliasRecord]],
    normalization_policy: GraphNormalizationPolicy,
) -> None:
    equivalence_converter = OpenCC(normalization_policy.equivalence_config)
    for entity in entities:
        entity_aliases = aliases_by_entity.get(entity.entity_id, ())
        if not entity_aliases:
            raise GraphBundleError(f"{entity.entity_type} semantic aliases are missing")
        if entity.projection_id != normalization_policy.projection_id:
            raise GraphBundleError("entity semantic projection policy binding is invalid")

        if entity.entity_type == "movie":
            movie_id = cast(str, entity.payload["movie_id"])
            occurrences = [
                occurrence for alias in entity_aliases for occurrence in alias.source_occurrences
            ]
            if any(occurrence.source_movie_id != movie_id for occurrence in occurrences):
                raise GraphBundleError("movie semantic alias source binding is invalid")
            chinese_titles = [
                occurrence.source_label
                for occurrence in occurrences
                if occurrence.source_field == "chinese_title"
            ]
            english_titles = [
                occurrence.source_label
                for occurrence in occurrences
                if occurrence.source_field == "english_title"
            ]
            if (
                len(chinese_titles) != 1
                or len(english_titles) > 1
                or any(occurrence.source_position != 0 for occurrence in occurrences)
            ):
                raise GraphBundleError("movie semantic title cardinality or position is invalid")
            canonical_label = chinese_titles[0]
            if (
                entity.entity_id != f"movie:{movie_id}"
                or entity.canonical_label != canonical_label
                or entity.canonical_key != normalize_query_key(canonical_label)
            ):
                raise GraphBundleError("movie semantic canonical identity is invalid")
            continue

        labels = {alias.source_label for alias in entity_aliases}
        if entity.entity_type == "genre":
            if len(labels) != 1:
                raise GraphBundleError("genre semantic label authority is ambiguous")
            canonical_label = next(iter(labels))
            if (
                entity.entity_id != genre_entity_id(canonical_label)
                or entity.canonical_label != canonical_label
                or entity.canonical_key != normalize_query_key(canonical_label)
            ):
                raise GraphBundleError("genre semantic canonical identity is invalid")
            continue

        equivalence_keys = {
            normalize_query_key(equivalence_converter.convert(label)) for label in labels
        }
        if len(equivalence_keys) != 1:
            raise GraphBundleError("person semantic equivalence keys conflict")
        equivalence_key = next(iter(equivalence_keys))
        preferred = [label for label in labels if label == equivalence_key]
        canonical_label = min(preferred or labels, key=lambda item: item.encode("utf-8"))
        if (
            entity.entity_id != person_entity_id(equivalence_key)
            or entity.canonical_key != equivalence_key
            or entity.canonical_label != canonical_label
        ):
            raise GraphBundleError("person semantic canonical identity is invalid")


def _projection_counts(
    entities: Sequence[GraphEntityRecord],
    aliases: Sequence[GraphAliasRecord],
    edges: Sequence[GraphEdgeRecord],
) -> dict[str, object]:
    entity_counts = Counter(item.entity_type for item in entities)
    alias_counts = Counter(
        "movie"
        if item.entity_id.startswith("movie:")
        else "person"
        if item.entity_id.startswith("person-name:")
        else "genre"
        for item in aliases
    )
    edge_counts = Counter(item.predicate for item in edges)
    return {
        "entities": {
            "movie": entity_counts["movie"],
            "person": entity_counts["person"],
            "genre": entity_counts["genre"],
            "total": len(entities),
        },
        "aliases": {
            "movie": alias_counts["movie"],
            "person": alias_counts["person"],
            "genre": alias_counts["genre"],
            "total": len(aliases),
        },
        "edges": {
            "DIRECTED_BY": edge_counts["DIRECTED_BY"],
            "WRITTEN_BY": edge_counts["WRITTEN_BY"],
            "ACTED_IN": edge_counts["ACTED_IN"],
            "HAS_GENRE": edge_counts["HAS_GENRE"],
            "total": len(edges),
        },
    }


def _read_movie_rows(content: bytes) -> list[dict[str, object]]:
    try:
        table = pq.read_table(pa.BufferReader(content))
    except Exception as exc:
        raise GraphBundleError("movies artifact is not readable Parquet") from exc
    expected_schema = pa.schema([(name, pa.string()) for name in MOVIE_FIELDS])
    if table.schema != expected_schema:
        raise GraphBundleError("movies artifact schema does not match the governed movie schema")
    return [cast(dict[str, object], row) for row in table.to_pylist()]


def _declared_movies_binding(manifest: Mapping[str, object]) -> Mapping[str, object]:
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise GraphBundleError("release manifest artifacts must be an array")
    matches = [
        item
        for item in artifacts
        if isinstance(item, dict) and item.get("relative_path") == _MOVIES_RELATIVE_PATH
    ]
    if len(matches) != 1:
        raise GraphBundleError("release manifest must authorize exactly one movies artifact")
    return cast(Mapping[str, object], matches[0])


def _contained_input(root: Path, candidate: Path) -> Path:
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise GraphBundleError("authorized source input is missing") from exc
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise GraphBundleError("authorized source input escapes the source root")
    return resolved


def _contained_artifact(root: Path, name: str) -> Path:
    _require_canonical_artifact_path(name)
    candidate = root / name
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise GraphBundleError(f"projection artifact is missing: {name}") from exc
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise GraphBundleError("projection artifact path escapes its bundle")
    return resolved


def _require_canonical_artifact_path(value: str) -> None:
    path = PurePosixPath(value)
    if (
        value not in _JSONL_ARTIFACT_NAMES
        or path.is_absolute()
        or len(path.parts) != 1
        or any(part in {"", ".", ".."} for part in path.parts)
        or "\\" in value
    ):
        raise GraphBundleError("projection artifact path is not canonical or contained")


def _load_canonical_object(
    content: bytes, label: str, *, require_final_newline: bool
) -> dict[str, object]:
    value = _load_strict_object(content, label)
    expected = canonical_json_bytes(value) + (b"\n" if require_final_newline else b"")
    if content != expected:
        raise GraphBundleError(f"{label} must use canonical bytes and one final newline")
    return value


def _load_strict_object(content: bytes, label: str) -> dict[str, object]:
    if content.startswith(b"\xef\xbb\xbf"):
        raise GraphBundleError(f"{label} must not contain a UTF-8 BOM")
    try:
        text = content.decode("utf-8", errors="strict")
        value = json.loads(text, object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise GraphBundleError(f"{label} is not strict UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise GraphBundleError(f"{label} is invalid JSON") from exc
    if not isinstance(value, dict):
        raise GraphBundleError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def _load_canonical_jsonl(content: bytes, label: str, schema_name: str) -> list[dict[str, object]]:
    if not content or not content.endswith(b"\n") or b"\r" in content:
        raise GraphBundleError(f"{label} must have canonical final newlines")
    records: list[dict[str, object]] = []
    for line_number, line in enumerate(content.splitlines(keepends=True), start=1):
        if not line.endswith(b"\n") or line == b"\n":
            raise GraphBundleError(f"{label} has a malformed JSONL line")
        record = _load_canonical_object(
            line, f"{label} line {line_number}", require_final_newline=True
        )
        _validate_schema(record, schema_name, f"{label} line {line_number}")
        records.append(record)
    return records


def _unique_object(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise GraphBundleError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _validate_schema(value: Mapping[str, object], name: str, label: str) -> None:
    try:
        _schema_validator(name).validate(value)
    except Exception as exc:
        raise GraphBundleError(f"{label} does not match its governed schema: {exc}") from exc


@cache
def _schema_validator(name: str) -> Draft202012Validator:
    schema = json.loads(files("hk_movie_rag.schemas").joinpath(name).read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _entity_record(value: Mapping[str, object]) -> GraphEntityRecord:
    try:
        return GraphEntityRecord(**cast(Any, dict(value)))
    except (TypeError, ValueError) as exc:
        raise GraphBundleError(f"entity record is invalid: {exc}") from exc


def _alias_record(value: Mapping[str, object]) -> GraphAliasRecord:
    try:
        fields_value = value.get("source_fields")
        occurrences_value = value.get("source_occurrences")
        if not isinstance(fields_value, list) or not isinstance(occurrences_value, list):
            raise TypeError("alias occurrence fields must be arrays")
        data = dict(value)
        data["source_fields"] = tuple(fields_value)
        data["source_occurrences"] = tuple(
            GraphOccurrenceRecord(**cast(Any, item)) for item in occurrences_value
        )
        return GraphAliasRecord(**cast(Any, data))
    except (TypeError, ValueError) as exc:
        raise GraphBundleError(f"alias record is invalid: {exc}") from exc


def _edge_record(value: Mapping[str, object]) -> GraphEdgeRecord:
    try:
        data = dict(value)
        positions = data.get("source_token_positions")
        if not isinstance(positions, list):
            raise TypeError("edge source_token_positions must be an array")
        data["source_token_positions"] = tuple(positions)
        return GraphEdgeRecord(**cast(Any, data))
    except (TypeError, ValueError) as exc:
        raise GraphBundleError(f"edge record is invalid: {exc}") from exc


def _load_yaml_mapping(content: bytes, label: str) -> Mapping[str, object]:
    try:
        text = content.decode("utf-8", errors="strict")
        value = yaml.safe_load(text)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise GraphBundleError(f"{label} is invalid strict UTF-8 YAML") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise GraphBundleError(f"{label} must be a string-keyed object")
    return cast(Mapping[str, object], value)


def _mapping(value: Mapping[str, object], key: str) -> Mapping[str, object]:
    item = value.get(key)
    if not isinstance(item, dict):
        raise GraphBundleError(f"field must be an object: {key}")
    return cast(Mapping[str, object], item)


def _required_text(value: Mapping[str, object], key: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item:
        raise GraphBundleError(f"field must be a non-empty string: {key}")
    item.encode("utf-8", errors="strict")
    return item


def _required_sha256(value: Mapping[str, object], key: str) -> str:
    item = _required_text(value, key)
    if len(item) != 64 or any(character not in "0123456789abcdef" for character in item):
        raise GraphBundleError(f"field must be a lowercase SHA-256: {key}")
    return item


def _required_int(value: Mapping[str, object], key: str, *, minimum: int) -> int:
    item = value.get(key)
    if type(item) is not int or item < minimum:
        raise GraphBundleError(f"field must be an integer >= {minimum}: {key}")
    return item


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
