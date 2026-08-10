from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import hk_movie_rag.kg_bundle as kg_bundle_module
from hk_movie_rag.cli import main
from hk_movie_rag.kg_bundle import (
    GRAPH_ARTIFACT_NAMES,
    GraphBundleError,
    bind_graph_projection_authority,
    build_graph_projection,
    verify_graph_projection,
)
from hk_movie_rag.kg_canonical import (
    canonical_json_bytes,
    edge_id,
    edge_payload_sha256,
    sha256_hex,
)
from hk_movie_rag.kg_policy import load_graph_normalization_policy
from hk_movie_rag.kg_projection import derive_graph_projection

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NORMALIZATION_POLICY = PROJECT_ROOT / "config" / "kg" / "normalization.v1.json"
RECOMMENDATION_POLICY = PROJECT_ROOT / "config" / "kg" / "recommendation.v1.json"
MOVIE_FIELDS = (
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
    "data_source",
)


def test_projection_build_is_byte_identical_and_preserves_governed_semantics(
    tmp_path: Path,
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    first = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "first",
    )
    second = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "second",
    )

    assert first.projection_digest == second.projection_digest
    for name in GRAPH_ARTIFACT_NAMES:
        assert (first.output_dir / name).read_bytes() == (second.output_dir / name).read_bytes()

    verified = verify_graph_projection(first.manifest_path)
    assert verified.projection_id == "v1.2-kg1"
    assert verified.rag_release_id == "tiny-rag-release"
    assert verified.manifest["expected_counts"] == {
        "aliases": {"genre": 2, "movie": 3, "person": 4, "total": 9},
        "edges": {
            "ACTED_IN": 3,
            "DIRECTED_BY": 2,
            "HAS_GENRE": 3,
            "WRITTEN_BY": 2,
            "total": 10,
        },
        "entities": {"genre": 2, "movie": 2, "person": 3, "total": 7},
    }
    entities = _jsonl(verified.entities_path)
    aliases = _jsonl(verified.aliases_path)
    edges = _jsonl(verified.edges_path)
    dragon = next(item for item in entities if item["canonical_key"] == "臺")
    assert dragon["canonical_label"] == "臺"
    assert {item["predicate"] for item in edges} == {
        "DIRECTED_BY",
        "WRITTEN_BY",
        "ACTED_IN",
        "HAS_GENRE",
    }
    repeated_director = next(
        item
        for item in edges
        if item["predicate"] == "DIRECTED_BY" and item["source_movie_id"] == "tiny-001"
    )
    assert repeated_director["source_token_positions"] == [0, 2]
    assert repeated_director["occurrence_count"] == 2
    same_title = next(
        item
        for item in aliases
        if item["entity_id"] == "movie:tiny-002" and item["source_label"] == "同名"
    )
    assert same_title["source_fields"] == ["chinese_title", "english_title"]
    assert same_title["occurrence_count"] == 2
    repeated_alias = next(
        item
        for item in aliases
        if item["entity_id"] == dragon["entity_id"] and item["source_label"] == "臺"
    )
    assert repeated_alias["occurrence_count"] == 5
    assert repeated_alias["source_fields"] == ["cast", "director", "screenwriter"]


def test_pure_projection_rejects_duplicate_movies_and_out_of_policy_values() -> None:
    rows = tiny_movie_rows()
    policy = load_graph_normalization_policy(NORMALIZATION_POLICY)
    with pytest.raises(ValueError, match="duplicate movie_id"):
        derive_graph_projection(
            [rows[0], rows[0]],
            projection_id="v1.2-kg1",
            rag_release_id="tiny-rag-release",
            policy=policy,
        )
    overlong = dict(rows[0], director="甲" * 257)
    with pytest.raises(ValueError, match="256"):
        derive_graph_projection(
            [overlong],
            projection_id="v1.2-kg1",
            rag_release_id="tiny-rag-release",
            policy=policy,
        )


