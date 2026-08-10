from __future__ import annotations

import math
import unicodedata
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[1]
HEX_A = "a" * 64
HEX_B = "b" * 64


def _occurrence() -> object:
    from hk_movie_rag.kg_types import GraphOccurrenceRecord

    return GraphOccurrenceRecord(
        source_movie_id="1978_ZQ_001",
        source_field="director",
        source_position=0,
        source_label="袁和平",
        source_value_sha256=HEX_A,
    )


def test_domain_separated_ids_match_golden_vectors() -> None:
    from hk_movie_rag.kg_canonical import alias_id, edge_id, genre_entity_id, person_entity_id

    assert person_entity_id("成龍") == (
        "person-name:480cd3f8abdb3584fe4f70eeb134ef4d97a2dcba5dc1bbdeb7d1d7940b028bcd"
    )
    assert genre_entity_id("動作") == "genre:%E5%8B%95%E4%BD%9C"
    assert alias_id("v1.2-kg1", "movie:1978_ZQ_001", "醉拳") == (
        "4e286f22db5352543547848ba87a0222d6859339b36208e7a130eb6fddf8e883"
    )
    assert (
        edge_id(
            "v1.2-kg1",
            "v1.2-demo",
            "movie:1978_ZQ_001",
            "DIRECTED_BY",
            "person-name:62630d4373189c93198bfe2348f71812a1d495b0a582b66c6a52e97caf9fb51a",
            "1978_ZQ_001",
            "director",
        )
        == "27bbe6a800ab906970b45d51523e59a18d01454e0c3a3131e81ba9857c71aa49"
    )


def test_split_positions_precede_empty_token_removal() -> None:
    from hk_movie_rag.kg_canonical import split_source_value

    assert split_source_value("袁和平、、成龍") == ((0, "袁和平"), (2, "成龍"))


def test_normalization_rejects_values_beyond_governed_codepoint_limits() -> None:
    from hk_movie_rag.kg_canonical import (
        normalize_source_label,
        source_value_sha256,
        split_source_value,
    )

    with pytest.raises(ValueError, match="256"):
        normalize_source_label("x" * 257)
    with pytest.raises(ValueError, match="4096"):
        split_source_value("x" * 4097)
    with pytest.raises(ValueError, match="4096"):
        source_value_sha256("x" * 4097)


def test_label_normalization_trims_edges_but_preserves_internal_whitespace() -> None:
    from hk_movie_rag.kg_canonical import normalize_query_key, normalize_source_label

    decomposed = "  A\u0301   B  "
    assert normalize_source_label(decomposed) == "Á   B"
    assert unicodedata.is_normalized("NFC", normalize_source_label(decomposed))
    assert normalize_query_key("  STRASSE\t  Straße  ") == "strasse strasse"


def test_text_helpers_reject_non_utf8_encodable_surrogates() -> None:
    from hk_movie_rag.kg_canonical import normalize_source_label, person_entity_id

    with pytest.raises(UnicodeEncodeError):
        normalize_source_label("bad\ud800")
    with pytest.raises(UnicodeEncodeError):
        person_entity_id("bad\ud800")


def test_canonical_json_is_unescaped_sorted_compact_and_rejects_nonfinite() -> None:
    from hk_movie_rag.kg_canonical import canonical_json_bytes

    assert canonical_json_bytes({"龍": 2, "a": "醉拳"}) == '{"a":"醉拳","龍":2}'.encode()
    for value in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            canonical_json_bytes({"value": value})


def test_canonical_jsonl_has_one_newline_per_record_including_final_record() -> None:
    from hk_movie_rag.kg_canonical import canonical_jsonl_bytes

    assert canonical_jsonl_bytes(({"b": 2, "a": 1}, {"name": "龍"})) == (
        b'{"a":1,"b":2}\n' + '{"name":"龍"}\n'.encode()
    )
    assert canonical_jsonl_bytes(()) == b""


