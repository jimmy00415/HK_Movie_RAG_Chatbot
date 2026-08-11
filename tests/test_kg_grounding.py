from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any, cast

import pytest

from hk_movie_rag.kg_db import GraphEntitySnapshot, GraphRecommendationPathSnapshot
from hk_movie_rag.kg_grounding import (
    GeneratedGraphAnswer,
    GraphEdgeEvidence,
    GraphExplanation,
    GraphExplanationService,
    GraphGroundingError,
    SuppliedEvidence,
    validate_graph_generated_answer,
)
from hk_movie_rag.kg_types import GraphEdgeRecord, GraphEntityRecord
from hk_movie_rag.rag_payload import rag_movie_payload_sha256
from hk_movie_rag.rag_query import EvidencePassage

RELEASE_ID = "v1.2-demo"
EDGE_IDS = ("1" * 64, "2" * 64, "3" * 64)
PERSON_ID = f"person-name:{'4' * 64}"
GENRE_ID = "genre:action"


def _movie(entity_id: str, label: str) -> GraphEntitySnapshot:
    movie_id = entity_id.removeprefix("movie:")
    payload: dict[str, object] = {
        "record_kind": "movie",
        "movie_id": movie_id,
        "chinese_title": label,
        "english_title": f"{label} English",
        "release_date": "1978-01-01",
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "袁和平",
        "cast": "成龍",
        "genre": "動作",
        "runtime_minutes": "100",
        "production_company": "fixture",
        "data_source": "governed fixture",
    }
    return GraphEntitySnapshot(
        GraphEntityRecord(
            "v1.2-kg1",
            entity_id,
            "movie",
            label,
            label.casefold(),
            "authoritative",
            rag_movie_payload_sha256(payload),
            None,
            {"movie_id": movie_id},
        ),
        (),
        payload,
        RELEASE_ID,
    )


def _related(entity_id: str, label: str) -> GraphEntitySnapshot:
    entity_type = "person" if entity_id.startswith("person-name:") else "genre"
    return GraphEntitySnapshot(
        GraphEntityRecord(
            "v1.2-kg1",
            entity_id,
            cast(Any, entity_type),
            label,
            label.casefold(),
            cast(Any, "name_only" if entity_type == "person" else "authoritative"),
            None,
            "5" * 64,
            {},
        ),
        (),
        None,
        RELEASE_ID,
    )


def _path(edge_count: int) -> GraphRecommendationPathSnapshot:
    first = _movie("movie:first", "第一部")
    person = _related(PERSON_ID, "袁和平")
    second = _movie("movie:second", "第二部")
    genre = _related(GENRE_ID, "動作")
    entities = (first, person, second, genre)[: edge_count + 1]
    edges = (
        GraphEdgeRecord(
            "v1.2-kg1",
            EDGE_IDS[0],
            RELEASE_ID,
            "movie:first",
            "DIRECTED_BY",
            PERSON_ID,
            "first",
            "director",
            "6" * 64,
            (0,),
            1,
            "7" * 64,
        ),
        GraphEdgeRecord(
            "v1.2-kg1",
            EDGE_IDS[1],
            RELEASE_ID,
            "movie:second",
            "DIRECTED_BY",
            PERSON_ID,
            "second",
            "director",
            "8" * 64,
            (0,),
            1,
            "9" * 64,
        ),
        GraphEdgeRecord(
            "v1.2-kg1",
            EDGE_IDS[2],
            RELEASE_ID,
            "movie:second",
            "HAS_GENRE",
            GENRE_ID,
            "second",
            "genre",
            "a" * 64,
            (0,),
            1,
            "b" * 64,
        ),
    )[:edge_count]
    return GraphRecommendationPathSnapshot(entities, edges)


def _graph_evidence(index: int) -> GraphEdgeEvidence:
    edge_id = EDGE_IDS[index]
    return GraphEdgeEvidence(
        f"graph:{edge_id}",
        edge_id,
        "DIRECTED_BY",
        "movie:first",
        "第一部",
        PERSON_ID,
        "袁和平",
        "first",
        "director",
        "6" * 64,
    )