def test_verifier_rejects_tamper_noncanonical_manifest_and_uncontained_paths(
    tmp_path: Path,
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    result = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "bundle",
    )
    original = result.manifest_path.read_bytes()
    manifest = json.loads(original)

    result.aliases_path.write_bytes(result.aliases_path.read_bytes() + b" ")
    with pytest.raises(GraphBundleError, match="alias|artifact|canonical|SHA|size"):
        verify_graph_projection(result.manifest_path)
    result = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "restored-bundle",
    )
    original = result.manifest_path.read_bytes()

    for bad_path in ("../kg_edges.jsonl", str((tmp_path / "outside.jsonl").resolve())):
        candidate = json.loads(original)
        candidate["artifacts"][1]["path"] = bad_path
        result.manifest_path.write_bytes(canonical_json_bytes(candidate) + b"\n")
        with pytest.raises(GraphBundleError, match="path|artifact"):
            verify_graph_projection(result.manifest_path)

    extra = json.loads(original)
    extra["artifacts"].append(
        {"path": "kg_projection_manifest.json", "row_count": 1, "sha256": "0" * 64, "size_bytes": 1}
    )
    result.manifest_path.write_bytes(canonical_json_bytes(extra) + b"\n")
    with pytest.raises(GraphBundleError, match="artifact|manifest"):
        verify_graph_projection(result.manifest_path)

    result.manifest_path.write_bytes(b'{"schema_version":"1.0","schema_version":"1.0"}\n')
    with pytest.raises(GraphBundleError, match="duplicate"):
        verify_graph_projection(result.manifest_path)
    result.manifest_path.write_bytes(json.dumps(manifest, indent=2).encode("utf-8") + b"\n")
    with pytest.raises(GraphBundleError, match="canonical"):
        verify_graph_projection(result.manifest_path)
    result.manifest_path.write_bytes(original.rstrip(b"\n"))
    with pytest.raises(GraphBundleError, match="newline|canonical"):
        verify_graph_projection(result.manifest_path)


def test_verifier_rejects_missing_endpoint_even_when_manifest_is_rebound(tmp_path: Path) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    result = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "bundle",
    )
    manifest = json.loads(result.manifest_path.read_bytes())
    edges = _jsonl(result.edges_path)
    edge = edges[0]
    edge["subject_entity_id"] = "person-name:" + "f" * 64
    edge["edge_id"] = edge_id(
        edge["projection_id"],
        edge["rag_release_id"],
        edge["subject_entity_id"],
        edge["predicate"],
        edge["object_entity_id"],
        edge["source_movie_id"],
        edge["source_field"],
    )
    edge["edge_payload_sha256"] = edge_payload_sha256(
        edge["edge_id"],
        edge["rag_release_id"],
        edge["subject_entity_id"],
        edge["predicate"],
        edge["object_entity_id"],
        edge["source_movie_id"],
        edge["source_field"],
        edge["source_value_sha256"],
        edge["source_token_positions"],
        edge["occurrence_count"],
    )
    edges[0] = edge
    edge_bytes = b"".join(canonical_json_bytes(item) + b"\n" for item in edges)
    result.edges_path.write_bytes(edge_bytes)
    artifact = next(item for item in manifest["artifacts"] if item["path"] == "kg_edges.jsonl")
    artifact["sha256"] = hashlib.sha256(edge_bytes).hexdigest()
    artifact["size_bytes"] = len(edge_bytes)
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    manifest["projection_digest"] = sha256_hex(
        "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
    )
    result.manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")

    with pytest.raises(GraphBundleError, match="endpoint|edge"):
        verify_graph_projection(result.manifest_path)


@pytest.mark.parametrize("operation", ["verify", "bind"])
def test_semantic_person_label_tamper_is_rejected_after_digest_rebinding(
    tmp_path: Path, operation: str
) -> None:
    result = _build_tiny_projection(tmp_path)
    entities = _jsonl(result.entities_path)
    person = next(item for item in entities if item["canonical_key"] == "臺")
    person["canonical_label"] = "台"
    _rewrite_artifact_and_manifest(result, "kg_entities.jsonl", entities)

    with pytest.raises(GraphBundleError, match="person|semantic|canonical"):
        if operation == "verify":
            verify_graph_projection(result.manifest_path)
        else:
            bind_graph_projection_authority(
                result.manifest_path, tmp_path / "forged-authority.json"
            )