def test_occurrence_and_collection_digests_are_domain_separated_golden_vectors() -> None:
    from hk_movie_rag.kg_canonical import (
        edge_payload_sha256,
        evidence_set_sha256,
        rag_movie_set_sha256,
        source_value_sha256,
    )

    occurrence = _occurrence()
    assert source_value_sha256("袁和平、成龍") == (
        "f561bbe3b33b3dcd47a04ae54142fada962e79c629ffa41ec07a48f976fd913a"
    )
    assert evidence_set_sha256((occurrence,)) == (
        "adc00d27d5aab9ebaed2d7c724c09c26d78d9f249b6c80c36d9dc6f194b7fbe9"
    )
    assert rag_movie_set_sha256((("movie:b", HEX_B), ("movie:a", HEX_A))) == (
        "0cb67715a6f321148d9495816ae3ef29959b2cb9ef5610d878eee806540cef68"
    )
    assert (
        edge_payload_sha256(
            edge_id="e" * 64,
            rag_release_id="v1.2-demo",
            subject_entity_id="movie:1978_ZQ_001",
            predicate="DIRECTED_BY",
            object_entity_id="person-name:" + HEX_A,
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_value_sha256=HEX_B,
            source_token_positions=(2, 0, 2),
            occurrence_count=2,
        )
        == "59c751ebce9ea1ea03022ce2038f54118ecfe2e52930e59e02daa371aecec298"
    )


def test_frozen_record_types_validate_nullability_direction_and_occurrences() -> None:
    from hk_movie_rag.kg_types import (
        GraphAliasRecord,
        GraphEdgeRecord,
        GraphEntityRecord,
        GraphOccurrenceRecord,
    )

    movie = GraphEntityRecord(
        projection_id="v1.2-kg1",
        entity_id="movie:1978_ZQ_001",
        entity_type="movie",
        canonical_label="醉拳",
        canonical_key="醉拳",
        identity_status="authoritative",
        movie_payload_sha256=HEX_A,
        evidence_set_sha256=None,
        payload={"movie_id": "1978_ZQ_001"},
    )
    with pytest.raises(FrozenInstanceError):
        movie.entity_id = "movie:changed"  # type: ignore[misc]
    with pytest.raises(ValueError, match="digest"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id="person-name:" + HEX_A,
            entity_type="person",
            canonical_label="成龍",
            canonical_key="成龍",
            identity_status="name_only",
            movie_payload_sha256=HEX_A,
            evidence_set_sha256=HEX_B,
            payload={},
        )
    with pytest.raises(ValueError, match="ASCII"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id="movie:醉拳",
            entity_type="movie",
            canonical_label="醉拳",
            canonical_key="醉拳",
            identity_status="authoritative",
            movie_payload_sha256=HEX_A,
            evidence_set_sha256=None,
            payload={},
        )
    with pytest.raises(ValueError, match="256"):
        GraphOccurrenceRecord(
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_position=0,
            source_label="x" * 257,
            source_value_sha256=HEX_A,
        )
    with pytest.raises(ValueError, match="position 0"):
        GraphOccurrenceRecord(
            source_movie_id="1978_ZQ_001",
            source_field="chinese_title",
            source_position=1,
            source_label="醉拳",
            source_value_sha256=HEX_A,
        )
    with pytest.raises(ValueError, match="entity_id"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id="movie:bad id",
            entity_type="movie",
            canonical_label="醉拳",
            canonical_key="醉拳",
            identity_status="authoritative",
            movie_payload_sha256=HEX_A,
            evidence_set_sha256=None,
            payload={},
        )

    occurrence = _occurrence()
    alias = GraphAliasRecord(
        projection_id="v1.2-kg1",
        alias_id=HEX_A,
        entity_id="person-name:" + HEX_B,
        source_label="袁和平",
        normalized_exact_key="袁和平",
        simplified_query_key="袁和平",
        source_fields=("director",),
        occurrence_count=1,
        source_occurrences=(occurrence,),
        evidence_set_sha256=HEX_B,
    )
    assert alias.occurrence_count == len(alias.source_occurrences)

    with pytest.raises(ValueError, match="direction"):
        GraphEdgeRecord(
            projection_id="v1.2-kg1",
            edge_id=HEX_A,
            rag_release_id="v1.2-demo",
            subject_entity_id="person-name:" + HEX_A,
            predicate="DIRECTED_BY",
            object_entity_id="movie:1978_ZQ_001",
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_value_sha256=HEX_A,
            source_token_positions=(0,),
            occurrence_count=1,
            edge_payload_sha256=HEX_B,
        )


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"movie_id": "1978_ZQ_001", "unexpected": True},
        {"movie_id": 1978},
        {"movie_id": "1979_OTHER_001"},
    ),
)
def test_movie_entity_rejects_open_or_unbound_payloads(payload: dict[str, object]) -> None:
    from hk_movie_rag.kg_types import GraphEntityRecord

    with pytest.raises((TypeError, ValueError), match="payload|movie_id"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id="movie:1978_ZQ_001",
            entity_type="movie",
            canonical_label="醉拳",
            canonical_key="醉拳",
            identity_status="authoritative",
            movie_payload_sha256=HEX_A,
            evidence_set_sha256=None,
            payload=payload,
        )


