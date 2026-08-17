"""Strict authenticated HTTP boundary for the six Graph Atlas operations."""

from __future__ import annotations

import inspect
import math
import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Annotated, Any, Literal, Protocol, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from starlette.concurrency import run_in_threadpool

from .kg_cursor import GraphCursorError, validate_graph_entity_id
from .kg_grounding import (
    GeneratedGraphAnswer,
    GraphEdgeEvidence,
    GraphExplanation,
    GraphGroundingError,
    validate_graph_generated_answer,
)
from .kg_query import (
    GraphNeighborhoodRequest as QueryGraphNeighborhoodRequest,
)
from .kg_query import GraphPathSelection as QueryGraphPathSelection
from .kg_query import GraphPathsRequest as QueryGraphPathsRequest
from .kg_query import (
    GraphQueryNotFoundError,
    GraphQueryValidationError,
)
from .kg_query import (
    GraphRecommendationRequest as QueryGraphRecommendationRequest,
)
from .kg_query import (
    GraphSearchRequest as QueryGraphSearchRequest,
)
from .kg_runtime import GraphRuntimeBinding
from .rag_payload import rag_movie_payload_sha256
from .rag_query import EvidencePassage

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_MOVIE_BARE_ID = re.compile(r"[A-Za-z0-9._~-]+\Z")
_CURSOR = re.compile(r"[\x21-\x7e]{1,1024}\Z")
_ENTITY_TYPES = frozenset({"movie", "person", "genre"})
_PREDICATES = frozenset({"ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"})
_EDGE_CONTRACTS = {
    "ACTED_IN": ("cast", "person", "movie"),
    "DIRECTED_BY": ("director", "movie", "person"),
    "HAS_GENRE": ("genre", "movie", "genre"),
    "WRITTEN_BY": ("screenwriter", "movie", "person"),
}
_DATA_TIERS = frozenset({"S", "A", "B"})
_UNSAFE_URI = re.compile(r"(?i)(?:postgres(?:ql)?|gcs|gs|s3|file|https?)://")
_UNSAFE_WINDOWS_PATH = re.compile(r"(?i)(?:^|[\s='\"(\[])\w:[\\/]")
_UNSAFE_UNC = re.compile(r"(?:^|[\s='\"(\[])\\\\[^\\/\s]+[\\/]")
_UNSAFE_TRAVERSAL = re.compile(r"(?:^|[\s='\"(\[\\/])[.][.][\\/]")
_UNSAFE_POSIX_PATH = re.compile(
    r"(?:^|[\s:：,，;；!！?？(（\[【{<='\"“”])(?:\.\.?/|/|~/)[^\s<>\[\]]+"
)
_UNSAFE_RELATIVE_FILE_PATH = re.compile(
    r"(?i)(?:^|[\s:：,，;；!！?？(（\[【{<='\"“”])"
    r"(?:[a-z0-9_.~-]+[\\/])+[a-z0-9_.~-]+\.[a-z0-9]{1,16}"
    r"(?=$|[\s:：,，;；!！?？)）\]】}>='\"“”])"
)
_UNSAFE_BASENAME = re.compile(r"[<>:\"/\\|?*\x00-\x1f]")
_PUBLIC_DETAILS = frozenset(
    {
        "authentication required",
        "graph not found",
        "graph entity not found",
        "invalid graph request",
        "unsupported graph media type",
        "graph temporarily unavailable",
        "graph explanation temporarily unavailable",
    }
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _http_array(value: object) -> object:
    return tuple(value) if type(value) is list else value


def _entity_id(value: object) -> str:
    try:
        return validate_graph_entity_id(value)[0]
    except GraphCursorError:
        raise ValueError("invalid graph entity ID") from None


def _edge_id(value: object) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError("invalid graph edge ID")
    return value


def _bare_movie_id(value: object) -> str:
    if type(value) is not str or _MOVIE_BARE_ID.fullmatch(value) is None:
        raise ValueError("invalid bare movie ID")
    try:
        safe_id, kind = validate_graph_entity_id(f"movie:{value}")
    except GraphCursorError:
        raise ValueError("invalid bare movie ID") from None
    if safe_id != f"movie:{value}" or kind != "movie":
        raise ValueError("invalid bare movie ID")
    return value


def _cursor(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str or _CURSOR.fullmatch(value) is None:
        raise ValueError("invalid graph cursor")
    return value


class GraphSearchQuery(_StrictModel):
    q: str = Field(min_length=1, max_length=128)
    entity_type: tuple[Literal["movie", "person", "genre"], ...] | None = None
    limit: int = Field(default=20, ge=1, le=20)
    cursor: str | None = None

    @field_validator("entity_type", mode="before")
    @classmethod
    def convert_entity_types(cls, value: object) -> object:
        return _http_array(value)

    @field_validator("q")
    @classmethod
    def validate_query(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFC", value).strip()
        if not normalized or len(normalized) > 128:
            raise ValueError("invalid graph query")
        normalized.encode("utf-8", errors="strict")
        return normalized

    @field_validator("entity_type")
    @classmethod
    def validate_entity_types(
        cls, value: tuple[Literal["movie", "person", "genre"], ...] | None
    ) -> tuple[Literal["movie", "person", "genre"], ...] | None:
        if value is not None and (not value or len(value) > 3 or len(set(value)) != len(value)):
            raise ValueError("invalid graph entity types")
        return value

    @field_validator("cursor")
    @classmethod
    def validate_cursor(cls, value: str | None) -> str | None:
        return _cursor(value)


class GraphPathSelection(_StrictModel):
    entity_ids: tuple[str, ...]
    edge_ids: tuple[str, ...]

    @field_validator("entity_ids", "edge_ids", mode="before")
    @classmethod
    def convert_arrays(cls, value: object) -> object:
        return _http_array(value)

    @field_validator("entity_ids")
    @classmethod
    def validate_entities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_entity_id(item) for item in value)

    @field_validator("edge_ids")
    @classmethod
    def validate_edges(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_edge_id(item) for item in value)


class GraphNeighborhoodRequest(_StrictModel):
    origin_entity_id: str
    expanded_entity_id: str
    path: GraphPathSelection
    predicates: tuple[Literal["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"], ...]
    page_size: int = Field(ge=1, le=30)
    cursor: str | None = None

    @field_validator("predicates", mode="before")
    @classmethod
    def convert_predicates(cls, value: object) -> object:
        return _http_array(value)

    @field_validator("origin_entity_id", "expanded_entity_id")
    @classmethod
    def validate_entity(cls, value: str) -> str:
        return _entity_id(value)

    @field_validator("predicates")
    @classmethod
    def validate_predicates(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(value) > 4 or len(set(value)) != len(value):
            raise ValueError("invalid graph predicates")
        return value

    @field_validator("cursor")
    @classmethod
    def validate_cursor(cls, value: str | None) -> str | None:
        return _cursor(value)

    @model_validator(mode="after")
    def validate_path(self) -> GraphNeighborhoodRequest:
        entities = self.path.entity_ids
        edges = self.path.edge_ids
        if (
            not 1 <= len(entities) <= 3
            or len(edges) != len(entities) - 1
            or len(set(entities)) != len(entities)
            or len(set(edges)) != len(edges)
            or entities[0] != self.origin_entity_id
            or entities[-1] != self.expanded_entity_id
        ):
            raise ValueError("invalid graph neighborhood path")
        return self


class GraphPathsRequest(_StrictModel):
    source_entity_id: str
    target_entity_id: str
    max_depth: int = Field(ge=1, le=3)
    max_paths: int = Field(ge=1, le=20)

    @field_validator("source_entity_id", "target_entity_id")
    @classmethod
    def validate_entity(cls, value: str) -> str:
        return _entity_id(value)

    @model_validator(mode="after")
    def distinct_endpoints(self) -> GraphPathsRequest:
        if self.source_entity_id == self.target_entity_id:
            raise ValueError("graph path endpoints must differ")
        return self


class GraphRecommendationRequest(_StrictModel):
    anchor_entity_id: str
    path: GraphPathSelection | None = None
    required_entity_ids: tuple[str, ...] = ()
    release_year_min: int | None = Field(default=None, ge=1888, le=2100)
    release_year_max: int | None = Field(default=None, ge=1888, le=2100)
    data_tiers: tuple[Literal["S", "A", "B"], ...] = ()
    preference: str = Field(default="", max_length=500)
    limit: int = Field(default=8, ge=1, le=8)
    excluded_movie_entity_ids: tuple[str, ...] = ()

    @field_validator(
        "required_entity_ids", "data_tiers", "excluded_movie_entity_ids", mode="before"
    )
    @classmethod
    def convert_arrays(cls, value: object) -> object:
        return _http_array(value)

    @field_validator("anchor_entity_id")
    @classmethod
    def movie_anchor(cls, value: str) -> str:
        safe = _entity_id(value)
        if not safe.startswith("movie:"):
            raise ValueError("movie anchor required")
        return safe

    @field_validator("required_entity_ids")
    @classmethod
    def required_entities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        safe = tuple(_entity_id(item) for item in value)
        if (
            len(safe) > 8
            or len(set(safe)) != len(safe)
            or any(not item.startswith(("person-name:", "genre:")) for item in safe)
        ):
            raise ValueError("invalid required graph entities")
        return safe

    @field_validator("data_tiers")
    @classmethod
    def tiers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 3 or len(set(value)) != len(value):
            raise ValueError("invalid data tiers")
        return value

    @field_validator("preference")
    @classmethod
    def preference_text(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFC", value).strip()
        if len(normalized) > 500:
            raise ValueError("invalid preference")
        normalized.encode("utf-8", errors="strict")
        return normalized

    @field_validator("excluded_movie_entity_ids")
    @classmethod
    def exclusions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        safe = tuple(_entity_id(item) for item in value)
        if (
            len(safe) > 32
            or len(set(safe)) != len(safe)
            or any(not item.startswith("movie:") for item in safe)
        ):
            raise ValueError("invalid exclusions")
        return safe

    @model_validator(mode="after")
    def cross_fields(self) -> GraphRecommendationRequest:
        if (
            self.release_year_min is not None
            and self.release_year_max is not None
            and self.release_year_min > self.release_year_max
        ):
            raise ValueError("invalid year range")
        if self.path is not None:
            entities = self.path.entity_ids
            edges = self.path.edge_ids
            if (
                not 1 <= len(entities) <= 4
                or len(edges) != len(entities) - 1
                or len(set(entities)) != len(entities)
                or len(set(edges)) != len(edges)
                or entities[0] != self.anchor_entity_id
            ):
                raise ValueError("invalid recommendation path")
        return self


class GraphExplainRequest(_StrictModel):
    question: str = Field(min_length=1, max_length=1000)
    path_entity_ids: tuple[str, ...]
    path_edge_ids: tuple[str, ...]

    @field_validator("path_entity_ids", "path_edge_ids", mode="before")
    @classmethod
    def convert_arrays(cls, value: object) -> object:
        return _http_array(value)

    @field_validator("question")
    @classmethod
    def question_text(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFC", value).strip()
        if not normalized or len(normalized) > 1000:
            raise ValueError("invalid graph question")
        normalized.encode("utf-8", errors="strict")
        return normalized

    @field_validator("path_entity_ids")
    @classmethod
    def entities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_entity_id(item) for item in value)

    @field_validator("path_edge_ids")
    @classmethod
    def edges(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_edge_id(item) for item in value)

    @model_validator(mode="after")
    def path_shape(self) -> GraphExplainRequest:
        if (
            not 2 <= len(self.path_entity_ids) <= 4
            or not 1 <= len(self.path_edge_ids) <= 3
            or len(self.path_edge_ids) != len(self.path_entity_ids) - 1
            or len(set(self.path_entity_ids)) != len(self.path_entity_ids)
            or len(set(self.path_edge_ids)) != len(self.path_edge_ids)
        ):
            raise ValueError("invalid explanation path")
        return self


class _MoviePayload(_StrictModel):
    record_kind: Literal["movie"]
    movie_id: str = Field(min_length=1, max_length=256)
    chinese_title: str = Field(max_length=512)
    english_title: str = Field(max_length=512)
    release_date: str = Field(max_length=64)
    production_region: str = Field(max_length=512)
    director: str = Field(max_length=2_048)
    screenwriter: str = Field(max_length=2_048)
    cast: str = Field(max_length=8_192)
    genre: str = Field(max_length=2_048)
    runtime_minutes: str = Field(max_length=64)
    production_company: str = Field(max_length=2_048)
    data_source: str = Field(max_length=2_048)

    @field_validator("movie_id")
    @classmethod
    def validate_movie_id(cls, value: str) -> str:
        return _bare_movie_id(value)


class _PublicAlias(_StrictModel):
    source_label: str = Field(min_length=1, max_length=256)
    source_fields: list[
        Literal[
            "chinese_title",
            "english_title",
            "director",
            "screenwriter",
            "cast",
            "genre",
        ]
    ] = Field(min_length=1, max_length=4)
    occurrence_count: int = Field(ge=1, le=18_632)
    source_movie_ids: list[str] = Field(min_length=1, max_length=4_658)
    evidence_set_sha256: str = Field(pattern=_SHA256_PATTERN)

    @field_validator("source_movie_ids")
    @classmethod
    def validate_movie_ids(cls, value: list[str]) -> list[str]:
        safe = [_bare_movie_id(item) for item in value]
        if len(set(safe)) != len(safe):
            raise ValueError("duplicate source movie IDs")
        return safe


_ALIAS_FIELDS_BY_ENTITY_TYPE = {
    "movie": frozenset({"chinese_title", "english_title"}),
    "person": frozenset({"director", "screenwriter", "cast"}),
    "genre": frozenset({"genre"}),
}


def _aliases_match_entity_type(
    aliases: list[_PublicAlias], entity_type: Literal["movie", "person", "genre"]
) -> bool:
    allowed = _ALIAS_FIELDS_BY_ENTITY_TYPE[entity_type]
    return all(
        len(alias.source_fields) == len(set(alias.source_fields))
        and set(alias.source_fields) <= allowed
        for alias in aliases
    )


class _PublicEntity(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    entity_id: str
    entity_type: Literal["movie", "person", "genre"]
    canonical_label: str = Field(min_length=1, max_length=256)
    identity_status: Literal["authoritative", "name_only"]
    identity_caveat: str | None = Field(max_length=512)
    movie_payload_sha256: str | None
    evidence_set_sha256: str | None
    aliases: list[_PublicAlias] = Field(max_length=128)
    movie_payload: _MoviePayload | None
    poster_url: str | None

    @model_validator(mode="after")
    def entity_contract(self) -> _PublicEntity:
        safe_id, kind = validate_graph_entity_id(self.entity_id)
        if (
            safe_id != self.entity_id
            or kind != self.entity_type
            or not _aliases_match_entity_type(self.aliases, self.entity_type)
        ):
            raise ValueError("entity identity mismatch")
        if self.entity_type == "movie":
            bare = self.entity_id.removeprefix("movie:")
            if (
                self.identity_status != "authoritative"
                or self.movie_payload is None
                or self.movie_payload.movie_id != bare
                or self.movie_payload_sha256 is None
                or _SHA256.fullmatch(self.movie_payload_sha256) is None
                or self.movie_payload_sha256
                != rag_movie_payload_sha256(self.movie_payload.model_dump(mode="python"))
                or self.evidence_set_sha256 is not None
                or self.identity_caveat is not None
                or self.poster_url not in {None, f"/api/posters/{bare}"}
            ):
                raise ValueError("movie response invalid")
        else:
            expected_caveat = (
                "Matched by exact governed credit name within this Release; "
                "same-name people may be combined."
                if self.entity_type == "person"
                else None
            )
            if (
                self.movie_payload is not None
                or self.movie_payload_sha256 is not None
                or self.poster_url is not None
                or self.evidence_set_sha256 is None
                or _SHA256.fullmatch(self.evidence_set_sha256) is None
                or (self.entity_type == "person") != (self.identity_status == "name_only")
                or self.identity_caveat != expected_caveat
            ):
                raise ValueError("non-movie response invalid")
        return self


class _PublicEdge(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    edge_id: str = Field(pattern=_SHA256_PATTERN)
    predicate: Literal["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"]
    subject_entity_id: str
    object_entity_id: str
    source_movie_id: str
    source_field: Literal["director", "screenwriter", "cast", "genre"]
    source_value_sha256: str = Field(pattern=_SHA256_PATTERN)
    occurrence_count: int = Field(ge=1, le=4_658)
    edge_payload_sha256: str = Field(pattern=_SHA256_PATTERN)

    @field_validator("subject_entity_id", "object_entity_id")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return _entity_id(value)

    @field_validator("source_movie_id")
    @classmethod
    def validate_source_movie_id(cls, value: str) -> str:
        return _bare_movie_id(value)

    @model_validator(mode="after")
    def edge_contract(self) -> _PublicEdge:
        expected_field, expected_subject_kind, expected_object_kind = _EDGE_CONTRACTS[
            self.predicate
        ]
        subject_id, subject_kind = validate_graph_entity_id(self.subject_entity_id)
        object_id, object_kind = validate_graph_entity_id(self.object_entity_id)
        movie_entity_id = (
            self.subject_entity_id if expected_subject_kind == "movie" else self.object_entity_id
        )
        if (
            self.source_field != expected_field
            or subject_id != self.subject_entity_id
            or subject_kind != expected_subject_kind
            or object_id != self.object_entity_id
            or object_kind != expected_object_kind
            or self.source_movie_id != movie_entity_id.removeprefix("movie:")
        ):
            raise ValueError("invalid public graph edge")
        return self


class _SearchItem(_StrictModel):
    entity: _PublicEntity
    match_kind: Literal["exact_source_label", "query_key", "prefix", "contained"]
    matched_aliases: list[_PublicAlias] = Field(max_length=128)
    simplified_collision: bool

    @model_validator(mode="after")
    def alias_contract(self) -> _SearchItem:
        if not _aliases_match_entity_type(self.matched_aliases, self.entity.entity_type):
            raise ValueError("search alias identity mismatch")
        return self


class _SearchResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    items: list[_SearchItem] = Field(max_length=20)
    next_cursor: str | None
    has_more: bool

    @model_validator(mode="after")
    def pagination(self) -> _SearchResponse:
        entity_ids = [item.entity.entity_id for item in self.items]
        if self.has_more != (self.next_cursor is not None) or len(set(entity_ids)) != len(
            entity_ids
        ):
            raise ValueError("invalid search pagination")
        _cursor(self.next_cursor)
        return self


class _EntityResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    entity: _PublicEntity


class _AdjacentGroup(_StrictModel):
    entity: _PublicEntity
    edges: list[_PublicEdge] = Field(min_length=1, max_length=4)


class _NeighborhoodResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    origin_entity_id: str
    expanded_entity_id: str
    groups: list[_AdjacentGroup] = Field(max_length=30)
    next_cursor: str | None
    has_more: bool

    @model_validator(mode="after")
    def pagination(self) -> _NeighborhoodResponse:
        _entity_id(self.origin_entity_id)
        _entity_id(self.expanded_entity_id)
        group_ids = [group.entity.entity_id for group in self.groups]
        edge_ids = [edge.edge_id for group in self.groups for edge in group.edges]
        if (
            self.has_more != (self.next_cursor is not None)
            or len(set(group_ids)) != len(group_ids)
            or len(set(edge_ids)) != len(edge_ids)
            or any(
                {edge.subject_entity_id, edge.object_entity_id}
                != {self.expanded_entity_id, group.entity.entity_id}
                for group in self.groups
                for edge in group.edges
            )
        ):
            raise ValueError("invalid neighborhood pagination")
        _cursor(self.next_cursor)
        return self


class _PublicPath(_StrictModel):
    entities: list[_PublicEntity] = Field(min_length=2, max_length=4)
    edges: list[_PublicEdge] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def shape(self) -> _PublicPath:
        entity_ids = [item.entity_id for item in self.entities]
        edge_ids = [item.edge_id for item in self.edges]
        if (
            len(self.edges) != len(self.entities) - 1
            or len(set(entity_ids)) != len(entity_ids)
            or len(set(edge_ids)) != len(edge_ids)
            or any(
                {edge.subject_entity_id, edge.object_entity_id}
                != {entity_ids[index], entity_ids[index + 1]}
                for index, edge in enumerate(self.edges)
            )
        ):
            raise ValueError("invalid public graph path")
        return self


class _PathsResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    source_entity_id: str
    target_entity_id: str
    paths: list[_PublicPath] = Field(max_length=20)
    incomplete: bool

    @model_validator(mode="after")
    def endpoint_contract(self) -> _PathsResponse:
        _entity_id(self.source_entity_id)
        _entity_id(self.target_entity_id)
        identities = [
            (
                tuple(entity.entity_id for entity in path.entities),
                tuple(edge.edge_id for edge in path.edges),
            )
            for path in self.paths
        ]
        edge_sequences = [tuple(edge.edge_id for edge in path.edges) for path in self.paths]
        if (
            (not self.paths and self.incomplete)
            or len({len(path.edges) for path in self.paths}) > 1
            or any(left >= right for left, right in pairwise(edge_sequences))
            or len(set(identities)) != len(identities)
            or any(
                path.entities[0].entity_id != self.source_entity_id
                or path.entities[-1].entity_id != self.target_entity_id
                for path in self.paths
            )
        ):
            raise ValueError("path endpoint mismatch")
        return self


class _RecommendationContributor(_StrictModel):
    entity: _PublicEntity
    anchor_edge_id: str = Field(pattern=_SHA256_PATTERN)
    candidate_edge_id: str = Field(pattern=_SHA256_PATTERN)

    @model_validator(mode="after")
    def distinct_edges(self) -> _RecommendationContributor:
        if self.anchor_edge_id == self.candidate_edge_id:
            raise ValueError("recommendation contributor edges are not distinct")
        return self


class _RecommendationReason(_StrictModel):
    component: Literal["shared_director", "shared_screenwriter", "shared_cast", "shared_genre"]
    contributors: list[_RecommendationContributor] = Field(min_length=1, max_length=32)
    additional_shared_count: int = Field(ge=0, le=4_657)

    @model_validator(mode="after")
    def contributor_contract(self) -> _RecommendationReason:
        entity_ids = [item.entity.entity_id for item in self.contributors]
        edge_ids = [
            edge_id
            for item in self.contributors
            for edge_id in (item.anchor_edge_id, item.candidate_edge_id)
        ]
        expected_type = "genre" if self.component == "shared_genre" else "person"
        cap = {
            "shared_director": 1,
            "shared_screenwriter": 1,
            "shared_cast": 3,
            "shared_genre": 2,
        }[self.component]
        total_shared = len(self.contributors) + self.additional_shared_count
        if (
            len(set(entity_ids)) != len(entity_ids)
            or len(set(edge_ids)) != len(edge_ids)
            or any(item.entity.entity_type != expected_type for item in self.contributors)
            or len(self.contributors) > cap
            or len(self.contributors) != min(total_shared, cap)
        ):
            raise ValueError("invalid recommendation contributors")
        return self


class _RecommendationItem(_StrictModel):
    entity: _PublicEntity
    graph_score: int = Field(gt=0, le=17)
    reasons: list[_RecommendationReason] = Field(min_length=1, max_length=4)
    semantic_distance: float | None = Field(ge=0, le=2)

    @field_validator("semantic_distance")
    @classmethod
    def finite_distance(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("invalid semantic distance")
        return value

    @model_validator(mode="after")
    def exact_score(self) -> _RecommendationItem:
        weights = {
            "shared_director": (5, 1),
            "shared_screenwriter": (4, 1),
            "shared_cast": (2, 3),
            "shared_genre": (1, 2),
        }
        expected = sum(
            weights[reason.component][0]
            * min(
                len(reason.contributors) + reason.additional_shared_count,
                weights[reason.component][1],
            )
            for reason in self.reasons
        )
        if self.graph_score != expected:
            raise ValueError("recommendation score mismatch")
        return self


class _RecommendationResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    anchor_entity_id: str
    items: list[_RecommendationItem] = Field(max_length=8)

    @model_validator(mode="after")
    def candidate_contract(self) -> _RecommendationResponse:
        _entity_id(self.anchor_entity_id)
        item_ids = [item.entity.entity_id for item in self.items]
        if len(set(item_ids)) != len(item_ids) or any(
            item.entity.entity_type != "movie"
            or item.entity.entity_id == self.anchor_entity_id
            or len({reason.component for reason in item.reasons}) != len(item.reasons)
            for item in self.items
        ):
            raise ValueError("invalid recommendation candidates")
        return self


class _GraphCitation(_StrictModel):
    citation_id: str = Field(min_length=1, max_length=512)
    source_kind: Literal["graph_edge"]
    edge_id: str = Field(pattern=_SHA256_PATTERN)
    predicate: Literal["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"]
    subject_entity_id: str
    subject_label: str = Field(min_length=1, max_length=256)
    object_entity_id: str
    object_label: str = Field(min_length=1, max_length=256)
    source_movie_id: str
    source_field: Literal["director", "screenwriter", "cast", "genre"]
    source_value_sha256: str = Field(pattern=_SHA256_PATTERN)

    @field_validator("subject_entity_id", "object_entity_id")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return _entity_id(value)

    @field_validator("source_movie_id")
    @classmethod
    def validate_source_movie_id(cls, value: str) -> str:
        return _bare_movie_id(value)

    @model_validator(mode="after")
    def graph_edge_contract(self) -> _GraphCitation:
        expected_field, expected_subject_kind, expected_object_kind = _EDGE_CONTRACTS[
            self.predicate
        ]
        _, subject_kind = validate_graph_entity_id(self.subject_entity_id)
        _, object_kind = validate_graph_entity_id(self.object_entity_id)
        movie_entity_id = (
            self.subject_entity_id if expected_subject_kind == "movie" else self.object_entity_id
        )
        if (
            self.citation_id != f"graph:{self.edge_id}"
            or self.source_field != expected_field
            or subject_kind != expected_subject_kind
            or object_kind != expected_object_kind
            or self.source_movie_id != movie_entity_id.removeprefix("movie:")
        ):
            raise ValueError("invalid graph citation")
        return self


class _PassageCitation(_StrictModel):
    citation_id: str = Field(min_length=1, max_length=512)
    source_kind: Literal["movie_metadata", "pdf_page"]
    movie_id: str = Field(min_length=1, max_length=256)
    page_number: int | None = Field(ge=1, le=100_000)
    source_filename: str | None = Field(max_length=256)

    @field_validator("source_filename")
    @classmethod
    def safe_filename(cls, value: str | None) -> str | None:
        if value is not None and (
            not value or value in {".", ".."} or _UNSAFE_BASENAME.search(value) is not None
        ):
            raise ValueError("unsafe source filename")
        return value

    @field_validator("movie_id")
    @classmethod
    def validate_movie_id(cls, value: str) -> str:
        return _bare_movie_id(value)

    @model_validator(mode="after")
    def discriminator_contract(self) -> _PassageCitation:
        if (
            self.source_kind == "pdf_page"
            and (self.page_number is None or self.source_filename is None)
        ) or (
            self.source_kind == "movie_metadata"
            and (self.page_number is not None or self.source_filename is not None)
        ):
            raise ValueError("invalid passage citation discriminator")
        return self


_PublicCitation = Annotated[_GraphCitation | _PassageCitation, Field(discriminator="source_kind")]


class _ExplanationResponse(_StrictModel):
    projection_id: str
    projection_digest: str = Field(pattern=_SHA256_PATTERN)
    rag_release_id: str
    answer_markdown: str = Field(min_length=1, max_length=10_000)
    citation_ids: list[str] = Field(min_length=1, max_length=11)
    citations: list[_PublicCitation] = Field(min_length=1, max_length=11)
    path_entity_ids: list[str] = Field(min_length=2, max_length=4)
    path_edge_ids: list[str] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def citation_contract(self) -> _ExplanationResponse:
        if self.citation_ids != [item.citation_id for item in self.citations]:
            raise ValueError("citation identity mismatch")
        if (
            not 2 <= len(self.path_entity_ids) <= 4
            or len(self.path_edge_ids) != len(self.path_entity_ids) - 1
        ):
            raise ValueError("path identity mismatch")
        return self


class GraphApiService(Protocol):
    def search(self, request: QueryGraphSearchRequest) -> object: ...

    def entity(self, entity_id: str) -> object: ...

    def neighborhood(self, request: QueryGraphNeighborhoodRequest) -> object: ...

    def paths(self, request: QueryGraphPathsRequest) -> object: ...

    def recommendations(self, request: QueryGraphRecommendationRequest) -> object: ...

    def explain(
        self, question: str, path_entity_ids: tuple[str, ...], path_edge_ids: tuple[str, ...]
    ) -> GraphExplanation: ...


class GraphServiceFacade:
    """One narrow router-facing facade over existing query and explanation services."""

    def __init__(self, query_service: Any, explanation_service: Any) -> None:
        self._query = query_service
        self._explanation = explanation_service

    def search(self, request: Any) -> Any:
        return self._query.search(request)

    def entity(self, entity_id: Any) -> Any:
        return self._query.entity(entity_id)

    def neighborhood(self, request: Any) -> Any:
        return self._query.neighborhood(request)

    def paths(self, request: Any) -> Any:
        return self._query.paths(request)

    def recommendations(self, request: Any) -> Any:
        return self._query.recommendations(request)

    def explain(
        self, question: str, path_entity_ids: tuple[str, ...], path_edge_ids: tuple[str, ...]
    ) -> Any:
        return self._explanation.explain(question, path_entity_ids, path_edge_ids)


@dataclass(frozen=True, slots=True)
class _Context:
    session: object
    binding: GraphRuntimeBinding
    service: GraphApiService


async def _call(value: Callable[[object], object], argument: object) -> object:
    result = value(argument)
    if inspect.isawaitable(result):
        return await cast(Awaitable[object], result)
    return result


def _binding_fields(binding: GraphRuntimeBinding) -> dict[str, str]:
    if (
        type(binding) is not GraphRuntimeBinding
        or binding.projection_id != "v1.2-kg1"
        or binding.rag_release_id != "v1.2-demo"
        or _SHA256.fullmatch(binding.projection_digest) is None
        or _SHA256.fullmatch(binding.manifest_file_sha256) is None
        or _SHA256.fullmatch(binding.graph_asset_sha256) is None
    ):
        raise ValueError("invalid runtime binding")
    return {
        "projection_id": binding.projection_id,
        "projection_digest": binding.projection_digest,
        "rag_release_id": binding.rag_release_id,
    }


def graph_error_response(
    status_code: int,
    detail: str,
    binding: GraphRuntimeBinding | None = None,
) -> JSONResponse:
    if detail not in _PUBLIC_DETAILS:
        detail = "graph temporarily unavailable"
    content: dict[str, object] = {"detail": detail, "request_id": secrets.token_hex(16)}
    if binding is not None:
        content.update(_binding_fields(binding))
    return JSONResponse(status_code=status_code, content=content)


async def _gated(
    request: Request,
    require_session: Callable[[Any], object],
    get_graph_binding: Callable[[Any], object],
    get_graph_service: Callable[[Any], object],
) -> _Context | JSONResponse:
    try:
        session = await _call(require_session, request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return graph_error_response(401, "authentication required")
        return graph_error_response(503, "graph temporarily unavailable")
    except Exception:  # noqa: BLE001 - dependency boundary must stay redacted
        return graph_error_response(503, "graph temporarily unavailable")
    try:
        raw_binding = await _call(get_graph_binding, session)
        if raw_binding is None:
            return graph_error_response(404, "graph not found")
        if type(raw_binding) is not GraphRuntimeBinding:
            raise ValueError("invalid binding")
        binding = raw_binding
        _binding_fields(binding)
    except Exception:  # noqa: BLE001 - dependency boundary must stay redacted
        return graph_error_response(503, "graph temporarily unavailable")
    try:
        service = await _call(get_graph_service, session)
        if service is None:
            return graph_error_response(503, "graph temporarily unavailable", binding)
    except Exception:  # noqa: BLE001 - dependency boundary must stay redacted
        return graph_error_response(503, "graph temporarily unavailable", binding)
    return _Context(session, binding, cast(GraphApiService, service))


def _parse_search(request: Request) -> GraphSearchQuery:
    allowed = {"q", "entity_type", "limit", "cursor"}
    values: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        if key not in allowed:
            raise ValueError("unknown query")
        values.setdefault(key, []).append(value)
    for scalar in ("q", "limit", "cursor"):
        if len(values.get(scalar, ())) > 1:
            raise ValueError("duplicate scalar")
    if "q" not in values:
        raise ValueError("missing query")
    payload: dict[str, object] = {"q": values["q"][0]}
    if "entity_type" in values:
        payload["entity_type"] = tuple(values["entity_type"])
    if "limit" in values:
        literal = values["limit"][0]
        if re.fullmatch(r"(?:[1-9]|1[0-9]|20)", literal) is None:
            raise ValueError("noncanonical integer")
        payload["limit"] = int(literal)
    if "cursor" in values:
        payload["cursor"] = values["cursor"][0]
    return GraphSearchQuery.model_validate(payload)


def _require_no_query(request: Request) -> None:
    if request.query_params:
        raise ValueError("query parameters not accepted")


def _entity_id_from_path(request: Request) -> str:
    raw_path = request.scope.get("raw_path")
    prefix = b"/api/graph/entities/"
    if type(raw_path) is bytes and raw_path.startswith(prefix):
        raw_entity_id = raw_path[len(prefix) :].split(b"?", 1)[0].decode("ascii", errors="strict")
        return _entity_id(raw_entity_id)
    return _entity_id(request.path_params["entity_id"])


def _valid_json_content_type(request: Request) -> bool:
    value = request.headers.get("content-type", "")
    pieces = [piece.strip() for piece in value.split(";")]
    if not pieces or pieces[0].lower() != "application/json":
        return False
    for parameter in pieces[1:]:
        if "=" not in parameter:
            return False
        key, parameter_value = (part.strip().lower() for part in parameter.split("=", 1))
        if key != "charset" or parameter_value.strip('"') not in {"utf-8", "utf8"}:
            return False
    return True


async def _json_body(request: Request) -> Mapping[str, object]:
    if not _valid_json_content_type(request):
        raise _MediaTypeError
    _require_no_query(request)
    value = await request.json()
    if type(value) is not dict:
        raise ValueError("JSON object required")
    return cast(Mapping[str, object], value)


class _MediaTypeError(ValueError):
    pass


def _unsafe(value: object) -> bool:
    if isinstance(value, str):
        if value.startswith("/api/posters/") and _MOVIE_BARE_ID.fullmatch(
            value.removeprefix("/api/posters/")
        ):
            return False
        return bool(
            _UNSAFE_URI.search(value)
            or _UNSAFE_WINDOWS_PATH.search(value)
            or _UNSAFE_UNC.search(value)
            or _UNSAFE_TRAVERSAL.search(value)
            or _UNSAFE_POSIX_PATH.search(value)
            or _UNSAFE_RELATIVE_FILE_PATH.search(value)
        )
    if isinstance(value, Mapping):
        return any(_unsafe(key) or _unsafe(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_unsafe(item) for item in value)
    return False


def _result_mapping(result: object) -> Mapping[str, object]:
    method = getattr(result, "to_dict", None)
    if not callable(method):
        raise TypeError("missing response serializer")
    payload = method()
    if type(payload) is not dict:
        raise ValueError("response object required")
    return cast(Mapping[str, object], payload)


def _validated_response(
    result: object,
    model: type[_StrictModel],
    binding: GraphRuntimeBinding,
    *,
    expected: Mapping[str, object] | None = None,
    collection_limit: tuple[str, int] | None = None,
    incomplete_collection_limit: tuple[str, int] | None = None,
    path_depth_limit: int | None = None,
    expected_entity_id: str | None = None,
    allowed_entity_types: frozenset[str] | None = None,
    allowed_predicates: frozenset[str] | None = None,
    forbidden_entity_ids: frozenset[str] = frozenset(),
    semantic_preference: bool | None = None,
) -> dict[str, object]:
    payload = _result_mapping(result)
    parsed = model.model_validate(payload)
    rendered = cast(dict[str, object], parsed.model_dump(mode="json"))
    binding_fields = _binding_fields(binding)
    if any(rendered.get(key) != value for key, value in binding_fields.items()):
        raise ValueError("response binding mismatch")
    _validate_nested_bindings(rendered, binding_fields)
    if expected is not None and any(rendered.get(key) != value for key, value in expected.items()):
        raise ValueError("response request identity mismatch")
    if collection_limit is not None:
        collection_name, limit = collection_limit
        collection = rendered.get(collection_name)
        if type(collection) is not list or len(collection) > limit:
            raise ValueError("response exceeds request limit")
    if incomplete_collection_limit is not None:
        collection_name, limit = incomplete_collection_limit
        collection = rendered.get(collection_name)
        if rendered.get("incomplete") is True and (
            type(collection) is not list or len(collection) != limit
        ):
            raise ValueError("incomplete response does not fill request limit")
    if path_depth_limit is not None:
        paths = rendered.get("paths")
        if type(paths) is not list or any(
            type(path) is not dict
            or type(path.get("edges")) is not list
            or len(path["edges"]) > path_depth_limit
            for path in paths
        ):
            raise ValueError("response exceeds path depth")
    if expected_entity_id is not None:
        entity = rendered.get("entity")
        if type(entity) is not dict or entity.get("entity_id") != expected_entity_id:
            raise ValueError("entity response identity mismatch")
    if allowed_entity_types is not None:
        items = rendered.get("items")
        if type(items) is not list or any(
            type(item) is not dict
            or type(item.get("entity")) is not dict
            or item["entity"].get("entity_type") not in allowed_entity_types
            for item in items
        ):
            raise ValueError("search response type mismatch")
    if allowed_predicates is not None:
        groups = rendered.get("groups")
        if type(groups) is not list or any(
            edge.get("predicate") not in allowed_predicates
            for group in groups
            if type(group) is dict and type(group.get("edges")) is list
            for edge in group["edges"]
            if type(edge) is dict
        ):
            raise ValueError("neighborhood response predicate mismatch")
    if forbidden_entity_ids:
        items = rendered.get("items")
        if type(items) is not list or any(
            type(item) is not dict
            or type(item.get("entity")) is not dict
            or item["entity"].get("entity_id") in forbidden_entity_ids
            for item in items
        ):
            raise ValueError("forbidden recommendation candidate")
    if semantic_preference is not None:
        items = rendered.get("items")
        if type(items) is not list or any(
            type(item) is not dict
            or ((item.get("semantic_distance") is not None) != semantic_preference)
            for item in items
        ):
            raise ValueError("recommendation semantic distance mismatch")
    if _unsafe(rendered):
        raise ValueError("unsafe response")
    return rendered


def _validate_nested_bindings(value: object, expected: Mapping[str, str]) -> None:
    if isinstance(value, Mapping):
        present = set(value) & set(expected)
        if present and (
            present != set(expected)
            or any(value.get(key) != item for key, item in expected.items())
        ):
            raise ValueError("nested binding mismatch")
        for item in value.values():
            _validate_nested_bindings(item, expected)
    elif isinstance(value, list):
        for item in value:
            _validate_nested_bindings(item, expected)


def _explanation_payload(
    value: object,
    request: GraphExplainRequest,
    binding: GraphRuntimeBinding,
) -> dict[str, object]:
    if type(value) is not GraphExplanation:
        raise ValueError("invalid explanation")
    if (
        value.path_entity_ids != request.path_entity_ids
        or value.path_edge_ids != request.path_edge_ids
        or value.citation_ids != tuple(_citation_id(item) for item in value.citations)
    ):
        raise ValueError("explanation identity mismatch")
    supplied_evidence: list[GraphEdgeEvidence | EvidencePassage] = []
    for item in value.citations:
        if type(item) is GraphEdgeEvidence:
            supplied_evidence.append(
                GraphEdgeEvidence(
                    evidence_id=item.evidence_id,
                    edge_id=item.edge_id,
                    predicate=item.predicate,
                    subject_entity_id=item.subject_entity_id,
                    subject_label=item.subject_label,
                    object_entity_id=item.object_entity_id,
                    object_label=item.object_label,
                    source_movie_id=item.source_movie_id,
                    source_field=item.source_field,
                    source_value_sha256=item.source_value_sha256,
                )
            )
        elif type(item) is EvidencePassage:
            supplied_evidence.append(item)
        else:
            raise ValueError("invalid explanation citation")
    validated_explanation = validate_graph_generated_answer(
        GeneratedGraphAnswer(value.answer_markdown, value.citation_ids),
        tuple(supplied_evidence),
        tuple(f"graph:{edge_id}" for edge_id in request.path_edge_ids),
    )
    path_movie_ids = {
        entity_id.removeprefix("movie:")
        for entity_id in request.path_entity_ids
        if entity_id.startswith("movie:")
    }
    if any(
        type(item) is EvidencePassage and item.movie_id not in path_movie_ids
        for item in validated_explanation.citations
    ):
        raise ValueError("explanation passage is foreign to selected path")
    graph_citations = tuple(
        item for item in validated_explanation.citations if type(item) is GraphEdgeEvidence
    )
    if tuple(item.edge_id for item in graph_citations) != request.path_edge_ids or any(
        {item.subject_entity_id, item.object_entity_id}
        != {
            request.path_entity_ids[index],
            request.path_entity_ids[index + 1],
        }
        for index, item in enumerate(graph_citations)
    ):
        raise ValueError("explanation graph citation mismatch")
    citations: list[dict[str, object]] = []
    for item in validated_explanation.citations:
        if type(item) is GraphEdgeEvidence:
            citations.append(
                {
                    "citation_id": item.evidence_id,
                    "source_kind": "graph_edge",
                    "edge_id": item.edge_id,
                    "predicate": item.predicate,
                    "subject_entity_id": item.subject_entity_id,
                    "subject_label": item.subject_label,
                    "object_entity_id": item.object_entity_id,
                    "object_label": item.object_label,
                    "source_movie_id": item.source_movie_id,
                    "source_field": item.source_field,
                    "source_value_sha256": item.source_value_sha256,
                }
            )
        elif type(item) is EvidencePassage:
            citations.append(
                {
                    "citation_id": item.passage_id,
                    "source_kind": item.source_kind,
                    "movie_id": item.movie_id,
                    "page_number": item.page_number,
                    "source_filename": item.source_filename,
                }
            )
        else:
            raise ValueError("invalid explanation citation")
    payload: dict[str, object] = {
        **_binding_fields(binding),
        "answer_markdown": value.answer_markdown,
        "citation_ids": list(value.citation_ids),
        "citations": citations,
        "path_entity_ids": list(value.path_entity_ids),
        "path_edge_ids": list(value.path_edge_ids),
    }
    parsed = _ExplanationResponse.model_validate(payload)
    rendered = cast(dict[str, object], parsed.model_dump(mode="json"))
    if _unsafe(rendered):
        raise ValueError("unsafe explanation")
    return rendered


def _citation_id(value: object) -> str:
    if type(value) is GraphEdgeEvidence:
        return value.evidence_id
    if type(value) is EvidencePassage:
        return value.passage_id
    raise ValueError("invalid citation")


def _operation_error(
    exc: Exception,
    binding: GraphRuntimeBinding,
    *,
    explanation: bool = False,
) -> JSONResponse:
    if isinstance(exc, (GraphCursorError, GraphQueryValidationError)):
        return graph_error_response(422, "invalid graph request", binding)
    if isinstance(exc, GraphQueryNotFoundError):
        return graph_error_response(404, "graph entity not found", binding)
    if explanation or isinstance(exc, GraphGroundingError):
        return graph_error_response(503, "graph explanation temporarily unavailable", binding)
    return graph_error_response(503, "graph temporarily unavailable", binding)


def create_graph_router(
    *,
    require_session: Callable[[Any], object],
    get_graph_service: Callable[[Any], object],
    get_graph_binding: Callable[[Any], object],
) -> APIRouter:
    """Create exactly six graph routes with explicit auth-first manual parsing."""
    router = APIRouter()

    @router.get("/api/graph/search")
    async def search(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            query = _parse_search(request)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            result = await run_in_threadpool(
                context.service.search,
                QueryGraphSearchRequest(
                    query=query.q,
                    entity_types=query.entity_type,
                    limit=query.limit,
                    cursor=query.cursor,
                ),
            )
            return _validated_response(
                result,
                _SearchResponse,
                context.binding,
                collection_limit=("items", query.limit),
                allowed_entity_types=(
                    frozenset(query.entity_type) if query.entity_type is not None else None
                ),
            )
        except Exception as exc:  # noqa: BLE001 - public graph boundary is redacted
            return _operation_error(exc, context.binding)

    @router.get("/api/graph/entities/{entity_id}")
    async def entity(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            _require_no_query(request)
            entity_id = _entity_id_from_path(request)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            result = await run_in_threadpool(context.service.entity, entity_id)
            return _validated_response(
                result,
                _EntityResponse,
                context.binding,
                expected_entity_id=entity_id,
            )
        except Exception as exc:  # noqa: BLE001
            return _operation_error(exc, context.binding)

    @router.post("/api/graph/neighborhood")
    async def neighborhood(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            payload = GraphNeighborhoodRequest.model_validate(await _json_body(request))
        except _MediaTypeError:
            return graph_error_response(415, "unsupported graph media type", context.binding)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            result = await run_in_threadpool(
                context.service.neighborhood,
                QueryGraphNeighborhoodRequest(
                    origin_entity_id=payload.origin_entity_id,
                    expanded_entity_id=payload.expanded_entity_id,
                    path=QueryGraphPathSelection(
                        entity_ids=payload.path.entity_ids,
                        edge_ids=payload.path.edge_ids,
                    ),
                    predicates=payload.predicates,
                    page_size=payload.page_size,
                    cursor=payload.cursor,
                ),
            )
            return _validated_response(
                result,
                _NeighborhoodResponse,
                context.binding,
                expected={
                    "origin_entity_id": payload.origin_entity_id,
                    "expanded_entity_id": payload.expanded_entity_id,
                },
                collection_limit=("groups", payload.page_size),
                allowed_predicates=frozenset(payload.predicates),
            )
        except Exception as exc:  # noqa: BLE001
            return _operation_error(exc, context.binding)

    @router.post("/api/graph/paths")
    async def paths(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            payload = GraphPathsRequest.model_validate(await _json_body(request))
        except _MediaTypeError:
            return graph_error_response(415, "unsupported graph media type", context.binding)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            result = await run_in_threadpool(
                context.service.paths,
                QueryGraphPathsRequest(
                    source_entity_id=payload.source_entity_id,
                    target_entity_id=payload.target_entity_id,
                    max_depth=payload.max_depth,
                    max_paths=payload.max_paths,
                ),
            )
            return _validated_response(
                result,
                _PathsResponse,
                context.binding,
                expected={
                    "source_entity_id": payload.source_entity_id,
                    "target_entity_id": payload.target_entity_id,
                },
                collection_limit=("paths", payload.max_paths),
                incomplete_collection_limit=("paths", payload.max_paths),
                path_depth_limit=payload.max_depth,
            )
        except Exception as exc:  # noqa: BLE001
            return _operation_error(exc, context.binding)

    @router.post("/api/graph/recommendations")
    async def recommendations(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            payload = GraphRecommendationRequest.model_validate(await _json_body(request))
        except _MediaTypeError:
            return graph_error_response(415, "unsupported graph media type", context.binding)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            selection = (
                None
                if payload.path is None
                else QueryGraphPathSelection(
                    entity_ids=payload.path.entity_ids,
                    edge_ids=payload.path.edge_ids,
                )
            )
            result = await run_in_threadpool(
                context.service.recommendations,
                QueryGraphRecommendationRequest(
                    anchor_entity_id=payload.anchor_entity_id,
                    path=selection,
                    required_entity_ids=payload.required_entity_ids,
                    release_year_min=payload.release_year_min,
                    release_year_max=payload.release_year_max,
                    data_tiers=payload.data_tiers,
                    preference=payload.preference,
                    limit=payload.limit,
                    excluded_movie_entity_ids=payload.excluded_movie_entity_ids,
                ),
            )
            return _validated_response(
                result,
                _RecommendationResponse,
                context.binding,
                expected={"anchor_entity_id": payload.anchor_entity_id},
                collection_limit=("items", payload.limit),
                forbidden_entity_ids=frozenset(
                    (
                        payload.anchor_entity_id,
                        *payload.excluded_movie_entity_ids,
                        *(
                            entity_id
                            for entity_id in (
                                () if payload.path is None else payload.path.entity_ids
                            )
                            if entity_id.startswith("movie:")
                        ),
                    )
                ),
                semantic_preference=bool(payload.preference),
            )
        except Exception as exc:  # noqa: BLE001
            return _operation_error(exc, context.binding)

    @router.post("/api/graph/explain")
    async def explain(request: Request) -> object:
        context = await _gated(request, require_session, get_graph_binding, get_graph_service)
        if isinstance(context, JSONResponse):
            return context
        try:
            payload = GraphExplainRequest.model_validate(await _json_body(request))
        except _MediaTypeError:
            return graph_error_response(415, "unsupported graph media type", context.binding)
        except Exception:  # noqa: BLE001 - parse boundary maps to fixed 422
            return graph_error_response(422, "invalid graph request", context.binding)
        try:
            result = await run_in_threadpool(
                context.service.explain,
                payload.question,
                payload.path_entity_ids,
                payload.path_edge_ids,
            )
            return _explanation_payload(result, payload, context.binding)
        except Exception as exc:  # noqa: BLE001
            return _operation_error(exc, context.binding, explanation=True)

    return router