def test_semantic_alias_simplified_key_tamper_is_rejected_after_digest_rebinding(
    tmp_path: Path,
) -> None:
    result = _build_tiny_projection(tmp_path)
    aliases = _jsonl(result.aliases_path)
    alias = next(item for item in aliases if item["source_label"] == "臺")
    alias["simplified_query_key"] = "wrong"
    _rewrite_artifact_and_manifest(result, "kg_aliases.jsonl", aliases)

    with pytest.raises(GraphBundleError, match="alias|simplified|semantic"):
        verify_graph_projection(result.manifest_path)


@pytest.mark.parametrize("operation", ["verify", "bind"])
def test_duplicate_english_title_source_slot_is_rejected_after_full_rebinding(
    tmp_path: Path, operation: str
) -> None:
    result = _build_tiny_projection(tmp_path)
    aliases = _jsonl(result.aliases_path)
    forged_label = "Forged English Title"
    occurrence = {
        "source_field": "english_title",
        "source_label": forged_label,
        "source_movie_id": "tiny-001",
        "source_position": 0,
        "source_value_sha256": sha256_hex(
            "hk-movie-kg/source-value/v1", forged_label.encode("utf-8")
        ),
    }
    forged_alias = {
        "alias_id": sha256_hex(
            "hk-movie-kg/alias-id/v1",
            canonical_json_bytes(["v1.2-kg1", "movie:tiny-001", forged_label]),
        ),
        "entity_id": "movie:tiny-001",
        "evidence_set_sha256": sha256_hex(
            "hk-movie-kg/evidence-set/v1", canonical_json_bytes([occurrence])
        ),
        "normalized_exact_key": "forged english title",
        "occurrence_count": 1,
        "projection_id": "v1.2-kg1",
        "simplified_query_key": "forged english title",
        "source_fields": ["english_title"],
        "source_label": forged_label,
        "source_occurrences": [occurrence],
    }
    aliases.append(forged_alias)
    aliases.sort(
        key=lambda item: (
            item["entity_id"],
            item["source_label"].encode("utf-8"),
            item["alias_id"],
        )
    )
    manifest = json.loads(result.manifest_path.read_bytes())
    expected_counts = manifest["expected_counts"]
    expected_counts["aliases"]["movie"] += 1
    expected_counts["aliases"]["total"] += 1
    _rewrite_artifact_and_manifest(
        result,
        "kg_aliases.jsonl",
        aliases,
        manifest_updates={"expected_counts": expected_counts},
    )

    authority = tmp_path / "forged-authority.json"
    with pytest.raises(GraphBundleError, match="source slot|title|occurrence|semantic"):
        if operation == "verify":
            verify_graph_projection(result.manifest_path)
        else:
            bind_graph_projection_authority(result.manifest_path, authority)
    assert not authority.exists()


def test_duplicate_source_slot_inside_one_alias_is_rejected_after_full_rebinding(
    tmp_path: Path,
) -> None:
    result = _build_tiny_projection(tmp_path)
    aliases = _jsonl(result.aliases_path)
    alias = next(item for item in aliases if item["source_label"] == "Dragon Gate")
    alias["source_occurrences"].append(dict(alias["source_occurrences"][0]))
    alias["occurrence_count"] = 2
    alias["evidence_set_sha256"] = sha256_hex(
        "hk-movie-kg/evidence-set/v1",
        canonical_json_bytes(alias["source_occurrences"]),
    )
    _rewrite_artifact_and_manifest(result, "kg_aliases.jsonl", aliases)

    with pytest.raises(GraphBundleError, match="source slot|occurrence|semantic"):
        verify_graph_projection(result.manifest_path)


@pytest.mark.parametrize("entity_type", ["movie", "genre"])
def test_movie_and_genre_semantic_tamper_is_rejected_after_digest_rebinding(
    tmp_path: Path, entity_type: str
) -> None:
    result = _build_tiny_projection(tmp_path)
    entities = _jsonl(result.entities_path)
    entity = next(item for item in entities if item["entity_type"] == entity_type)
    entity["canonical_key"] = "wrong"
    _rewrite_artifact_and_manifest(result, "kg_entities.jsonl", entities)

    with pytest.raises(GraphBundleError, match=f"{entity_type}|semantic|canonical"):
        verify_graph_projection(result.manifest_path)