def test_movie_entity_rejects_omitted_payload() -> None:
    from hk_movie_rag.kg_types import GraphEntityRecord

    with pytest.raises(ValueError, match="payload"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id="movie:1978_ZQ_001",
            entity_type="movie",
            canonical_label="醉拳",
            canonical_key="醉拳",
            identity_status="authoritative",
            movie_payload_sha256=HEX_A,
            evidence_set_sha256=None,
        )


@pytest.mark.parametrize(
    ("entity_type", "entity_id", "identity_status"),
    (
        ("person", "person-name:" + HEX_A, "name_only"),
        ("genre", "genre:%E5%8B%95%E4%BD%9C", "authoritative"),
    ),
)
def test_non_movie_entities_reject_nonempty_payloads(
    entity_type: object, entity_id: str, identity_status: object
) -> None:
    from hk_movie_rag.kg_types import GraphEntityRecord

    with pytest.raises(ValueError, match="payload"):
        GraphEntityRecord(
            projection_id="v1.2-kg1",
            entity_id=entity_id,
            entity_type=entity_type,  # type: ignore[arg-type]
            canonical_label="label",
            canonical_key="label",
            identity_status=identity_status,  # type: ignore[arg-type]
            movie_payload_sha256=None,
            evidence_set_sha256=HEX_B,
            payload={"unexpected": True},
        )


@pytest.mark.parametrize("bad_position", (0.0, False))
def test_occurrence_rejects_non_integer_source_positions(bad_position: object) -> None:
    from hk_movie_rag.kg_types import GraphOccurrenceRecord

    with pytest.raises(ValueError, match="integer"):
        GraphOccurrenceRecord(
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_position=bad_position,  # type: ignore[arg-type]
            source_label="袁和平",
            source_value_sha256=HEX_A,
        )


@pytest.mark.parametrize("bad_count", (1.0, True))
def test_alias_rejects_non_integer_occurrence_counts(bad_count: object) -> None:
    from hk_movie_rag.kg_types import GraphAliasRecord

    occurrence = _occurrence()
    with pytest.raises(ValueError, match="integer"):
        GraphAliasRecord(
            projection_id="v1.2-kg1",
            alias_id=HEX_A,
            entity_id="person-name:" + HEX_B,
            source_label="袁和平",
            normalized_exact_key="袁和平",
            simplified_query_key="袁和平",
            source_fields=("director",),
            occurrence_count=bad_count,  # type: ignore[arg-type]
            source_occurrences=(occurrence,),  # type: ignore[arg-type]
            evidence_set_sha256=HEX_B,
        )


