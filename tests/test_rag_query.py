"""Grounding contracts for retrieval and Vertex-backed movie answers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from hk_movie_rag.rag_db import RagDatabaseError, RagRepository, ReleaseState
from hk_movie_rag.rag_query import (
    EvidencePassage,
    GeneratedAnswer,
    GroundingError,
    QueryService,
    QueryValidationError,
)
from hk_movie_rag.vertex_clients import VertexGenerationClient, VertexGenerationError

RELEASE_ID = "v1.2-demo"


def _passage(
    passage_id: str,
    movie_id: str,
    *,
    chinese_title: str,
    english_title: str,
    passage_kind: str = "metadata",
    page_number: int = 0,
    source_filename: str | None = None,
    poster_available: bool = False,
    distance: float = 0.2,
) -> dict[str, object]:
    body = f"{chinese_title} 的受控證據：{passage_id}"
    if passage_kind == "metadata":
        body = "\n".join(
            (
                f"movie_id: {movie_id}",
                f"chinese_title: {chinese_title}",
                f"english_title: {english_title}",
                "release_date: 1978-10-05",
                "production_region: Hong Kong",
                "director: 測試導演",
                "screenwriter: 測試編劇",
                "cast: 測試演員",
                "genre: 動作",
                "runtime_minutes: 100",
                "production_company: 測試公司",
                "data_source: fixture",
            )
        )
    return {
        "passage_id": passage_id,
        "movie_id": movie_id,
        "passage_kind": passage_kind,
        "body": body,
        "page_number": page_number,
        "document_id": "deep-doc" if passage_kind == "pdf" else None,
        "source_filename": source_filename,
        "movie": {
            "movie_id": movie_id,
            "chinese_title": chinese_title,
            "english_title": english_title,
            "release_date": "1978-10-05",
            "director": "測試導演",
            "cast": "測試演員",
            "genre": "動作",
        },
        "poster_available": poster_available,
        "distance": distance,
    }


@dataclass
class FakeRepository:
    passages: list[dict[str, object]]
    status: str = "active"
    embedding_model: str = "gemini-embedding-2"
    embedding_dimension: int = 768
    calls: list[dict[str, object]] = field(default_factory=list)
    state_calls: list[str] = field(default_factory=list)

    def release_state(self, release_id: str) -> ReleaseState:
        self.state_calls.append(release_id)
        return ReleaseState(
            self.status,
            self.embedding_model,
            self.embedding_dimension,
            len(self.passages),
        )

    def search(
        self,
        release_id: str,
        embedding: list[float],
        limit: int = 8,
        *,
        question: str | None = None,
        embedding_model: str | None = None,
        embedding_dimension: int | None = None,
    ) -> list[dict[str, object]]:
        self.calls.append(
            {
                "release_id": release_id,
                "embedding": embedding,
                "limit": limit,
                "question": question,
                "embedding_model": embedding_model,
                "embedding_dimension": embedding_dimension,
            }
        )
        return self.passages


@dataclass
class FakeEmbeddingClient:
    model: str = "gemini-embedding-2"
    dimension: int = 768
    calls: list[str] = field(default_factory=list)

    def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        return [0.125] * 768


@dataclass
class FakeGenerationClient:
    answer: GeneratedAnswer
    calls: list[tuple[str, tuple[EvidencePassage, ...]]] = field(default_factory=list)

    def generate_grounded(
        self, question: str, passages: tuple[EvidencePassage, ...]
    ) -> GeneratedAnswer:
        self.calls.append((question, passages))
        return self.answer


def _service(
    passages: list[dict[str, object]],
    answer_markdown: str,
    citation_ids: tuple[str, ...],
) -> tuple[QueryService, FakeRepository, FakeEmbeddingClient, FakeGenerationClient]:
    repository = FakeRepository(passages)
    embedder = FakeEmbeddingClient()
    generator = FakeGenerationClient(GeneratedAnswer(answer_markdown, citation_ids))
    service = QueryService(RELEASE_ID, repository, embedder, generator)
    return service, repository, embedder, generator


def _two_citation_passages() -> list[dict[str, object]]:
    return [
        _passage(
            "metadata:first",
            "first",
            chinese_title="第一部",
            english_title="First",
        ),
        _passage(
            "metadata:second",
            "second",
            chinese_title="第二部",
            english_title="Second",
        ),
    ]


@pytest.mark.parametrize("question", ["", "  \n\t  ", "問" * 1001])
def test_answer_rejects_empty_or_overlong_questions_before_remote_calls(question: str) -> None:
    service, repository, embedder, generator = _service([], "", ())

    with pytest.raises(QueryValidationError, match="question"):
        service.answer(question)

    assert repository.calls == []
    assert embedder.calls == []
    assert generator.calls == []


def test_mixed_language_question_uses_exact_query_envelope_and_trimmed_question() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, repository, embedder, generator = _service(
        [passage],
        "《醉拳》是 Drunken Master。[metadata:1978_ZQ_001]",
        ("metadata:1978_ZQ_001",),
    )

    answer = service.answer("  醉拳 / Drunken Master 是誰主演？  ")

    assert answer.citations[0].citation_id == "metadata:1978_ZQ_001"
    assert embedder.calls == [
        "task: search result | query: 醉拳 / Drunken Master 是誰主演？"
    ]
    assert repository.calls[0]["question"] == "醉拳 / Drunken Master 是誰主演？"
    assert repository.calls[0]["limit"] == 8
    assert repository.calls[0]["embedding_model"] == "gemini-embedding-2"
    assert repository.calls[0]["embedding_dimension"] == 768
    assert repository.state_calls == [RELEASE_ID]
    assert generator.calls[0][0] == "醉拳 / Drunken Master 是誰主演？"


def test_query_rejects_active_fallback_release_with_primary_embedding_client() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, repository, embedder, generator = _service(
        [passage],
        "不得使用。[metadata:1978_ZQ_001]",
        ("metadata:1978_ZQ_001",),
    )
    repository.embedding_model = "gemini-embedding-001"

    with pytest.raises(GroundingError, match="query embedding contract"):
        service.answer("醉拳是誰主演？")

    assert repository.state_calls == [RELEASE_ID]
    assert repository.calls == []
    assert embedder.calls == []
    assert generator.calls == []


@pytest.mark.parametrize(
    ("status", "model", "dimension"),
    [
        ("loading", "gemini-embedding-2", 768),
        ("active", "gemini-embedding-2", 1536),
    ],
)
def test_query_requires_active_release_with_exact_client_dimension(
    status: str, model: str, dimension: int
) -> None:
    service, repository, embedder, generator = _service([], "", ())
    repository.status = status
    repository.embedding_model = model
    repository.embedding_dimension = dimension

    with pytest.raises(GroundingError, match="query embedding contract"):
        service.answer("問題")

    assert repository.calls == []
    assert embedder.calls == []
    assert generator.calls == []


def test_exact_title_precedes_a_closer_vector_result() -> None:
    vector_first = _passage(
        "metadata:other",
        "other",
        chinese_title="其他電影",
        english_title="Other Film",
        distance=0.01,
    )
    exact_later = _passage(
        "metadata:1982_ZJPD_001",
        "1982_ZJPD_001",
        chinese_title="最佳拍檔",
        english_title="Aces Go Places",
        distance=0.9,
    )
    service, _, _, generator = _service(
        [vector_first, exact_later],
        "《最佳拍檔》有結構化資料。[metadata:1982_ZJPD_001]",
        ("metadata:1982_ZJPD_001",),
    )

    service.answer("Aces Go Places / 最佳拍檔的資料")

    assert [item.passage_id for item in generator.calls[0][1]] == [
        "metadata:1982_ZJPD_001"
    ]


def test_retrieval_deduplicates_passages_and_never_supplies_more_than_eight() -> None:
    passages = [
        _passage(
            f"metadata:movie-{index}",
            f"movie-{index}",
            chinese_title=f"電影{index}",
            english_title=f"Film {index}",
        )
        for index in range(10)
    ]
    passages.insert(1, dict(passages[0]))
    service, _, _, generator = _service(
        passages,
        "第一部電影有資料。[metadata:movie-0]",
        ("metadata:movie-0",),
    )

    service.answer("列出相關電影")

    evidence = generator.calls[0][1]
    assert len(evidence) == 8
    assert len({item.passage_id for item in evidence}) == 8


def test_answer_rejects_model_citation_not_in_retrieval() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service([passage], "unsupported [P:missing]", ("P:missing",))

    with pytest.raises(GroundingError, match="unknown citation"):
        service.answer("問題")


def test_answer_rejects_duplicate_citation_ids() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service(
        [passage],
        "有資料。[metadata:1978_ZQ_001]",
        ("metadata:1978_ZQ_001", "metadata:1978_ZQ_001"),
    )

    with pytest.raises(GroundingError, match="duplicate citation"):
        service.answer("問題")


def test_answer_rejects_uncited_generated_claim_line() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service(
        [passage],
        "《醉拳》有結構化資料。[metadata:1978_ZQ_001]\n但這一行沒有引用。",
        ("metadata:1978_ZQ_001",),
    )

    with pytest.raises(GroundingError, match="uncited generated claim"):
        service.answer("問題")


@pytest.mark.parametrize(
    "answer_markdown",
    [
        "更多資料見 https://example.com。[metadata:1978_ZQ_001]",
        "[更多資料](https://example.com)。[metadata:1978_ZQ_001]",
        "圖片位於 gs://private-bucket/poster.webp。[metadata:1978_ZQ_001]",
        "更多資料見 example.com/path。[metadata:1978_ZQ_001]",
        "圖片路徑 /api/posters/movie。[metadata:1978_ZQ_001]",
        "路徑:/api/poster。[metadata:1978_ZQ_001]",
        "路徑:../api/poster。[metadata:1978_ZQ_001]",
        "路徑:./api/poster。[metadata:1978_ZQ_001]",
        "路徑:(/api/poster)。[metadata:1978_ZQ_001]",
        "路徑:/海報/醉拳。[metadata:1978_ZQ_001]",
        "data:text/html,x。[metadata:1978_ZQ_001]",
        '<a href="/api/poster">資料</a>。[metadata:1978_ZQ_001]',
    ],
)
def test_answer_rejects_urls_and_markdown_links(answer_markdown: str) -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service(
        [passage], answer_markdown, ("metadata:1978_ZQ_001",)
    )

    with pytest.raises(GroundingError, match="URL or Markdown link"):
        service.answer("問題")


@pytest.mark.parametrize(
    "answer_markdown",
    [
        "這是有效的普通句子，沒有外部連結。[metadata:1978_ZQ_001]",
        "《醉拳》的類型是動作/喜劇。[metadata:1978_ZQ_001]",
        "年份是 1978；片長是 100 分鐘。[metadata:1978_ZQ_001]",
    ],
)
def test_answer_allows_plain_prose_and_punctuation(answer_markdown: str) -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service(
        [passage], answer_markdown, ("metadata:1978_ZQ_001",)
    )

    assert service.answer("醉拳的基本資料").answer_markdown == answer_markdown


def test_answer_rejects_citation_markers_without_substantive_text() -> None:
    passage = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
    )
    service, *_ = _service(
        [passage], "。[metadata:1978_ZQ_001]", ("metadata:1978_ZQ_001",)
    )

    with pytest.raises(GroundingError, match="substantive"):
        service.answer("問題")


@pytest.mark.parametrize("separator", [",", ", ", "，", "， "])
def test_grouped_known_inline_citations_are_normalized_to_separate_markers(
    separator: str,
) -> None:
    service, *_ = _service(
        _two_citation_passages(),
        f"兩部都有資料。[metadata:first{separator}metadata:second]",
        ("metadata:first", "metadata:second"),
    )

    result = service.answer("比較兩部電影")

    assert result.answer_markdown == "兩部都有資料。[metadata:first][metadata:second]"
    assert [citation.citation_id for citation in result.citations] == [
        "metadata:first",
        "metadata:second",
    ]


@pytest.mark.parametrize(
    ("marker", "citation_ids"),
    [
        ("[metadata:first, metadata:missing]", ("metadata:first",)),
        ("[metadata:first,]", ("metadata:first",)),
        ("[,metadata:second]", ("metadata:second",)),
        (
            "[metadata:first,,metadata:second]",
            ("metadata:first", "metadata:second"),
        ),
        (
            "[metadata:first；metadata:second]",
            ("metadata:first", "metadata:second"),
        ),
    ],
)
def test_grouped_inline_citations_reject_unknown_empty_or_other_delimiters(
    marker: str, citation_ids: tuple[str, ...]
) -> None:
    service, *_ = _service(
        _two_citation_passages(),
        f"兩部都有資料。{marker}",
        citation_ids,
    )

    with pytest.raises(GroundingError, match="unknown citation"):
        service.answer("比較兩部電影")


def test_exact_known_citation_id_containing_a_comma_is_not_split() -> None:
    composite_id = "metadata:first,metadata:second"
    composite = _passage(
        composite_id,
        "composite",
        chinese_title="複合識別碼",
        english_title="Composite ID",
    )
    service, *_ = _service(
        [composite, *_two_citation_passages()],
        f"這是單一證據。[{composite_id}]",
        (composite_id,),
    )

    result = service.answer("比較兩部電影")

    assert result.answer_markdown == f"這是單一證據。[{composite_id}]"
    assert [citation.citation_id for citation in result.citations] == [composite_id]


def test_grouped_inline_citations_do_not_expand_the_declared_citation_set() -> None:
    service, *_ = _service(
        _two_citation_passages(),
        "兩部都有資料。[metadata:first, metadata:second]",
        ("metadata:first",),
    )

    with pytest.raises(GroundingError, match="inline citations"):
        service.answer("比較兩部電影")


def test_grouped_inline_citations_do_not_relax_per_line_grounding() -> None:
    service, *_ = _service(
        _two_citation_passages(),
        "第一行有資料。[metadata:first, metadata:second]\n第二行沒有引用。",
        ("metadata:first", "metadata:second"),
    )

    with pytest.raises(GroundingError, match="uncited generated claim"):
        service.answer("比較兩部電影")


@pytest.mark.parametrize(
    "answer_markdown",
    [
        "資料。[metadata:first, metadata:second](relative-target)",
        "路徑:/api/poster。[metadata:first, metadata:second]",
    ],
)
def test_grouped_inline_citations_do_not_relax_link_or_path_rejection(
    answer_markdown: str,
) -> None:
    service, *_ = _service(
        _two_citation_passages(),
        answer_markdown,
        ("metadata:first", "metadata:second"),
    )

    with pytest.raises(GroundingError, match="URL or Markdown link"):
        service.answer("比較兩部電影")


def test_inline_citations_must_exactly_match_declared_citation_ids() -> None:
    first = _passage(
        "metadata:first",
        "first",
        chinese_title="第一部",
        english_title="First",
    )
    second = _passage(
        "metadata:second",
        "second",
        chinese_title="第二部",
        english_title="Second",
    )
    service, *_ = _service(
        [first, second],
        "兩部都有資料。[metadata:first][metadata:second]",
        ("metadata:first",),
    )

    with pytest.raises(GroundingError, match="inline citations"):
        service.answer("比較兩部電影")


def test_pdf_page_citation_is_preserved_from_repository_record() -> None:
    page = _passage(
        "pdf:drunken-master:p2",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
        passage_kind="pdf",
        page_number=2,
        source_filename="S 級港⽚-醉拳.pdf",
        poster_available=True,
    )
    service, *_ = _service(
        [page],
        "分析見第二頁。[pdf:drunken-master:p2]",
        ("pdf:drunken-master:p2",),
    )

    result = service.answer("醉拳的美學分析")

    assert result.citations[0].source_kind == "pdf_page"
    assert result.citations[0].page_number == 2
    assert result.citations[0].source_filename == "S 級港⽚-醉拳.pdf"
    assert result.movies[0].poster_url == "/api/posters/1978_ZQ_001"


def test_cross_film_answer_deduplicates_movie_cards_and_uses_repository_poster_state() -> None:
    drunken_metadata = _passage(
        "metadata:1978_ZQ_001",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
        poster_available=True,
    )
    drunken_page = _passage(
        "pdf:drunken:p1",
        "1978_ZQ_001",
        chinese_title="醉拳",
        english_title="Drunken Master",
        passage_kind="pdf",
        page_number=1,
        source_filename="drunken.pdf",
        poster_available=True,
    )
    aces_page = _passage(
        "pdf:aces:p1",
        "1982_ZJPD_001",
        chinese_title="最佳拍檔",
        english_title="Aces Go Places",
        passage_kind="pdf",
        page_number=1,
        source_filename="aces.pdf",
        poster_available=False,
    )
    service, *_ = _service(
        [drunken_metadata, drunken_page, aces_page],
        (
            "兩片的分析可比較。[pdf:drunken:p1][pdf:aces:p1]\n"
            "《醉拳》另有結構化資料。[metadata:1978_ZQ_001]"
        ),
        ("pdf:drunken:p1", "pdf:aces:p1", "metadata:1978_ZQ_001"),
    )

    result = service.answer("比較醉拳和最佳拍檔")

    assert [movie.movie_id for movie in result.movies] == ["1978_ZQ_001", "1982_ZJPD_001"]
    assert result.movies[0].poster_url == "/api/posters/1978_ZQ_001"
    assert result.movies[1].poster_url is None


def test_metadata_only_movie_does_not_gain_deep_analysis() -> None:
    passage = _passage(
        "metadata:no-deep",
        "no-deep",
        chinese_title="沒有深度文檔",
        english_title="Metadata Only",
    )
    service, *_ = _service(
        [passage],
        "目前只有結構化電影資料，不能提供深度美學分析。[metadata:no-deep]",
        ("metadata:no-deep",),
    )

    result = service.answer("分析一部沒有深度文檔的電影美學")

    assert "目前只有結構化電影資料" in result.answer_markdown
    assert all(citation.source_kind == "movie_metadata" for citation in result.citations)


@pytest.mark.parametrize(
    "deep_wording",
    [
        "燈光手法",
        "灯光手法",
        "角色塑造",
        "如何呈現",
        "如何呈现",
        "摄影风格",
    ],
)
def test_exact_metadata_only_target_is_not_upgraded_by_unrelated_pdf(
    deep_wording: str,
) -> None:
    target_metadata = _passage(
        "metadata:no-deep",
        "no-deep",
        chinese_title="沒有深度文檔",
        english_title="Metadata Only",
    )
    unrelated_pdf = _passage(
        "pdf:unrelated:p1",
        "unrelated",
        chinese_title="其他深度電影",
        english_title="Unrelated Deep Film",
        passage_kind="pdf",
        page_number=1,
        source_filename="unrelated.pdf",
        distance=0.001,
    )
    service, _, _, generator = _service(
        [unrelated_pdf, target_metadata],
        "錯誤地借用了別片分析。[pdf:unrelated:p1]",
        ("pdf:unrelated:p1",),
    )

    result = service.answer(f"沒有深度文檔的{deep_wording}是怎樣的？")

    assert "目前只有結構化電影資料" in result.answer_markdown
    assert [citation.citation_id for citation in result.citations] == ["metadata:no-deep"]
    assert [movie.movie_id for movie in result.movies] == ["no-deep"]
    assert generator.calls == []


@pytest.mark.parametrize(
    "question",
    [
        "無間道透過色彩傳達了甚麼？",
        "無間道的畫面如何營造張力？",
        "無間道導演用了甚麼手法？",
        "How does Infernal Affairs use colour to convey emotion?",
    ],
)
def test_metadata_only_exact_target_refuses_every_non_whitelisted_intent(
    question: str,
) -> None:
    target_metadata = _passage(
        "metadata:ia",
        "2002_IA_001",
        chinese_title="無間道",
        english_title="Infernal Affairs",
    )
    unrelated_pdf = _passage(
        "pdf:unrelated:p1",
        "unrelated",
        chinese_title="其他深度電影",
        english_title="Unrelated Deep Film",
        passage_kind="pdf",
        page_number=1,
        source_filename="unrelated.pdf",
        distance=0.001,
    )
    service, _, _, generator = _service(
        [unrelated_pdf, target_metadata],
        "不應借用其他電影的內容。[pdf:unrelated:p1]",
        ("pdf:unrelated:p1",),
    )

    result = service.answer(question)

    assert "目前只有結構化電影資料" in result.answer_markdown
    assert [citation.citation_id for citation in result.citations] == ["metadata:ia"]
    assert generator.calls == []


@pytest.mark.parametrize(
    "question",
    [
        "無間道是哪一年上映？",
        "無間道的導演是誰？",
        "無間道的主演有哪些？",
        "What is the runtime of Infernal Affairs?",
        "Who stars in Infernal Affairs?",
        "Tell me the basic information about Infernal Affairs.",
    ],
)
def test_metadata_only_exact_target_allows_present_canonical_metadata_intents(
    question: str,
) -> None:
    target_metadata = _passage(
        "metadata:ia",
        "2002_IA_001",
        chinese_title="無間道",
        english_title="Infernal Affairs",
    )
    unrelated_pdf = _passage(
        "pdf:unrelated:p1",
        "unrelated",
        chinese_title="其他深度電影",
        english_title="Unrelated Deep Film",
        passage_kind="pdf",
        page_number=1,
        source_filename="unrelated.pdf",
        distance=0.001,
    )
    service, _, _, generator = _service(
        [unrelated_pdf, target_metadata],
        "結構化資料可以回答。[metadata:ia]",
        ("metadata:ia",),
    )

    result = service.answer(question)

    assert result.answer_markdown == "結構化資料可以回答。[metadata:ia]"
    assert [item.passage_id for item in generator.calls[0][1]] == ["metadata:ia"]


@pytest.mark.parametrize("question", ["無間道使用甚麼語言？", "What is its rating, 無間道?"])
def test_metadata_whitelist_still_refuses_fields_absent_from_the_passage(question: str) -> None:
    target_metadata = _passage(
        "metadata:ia",
        "2002_IA_001",
        chinese_title="無間道",
        english_title="Infernal Affairs",
    )
    service, _, _, generator = _service(
        [target_metadata],
        "模型不應補完缺失欄位。[metadata:ia]",
        ("metadata:ia",),
    )

    result = service.answer(question)

    assert "目前只有結構化電影資料" in result.answer_markdown
    assert generator.calls == []


def test_no_retrieved_evidence_returns_deterministic_insufficient_answer() -> None:
    service, _, _, generator = _service([], "must not be used", ())

    result = service.answer("資料庫完全沒有命中的問題")

    assert result.answer_markdown == "目前沒有足夠的檢索證據回答這個問題。"
    assert result.citations == ()
    assert result.movies == ()
    assert generator.calls == []


class _GenerationModels:
    def __init__(self, response: object | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.response = response or SimpleNamespace(
            parsed={
                "answer_markdown": "有證據。[metadata:movie]",
                "citation_ids": ["metadata:movie"],
            },
            text=None,
        )

    def generate_content(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        return self.response


def _vertex_evidence() -> tuple[EvidencePassage, ...]:
    return (
        EvidencePassage(
            passage_id="metadata:movie",
            movie_id="movie",
            source_kind="movie_metadata",
            body="受控資料",
            page_number=None,
            source_filename=None,
            movie={"movie_id": "movie", "chinese_title": "電影"},
            poster_available=False,
        ),
    )


def test_vertex_generation_uses_fixed_model_json_schema_and_no_custom_sampling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = _GenerationModels()
    observed_client: dict[str, object] = {}

    def fake_client(**kwargs: object) -> object:
        observed_client.update(kwargs)
        return SimpleNamespace(models=models)

    monkeypatch.setattr("hk_movie_rag.vertex_clients.genai.Client", fake_client)
    client = VertexGenerationClient(
        "motionexpaiweb", "global", "gemini-3.5-flash-lite"
    )
    evidence = _vertex_evidence()

    result = client.generate_grounded("電影是甚麼？", evidence)

    assert result == GeneratedAnswer("有證據。[metadata:movie]", ("metadata:movie",))
    assert observed_client["vertexai"] is True
    assert observed_client["project"] == "motionexpaiweb"
    assert observed_client["location"] == "global"
    call = models.calls[0]
    assert call["model"] == "gemini-3.5-flash-lite"
    config = call["config"]
    assert config.max_output_tokens == 1024
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema["required"] == ["answer_markdown", "citation_ids"]
    assert config.temperature is None
    assert config.top_k is None
    assert config.top_p is None
    assert "只可使用" in config.system_instruction
    assert "目前只有結構化電影資料" in config.system_instruction
    assert "獨立方括號" in config.system_instruction
    assert "[id1][id2]" in config.system_instruction
    assert "metadata:movie" in str(call["contents"])


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(parsed=None, text="{not-json"),
        SimpleNamespace(
            parsed={
                "answer_markdown": "有證據。[metadata:movie]",
                "citation_ids": ["metadata:movie"],
                "poster_url": "https://model-controlled.invalid/poster",
            },
            text=None,
        ),
    ],
)
def test_vertex_generation_rejects_malformed_json_and_extra_keys(
    monkeypatch: pytest.MonkeyPatch, response: object
) -> None:
    models = _GenerationModels(response)
    monkeypatch.setattr(
        "hk_movie_rag.vertex_clients.genai.Client",
        lambda **_kwargs: SimpleNamespace(models=models),
    )
    client = VertexGenerationClient(
        "motionexpaiweb", "global", "gemini-3.5-flash-lite"
    )

    with pytest.raises(VertexGenerationError, match="generation response"):
        client.generate_grounded("問題", _vertex_evidence())


@dataclass(frozen=True)
class _SqlCall:
    sql: str
    params: tuple[object, ...]


@dataclass
class _SearchConnection:
    calls: list[_SqlCall] = field(default_factory=list)
    contract_matches: bool = True

    @contextmanager
    def transaction(self) -> Iterator[_SearchConnection]:
        yield self

    @contextmanager
    def cursor(self) -> Iterator[_SearchCursor]:
        yield _SearchCursor(self)


class _SearchCursor:
    def __init__(self, connection: _SearchConnection) -> None:
        self.connection = connection

    def execute(self, sql: str, params: tuple[object, ...] | None = None) -> None:
        self.connection.calls.append(_SqlCall(sql, params or ()))

    def fetchone(self) -> tuple[object, ...] | None:
        return (RELEASE_ID,) if self.connection.contract_matches else None

    def fetchall(self) -> list[tuple[object, ...]]:
        return [
            (
                "pdf:drunken:p1",
                "1978_ZQ_001",
                "pdf",
                "page body",
                1,
                "drunken-doc",
                "drunken.pdf",
                {"movie_id": "1978_ZQ_001", "chinese_title": "醉拳"},
                True,
                0.25,
            )
        ]


def test_repository_question_search_returns_grounding_records_and_exact_match_sql() -> None:
    connection = _SearchConnection()
    repository = RagRepository(connection)

    result = repository.search(
        RELEASE_ID,
        [0.1] * 768,
        limit=8,
        question="比較醉拳與其他電影",
        embedding_model="gemini-embedding-2",
        embedding_dimension=768,
    )

    assert result[0]["page_number"] == 1
    assert result[0]["movie"] == {
        "movie_id": "1978_ZQ_001",
        "chinese_title": "醉拳",
    }
    assert result[0]["poster_available"] is True
    contract_call = connection.calls[0]
    assert "FOR SHARE" in contract_call.sql
    assert contract_call.params == (RELEASE_ID, "gemini-embedding-2", 768)
    call = connection.calls[1]
    assert "exact_position" in call.sql
    assert "payload ->> 'chinese_title'" in call.sql
    assert "quality_status" in call.sql
    assert "asset.is_primary" in call.sql
    assert "asset.derived_content_sha256 ~ '^[0-9a-f]{64}$'" in call.sql
    assert "asset.derived_byte_length > 0" in call.sql
    assert "asset.derived_mime_type = 'image/webp'" in call.sql
    assert call.params[-1] == 8
    assert "比較醉拳與其他電影" in call.params


def test_repository_question_search_fails_if_active_contract_changes_before_search() -> None:
    connection = _SearchConnection(contract_matches=False)
    repository = RagRepository(connection)

    with pytest.raises(RagDatabaseError, match="query embedding contract"):
        repository.search(
            RELEASE_ID,
            [0.1] * 768,
            limit=8,
            question="醉拳",
            embedding_model="gemini-embedding-2",
            embedding_dimension=768,
        )

    assert len(connection.calls) == 1
    assert "FOR SHARE" in connection.calls[0].sql