def test_rag_movie_set_digest_is_recomputed_from_movie_entities(tmp_path: Path) -> None:
    result = _build_tiny_projection(tmp_path)
    _rewrite_manifest(result.manifest_path, {"rag_movie_set_sha256": "b" * 64})

    with pytest.raises(GraphBundleError, match="movie-set|movie set|RAG"):
        verify_graph_projection(result.manifest_path)


def test_manifest_policy_hashes_must_match_packaged_policy_bytes(tmp_path: Path) -> None:
    result = _build_tiny_projection(tmp_path)
    _rewrite_manifest(result.manifest_path, {"normalization_policy_sha256": "f" * 64})

    with pytest.raises(GraphBundleError, match="normalization policy"):
        verify_graph_projection(result.manifest_path)


def test_build_hashes_and_parses_each_input_from_one_byte_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    input_paths = {
        (source_root / "data/release/v1.2/release_manifest.json").resolve(),
        (source_root / "data/release/v1.2/movies.parquet").resolve(),
        rag_config.resolve(),
        NORMALIZATION_POLICY.resolve(),
        RECOMMENDATION_POLICY.resolve(),
    }
    calls: Counter[Path] = Counter()
    original_read_bytes = Path.read_bytes

    def counted_read_bytes(path: Path) -> bytes:
        resolved = path.resolve()
        if resolved in input_paths:
            calls[resolved] += 1
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "snapshot-build",
    )

    assert calls == Counter({path: 1 for path in input_paths})


def test_movies_parquet_parse_uses_the_exact_hashed_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    movies_path = (source_root / "data/release/v1.2/movies.parquet").resolve()
    replacement_rows = tiny_movie_rows()
    replacement_rows[0] = {**replacement_rows[0], "chinese_title": "惡意替換"}
    replacement_bytes = _parquet_bytes(replacement_rows)
    original_read_bytes = Path.read_bytes
    replaced = False

    def replace_after_snapshot(path: Path) -> bytes:
        nonlocal replaced
        content = original_read_bytes(path)
        if path.resolve() == movies_path and not replaced:
            replaced = True
            movies_path.write_bytes(replacement_bytes)
        return content

    monkeypatch.setattr(Path, "read_bytes", replace_after_snapshot)
    result = build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "snapshot-build",
    )
    movies = [item for item in _jsonl(result.entities_path) if item["entity_type"] == "movie"]

    assert replaced is True
    assert (
        next(item for item in movies if item["entity_id"] == "movie:tiny-001")["canonical_label"]
        == "龍門"
    )


def test_existing_output_directory_fails_without_partial_publication(tmp_path: Path) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    output = tmp_path / "existing-output"
    output.mkdir()

    with pytest.raises(GraphBundleError, match="output.*exists|already exists"):
        build_graph_projection(
            source_root,
            rag_config,
            NORMALIZATION_POLICY,
            RECOMMENDATION_POLICY,
            output,
        )

    assert list(output.iterdir()) == []
    assert not any(path.name.startswith(".existing-output.staging-") for path in tmp_path.iterdir())


def test_staging_is_removed_when_prepublication_verification_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    output = tmp_path / "unpublished-output"

    def reject_staged_bundle(manifest_path: Path, **_: object) -> Any:
        assert manifest_path.parent.name.startswith(".unpublished-output.staging-")
        raise GraphBundleError("injected prepublication rejection")

    monkeypatch.setattr(kg_bundle_module, "verify_graph_projection", reject_staged_bundle)
    with pytest.raises(GraphBundleError, match="injected prepublication rejection"):
        build_graph_projection(
            source_root,
            rag_config,
            NORMALIZATION_POLICY,
            RECOMMENDATION_POLICY,
            output,
        )

    assert not output.exists()
    assert not any(
        path.name.startswith(".unpublished-output.staging-") for path in tmp_path.iterdir()
    )


def test_existing_artifact_symlink_never_modifies_external_target(tmp_path: Path) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    output = tmp_path / "symlink-output"
    output.mkdir()
    external = tmp_path / "external-sentinel.jsonl"
    external.write_bytes(b"external-sentinel\n")
    linked_artifact = output / "kg_entities.jsonl"
    _symlink_or_hardlink(linked_artifact, external)

    with pytest.raises(GraphBundleError, match="output.*exists|already exists|artifact"):
        build_graph_projection(
            source_root,
            rag_config,
            NORMALIZATION_POLICY,
            RECOMMENDATION_POLICY,
            output,
        )

    assert external.read_bytes() == b"external-sentinel\n"
    assert linked_artifact.samefile(external)