@pytest.mark.parametrize(
    ("source_label", "bad_exact_key"),
    (
        ("Á", "a\u0301"),
        ("Foo Bar", "FOO BAR"),
        ("Foo Bar", "foo\tbar"),
        ("Foo Bar", "foo  bar"),
        ("Foo Bar", "different"),
    ),
)
def test_alias_rejects_noncanonical_or_mismatched_exact_keys(
    source_label: str, bad_exact_key: str
) -> None:
    from hk_movie_rag.kg_types import GraphAliasRecord, GraphOccurrenceRecord

    occurrence = GraphOccurrenceRecord(
        source_movie_id="1978_ZQ_001",
        source_field="director",
        source_position=0,
        source_label=source_label,
        source_value_sha256=HEX_A,
    )
    with pytest.raises(ValueError, match="normalized_exact_key"):
        GraphAliasRecord(
            projection_id="v1.2-kg1",
            alias_id=HEX_A,
            entity_id="person-name:" + HEX_B,
            source_label=source_label,
            normalized_exact_key=bad_exact_key,
            simplified_query_key="canonical",
            source_fields=("director",),
            occurrence_count=1,
            source_occurrences=(occurrence,),
            evidence_set_sha256=HEX_B,
        )


@pytest.mark.parametrize(
    "bad_simplified_key",
    ("a\u0301", "UPPERCASE", "foo\tbar", "foo  bar"),
)
def test_alias_rejects_noncanonical_simplified_query_keys(bad_simplified_key: str) -> None:
    from hk_movie_rag.kg_types import GraphAliasRecord, GraphOccurrenceRecord

    occurrence = GraphOccurrenceRecord(
        source_movie_id="1978_ZQ_001",
        source_field="director",
        source_position=0,
        source_label="Foo   Bar",
        source_value_sha256=HEX_A,
    )
    with pytest.raises(ValueError, match="simplified_query_key"):
        GraphAliasRecord(
            projection_id="v1.2-kg1",
            alias_id=HEX_A,
            entity_id="person-name:" + HEX_B,
            source_label="Foo   Bar",
            normalized_exact_key="foo bar",
            simplified_query_key=bad_simplified_key,
            source_fields=("director",),
            occurrence_count=1,
            source_occurrences=(occurrence,),
            evidence_set_sha256=HEX_B,
        )


@pytest.mark.parametrize("bad_position", (0.0, False))
def test_edge_rejects_non_integer_source_positions(bad_position: object) -> None:
    from hk_movie_rag.kg_types import GraphEdgeRecord

    with pytest.raises(ValueError, match="integer"):
        GraphEdgeRecord(
            projection_id="v1.2-kg1",
            edge_id=HEX_A,
            rag_release_id="v1.2-demo",
            subject_entity_id="movie:1978_ZQ_001",
            predicate="DIRECTED_BY",
            object_entity_id="person-name:" + HEX_B,
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_value_sha256=HEX_A,
            source_token_positions=(bad_position,),  # type: ignore[arg-type]
            occurrence_count=1,
            edge_payload_sha256=HEX_B,
        )


@pytest.mark.parametrize("bad_count", (1.0, True))
def test_edge_rejects_non_integer_occurrence_counts(bad_count: object) -> None:
    from hk_movie_rag.kg_types import GraphEdgeRecord

    with pytest.raises(ValueError, match="integer"):
        GraphEdgeRecord(
            projection_id="v1.2-kg1",
            edge_id=HEX_A,
            rag_release_id="v1.2-demo",
            subject_entity_id="movie:1978_ZQ_001",
            predicate="DIRECTED_BY",
            object_entity_id="person-name:" + HEX_B,
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_value_sha256=HEX_A,
            source_token_positions=(0,),
            occurrence_count=bad_count,  # type: ignore[arg-type]
            edge_payload_sha256=HEX_B,
        )


