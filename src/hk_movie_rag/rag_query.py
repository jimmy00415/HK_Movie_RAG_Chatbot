"""Release-scoped retrieval, grounded generation, and citation validation."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import quote

from .vertex_clients import EmbeddingClient

_MAX_QUESTION_CHARACTERS = 1000
_MAX_PASSAGES = 8
_DEEP_ANALYSIS_MARKERS = (
    "分析",
    "美學",
    "風格",
    "鏡頭",
    "敘事",
    "主題",
    "評論",
    "解讀",
    "深度",
    "aesthetic",
    "analysis",
    "cinematography",
    "narrative",
    "style",
    "theme",
)
_BRACKETED_TOKEN = re.compile(r"\[([^\[\]\r\n]+)\]")


class QueryValidationError(ValueError):
    """Raised when a user question is outside the bounded demo contract."""


class GroundingError(RuntimeError):
    """Raised when retrieval or generation cannot prove a grounded answer."""


@dataclass(frozen=True)
class GeneratedAnswer:
    """Strict output accepted from a generation adapter before grounding checks."""

    answer_markdown: str
    citation_ids: tuple[str, ...]


@dataclass(frozen=True)
class EvidencePassage:
    """One immutable repository passage supplied to the generator."""

    passage_id: str
    movie_id: str
    source_kind: Literal["movie_metadata", "pdf_page"]
    body: str
    page_number: int | None
    source_filename: str | None
    movie: Mapping[str, object]
    poster_available: bool


@dataclass(frozen=True)
class Citation:
    """Server-built citation; every field originates in a repository record."""

    citation_id: str
    movie_id: str
    movie_title: str
    source_kind: Literal["movie_metadata", "pdf_page"]
    page_number: int | None
    source_filename: str | None
    excerpt: str


@dataclass(frozen=True)
class MovieCard:
    """Deduplicated movie metadata and an optional same-origin poster route."""

    movie_id: str
    chinese_title: str
    english_title: str
    release_date: str
    director: str
    cast: str
    genre: str
    poster_url: str | None


@dataclass(frozen=True)
class ChatAnswer:
    """Validated answer returned by the application service."""

    answer_markdown: str
    citations: tuple[Citation, ...]
    movies: tuple[MovieCard, ...]


class QueryRepository(Protocol):
    """Read boundary required by :class:`QueryService`."""

    def search(
        self,
        release_id: str,
        embedding: Sequence[float],
        limit: int = _MAX_PASSAGES,
        *,
        question: str | None = None,
    ) -> list[dict[str, object]]: ...


class GenerationClient(Protocol):
    """Grounded generation boundary implemented by the Vertex adapter."""

    def generate_grounded(
        self, question: str, passages: tuple[EvidencePassage, ...]
    ) -> GeneratedAnswer: ...


class QueryService:
    """Answer bounded questions from one active RAG release."""

    def __init__(
        self,
        release_id: str,
        repository: QueryRepository,
        embedding_client: EmbeddingClient,
        generator: GenerationClient,
    ) -> None:
        if not release_id.strip():
            raise QueryValidationError("release ID must be non-empty")
        self.release_id = release_id
        self.repository = repository
        self.embedding_client = embedding_client
        self.generator = generator

    def answer(self, question: str) -> ChatAnswer:
        """Retrieve at most eight unique passages and return a cited answer."""
        normalized = _validated_question(question)
        query_text = f"task: search result | query: {normalized}"
        query_embedding = self.embedding_client.embed_query(query_text)
        records = self.repository.search(
            self.release_id,
            query_embedding,
            limit=_MAX_PASSAGES,
            question=normalized,
        )
        evidence = _ordered_unique_evidence(normalized, records)
        if not evidence:
            return ChatAnswer(
                answer_markdown="目前沒有足夠的檢索證據回答這個問題。",
                citations=(),
                movies=(),
            )

        if _requires_deep_evidence(normalized) and all(
            passage.source_kind == "movie_metadata" for passage in evidence
        ):
            citation_ids = tuple(passage.passage_id for passage in evidence)
            citations = _build_citations(citation_ids, evidence)
            markers = "".join(f"[{citation_id}]" for citation_id in citation_ids)
            return ChatAnswer(
                answer_markdown=(
                    "目前只有結構化電影資料，不能提供沒有深度文檔支持的分析。"
                    f"{markers}"
                ),
                citations=citations,
                movies=_build_movie_cards(citations, evidence),
            )

        generated = self.generator.generate_grounded(normalized, evidence)
        answer_markdown, citation_ids = _validated_generated_answer(generated, evidence)
        citations = _build_citations(citation_ids, evidence)
        return ChatAnswer(
            answer_markdown=answer_markdown,
            citations=citations,
            movies=_build_movie_cards(citations, evidence),
        )


def _validated_question(question: str) -> str:
    if not isinstance(question, str):
        raise QueryValidationError("question must be text")
    normalized = question.strip()
    if not normalized:
        raise QueryValidationError("question must be non-empty")
    if len(normalized) > _MAX_QUESTION_CHARACTERS:
        raise QueryValidationError("question must contain at most 1000 characters")
    return normalized


def _ordered_unique_evidence(
    question: str, records: Sequence[Mapping[str, object]]
) -> tuple[EvidencePassage, ...]:
    parsed = [_evidence_from_record(record) for record in records]
    indexed = list(enumerate(parsed))
    indexed.sort(key=lambda item: _evidence_order(question, item[1], item[0]))
    unique: list[EvidencePassage] = []
    seen: set[str] = set()
    for _, passage in indexed:
        if passage.passage_id in seen:
            continue
        seen.add(passage.passage_id)
        unique.append(passage)
        if len(unique) == _MAX_PASSAGES:
            break
    return tuple(unique)


def _evidence_order(
    question: str, passage: EvidencePassage, original_index: int
) -> tuple[int, int, int]:
    folded_question = question.casefold()
    terms = (
        passage.movie_id,
        _movie_text(passage.movie, "chinese_title"),
        _movie_text(passage.movie, "english_title"),
    )
    positions = [
        position
        for term in terms
        if term.strip() and (position := folded_question.find(term.casefold())) >= 0
    ]
    if positions:
        return (0, min(positions), original_index)
    return (1, original_index, original_index)


def _evidence_from_record(record: Mapping[str, object]) -> EvidencePassage:
    passage_id = _required_record_text(record, "passage_id")
    movie_id = _required_record_text(record, "movie_id")
    body = _required_record_text(record, "body")
    passage_kind = _required_record_text(record, "passage_kind")
    movie = record.get("movie")
    if not isinstance(movie, Mapping):
        raise GroundingError("repository passage has no movie record")
    movie_record = dict(movie)
    if _movie_text(movie_record, "movie_id") != movie_id:
        raise GroundingError("repository passage movie identity mismatch")
    poster_available = record.get("poster_available", False)
    if not isinstance(poster_available, bool):
        raise GroundingError("repository passage poster state is invalid")

    if passage_kind == "metadata":
        source_kind: Literal["movie_metadata", "pdf_page"] = "movie_metadata"
        page_number = None
        source_filename = None
    elif passage_kind == "pdf":
        source_kind = "pdf_page"
        raw_page = record.get("page_number")
        if not isinstance(raw_page, int) or isinstance(raw_page, bool) or raw_page < 1:
            raise GroundingError("repository PDF passage page number is invalid")
        page_number = raw_page
        raw_filename = record.get("source_filename")
        if not isinstance(raw_filename, str) or not raw_filename:
            raise GroundingError("repository PDF passage source is invalid")
        source_filename = raw_filename
    else:
        raise GroundingError("repository passage source kind is invalid")

    return EvidencePassage(
        passage_id=passage_id,
        movie_id=movie_id,
        source_kind=source_kind,
        body=body,
        page_number=page_number,
        source_filename=source_filename,
        movie=movie_record,
        poster_available=poster_available,
    )


def _validated_generated_answer(
    generated: GeneratedAnswer, evidence: Sequence[EvidencePassage]
) -> tuple[str, tuple[str, ...]]:
    if not isinstance(generated, GeneratedAnswer):
        raise GroundingError("generation response is invalid")
    answer_markdown = generated.answer_markdown.strip()
    if not answer_markdown:
        raise GroundingError("generation response is empty")
    if not isinstance(generated.citation_ids, tuple) or not all(
        isinstance(citation_id, str) and citation_id
        for citation_id in generated.citation_ids
    ):
        raise GroundingError("generation citation list is invalid")
    citation_ids = generated.citation_ids
    if len(set(citation_ids)) != len(citation_ids):
        raise GroundingError("duplicate citation ID")
    known = {passage.passage_id for passage in evidence}
    unknown = [citation_id for citation_id in citation_ids if citation_id not in known]
    if unknown:
        raise GroundingError("unknown citation ID")
    if not citation_ids:
        raise GroundingError("uncited generated claim")

    markers = {f"[{citation_id}]" for citation_id in citation_ids}
    bracketed = set(_BRACKETED_TOKEN.findall(answer_markdown))
    if any(token not in known for token in bracketed):
        raise GroundingError("unknown citation ID")
    if any(marker not in answer_markdown for marker in markers):
        raise GroundingError("declared citation is missing from answer")
    for line in answer_markdown.splitlines():
        if line.strip() and not any(marker in line for marker in markers):
            raise GroundingError("uncited generated claim")
    return answer_markdown, citation_ids


def _build_citations(
    citation_ids: Sequence[str], evidence: Sequence[EvidencePassage]
) -> tuple[Citation, ...]:
    evidence_by_id = {passage.passage_id: passage for passage in evidence}
    citations: list[Citation] = []
    for citation_id in citation_ids:
        passage = evidence_by_id[citation_id]
        movie_title = _movie_text(passage.movie, "chinese_title") or _movie_text(
            passage.movie, "english_title"
        )
        citations.append(
            Citation(
                citation_id=citation_id,
                movie_id=passage.movie_id,
                movie_title=movie_title or passage.movie_id,
                source_kind=passage.source_kind,
                page_number=passage.page_number,
                source_filename=passage.source_filename,
                excerpt=_excerpt(passage.body),
            )
        )
    return tuple(citations)


def _build_movie_cards(
    citations: Sequence[Citation], evidence: Sequence[EvidencePassage]
) -> tuple[MovieCard, ...]:
    cited_movie_ids = dict.fromkeys(citation.movie_id for citation in citations)
    cards: list[MovieCard] = []
    for movie_id in cited_movie_ids:
        movie_passages = [passage for passage in evidence if passage.movie_id == movie_id]
        if not movie_passages:
            raise GroundingError("citation movie record is unavailable")
        movie = movie_passages[0].movie
        poster_available = any(passage.poster_available for passage in movie_passages)
        cards.append(
            MovieCard(
                movie_id=movie_id,
                chinese_title=_movie_text(movie, "chinese_title"),
                english_title=_movie_text(movie, "english_title"),
                release_date=_movie_text(movie, "release_date"),
                director=_movie_text(movie, "director"),
                cast=_movie_text(movie, "cast"),
                genre=_movie_text(movie, "genre"),
                poster_url=(
                    f"/api/posters/{quote(movie_id, safe='')}" if poster_available else None
                ),
            )
        )
    return tuple(cards)


def _required_record_text(record: Mapping[str, object], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise GroundingError(f"repository passage field is invalid: {key}")
    return value


def _movie_text(movie: Mapping[str, object], key: str) -> str:
    value = movie.get(key)
    return value if isinstance(value, str) else ""


def _excerpt(body: str, limit: int = 360) -> str:
    normalized = " ".join(body.split())
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: limit - 1].rstrip()}…"


def _requires_deep_evidence(question: str) -> bool:
    folded = question.casefold()
    return any(marker in folded for marker in _DEEP_ANALYSIS_MARKERS)
