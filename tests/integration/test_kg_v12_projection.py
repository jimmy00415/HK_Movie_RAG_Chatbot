from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from hk_movie_rag.kg_bundle import (
    GRAPH_ARTIFACT_NAMES,
    build_graph_projection,
    verify_graph_projection,
)
from hk_movie_rag.kg_canonical import normalize_source_label, split_source_value
from hk_movie_rag.kg_policy import load_graph_normalization_policy

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RAG_CONFIG = PROJECT_ROOT / "config" / "rag_demo.yaml"
NORMALIZATION_POLICY = PROJECT_ROOT / "config" / "kg" / "normalization.v1.json"
RECOMMENDATION_POLICY = PROJECT_ROOT / "config" / "kg" / "recommendation.v1.json"
PACKAGED_AUTHORITY = (
    PROJECT_ROOT / "src" / "hk_movie_rag" / "authorities" / "kg_projection_v1_2_kg1.json"
)
EXPECTED_PROJECTION_DIGEST = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
EXPECTED_ARTIFACTS = [
    {
        "path": "kg_aliases.jsonl",
        "row_count": 14602,
        "sha256": "2fc3a211e12fb002e7dcf3bbe416e19fc196dd89d45b5d9e1892dd8c2026ec59",
        "size_bytes": 14470601,
    },
    {
        "path": "kg_edges.jsonl",
        "row_count": 32083,
        "sha256": "dd15f266060ad86cec3856ec27fcdd908c5a2e6b5a77eea75bfeeffd6741456e",
        "size_bytes": 18503150,
    },
    {
        "path": "kg_entities.jsonl",
        "row_count": 10730,
        "sha256": "58d0cc52c0a2a7428d62ee26f2ee7870d04afb9319b5363dde3245c253b1f201",
        "size_bytes": 3785102,
    },
]


def test_real_v12_projection_matches_governed_authority(tmp_path: Path) -> None:
    configured = os.environ.get("HK_MOVIE_RAG_SOURCE_ROOT")
    if not configured:
        pytest.skip("HK_MOVIE_RAG_SOURCE_ROOT is absent; governed v1.2 source is opt-in")
    source_root = Path(configured).resolve(strict=True)
    first = build_graph_projection(
        source_root, RAG_CONFIG, NORMALIZATION_POLICY, RECOMMENDATION_POLICY, tmp_path / "first"
    )
    second = build_graph_projection(
        source_root, RAG_CONFIG, NORMALIZATION_POLICY, RECOMMENDATION_POLICY, tmp_path / "second"
    )
    for name in GRAPH_ARTIFACT_NAMES:
        assert (first.output_dir / name).read_bytes() == (second.output_dir / name).read_bytes()

    authority_bytes = PACKAGED_AUTHORITY.read_bytes()
    assert first.manifest_bytes == authority_bytes
    assert second.manifest_bytes == authority_bytes
    first_verified = verify_graph_projection(
        first.manifest_path, expected_authority_path=PACKAGED_AUTHORITY
    )
    second_verified = verify_graph_projection(
        second.manifest_path, expected_authority_path=PACKAGED_AUTHORITY
    )
    assert first_verified.projection_digest == EXPECTED_PROJECTION_DIGEST
    assert second_verified.projection_digest == EXPECTED_PROJECTION_DIGEST

    manifest = json.loads(first.manifest_bytes)
    assert manifest["projection_digest"] == EXPECTED_PROJECTION_DIGEST
    assert manifest["artifacts"] == EXPECTED_ARTIFACTS
    assert (
        manifest["release_manifest_file_sha256"]
        == "e9842db33208e7146d78d86689b13f81fffcf41288d79d84e599b93050445e2c"
    )
    assert (
        manifest["upstream_source_manifest_sha256"]
        == "cbd529e126e8b72dccac302d9746fcfa63318caecbcda24548c05e282e13f974"
    )
    assert (
        manifest["movies_artifact_sha256"]
        == "c3f7b30a6305dec7f2cabca1397974012fc8dcfba9ee96ec69fe385dfdd3a58f"
    )
    assert (source_root / "data/release/v1.2/movies.parquet").stat().st_size == 297665
    assert (
        manifest["rag_config_sha256"]
        == "81a3794b29a2e02048a7e2b4bd7b3c1e38c82491b60132c0a04c75c4ba1ce0d0"
    )
    assert manifest["expected_counts"] == {
        "entities": {"movie": 4658, "person": 6039, "genre": 33, "total": 10730},
        "aliases": {"movie": 8526, "person": 6043, "genre": 33, "total": 14602},
        "edges": {
            "DIRECTED_BY": 5185,
            "WRITTEN_BY": 6969,
            "ACTED_IN": 13740,
            "HAS_GENRE": 6189,
            "total": 32083,
        },
    }

    entities = _jsonl(first.entities_path)
    aliases = _jsonl(first.aliases_path)
    edges = _jsonl(first.edges_path)
    assert Counter(item["entity_type"] for item in entities) == {
        "movie": 4658,
        "person": 6039,
        "genre": 33,
    }
    assert Counter(item["predicate"] for item in edges) == {
        "DIRECTED_BY": 5185,
        "WRITTEN_BY": 6969,
        "ACTED_IN": 13740,
        "HAS_GENRE": 6189,
    }
    assert (
        sum(item["occurrence_count"] - 1 for item in edges if item["predicate"] == "WRITTEN_BY")
        == 14
    )
    person_spellings: dict[str, set[str]] = defaultdict(set)
    simplified_people: dict[str, set[str]] = defaultdict(set)
    for item in aliases:
        if str(item["entity_id"]).startswith("person-name:"):
            person_spellings[item["entity_id"]].add(item["source_label"])
            simplified_people[item["simplified_query_key"]].add(item["entity_id"])
    assert sum(len(labels) > 1 for labels in person_spellings.values()) == 4
    assert sum(len(entity_ids) > 1 for entity_ids in simplified_people.values()) == 3
    assert (
        sum(
            item["entity_id"].startswith("movie:")
            and item["occurrence_count"] == 2
            and item["source_fields"] == ["chinese_title", "english_title"]
            for item in aliases
        )
        == 16
    )

    policy = load_graph_normalization_policy(NORMALIZATION_POLICY)
    rows = pq.read_table(source_root / "data/release/v1.2/movies.parquet").to_pylist()
    for row in rows:
        for field in (
            "chinese_title",
            "english_title",
            "director",
            "screenwriter",
            "cast",
            "genre",
        ):
            value = row[field]
            assert isinstance(value, str)
            assert len(value) <= policy.source_field_max_codepoints
            labels = (
                ((0, normalize_source_label(value)),)
                if field in {"chinese_title", "english_title"} and normalize_source_label(value)
                else split_source_value(value)
                if field not in {"chinese_title", "english_title"}
                else ()
            )
            assert all(len(label) <= policy.source_label_max_codepoints for _, label in labels)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