def _passage(*, source_kind: str = "movie_metadata") -> EvidencePassage:
    return EvidencePassage(
        "passage:optional",
        "first",
        cast(Any, source_kind),
        "受管治的可選段落。",
        1 if source_kind == "pdf_page" else None,
        "analysis.pdf" if source_kind == "pdf_page" else None,
        {"movie_id": "first", "chinese_title": "第一部"},
        False,
        0.1,
    )


SUPPLIED_EVIDENCE: tuple[SuppliedEvidence, ...] = (
    _graph_evidence(0),
    _passage(),
    _graph_evidence(1),
)
REQUIRED = (f"graph:{EDGE_IDS[0]}", f"graph:{EDGE_IDS[1]}")


@pytest.mark.parametrize(
    "citation_ids",
    [
        (REQUIRED[1], REQUIRED[0]),
        (REQUIRED[0],),
        (REQUIRED[0], REQUIRED[0], REQUIRED[1]),
        (REQUIRED[0], "invented:x", REQUIRED[1]),
    ],
)
def test_required_graph_citations_reject_reordered_missing_duplicate_or_foreign(
    citation_ids: tuple[str, ...],
) -> None:
    answer = "關係一。[{}]\n關係二。[{}]".format(*REQUIRED)
    with pytest.raises(GraphGroundingError):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, citation_ids), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize(
    "answer",
    [
        f"關係。[{REQUIRED[1]}][{REQUIRED[0]}]",
        f"關係。[{REQUIRED[0]}]",
        f"關係。[{REQUIRED[0]}][{REQUIRED[0]}][{REQUIRED[1]}]",
        f"關係。[{REQUIRED[0]}][invented:x][{REQUIRED[1]}]",
    ],
)
def test_required_graph_markers_reject_reordered_missing_duplicate_or_foreign(answer: str) -> None:
    with pytest.raises(GraphGroundingError):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize(
    "target",
    [
        "#fragment",
        "relative",
        "javascript%3Aalert",
        "javascript&#58;alert",
        "javascript&#x3A;alert",
    ],
)
def test_citation_marker_cannot_be_used_as_a_markdown_link(target: str) -> None:
    answer = f"第一段。[{REQUIRED[0]}]({target})\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize(
    "answer",
    [
        f'<a href="#fragment">第一段</a>[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]',
        f'<img src="relative">第一段。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]',
        f'href="relative" 第一段。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]',
    ],
)
def test_raw_html_links_and_link_attributes_are_rejected(answer: str) -> None:
    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize(
    "answer",
    [
        f"第一段。<!--[{REQUIRED[0]}]-->\n第二段。[{REQUIRED[1]}]",
        f'<input title="[{REQUIRED[0]}]" value="Unsupported claim">\n第二段。[{REQUIRED[1]}]',
        f"[{REQUIRED[0]}]: relative\n第二段。[{REQUIRED[1]}]",
        f" [alt [{REQUIRED[0]}]]: relative\n第二段。[{REQUIRED[1]}]",
        f"第一段。<?target [{REQUIRED[0]}]?>\n第二段。[{REQUIRED[1]}]",
        f"第一段。<!DOCTYPE [{REQUIRED[0]}]>\n第二段。[{REQUIRED[1]}]",
        f"第一段。<![CDATA[[{REQUIRED[0]}]]]>\n第二段。[{REQUIRED[1]}]",
    ],
)
def test_hidden_citation_markers_are_rejected(answer: str) -> None:
    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


def test_multiline_markdown_reference_definition_cannot_hide_markers() -> None:
    answer = f'[{REQUIRED[0]}]:\nrelative "[{REQUIRED[1]}]"'

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("container_prefix", ["> ", "- ", "1. "])
def test_commonmark_container_cannot_hide_reference_definition_markers(
    container_prefix: str,
) -> None:
    answer = f'{container_prefix}[{REQUIRED[0]}]: relative "[{REQUIRED[1]}]"'

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("path", ["folder/secret", r"folder\secret"])
def test_commonmark_blockquote_cannot_hide_paths(path: str) -> None:
    answer = f">{path}。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