def test_projection_records_require_and_preserve_deterministic_sort_orders() -> None:
    from hk_movie_rag.kg_canonical import alias_sort_key, edge_sort_key, entity_sort_key
    from hk_movie_rag.kg_types import GraphProjectionRecords

    assert entity_sort_key({"entity_type": "person", "entity_id": "person-name:b"}) == (
        "person",
        "person-name:b",
    )
    assert alias_sort_key({"entity_id": "movie:1", "source_label": "龍", "alias_id": "a"}) == (
        "movie:1",
        "龍".encode(),
        "a",
    )
    assert edge_sort_key(
        {
            "subject_entity_id": "movie:1",
            "predicate": "DIRECTED_BY",
            "object_entity_id": "person-name:a",
            "source_movie_id": "1",
            "source_field": "director",
            "edge_id": "e",
        }
    ) == ("movie:1", "DIRECTED_BY", "person-name:a", "1", "director", "e")
    assert GraphProjectionRecords(entities=(), aliases=(), edges=()).entities == ()


@pytest.mark.parametrize(
    ("schema_name", "instance"),
    (
        (
            "kg_entity.schema.json",
            {
                "projection_id": "v1.2-kg1",
                "entity_id": "movie:1978_ZQ_001",
                "entity_type": "movie",
                "canonical_label": "醉拳",
                "canonical_key": "醉拳",
                "identity_status": "authoritative",
                "movie_payload_sha256": HEX_A,
                "evidence_set_sha256": None,
                "payload": {"movie_id": "1978_ZQ_001"},
            },
        ),
        (
            "kg_alias.schema.json",
            {
                "projection_id": "v1.2-kg1",
                "alias_id": HEX_A,
                "entity_id": "person-name:" + HEX_B,
                "source_label": "袁和平",
                "normalized_exact_key": "袁和平",
                "simplified_query_key": "袁和平",
                "source_fields": ["director"],
                "occurrence_count": 1,
                "source_occurrences": [
                    {
                        "source_movie_id": "1978_ZQ_001",
                        "source_field": "director",
                        "source_position": 0,
                        "source_label": "袁和平",
                        "source_value_sha256": HEX_A,
                    }
                ],
                "evidence_set_sha256": HEX_B,
            },
        ),
        (
            "kg_edge.schema.json",
            {
                "projection_id": "v1.2-kg1",
                "edge_id": HEX_A,
                "rag_release_id": "v1.2-demo",
                "subject_entity_id": "movie:1978_ZQ_001",
                "predicate": "DIRECTED_BY",
                "object_entity_id": "person-name:" + HEX_B,
                "source_movie_id": "1978_ZQ_001",
                "source_field": "director",
                "source_value_sha256": HEX_A,
                "source_token_positions": [0],
                "occurrence_count": 1,
                "edge_payload_sha256": HEX_B,
            },
        ),
    ),
)
def test_record_schemas_accept_valid_records_and_reject_additional_properties(
    schema_name: str, instance: dict[str, object]
) -> None:
    import json

    root_path = ROOT / "schemas" / schema_name
    package_path = ROOT / "src/hk_movie_rag/schemas" / schema_name
    assert root_path.read_bytes() == package_path.read_bytes()
    schema = json.loads(root_path.read_bytes())
    validator = Draft202012Validator(schema)
    validator.validate(instance)
    with pytest.raises(ValidationError):
        validator.validate({**instance, "unexpected": True})