def test_authority_binding_atomically_replaces_symlink_without_following_it(
    tmp_path: Path,
) -> None:
    result = _build_tiny_projection(tmp_path)
    external = tmp_path / "external-authority-sentinel.json"
    external.write_bytes(b"external-sentinel\n")
    authority = tmp_path / "authority.json"
    _symlink_or_hardlink(authority, external)

    bind_graph_projection_authority(result.manifest_path, authority)

    assert external.read_bytes() == b"external-sentinel\n"
    assert authority.is_symlink() is False
    assert authority.samefile(external) is False
    assert authority.read_bytes() == result.manifest_bytes


def test_source_policy_authority_and_cli_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    output = tmp_path / "cli-output"
    _run_cli(
        [
            "build-kg-projection",
            "--source-root",
            str(source_root),
            "--rag-config",
            str(rag_config),
            "--normalization-policy",
            str(NORMALIZATION_POLICY),
            "--recommendation-policy",
            str(RECOMMENDATION_POLICY),
            "--output",
            str(output),
        ]
    )
    built = json.loads(capsys.readouterr().out)
    assert built["projection_id"] == "v1.2-kg1"
    assert built["entity_count"] == 7
    assert built["alias_count"] == 9
    assert built["edge_count"] == 10

    manifest_path = output / "kg_projection_manifest.json"
    authority_path = tmp_path / "authority.json"
    bind_graph_projection_authority(manifest_path, authority_path)
    assert authority_path.read_bytes() == manifest_path.read_bytes()
    bind_graph_projection_authority(manifest_path, authority_path, check=True)
    authority_path.write_bytes(b"{}\n")
    with pytest.raises(GraphBundleError, match="drift"):
        bind_graph_projection_authority(manifest_path, authority_path, check=True)
    with pytest.raises(GraphBundleError, match="authority"):
        verify_graph_projection(manifest_path, expected_authority_path=authority_path)

    cli_authority = tmp_path / "cli-authority.json"
    _run_cli(
        [
            "bind-kg-projection-authority",
            str(manifest_path),
            str(cli_authority),
        ]
    )
    assert json.loads(capsys.readouterr().out) == {
        "authority": str(cli_authority),
        "checked": False,
    }
    _run_cli(
        [
            "bind-kg-projection-authority",
            str(manifest_path),
            str(cli_authority),
            "--check",
        ]
    )
    assert json.loads(capsys.readouterr().out) == {
        "authority": str(cli_authority),
        "checked": True,
    }

    _run_cli(["verify-kg-projection", str(manifest_path)])
    verified = json.loads(capsys.readouterr().out)
    assert verified == {
        "alias_count": 9,
        "edge_count": 10,
        "entity_count": 7,
        "projection_digest": built["projection_digest"],
        "projection_id": "v1.2-kg1",
        "rag_release_id": "tiny-rag-release",
        "valid": True,
    }

    movies = source_root / "data" / "release" / "v1.2" / "movies.parquet"
    movies.write_bytes(movies.read_bytes() + b"tamper")
    with pytest.raises(GraphBundleError, match="movies artifact"):
        build_graph_projection(
            source_root,
            rag_config,
            NORMALIZATION_POLICY,
            RECOMMENDATION_POLICY,
            tmp_path / "tampered-source",
        )
    policy_source, policy_config = write_tiny_authorized_release(tmp_path / "policy-source")
    bad_policy = tmp_path / "normalization.json"
    bad_policy.write_bytes(NORMALIZATION_POLICY.read_bytes().replace(b"4096", b"4095"))
    with pytest.raises(ValueError, match="policy"):
        build_graph_projection(
            policy_source,
            policy_config,
            bad_policy,
            RECOMMENDATION_POLICY,
            tmp_path / "tampered-policy",
        )


