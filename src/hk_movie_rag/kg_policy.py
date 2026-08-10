from __future__ import annotations

import importlib.metadata
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from opencc import OpenCC

from hk_movie_rag.kg_canonical import canonical_json_bytes
from hk_movie_rag.kg_types import (
    GraphNormalizationPolicy,
    GraphRecommendationComponent,
    GraphRecommendationPolicy,
    GraphSemanticTiebreakPolicy,
)

_OPENCC_PACKAGE = "opencc"
_OPENCC_VERSION = "1.4.1"
_EQUIVALENCE_CONFIG = "hk2t"
_SIMPLIFIED_QUERY_CONFIG = "hk2s"


def _read_canonical_object_bytes(raw: bytes) -> Mapping[str, Any]:
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("policy must be canonical UTF-8 without BOM")
    try:
        decoded = raw.decode("utf-8", errors="strict")
        value = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("policy must be strict canonical UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise TypeError("policy must be a JSON object")
    if raw != canonical_json_bytes(value) + b"\n":
        raise ValueError("policy must use canonical JSON bytes and one final newline")
    return cast(Mapping[str, Any], value)


def _require_fields(value: Mapping[str, Any], required: set[str], label: str) -> None:
    if set(value) != required:
        raise ValueError(f"{label} policy fields do not match the governed contract")


def load_graph_normalization_policy(path: Path) -> GraphNormalizationPolicy:
    return load_graph_normalization_policy_bytes(path.read_bytes())


def load_graph_normalization_policy_bytes(raw: bytes) -> GraphNormalizationPolicy:
    value = _read_canonical_object_bytes(raw)
    _require_fields(
        value,
        {
            "entity_id_max_ascii_bytes",
            "opencc",
            "policy_id",
            "projection_id",
            "query_casefold",
            "schema_version",
            "separator_pattern",
            "source_field_max_codepoints",
            "source_label_max_codepoints",
            "unicode_normalization",
        },
        "normalization",
    )
    opencc_value = value["opencc"]
    if not isinstance(opencc_value, dict):
        raise TypeError("OpenCC policy must be an object")
    _require_fields(
        opencc_value,
        {"equivalence_config", "package", "simplified_query_config", "version"},
        "OpenCC",
    )
    expected = {
        "package": _OPENCC_PACKAGE,
        "version": _OPENCC_VERSION,
        "equivalence_config": _EQUIVALENCE_CONFIG,
        "simplified_query_config": _SIMPLIFIED_QUERY_CONFIG,
    }
    if opencc_value != expected:
        raise ValueError("OpenCC package/config policy differs from the governed runtime")
    runtime_version = importlib.metadata.version(_OPENCC_PACKAGE)
    if runtime_version != _OPENCC_VERSION:
        raise ValueError("OpenCC runtime version differs from the governed policy")
    try:
        OpenCC(_EQUIVALENCE_CONFIG)
        OpenCC(_SIMPLIFIED_QUERY_CONFIG)
    except Exception as exc:
        raise ValueError("OpenCC runtime does not provide the governed configurations") from exc
    exact = {
        "entity_id_max_ascii_bytes": 256,
        "policy_id": "kg-normalization-v1",
        "projection_id": "v1.2-kg1",
        "query_casefold": "unicode-default",
        "schema_version": "1.0",
        "separator_pattern": "[、,，/;；]",
        "source_field_max_codepoints": 4096,
        "source_label_max_codepoints": 256,
        "unicode_normalization": "NFC",
    }
    if {key: value[key] for key in exact} != exact:
        raise ValueError("normalization policy values differ from the governed contract")
    return GraphNormalizationPolicy(
        entity_id_max_ascii_bytes=256,
        opencc_package=_OPENCC_PACKAGE,
        opencc_version=_OPENCC_VERSION,
        equivalence_config=_EQUIVALENCE_CONFIG,
        simplified_query_config=_SIMPLIFIED_QUERY_CONFIG,
        policy_id="kg-normalization-v1",
        projection_id="v1.2-kg1",
        query_casefold="unicode-default",
        schema_version="1.0",
        separator_pattern="[、,，/;；]",
        source_field_max_codepoints=4096,
        source_label_max_codepoints=256,
        unicode_normalization="NFC",
    )


def _component_items(
    value: object, name: str
) -> tuple[tuple[GraphRecommendationComponent, int], ...]:
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be an object")
    return tuple(
        (cast(GraphRecommendationComponent, key), cast(int, item))
        for key, item in sorted(value.items())
    )


def load_graph_recommendation_policy(path: Path) -> GraphRecommendationPolicy:
    return load_graph_recommendation_policy_bytes(path.read_bytes())


def load_graph_recommendation_policy_bytes(raw: bytes) -> GraphRecommendationPolicy:
    value = _read_canonical_object_bytes(raw)
    _require_fields(
        value,
        {
            "candidate_requires_positive_graph_score",
            "component_order",
            "contribution_caps",
            "policy_id",
            "same_role_only",
            "schema_version",
            "semantic_tiebreak",
            "weights",
        },
        "recommendation",
    )
    semantic = value["semantic_tiebreak"]
    if not isinstance(semantic, dict):
        raise TypeError("semantic_tiebreak must be an object")
    _require_fields(
        semantic,
        {
            "embedding_calls",
            "enabled",
            "max_preference_codepoints",
            "passage_kind",
            "within_equal_graph_score_only",
        },
        "semantic tiebreak",
    )
    expected = json.loads(
        '{"candidate_requires_positive_graph_score":true,"component_order":['
        '"shared_director","shared_screenwriter","shared_cast","shared_genre"],'
        '"contribution_caps":{"shared_cast":3,"shared_genre":2},'
        '"policy_id":"kg-recommendation-v1","same_role_only":true,"schema_version":"1.0",'
        '"semantic_tiebreak":{"embedding_calls":1,"enabled":true,'
        '"max_preference_codepoints":500,"passage_kind":"movie_metadata",'
        '"within_equal_graph_score_only":true},"weights":{"shared_cast":2,'
        '"shared_director":5,"shared_genre":1,"shared_screenwriter":4}}'
    )
    if value != expected:
        raise ValueError("recommendation policy values differ from the governed contract")
    components = tuple(cast(list[str], value["component_order"]))
    return GraphRecommendationPolicy(
        candidate_requires_positive_graph_score=True,
        component_order=cast(tuple[GraphRecommendationComponent, ...], components),
        contribution_caps=_component_items(value["contribution_caps"], "contribution_caps"),
        policy_id="kg-recommendation-v1",
        same_role_only=True,
        schema_version="1.0",
        semantic_tiebreak=GraphSemanticTiebreakPolicy(
            embedding_calls=1,
            enabled=True,
            max_preference_codepoints=500,
            passage_kind="movie_metadata",
            within_equal_graph_score_only=True,
        ),
        weights=_component_items(value["weights"], "weights"),
    )
