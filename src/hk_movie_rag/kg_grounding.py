"""Single-turn, path-bound grounding for Graph Atlas relationship explanations."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol, TypeAlias, cast

from .kg_db import GraphRecommendationPathSnapshot
from .kg_types import GraphPredicate, GraphSourceField
from .rag_query import (
    EvidencePassage,
    QueryEmbeddingClient,
    _ordered_unique_evidence,
    _validated_query_contract,
)
from .retrieval import has_deep_analysis_intent

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_MARKER_RE = re.compile(r"\[([^\[\]\r\n]+)\]")
_MARKDOWN_INLINE_DESTINATION_RE = re.compile(r"\]\(")
_MARKDOWN_REFERENCE_DEFINITION_RE = re.compile(r"\[[^\r\n]*\]:")
_MARKDOWN_BLOCKQUOTE_RE = re.compile(r"(?m)^[ \t]{0,3}>")
_RAW_HTML_RE = re.compile(r"(?is)<\s*(?:[!?]|/?\s*[a-z][^>]*>)")
_HTML_LINK_ATTRIBUTE_RE = re.compile(r"(?i)\b(?:href|src)\s*=")
_URI_RE = re.compile(r"(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}:(?=\S)")
_DOMAIN_RE = re.compile(r"(?i)\b(?:www\.|(?:[a-z0-9](?:[a-z0-9-]{0,62})\.)+)[a-z]{2,63}")
_PATH_RE = re.compile(
    r"(?:^|[\s:：,，;；!！?？(（\[【{<='\"“”])(?:"
    r"(?:\.\.?/|/|~/)[^\s<>\[\]]+|"
    r"(?=[^\s<>\[\]]*[^\W\d_])[^/\s<>\[\]]+(?:/[^\s<>\[\]]+)+)"
)
_WINDOWS_PATH_RE = re.compile(
    r"(?i)(?:^|[\s:：,，;；!！?？(（\[【{<='\"“”])"
    r"(?:\\\\[^\\\s<>:\"|?*]+\\[^\\\s<>:\"|?*]+|"
    r"\\[^\\\s<>:\"|?*]+|"
    r"(?:\.{1,2}|[^\\\s<>:\"|?*]+)\\[^\\\s<>:\"|?*]+)"
)
_MAX_PASSAGES = 8
_UNSUPPORTED_DEEP = "目前只有結構化關係證據，不能提供沒有深度文檔支持的分析。"
_HISTORICAL_WORDS = ("歷史", "历史")
_HISTORICAL_ENGLISH_RE = re.compile(
    r"(?<![a-z0-9])(?:history|histories|historic|historical|historically|historian|"
    r"historians|historiography|historiographical)(?![a-z0-9])"
)
_GRAPH_QUALITATIVE_CHINESE_PATTERNS = (
    re.compile(r"(?:特色|特[點点]|代表性|獨特|独特)"),
    re.compile(
        r"(?:(?:共同|常[見见])[^？?。！!\r\n]{0,24}(?:元素|角色)|"
        r"(?:元素|角色)[^？?。！!\r\n]{0,24}(?:共同|常[見见]))"
    ),
    re.compile(r"(?:表[現现]|呈[現现])"),
    re.compile(r"(?:節奏|节奏)"),
)
_ENGLISH_WORD_RE = re.compile(r"[a-z]+(?:-[a-z]+)?")
_REPRESENTATIVE_WORDS = frozenset({"representative", "distinctive"})
_COMMON_WORDS = frozenset({"common"})
_COMMON_AT_END_RE = re.compile(r"\bcommon\b[.!?]?\s*(?:\[[^\]\r\n]+\]\s*)*\Z")
_COPULA_WORDS = frozenset({"am", "are", "be", "been", "being", "is", "was", "were"})
_ELEMENT_ROLE_WORDS = frozenset({"element", "elements", "role", "roles"})
_STRUCTURED_COMMON_NOUNS = frozenset(
    {
        "actor",
        "actors",
        "director",
        "directors",
        "genre",
        "genres",
        "movie",
        "movies",
        "predicate",
        "predicates",
        "screenwriter",
        "screenwriters",
        "type",
        "types",
        "writer",
        "writers",
    }
)
_HOW_WORDS = frozenset({"how"})
_RELATIONSHIP_WORDS = frozenset({"relationship", "relationships"})
_REPRESENTATION_WORDS = frozenset(
    {
        "depict",
        "depicted",
        "depicting",
        "depicts",
        "express",
        "expressed",
        "expresses",
        "expressing",
        "portray",
        "portrayed",
        "portraying",
        "portrays",
        "present",
        "presented",
        "presenting",
        "presents",
        "represent",
        "represented",
        "representing",
        "represents",
    }
)
_ASSERTIVE_REPRESENTATION_WORDS = _REPRESENTATION_WORDS - {"present"}
_PACING_WORDS = frozenset({"fast-paced", "pacing"})
_PACE_MODIFIER_WORDS = frozenset({"brisk", "briskly", "fast"})
_PACED_WORDS = frozenset({"paced"})
_BRISK_WORDS = frozenset({"brisk", "briskly"})


class GraphGroundingError(RuntimeError):
    """Controlled failure for a graph explanation that cannot be proven."""


@dataclass(frozen=True, slots=True)
class GraphEdgeEvidence:
    """One server-created immutable graph edge supplied to generation."""

    evidence_id: str
    edge_id: str
    predicate: GraphPredicate
    subject_entity_id: str
    subject_label: str
    object_entity_id: str
    object_label: str
    source_movie_id: str
    source_field: GraphSourceField
    source_value_sha256: str

    def __post_init__(self) -> None:
        contract = {
            "DIRECTED_BY": "director",
            "WRITTEN_BY": "screenwriter",
            "ACTED_IN": "cast",
            "HAS_GENRE": "genre",
        }
        if (
            type(self.edge_id) is not str
            or _SHA256_RE.fullmatch(self.edge_id) is None
            or self.evidence_id != f"graph:{self.edge_id}"
            or contract.get(self.predicate) != self.source_field
            or type(self.source_value_sha256) is not str
            or _SHA256_RE.fullmatch(self.source_value_sha256) is None
        ):
            raise GraphGroundingError("graph edge evidence is invalid")
        for value in (
            self.subject_entity_id,
            self.subject_label,
            self.object_entity_id,
            self.object_label,
            self.source_movie_id,
        ):
            if type(value) is not str or not value.strip() or len(value) > 256:
                raise GraphGroundingError("graph edge evidence is invalid")


SuppliedEvidence: TypeAlias = GraphEdgeEvidence | EvidencePassage


@dataclass(frozen=True, slots=True)
class GeneratedGraphAnswer:
    """Strict provider output before server grounding validation."""

    answer_markdown: str
    citation_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            type(self.answer_markdown) is not str
            or isinstance(self.citation_ids, (str, bytes))
            or not isinstance(self.citation_ids, Sequence)
        ):
            raise GraphGroundingError("graph generation response is invalid")
        object.__setattr__(self, "citation_ids", tuple(self.citation_ids))


@dataclass(frozen=True, slots=True)
class GraphExplanation:
    """Fully validated explanation plus ordered evidence and selected path identity."""

    answer_markdown: str
    citation_ids: tuple[str, ...]
    citations: tuple[SuppliedEvidence, ...]
    path_entity_ids: tuple[str, ...] = ()
    path_edge_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.citation_ids, (str, bytes)) or isinstance(self.citations, (str, bytes)):
            raise GraphGroundingError("graph explanation is invalid")
        citation_ids = tuple(self.citation_ids)
        citations = tuple(_validated_supplied_evidence(item) for item in self.citations)
        if citation_ids != tuple(_evidence_id(item) for item in citations):
            raise GraphGroundingError("graph explanation citation binding is invalid")
        object.__setattr__(self, "citation_ids", citation_ids)
        object.__setattr__(self, "citations", citations)
        object.__setattr__(self, "path_entity_ids", tuple(self.path_entity_ids))
        object.__setattr__(self, "path_edge_ids", tuple(self.path_edge_ids))


class GraphGenerationClient(Protocol):
    def generate_graph_explanation(
        self,
        question: str,
        supplied_evidence: tuple[SuppliedEvidence, ...],
        required_graph_citation_ids: tuple[str, ...],
    ) -> GeneratedGraphAnswer: ...


class _PathReloader(Protocol):
    def reload_explanation_path(
        self, path_entity_ids: tuple[str, ...], path_edge_ids: tuple[str, ...]
    ) -> GraphRecommendationPathSnapshot: ...


class _RagRepository(Protocol):
    def assert_query_ready(self, release_id: str) -> None: ...

    def release_state(self, release_id: str) -> object: ...

    def search(
        self,
        release_id: str,
        embedding: Sequence[float],
        limit: int = _MAX_PASSAGES,
        *,
        question: str | None = None,
        embedding_model: str | None = None,
        embedding_dimension: int | None = None,
        target_movie_ids: tuple[str, ...] = (),
    ) -> list[dict[str, object]]: ...


def validate_graph_generated_answer(
    answer: GeneratedGraphAnswer,
    supplied_evidence: tuple[SuppliedEvidence, ...],
    required_graph_citation_ids: tuple[str, ...],
) -> GraphExplanation:
    """Require an exact graph citation subsequence and exact ordered text markers."""
    if type(answer) is not GeneratedGraphAnswer or type(supplied_evidence) is not tuple:
        raise GraphGroundingError("graph generation response is invalid")
    evidence = tuple(_validated_supplied_evidence(item) for item in supplied_evidence)
    evidence_by_id: dict[str, SuppliedEvidence] = {}
    for item in evidence:
        evidence_id = _evidence_id(item)
        if evidence_id in evidence_by_id:
            raise GraphGroundingError("supplied graph evidence identity is invalid")
        evidence_by_id[evidence_id] = item
    if (
        type(required_graph_citation_ids) is not tuple
        or not required_graph_citation_ids
        or len(set(required_graph_citation_ids)) != len(required_graph_citation_ids)
        or any(
            type(item) is not str
            or not item.startswith("graph:")
            or type(evidence_by_id.get(item)) is not GraphEdgeEvidence
            for item in required_graph_citation_ids
        )
    ):
        raise GraphGroundingError("required graph citation IDs are invalid")
    if type(answer.citation_ids) is not tuple or not answer.citation_ids:
        raise GraphGroundingError("graph generation citation list is invalid")
    citation_ids = answer.citation_ids
    if (
        any(type(item) is not str or not item for item in citation_ids)
        or len(set(citation_ids)) != len(citation_ids)
        or any(item not in evidence_by_id for item in citation_ids)
        or tuple(item for item in citation_ids if item.startswith("graph:"))
        != required_graph_citation_ids
    ):
        raise GraphGroundingError("graph generation citations are invalid")
    if type(answer.answer_markdown) is not str:
        raise GraphGroundingError("graph generation response is invalid")
    markdown = answer.answer_markdown.strip()
    marker_ids = tuple(_MARKER_RE.findall(markdown))
    if not markdown or marker_ids != citation_ids:
        raise GraphGroundingError("graph citation markers are invalid")
    without_markers = markdown
    for citation_id in citation_ids:
        without_markers = without_markers.replace(f"[{citation_id}]", "", 1)
    if (
        _MARKDOWN_INLINE_DESTINATION_RE.search(markdown)
        or _MARKDOWN_REFERENCE_DEFINITION_RE.search(markdown)
        or _MARKDOWN_BLOCKQUOTE_RE.search(markdown)
        or _RAW_HTML_RE.search(markdown)
        or _HTML_LINK_ATTRIBUTE_RE.search(markdown)
        or _URI_RE.search(without_markers)
        or _DOMAIN_RE.search(without_markers)
        or _PATH_RE.search(without_markers)
        or _WINDOWS_PATH_RE.search(without_markers)
        or not any(character.isalnum() for character in without_markers)
    ):
        raise GraphGroundingError("graph generation response is invalid")
    for line in markdown.splitlines():
        if not line.strip():
            continue
        line_marker_ids = tuple(_MARKER_RE.findall(line))
        if not line_marker_ids:
            raise GraphGroundingError("graph generation contains an uncited claim")
        if _requires_deep_evidence(line) and not any(
            type(evidence_by_id[citation_id]) is EvidencePassage
            and cast(EvidencePassage, evidence_by_id[citation_id]).source_kind == "pdf_page"
            for citation_id in line_marker_ids
        ):
            raise GraphGroundingError("deep graph claim is not document grounded")
    return GraphExplanation(
        markdown,
        citation_ids,
        tuple(evidence_by_id[item] for item in citation_ids),
    )


class GraphExplanationService:
    """Reload a selected graph path and generate one history-free explanation."""

    def __init__(
        self,
        *,
        path_reloader: _PathReloader,
        generator: GraphGenerationClient,
        rag_repository: _RagRepository | None = None,
        embedding_client: QueryEmbeddingClient | None = None,
    ) -> None:
        if (rag_repository is None) != (embedding_client is None):
            raise TypeError("graph RAG dependencies must be supplied together")
        self._path_reloader = path_reloader
        self._generator = generator
        self._rag_repository = rag_repository
        self._embedding_client = embedding_client

    def explain(
        self,
        question: str,
        path_entity_ids: tuple[str, ...],
        path_edge_ids: tuple[str, ...],
    ) -> GraphExplanation:
        normalized = _question(question)
        if type(path_entity_ids) is not tuple or type(path_edge_ids) is not tuple:
            raise GraphGroundingError("graph explanation request is invalid")
        try:
            path = self._path_reloader.reload_explanation_path(path_entity_ids, path_edge_ids)
            if type(path) is not GraphRecommendationPathSnapshot:
                raise TypeError("invalid reloaded path")
            trusted_entity_ids = tuple(item.record.entity_id for item in path.entities)
            trusted_edge_ids = tuple(item.edge_id for item in path.edges)
            if trusted_entity_ids != path_entity_ids or trusted_edge_ids != path_edge_ids:
                raise ValueError("reloaded path identity mismatch")
            labels = {item.record.entity_id: item.record.canonical_label for item in path.entities}
            graph_evidence = tuple(
                GraphEdgeEvidence(
                    evidence_id=f"graph:{edge.edge_id}",
                    edge_id=edge.edge_id,
                    predicate=edge.predicate,
                    subject_entity_id=edge.subject_entity_id,
                    subject_label=labels[edge.subject_entity_id],
                    object_entity_id=edge.object_entity_id,
                    object_label=labels[edge.object_entity_id],
                    source_movie_id=edge.source_movie_id,
                    source_field=edge.source_field,
                    source_value_sha256=edge.source_value_sha256,
                )
                for edge in path.edges
            )
            passages = self._optional_passages(normalized, path)
            supplied: tuple[SuppliedEvidence, ...] = (*graph_evidence, *passages)
            required = tuple(item.evidence_id for item in graph_evidence)
            requires_deep_evidence = _requires_deep_evidence(normalized)
            has_pdf_evidence = any(item.source_kind == "pdf_page" for item in passages)
            if requires_deep_evidence and not has_pdf_evidence:
                generated = GeneratedGraphAnswer(
                    _UNSUPPORTED_DEEP + "".join(f"[{item}]" for item in required),
                    required,
                )
            else:
                generated = self._generator.generate_graph_explanation(
                    normalized, supplied, required
                )
            explanation = validate_graph_generated_answer(generated, supplied, required)
            if (
                requires_deep_evidence
                and has_pdf_evidence
                and not any(
                    type(item) is EvidencePassage and item.source_kind == "pdf_page"
                    for item in explanation.citations
                )
            ):
                raise GraphGroundingError("deep graph explanation is not document grounded")
        except GraphGroundingError:
            raise GraphGroundingError("graph explanation is unavailable") from None
        except Exception:  # noqa: BLE001 - repository and provider boundaries stay redacted
            raise GraphGroundingError("graph explanation is unavailable") from None
        return GraphExplanation(
            explanation.answer_markdown,
            explanation.citation_ids,
            explanation.citations,
            trusted_entity_ids,
            trusted_edge_ids,
        )

    def _optional_passages(
        self, question: str, path: GraphRecommendationPathSnapshot
    ) -> tuple[EvidencePassage, ...]:
        repository = self._rag_repository
        client = self._embedding_client
        if repository is None or client is None:
            return ()
        model, dimension = _validated_query_contract(client)
        release_ids = {item.rag_release_id for item in path.entities}
        if len(release_ids) != 1:
            raise GraphGroundingError("graph path release binding is invalid")
        release_id = next(iter(release_ids))
        movie_ids = tuple(
            cast(str, item.record.payload["movie_id"])
            for item in path.entities
            if item.record.entity_type == "movie"
        )
        repository.assert_query_ready(release_id)
        state = repository.release_state(release_id)
        if (
            getattr(state, "status", None) != "active"
            or getattr(state, "embedding_model", None) != model
            or getattr(state, "embedding_dimension", None) != dimension
        ):
            raise GraphGroundingError("active release does not match graph query contract")
        embedding = client.embed_query(f"task: search result | query: {question}")
        if (
            not isinstance(embedding, Sequence)
            or isinstance(embedding, (str, bytes))
            or len(embedding) != dimension
            or any(type(value) is not float or not math.isfinite(value) for value in embedding)
        ):
            raise GraphGroundingError("graph query embedding is invalid")
        records = repository.search(
            release_id,
            embedding,
            limit=_MAX_PASSAGES,
            question=question,
            embedding_model=model,
            embedding_dimension=dimension,
            target_movie_ids=movie_ids,
        )
        passages = _ordered_unique_evidence(question, records, distance_cutoff=None)
        if any(item.movie_id not in movie_ids for item in passages):
            raise GraphGroundingError("graph passage scope is invalid")
        return tuple(_validated_passage(item) for item in passages)


def _question(value: object) -> str:
    if type(value) is not str:
        raise GraphGroundingError("graph explanation request is invalid")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphGroundingError("graph explanation request is invalid") from None
    normalized = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(normalized) <= 1_000:
        raise GraphGroundingError("graph explanation request is invalid")
    return normalized


def _requires_deep_evidence(question: str) -> bool:
    folded = question.casefold()
    return (
        has_deep_analysis_intent(question)
        or _has_graph_qualitative_intent(folded)
        or any(word in folded for word in _HISTORICAL_WORDS)
        or _HISTORICAL_ENGLISH_RE.search(folded) is not None
    )


def _has_graph_qualitative_intent(folded: str) -> bool:
    if any(pattern.search(folded) is not None for pattern in _GRAPH_QUALITATIVE_CHINESE_PATTERNS):
        return True
    words = tuple(_ENGLISH_WORD_RE.findall(folded))
    return (
        any(word in _PACING_WORDS for word in words)
        or any(word in _ASSERTIVE_REPRESENTATION_WORDS for word in words)
        or any(word in _REPRESENTATIVE_WORDS for word in words)
        or _has_contextual_common(folded, words)
        or _word_families_within(words, _BRISK_WORDS, _RELATIONSHIP_WORDS, 2)
        or _word_families_within(words, _PACE_MODIFIER_WORDS, _PACED_WORDS, 0)
        or _word_families_within(words, _COMMON_WORDS, _ELEMENT_ROLE_WORDS, 6)
        or _word_families_within(words, _HOW_WORDS, _REPRESENTATION_WORDS, 12)
    )


def _has_contextual_common(folded: str, words: tuple[str, ...]) -> bool:
    for index, word in enumerate(words):
        if word != "common" or (
            index + 1 < len(words) and words[index + 1] in _STRUCTURED_COMMON_NOUNS
        ):
            continue
        if _COMMON_AT_END_RE.search(folded) is not None or any(
            words[position] in _COPULA_WORDS
            for position in range(max(0, index - 4), min(len(words), index + 5))
        ):
            return True
    return False


def _word_families_within(
    words: tuple[str, ...], left: frozenset[str], right: frozenset[str], distance: int
) -> bool:
    left_positions = tuple(index for index, word in enumerate(words) if word in left)
    right_positions = tuple(index for index, word in enumerate(words) if word in right)
    return any(
        abs(left_index - right_index) - 1 <= distance
        for left_index in left_positions
        for right_index in right_positions
    )


def _evidence_id(item: SuppliedEvidence) -> str:
    return item.evidence_id if isinstance(item, GraphEdgeEvidence) else item.passage_id


def _validated_supplied_evidence(value: object) -> SuppliedEvidence:
    if type(value) is GraphEdgeEvidence:
        return cast(GraphEdgeEvidence, value)
    if type(value) is EvidencePassage:
        return _validated_passage(cast(EvidencePassage, value))
    raise GraphGroundingError("supplied graph evidence is invalid")


def _validated_passage(value: EvidencePassage) -> EvidencePassage:
    if (
        type(value.passage_id) is not str
        or not value.passage_id
        or value.passage_id.startswith("graph:")
        or type(value.movie_id) is not str
        or not value.movie_id
        or value.source_kind not in {"movie_metadata", "pdf_page"}
        or type(value.body) is not str
        or not value.body
        or not isinstance(value.movie, Mapping)
        or value.movie.get("movie_id") != value.movie_id
        or type(value.poster_available) is not bool
        or (
            value.source_kind == "movie_metadata"
            and (value.page_number is not None or value.source_filename is not None)
        )
        or (
            value.source_kind == "pdf_page"
            and (
                type(value.page_number) is not int
                or value.page_number < 1
                or type(value.source_filename) is not str
                or not value.source_filename
            )
        )
    ):
        raise GraphGroundingError("supplied passage evidence is invalid")
    return EvidencePassage(
        value.passage_id,
        value.movie_id,
        value.source_kind,
        value.body,
        value.page_number,
        value.source_filename,
        MappingProxyType(dict(value.movie)),
        value.poster_available,
        value.distance,
    )
