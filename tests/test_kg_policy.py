from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NORMALIZATION_BYTES = (
    b'{"entity_id_max_ascii_bytes":256,"opencc":{"equivalence_config":"hk2t",'
    b'"package":"opencc","simplified_query_config":"hk2s","version":"1.4.1"},'
    b'"policy_id":"kg-normalization-v1","projection_id":"v1.2-kg1",'
    b'"query_casefold":"unicode-default","schema_version":"1.0",'
    b'"separator_pattern":"[\xe3\x80\x81,\xef\xbc\x8c/;\xef\xbc\x9b]",'
    b'"source_field_max_codepoints":4096,"source_label_max_codepoints":256,'
    b'"unicode_normalization":"NFC"}\n'
)
RECOMMENDATION_BYTES = (
    b'{"candidate_requires_positive_graph_score":true,"component_order":['
    b'"shared_director","shared_screenwriter","shared_cast","shared_genre"],'
    b'"contribution_caps":{"shared_cast":3,"shared_genre":2},'
    b'"policy_id":"kg-recommendation-v1","same_role_only":true,"schema_version":"1.0",'
    b'"semantic_tiebreak":{"embedding_calls":1,"enabled":true,'
    b'"max_preference_codepoints":500,"passage_kind":"movie_metadata",'
    b'"within_equal_graph_score_only":true},"weights":{"shared_cast":2,'
    b'"shared_director":5,"shared_genre":1,"shared_screenwriter":4}}\n'
)


def test_policy_files_are_exact_canonical_bytes_and_packaged_mirrors() -> None:
    pairs = (
        (
            ROOT / "config/kg/normalization.v1.json",
            ROOT / "src/hk_movie_rag/policies/kg_normalization_v1.json",
            NORMALIZATION_BYTES,
        ),
        (
            ROOT / "config/kg/recommendation.v1.json",
            ROOT / "src/hk_movie_rag/policies/kg_recommendation_v1.json",
            RECOMMENDATION_BYTES,
        ),
    )
    for root_path, packaged_path, expected in pairs:
        assert root_path.read_bytes() == expected
        assert packaged_path.read_bytes() == expected
        assert root_path.read_bytes() == packaged_path.read_bytes()
        assert not expected.startswith(b"\xef\xbb\xbf")
        assert expected.endswith(b"\n") and not expected.endswith(b"\n\n")


def test_normalization_policy_loads_runtime_bound_opencc_and_is_frozen() -> None:
    from hk_movie_rag.kg_policy import load_graph_normalization_policy

    policy = load_graph_normalization_policy(ROOT / "config/kg/normalization.v1.json")

    assert policy.policy_id == "kg-normalization-v1"
    assert policy.projection_id == "v1.2-kg1"
    assert policy.opencc_package == "opencc"
    assert policy.opencc_version == "1.4.1"
    assert policy.equivalence_config == "hk2t"
    assert policy.simplified_query_config == "hk2s"
    assert policy.equivalence_key("衞") == "衛"
    assert policy.simplified_query_key("成龍") == "成龙"
    with pytest.raises(FrozenInstanceError):
        policy.policy_id = "changed"  # type: ignore[misc]


def test_policy_byte_loaders_match_path_loaders_without_filesystem_adapters() -> None:
    from hk_movie_rag.kg_policy import (
        load_graph_normalization_policy,
        load_graph_normalization_policy_bytes,
        load_graph_recommendation_policy,
        load_graph_recommendation_policy_bytes,
    )

    assert load_graph_normalization_policy_bytes(
        NORMALIZATION_BYTES
    ) == load_graph_normalization_policy(ROOT / "config/kg/normalization.v1.json")
    assert load_graph_recommendation_policy_bytes(
        RECOMMENDATION_BYTES
    ) == load_graph_recommendation_policy(ROOT / "config/kg/recommendation.v1.json")


@pytest.mark.parametrize(
    ("section", "key", "value"),
    (
        ("opencc", "package", "not-opencc"),
        ("opencc", "version", "1.4.0"),
        ("opencc", "equivalence_config", "t2hk"),
        ("opencc", "simplified_query_config", "t2s"),
    ),
)
def test_normalization_policy_rejects_runtime_package_or_config_drift(
    tmp_path: Path, section: str, key: str, value: str
) -> None:
    from hk_movie_rag.kg_policy import load_graph_normalization_policy

    document = json.loads(NORMALIZATION_BYTES)
    document[section][key] = value
    path = tmp_path / "normalization.json"
    path.write_text(
        json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(ValueError, match="OpenCC"):
        load_graph_normalization_policy(path)


def test_policy_loaders_reject_noncanonical_or_extra_fields(tmp_path: Path) -> None:
    from hk_movie_rag.kg_policy import (
        load_graph_normalization_policy,
        load_graph_recommendation_policy,
    )

    normalization = tmp_path / "normalization.json"
    normalization.write_bytes(NORMALIZATION_BYTES.rstrip(b"\n"))
    with pytest.raises(ValueError, match="canonical"):
        load_graph_normalization_policy(normalization)

    recommendation_document = json.loads(RECOMMENDATION_BYTES)
    recommendation_document["unexpected"] = True
    recommendation = tmp_path / "recommendation.json"
    recommendation.write_text(
        json.dumps(
            recommendation_document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ValueError, match="fields"):
        load_graph_recommendation_policy(recommendation)


def test_recommendation_policy_loads_exact_governed_values_and_is_frozen() -> None:
    from hk_movie_rag.kg_policy import load_graph_recommendation_policy

    policy = load_graph_recommendation_policy(ROOT / "config/kg/recommendation.v1.json")

    assert policy.component_order == (
        "shared_director",
        "shared_screenwriter",
        "shared_cast",
        "shared_genre",
    )
    assert policy.weights == (
        ("shared_cast", 2),
        ("shared_director", 5),
        ("shared_genre", 1),
        ("shared_screenwriter", 4),
    )
    assert policy.contribution_caps == (("shared_cast", 3), ("shared_genre", 2))
    assert policy.semantic_tiebreak.max_preference_codepoints == 500
    with pytest.raises(FrozenInstanceError):
        policy.same_role_only = False  # type: ignore[misc]