def test_visible_line_start_citations_without_colons_remain_valid() -> None:
    answer = f"[{REQUIRED[0]}]. 第一段。\n[{REQUIRED[1]}]. 第二段。"

    explanation = validate_graph_generated_answer(
        GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
    )

    assert explanation.answer_markdown == answer
    assert explanation.citation_ids == REQUIRED


def test_markdown_image_cannot_hide_a_citation_marker() -> None:
    answer = f"第一段。![{REQUIRED[0]}](relative)\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("prefix", ["", "!"])
def test_empty_markdown_link_or_image_label_cannot_hide_marker_in_target(
    prefix: str,
) -> None:
    answer = f"第一段。{prefix}[]([{REQUIRED[0]}])\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("prefix", ["", "!"])
def test_nested_markdown_link_or_image_label_cannot_hide_a_marker(prefix: str) -> None:
    answer = f"第一段。{prefix}[alt [{REQUIRED[0]}]]()\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize(
    "path", [r"\\server\share", r"\secret", r".\secret", r"..\secret", r"folder\secret"]
)
def test_generated_answer_rejects_windows_paths(path: str) -> None:
    answer = f"第一段包含 {path}。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("path", ["folder/secret", "docs/secret.txt", "~/secret"])
def test_generated_answer_rejects_relative_posix_paths(path: str) -> None:
    answer = f"第一段包含 {path}。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


@pytest.mark.parametrize("numeric_slashes", ["1/2", "2026/08/10"])
def test_numeric_fractions_and_dates_are_not_treated_as_paths(
    numeric_slashes: str,
) -> None:
    answer = f"第一段包含 {numeric_slashes}。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]"

    explanation = validate_graph_generated_answer(
        GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
    )

    assert explanation.answer_markdown == answer
    assert explanation.citation_ids == REQUIRED


def test_drive_letter_windows_path_is_already_rejected_as_a_uri() -> None:
    answer = f"第一段包含 C:\\secret。[{REQUIRED[0]}]\n第二段。[{REQUIRED[1]}]"

    with pytest.raises(GraphGroundingError, match="^graph generation response is invalid$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, REQUIRED), SUPPLIED_EVIDENCE, REQUIRED
        )


def test_optional_passage_citation_may_interleave_the_exact_graph_subsequence() -> None:
    optional_id = "passage:optional"
    citation_ids = (REQUIRED[0], optional_id, REQUIRED[1])
    explanation = validate_graph_generated_answer(
        GeneratedGraphAnswer(
            f"第一段。[{REQUIRED[0]}]\n補充。[{optional_id}]\n第二段。[{REQUIRED[1]}]", citation_ids
        ),
        SUPPLIED_EVIDENCE,
        REQUIRED,
    )
    assert explanation.citation_ids == citation_ids
    assert explanation.citations == SUPPLIED_EVIDENCE


@pytest.mark.parametrize(
    "claim",
    [
        "這段關係具有鮮明特色。",
        "這段關係展現獨特美學。",
        "這段關係具有重要歷史意義。",
    ],
)
def test_each_qualitative_deep_or_historical_claim_line_requires_its_own_pdf_marker(
    claim: str,
) -> None:
    graph_id = REQUIRED[0]
    pdf = _passage(source_kind="pdf_page")
    supplied: tuple[SuppliedEvidence, ...] = (_graph_evidence(0), pdf)
    answer = f"{claim}[{graph_id}]\n已檢索到 PDF。[{pdf.passage_id}]"

    with pytest.raises(GraphGroundingError, match="^deep graph claim is not document grounded$"):
        validate_graph_generated_answer(
            GeneratedGraphAnswer(answer, (graph_id, pdf.passage_id)), supplied, (graph_id,)
        )


def test_structural_graph_line_needs_no_pdf_when_deep_line_has_its_own_pdf_marker() -> None:
    graph_id = REQUIRED[0]
    pdf = _passage(source_kind="pdf_page")
    supplied: tuple[SuppliedEvidence, ...] = (_graph_evidence(0), pdf)
    citation_ids = (graph_id, pdf.passage_id)

    explanation = validate_graph_generated_answer(
        GeneratedGraphAnswer(
            f"袁和平導演第一部。[{graph_id}]\nPDF 顯示動作美學。[{pdf.passage_id}]",
            citation_ids,
        ),
        supplied,
        (graph_id,),
    )

    assert explanation.citation_ids == citation_ids