def test_entity_and_edge_schemas_reject_digest_nullability_and_wrong_direction() -> None:
    import json

    entity_schema = json.loads((ROOT / "schemas/kg_entity.schema.json").read_bytes())
    with pytest.raises(ValidationError):
        Draft202012Validator(entity_schema).validate(
            {
                "projection_id": "v1.2-kg1",
                "entity_id": "movie:1978_ZQ_001",
                "entity_type": "movie",
                "canonical_label": "醉拳",
                "canonical_key": "醉拳",
                "identity_status": "authoritative",
                "movie_payload_sha256": None,
                "evidence_set_sha256": HEX_A,
                "payload": {},
            }
        )

    edge_schema = json.loads((ROOT / "schemas/kg_edge.schema.json").read_bytes())
    invalid_edge = {
        "projection_id": "v1.2-kg1",
        "edge_id": HEX_A,
        "rag_release_id": "v1.2-demo",
        "subject_entity_id": "person-name:" + HEX_B,
        "predicate": "DIRECTED_BY",
        "object_entity_id": "movie:1978_ZQ_001",
        "source_movie_id": "1978_ZQ_001",
        "source_field": "director",
        "source_value_sha256": HEX_A,
        "source_token_positions": [0],
        "occurrence_count": 1,
        "edge_payload_sha256": HEX_B,
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(edge_schema).validate(invalid_edge)


def test_alias_schema_requires_title_occurrence_position_zero() -> None:
    import json

    alias_schema = json.loads((ROOT / "schemas/kg_alias.schema.json").read_bytes())
    invalid_alias = {
        "projection_id": "v1.2-kg1",
        "alias_id": HEX_A,
        "entity_id": "movie:1978_ZQ_001",
        "source_label": "醉拳",
        "normalized_exact_key": "醉拳",
        "simplified_query_key": "醉拳",
        "source_fields": ["chinese_title"],
        "occurrence_count": 1,
        "source_occurrences": [
            {
                "source_movie_id": "1978_ZQ_001",
                "source_field": "chinese_title",
                "source_position": 1,
                "source_label": "醉拳",
                "source_value_sha256": HEX_A,
            }
        ],
        "evidence_set_sha256": HEX_B,
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(alias_schema).validate(invalid_alias)


def test_entity_schema_closes_conditional_payload_shapes() -> None:
    import json

    entity_schema = json.loads((ROOT / "schemas/kg_entity.schema.json").read_bytes())
    validator = Draft202012Validator(entity_schema)
    movie = {
        "projection_id": "v1.2-kg1",
        "entity_id": "movie:1978_ZQ_001",
        "entity_type": "movie",
        "canonical_label": "醉拳",
        "canonical_key": "醉拳",
        "identity_status": "authoritative",
        "movie_payload_sha256": HEX_A,
        "evidence_set_sha256": None,
        "payload": {"movie_id": "1978_ZQ_001"},
    }
    invalid_movies = (
        {key: value for key, value in movie.items() if key != "payload"},
        {**movie, "payload": {}},
        {**movie, "payload": {"movie_id": 1978}},
        {**movie, "payload": {"movie_id": "1978_ZQ_001", "unexpected": True}},
    )
    for invalid in invalid_movies:
        with pytest.raises(ValidationError):
            validator.validate(invalid)

    for entity_type, entity_id, identity_status in (
        ("person", "person-name:" + HEX_A, "name_only"),
        ("genre", "genre:%E5%8B%95%E4%BD%9C", "authoritative"),
    ):
        with pytest.raises(ValidationError):
            validator.validate(
                {
                    "projection_id": "v1.2-kg1",
                    "entity_id": entity_id,
                    "entity_type": entity_type,
                    "canonical_label": "label",
                    "canonical_key": "label",
                    "identity_status": identity_status,
                    "movie_payload_sha256": None,
                    "evidence_set_sha256": HEX_B,
                    "payload": {"unexpected": True},
                }
            )


def test_projection_manifest_schema_is_packaged_and_closed() -> None:
    import json

    root_path = ROOT / "schemas/kg_projection_manifest.schema.json"
    package_path = ROOT / "src/hk_movie_rag/schemas/kg_projection_manifest.schema.json"
    assert root_path.read_bytes() == package_path.read_bytes()
    schema = json.loads(root_path.read_bytes())
    assert schema["additionalProperties"] is False
