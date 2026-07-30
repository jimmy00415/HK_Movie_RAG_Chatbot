"""Grounding contracts for retrieval and Vertex-backed movie answers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from hk_movie_rag.rag_db import RagRepository
from hk_movie_rag.rag_query import (
    EvidencePassage,
    GeneratedAnswer,
    GroundingError,
    QueryService,
    QueryValidationError,
)
from hk_movie_rag.vertex_clients import VertexGenerationClient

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
    return {
        "passage_id": passage_id,
        "movie_id": movie_id,
        "passage_kind": passage_kind,
        "body": f"{chinese_title} 的受控證據：{passage_id}",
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
    calls: list[dict[str, object]] = field(default_factory=list)

    def search(
        self,
        release_id: str,
        embedding: list[float],
        limit: int = 8,
        *,
        question: str | None = None,
    ) -> list[dict[str, object]]:
        self.calls.append(
            {
                "release_id": release_id,
                "embedding": embedding,
                "limit": limit,
                "question": question,
            }
        )
        return self.passages


@dataclass
class FakeEmbeddingClient:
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
    assert generator.calls[0][0] == "醉拳 / Drunken Master 是誰主演？"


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
        "metadata:1982_ZJPD_001",
        "metadata:other",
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


def test_no_retrieved_evidence_returns_deterministic_insufficient_answer() -> None:
    service, _, _, generator = _service([], "must not be used", ())

    result = service.answer("資料庫完全沒有命中的問題")

    assert result.answer_markdown == "目前沒有足夠的檢索證據回答這個問題。"
    assert result.citations == ()
    assert result.movies == ()
    assert generator.calls == []


class _GenerationModels:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def generate_content(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        return SimpleNamespace(
            parsed={
                "answer_markdown": "有證據。[metadata:movie]",
                "citation_ids": ["metadata:movie"],
            },
            text=None,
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
    evidence = (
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
    assert "metadata:movie" in str(call["contents"])


@dataclass(frozen=True)
class _SqlCall:
    sql: str
    params: tuple[object, ...]


@dataclass
class _SearchConnection:
    calls: list[_SqlCall] = field(default_factory=list)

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
    )

    assert result[0]["page_number"] == 1
    assert result[0]["movie"] == {
        "movie_id": "1978_ZQ_001",
        "chinese_title": "醉拳",
    }
    assert result[0]["poster_available"] is True
    call = connection.calls[0]
    assert "exact_position" in call.sql
    assert "payload ->> 'chinese_title'" in call.sql
    assert "quality_status" in call.sql
    assert call.params[-1] == 8
    assert "比較醉拳與其他電影" in call.params