def test_graph_grounding_types_are_immutable_and_service_has_no_history_or_evidence_body_input() -> (
    None
):
    evidence = _graph_evidence(0)
    with pytest.raises(FrozenInstanceError):
        evidence.edge_id = "tampered"  # type: ignore[misc]
    assert tuple(inspect.signature(GraphExplanationService.explain).parameters) == (
        "self",
        "question",
        "path_entity_ids",
        "path_edge_ids",
    )


def test_generated_answer_and_explanation_copy_nested_mutable_inputs() -> None:
    citation_ids = [REQUIRED[0]]
    answer = GeneratedGraphAnswer("關係。", cast(Any, citation_ids))
    movie = {"movie_id": "first", "chinese_title": "第一部"}
    passage = EvidencePassage(
        "passage:copy", "first", "movie_metadata", "body", None, None, movie, False
    )
    explanation = GraphExplanation("關係。", ("passage:copy",), (passage,))

    citation_ids.append(REQUIRED[1])
    movie["chinese_title"] = "tampered"

    assert answer.citation_ids == (REQUIRED[0],)
    copied_passage = cast(EvidencePassage, explanation.citations[0])
    assert copied_passage.movie["chinese_title"] == "第一部"


@dataclass
class _PathReloader:
    path: GraphRecommendationPathSnapshot
    calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = field(default_factory=list)
    failure: Exception | None = None

    def reload_explanation_path(
        self, path_entity_ids: tuple[str, ...], path_edge_ids: tuple[str, ...]
    ) -> GraphRecommendationPathSnapshot:
        self.calls.append((path_entity_ids, path_edge_ids))
        if self.failure is not None:
            raise self.failure
        return self.path


@dataclass
class _Generator:
    calls: list[tuple[str, tuple[SuppliedEvidence, ...], tuple[str, ...]]] = field(
        default_factory=list
    )
    failure: Exception | None = None
    answer: GeneratedGraphAnswer | None = None

    def generate_graph_explanation(
        self,
        question: str,
        supplied_evidence: tuple[SuppliedEvidence, ...],
        required_graph_citation_ids: tuple[str, ...],
    ) -> GeneratedGraphAnswer:
        self.calls.append((question, supplied_evidence, required_graph_citation_ids))
        if self.failure is not None:
            raise self.failure
        if self.answer is not None:
            return self.answer
        return GeneratedGraphAnswer(
            "\n".join(f"受管治的關係。[{item}]" for item in required_graph_citation_ids),
            required_graph_citation_ids,
        )


@dataclass(frozen=True)
class _ReleaseState:
    status: str = "active"
    embedding_model: str = "text-embedding-005"
    embedding_dimension: int = 768


@dataclass
class _RagRepository:
    records: list[dict[str, object]]
    search_calls: list[dict[str, object]] = field(default_factory=list)

    def assert_query_ready(self, release_id: str) -> None:
        assert release_id == RELEASE_ID

    def release_state(self, release_id: str) -> _ReleaseState:
        assert release_id == RELEASE_ID
        return _ReleaseState()

    def search(
        self, release_id: str, embedding: object, limit: int = 8, **kwargs: object
    ) -> list[dict[str, object]]:
        self.search_calls.append(
            {"release_id": release_id, "embedding": embedding, "limit": limit, **kwargs}
        )
        return self.records


@dataclass
class _Embedder:
    model: str = "text-embedding-005"
    dimension: int = 768
    calls: list[str] = field(default_factory=list)

    def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        return [0.0] * self.dimension


def _record(movie_id: str, *, passage_kind: str = "metadata") -> dict[str, object]:
    return {
        "passage_id": f"passage:{movie_id}:{passage_kind}",
        "movie_id": movie_id,
        "body": "受管治的段落",
        "passage_kind": passage_kind,
        "page_number": 1 if passage_kind == "pdf" else None,
        "source_filename": "analysis.pdf" if passage_kind == "pdf" else None,
        "movie": {"movie_id": movie_id, "chinese_title": movie_id},
        "poster_available": False,
        "distance": 0.1,
    }