def write_tiny_authorized_release(root: Path) -> tuple[Path, Path]:
    release_dir = root / "data" / "release" / "v1.2"
    release_dir.mkdir(parents=True)
    table = pa.Table.from_pylist(
        tiny_movie_rows(), schema=pa.schema([(name, pa.string()) for name in MOVIE_FIELDS])
    )
    movies_path = release_dir / "movies.parquet"
    pq.write_table(table, movies_path)
    movies_bytes = movies_path.read_bytes()
    manifest = {
        "artifacts": [
            {
                "relative_path": "data/release/v1.2/movies.parquet",
                "row_count": len(tiny_movie_rows()),
                "schema_path": "schemas/movie.schema.json",
                "sha256": hashlib.sha256(movies_bytes).hexdigest(),
                "size_bytes": len(movies_bytes),
            }
        ],
        "expected_counts": {
            "audit_rows": 0,
            "pilot_movies": 0,
            "quarantine_movies": 0,
            "release_movies": len(tiny_movie_rows()),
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
    manifest_path = release_dir / "release_manifest.json"
    manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")
    rag_config = root / "rag_demo.yaml"
    rag_config.write_text(
        'schema_version: "1.1"\n'
        "rag_release_id: tiny-rag-release\n"
        f"parent_release_manifest_sha256: {hashlib.sha256(manifest_path.read_bytes()).hexdigest()}\n",
        encoding="utf-8",
        newline="\n",
    )
    return root, rag_config


def tiny_movie_rows() -> list[dict[str, str]]:
    return [
        {
            "movie_id": "tiny-001",
            "chinese_title": "龍門",
            "english_title": "Dragon Gate",
            "release_date": "2000-01-01",
            "production_region": "香港",
            "director": "台、 、臺",
            "screenwriter": "臺、臺",
            "cast": "臺,李小龍",
            "genre": "動作、喜劇",
            "runtime_minutes": "90",
            "production_company": "甲公司",
            "data_source": "fixture",
        },
        {
            "movie_id": "tiny-002",
            "chinese_title": "同名",
            "english_title": "同名",
            "release_date": "2001-01-01",
            "production_region": "香港",
            "director": "臺",
            "screenwriter": "編劇甲",
            "cast": "台",
            "genre": "喜劇",
            "runtime_minutes": "91",
            "production_company": "乙公司",
            "data_source": "fixture",
        },
    ]


def _build_tiny_projection(tmp_path: Path) -> Any:
    source_root, rag_config = write_tiny_authorized_release(tmp_path / "source")
    return build_graph_projection(
        source_root,
        rag_config,
        NORMALIZATION_POLICY,
        RECOMMENDATION_POLICY,
        tmp_path / "bundle",
    )


def _rewrite_artifact_and_manifest(
    result: Any,
    artifact_name: str,
    records: list[dict[str, Any]],
    *,
    manifest_updates: dict[str, Any] | None = None,
) -> None:
    artifact_path = result.output_dir / artifact_name
    artifact_bytes = b"".join(canonical_json_bytes(record) + b"\n" for record in records)
    artifact_path.write_bytes(artifact_bytes)
    manifest = json.loads(result.manifest_path.read_bytes())
    artifact = next(item for item in manifest["artifacts"] if item["path"] == artifact_name)
    artifact.update(
        {
            "row_count": len(records),
            "sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "size_bytes": len(artifact_bytes),
        }
    )
    if manifest_updates:
        manifest.update(manifest_updates)
    _write_rebound_manifest(result.manifest_path, manifest)


def _rewrite_manifest(manifest_path: Path, updates: dict[str, Any]) -> None:
    manifest = json.loads(manifest_path.read_bytes())
    manifest.update(updates)
    _write_rebound_manifest(manifest_path, manifest)


def _write_rebound_manifest(manifest_path: Path, manifest: dict[str, Any]) -> None:
    digest_input = {key: value for key, value in manifest.items() if key != "projection_digest"}
    manifest["projection_digest"] = sha256_hex(
        "hk-movie-kg/projection/v1", canonical_json_bytes(digest_input)
    )
    manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")


def _parquet_bytes(rows: list[dict[str, str]]) -> bytes:
    table = pa.Table.from_pylist(
        rows, schema=pa.schema([(name, pa.string()) for name in MOVIE_FIELDS])
    )
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    return sink.getvalue().to_pybytes()


def _symlink_or_hardlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        link.hardlink_to(target)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _run_cli(argv: list[str]) -> None:
    original = sys.argv
    try:
        sys.argv = ["hk-movie-rag", *argv]
        main()
    finally:
        sys.argv = original