@pytest.mark.parametrize("edge_count", [1, 2, 3])
def test_service_reloads_two_to_four_entities_and_builds_server_owned_graph_evidence(
    edge_count: int,
) -> None:
    path = _path(edge_count)
    reloader, generator = _PathReloader(path), _Generator()
    service = GraphExplanationService(path_reloader=reloader, generator=generator)
    entity_ids = tuple(item.record.entity_id for item in path.entities)
    edge_ids = tuple(item.edge_id for item in path.edges)
    explanation = service.explain("它們有甚麼關係？", entity_ids, edge_ids)
    assert reloader.calls == [(entity_ids, edge_ids)]
    supplied = generator.calls[0][1]
    assert all(type(item) is GraphEdgeEvidence for item in supplied)
    assert tuple(
        item.evidence_id for item in supplied if isinstance(item, GraphEdgeEvidence)
    ) == tuple(f"graph:{edge_id}" for edge_id in edge_ids)
    assert explanation.path_entity_ids == entity_ids
    assert explanation.path_edge_ids == edge_ids


def test_optional_rag_is_restricted_to_validated_path_movies_and_eight_passages() -> None:
    path = _path(2)
    repository, embedder, generator = (
        _RagRepository([_record("first"), _record("second", passage_kind="pdf")]),
        _Embedder(),
        _Generator(),
    )
    service = GraphExplanationService(
        path_reloader=_PathReloader(path),
        generator=generator,
        rag_repository=repository,
        embedding_client=embedder,
    )
    service.explain(
        "它們有甚麼關係？",
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )
    assert repository.search_calls[0]["limit"] == 8
    assert repository.search_calls[0]["target_movie_ids"] == ("first", "second")
    assert len(generator.calls[0][1]) == 4


def test_optional_rag_never_supplies_more_than_the_existing_eight_passage_budget() -> None:
    path = _path(1)
    records = []
    for index in range(9):
        record = _record("first")
        record["passage_id"] = f"passage:first:{index}"
        records.append(record)
    generator = _Generator()
    service = GraphExplanationService(
        path_reloader=_PathReloader(path),
        generator=generator,
        rag_repository=_RagRepository(records),
        embedding_client=_Embedder(),
    )
    service.explain(
        "它們有甚麼關係？",
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )
    assert len(generator.calls[0][1]) == 1 + 8


def test_no_optional_rag_supplies_only_mandatory_graph_evidence() -> None:
    path, generator = _path(1), _Generator()
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)
    service.explain(
        "它們有甚麼關係？",
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )
    assert all(type(item) is GraphEdgeEvidence for item in generator.calls[0][1])


@pytest.mark.parametrize("question", ["", "   ", "x" * 1_001, "\ud800"])
def test_question_contract_rejects_empty_oversized_or_invalid_unicode(
    question: str,
) -> None:
    path = _path(1)
    reloader, generator = _PathReloader(path), _Generator()
    service = GraphExplanationService(path_reloader=reloader, generator=generator)

    with pytest.raises(
        GraphGroundingError, match="^graph explanation request is invalid$"
    ) as captured:
        service.explain(
            question,
            tuple(item.record.entity_id for item in path.entities),
            tuple(item.edge_id for item in path.edges),
        )

    assert captured.value.__cause__ is None
    assert not reloader.calls
    assert not generator.calls


def test_question_contract_accepts_exactly_one_thousand_normalized_characters() -> None:
    path, generator = _path(1), _Generator()
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)
    question = "x" * 1_000

    result = service.explain(
        question,
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )

    assert result.answer_markdown
    assert generator.calls[0][0] == question


def test_deep_question_without_pdf_evidence_stays_explicitly_unavailable() -> None:
    path, generator = _path(1), _Generator()
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)
    result = service.explain(
        "分析這段關係的美學與敘事。",
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )
    assert "只有結構化關係證據" in result.answer_markdown
    assert "不能提供沒有深度文檔支持的分析" in result.answer_markdown
    assert not generator.calls


@pytest.mark.parametrize(
    "question",
    [
        "請解釋這段關係的歷史背景。",
        "Explain the historical context of this relationship.",
        "Explain the historic context of this relationship.",
        "Historically, explain this relationship.",
        "Explain the history of this relationship.",
        "Compare the histories of these relationships.",
        "Ask a historian about this relationship.",
        "Ask historians about this relationship.",
        "Explain the historiography of this relationship.",
        "Give a historiographical account of this relationship.",
    ],
)
def test_historical_relationship_claim_without_pdf_stays_explicitly_unavailable(
    question: str,
) -> None:
    path, generator = _path(1), _Generator()
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)
    result = service.explain(
        question,
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )
    assert "只有結構化關係證據" in result.answer_markdown
    assert not generator.calls


@pytest.mark.parametrize(
    "question",
    [
        "這段關係有什麼代表特色？",
        "香港動作喜劇有什麼代表特色？",
        "香港電影裡的師徒關係如何表現？",
        "港產片如何呈現都市空間？",
        "What are the representative features of this relationship?",
        "What is the representative feature of this relationship?",
        "What are the representative characteristics of this relationship?",
        "What is the representative characteristic of this relationship?",
        "七十年代功夫片常見什麼元素？",
        "七十年代功夫片常见什么角色？",
        "這段關係如何表現？",
        "港产片如何呈现都市空间？",
        "想看節奏明快的香港動作片。",
        "想看快节奏的香港动作片。",
        "What are the common elements of this relationship?",
        "What common role connects these entities?",
        "How is this relationship portrayed?",
        "How does this film present urban space?",
        "Does this relationship have fast-paced storytelling?",
        "What does the pacing of this relationship reveal?",
        "What elements are common to these films?",
        "這段關係有哪些共同元素？",
        "這段關係如何在電影中呈現？",
        "這段關係的節奏如何？",
        "Does this relationship feel fast paced?",
        "Is this relationship brisk paced?",
        "Is this relationship briskly paced?",
        "Is this relationship representative?",
        "Is this relationship distinctive?",
        "這段關係有代表性嗎？",
        "這段關係獨特嗎？",
        "这段关系独特吗？",
        "Is this relationship common?",
        "Is this relationship brisk?",
        "Is this a brisk relationship?",
    ],
)
def test_governed_unsupported_qualitative_question_cannot_reach_graph_only_generation(
    question: str,
) -> None:
    path = _path(1)
    graph_id = f"graph:{path.edges[0].edge_id}"
    generator = _Generator(
        answer=GeneratedGraphAnswer(
            f"這段關係很有代表性。[{graph_id}]",
            (graph_id,),
        )
    )
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)

    result = service.explain(
        question,
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )

    assert "只有結構化關係證據" in result.answer_markdown
    assert "代表性" not in result.answer_markdown
    assert not generator.calls


@pytest.mark.parametrize(
    "question",
    [
        "這部電影與動作類型有什麼關係？",
        "這條邊的謂詞是什麼？",
        "What type of relationship connects these entities?",
        "Who is the common director on this path?",
    ],
)
def test_straightforward_graph_relation_and_type_questions_still_generate(
    question: str,
) -> None:
    path, generator = _path(3), _Generator()
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)

    result = service.explain(
        question,
        tuple(item.record.entity_id for item in path.entities),
        tuple(item.edge_id for item in path.edges),
    )

    assert "受管治的關係" in result.answer_markdown
    assert len(generator.calls) == 1


def test_deep_explanation_with_available_pdf_must_actually_cite_a_pdf_passage() -> None:
    path = _path(1)
    graph_id = f"graph:{path.edges[0].edge_id}"
    generator = _Generator(
        answer=GeneratedGraphAnswer(f"聲稱有深度分析。[{graph_id}]", (graph_id,))
    )
    service = GraphExplanationService(
        path_reloader=_PathReloader(path),
        generator=generator,
        rag_repository=_RagRepository([_record("first", passage_kind="pdf")]),
        embedding_client=_Embedder(),
    )
    with pytest.raises(GraphGroundingError, match="^graph explanation is unavailable$"):
        service.explain(
            "分析這段關係的敘事意義。",
            tuple(item.record.entity_id for item in path.entities),
            tuple(item.edge_id for item in path.edges),
        )


@pytest.mark.parametrize(
    "provider_answer",
    [
        "這段關係具有重要歷史意義。",
        "這段關係具有鮮明特色。",
        "These histories frame the relationship.",
        "A historian would frame the relationship.",
        "Historians would frame the relationship.",
        "The historiography frames the relationship.",
        "This historiographical account frames the relationship.",
        "This relationship is representative.",
        "This relationship is distinctive.",
        "這段關係具有代表性。",
        "這段關係很獨特。",
        "这段关系很独特。",
        "These films portray the relationship.",
        "This film portrays the relationship.",
        "These films depict the relationship.",
        "This film depicts the relationship.",
        "These films express the relationship.",
        "This film expresses the relationship.",
        "These films represent the relationship.",
        "This film represents the relationship.",
        "This relationship was represented in the film.",
        "This film is representing the relationship.",
        "This relationship is common.",
        "This relationship is brisk.",
        "This is a brisk relationship.",
        "The storytelling is brisk.",
    ],
)
def test_structural_question_cannot_return_provider_qualitative_claim_without_pdf(
    provider_answer: str,
) -> None:
    path = _path(1)
    graph_id = f"graph:{path.edges[0].edge_id}"
    generator = _Generator(
        answer=GeneratedGraphAnswer(f"{provider_answer}[{graph_id}]", (graph_id,))
    )
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)

    with pytest.raises(GraphGroundingError, match="^graph explanation is unavailable$") as captured:
        service.explain(
            "它們有甚麼關係？",
            tuple(item.record.entity_id for item in path.entities),
            tuple(item.edge_id for item in path.edges),
        )

    assert captured.value.__cause__ is None
    assert provider_answer not in str(captured.value)


def test_link_shaped_citation_rejects_whole_service_answer_with_redaction() -> None:
    path = _path(1)
    entity_ids = tuple(item.record.entity_id for item in path.entities)
    edge_ids = tuple(item.edge_id for item in path.edges)
    graph_id = f"graph:{path.edges[0].edge_id}"
    generator = _Generator(
        answer=GeneratedGraphAnswer(
            f"partial secret prose.[{graph_id}](relative-secret-target)", (graph_id,)
        )
    )
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)

    with pytest.raises(GraphGroundingError, match="^graph explanation is unavailable$") as captured:
        service.explain("關係？", entity_ids, edge_ids)

    assert captured.value.__cause__ is None
    assert "partial secret prose" not in str(captured.value)
    assert entity_ids == tuple(item.record.entity_id for item in path.entities)
    assert edge_ids == tuple(item.edge_id for item in path.edges)


def test_path_or_provider_failure_is_redacted_and_preserves_caller_path_state() -> None:
    path = _path(2)
    entity_ids = tuple(item.record.entity_id for item in path.entities)
    edge_ids = tuple(item.edge_id for item in path.edges)
    for service in (
        GraphExplanationService(
            path_reloader=_PathReloader(path, failure=RuntimeError("secret path detail")),
            generator=_Generator(),
        ),
        GraphExplanationService(
            path_reloader=_PathReloader(path),
            generator=_Generator(failure=TimeoutError("secret timeout detail")),
        ),
    ):
        with pytest.raises(
            GraphGroundingError, match="^graph explanation is unavailable$"
        ) as captured:
            service.explain("關係？", entity_ids, edge_ids)
        assert captured.value.__cause__ is None
        assert entity_ids == tuple(item.record.entity_id for item in path.entities)
        assert edge_ids == tuple(item.edge_id for item in path.edges)


def test_invalid_generated_citation_rejects_whole_answer_and_preserves_path_state() -> None:
    path = _path(2)
    entity_ids = tuple(item.record.entity_id for item in path.entities)
    edge_ids = tuple(item.edge_id for item in path.edges)
    generator = _Generator(
        answer=GeneratedGraphAnswer(f"部分答案。[graph:{EDGE_IDS[0]}]", (f"graph:{EDGE_IDS[0]}",))
    )
    service = GraphExplanationService(path_reloader=_PathReloader(path), generator=generator)
    with pytest.raises(GraphGroundingError, match="^graph explanation is unavailable$"):
        service.explain("關係？", entity_ids, edge_ids)
    assert entity_ids == tuple(item.record.entity_id for item in path.entities)
    assert edge_ids == tuple(item.edge_id for item in path.edges)
