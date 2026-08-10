"""Bounded, evidence-preserving graph search and one-hop query orchestration."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from importlib.resources import files
from types import MappingProxyType
from typing import Protocol, cast

from .kg_canonical import canonical_json_bytes, normalize_query_key
from .kg_cursor import (
    GraphCursorCodec,
    GraphCursorError,
    validate_graph_cursor_sort_key,
)
from .kg_db import (
    GraphAdjacentGroupSnapshot,
    GraphBinding,
    GraphEntitySnapshot,
    GraphNeighborhoodPage,
    GraphPathSnapshot,
    GraphSearchPage,
    GraphSearchRow,
)
from .kg_policy import load_graph_normalization_policy_bytes
from .kg_projection import MOVIE_FIELDS
from .kg_types import (
    GraphAliasRecord,
    GraphEdgeRecord,
    GraphEntityRecord,
    GraphEntityType,
    GraphPredicate,
    _entity_kind,
)
from .rag_payload import rag_movie_payload_sha256

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_MOVIE_BARE_ID_RE = re.compile(r"[A-Za-z0-9._~-]+\Z")
_ENTITY_TYPES: tuple[GraphEntityType, ...] = ("movie", "person", "genre")
_PREDICATES: tuple[GraphPredicate, ...] = (
    "ACTED_IN",
    "DIRECTED_BY",
    "HAS_GENRE",
    "WRITTEN_BY",
)
_PERSON_IDENTITY_CAVEAT = (
    "Matched by exact governed credit name within this Release; same-name people may be combined."
)
_POSTER_CHUNK_SIZE = 8
_MAX_POSTER_BYTES = 16 * 1024 * 1024
_MOVIE_PAYLOAD_KEYS = {"record_kind", *MOVIE_FIELDS}


class GraphQueryError(RuntimeError):
    """Base class for controlled graph query errors."""


class GraphQueryValidationError(GraphQueryError):
    """Raised for invalid caller-controlled graph query values."""


class GraphQueryNotFoundError(GraphQueryError):
    """Raised when an exact bound graph entity does not exist."""


class GraphQueryUnavailableError(GraphQueryError):
    """Raised when graph authority cannot be safely served."""


@dataclass(frozen=True, slots=True)
class GraphSearchRequest:
    query: str
    entity_types: tuple[GraphEntityType, ...] | None = None
    limit: int = 20
    cursor: str | None = None

    def __post_init__(self) -> None:
        if self.entity_types is not None and not isinstance(self.entity_types, (str, bytes)):
            object.__setattr__(self, "entity_types", tuple(self.entity_types))


@dataclass(frozen=True, slots=True)
class GraphPathSelection:
    entity_ids: tuple[str, ...]
    edge_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.entity_ids, (str, bytes)):
            object.__setattr__(self, "entity_ids", tuple(self.entity_ids))
        if not isinstance(self.edge_ids, (str, bytes)):
            object.__setattr__(self, "edge_ids", tuple(self.edge_ids))


@dataclass(frozen=True, slots=True)
class GraphNeighborhoodRequest:
    origin_entity_id: str
    expanded_entity_id: str
    path: GraphPathSelection
    predicates: tuple[GraphPredicate, ...]
    page_size: int = 30
    cursor: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.predicates, (str, bytes)):
            object.__setattr__(self, "predicates", tuple(self.predicates))


@dataclass(frozen=True, slots=True)
class PublicGraphAlias:
    source_label: str
    source_fields: tuple[str, ...]
    occurrence_count: int
    source_movie_ids: tuple[str, ...]
    evidence_set_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_fields", tuple(self.source_fields))
        object.__setattr__(self, "source_movie_ids", tuple(self.source_movie_ids))

    def to_dict(self) -> dict[str, object]:
        return {
            "source_label": self.source_label,
            "source_fields": list(self.source_fields),
            "occurrence_count": self.occurrence_count,
            "source_movie_ids": list(self.source_movie_ids),
            "evidence_set_sha256": self.evidence_set_sha256,
        }


@dataclass(frozen=True, slots=True)
class PublicGraphEntity:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    entity_id: str
    entity_type: GraphEntityType
    canonical_label: str
    identity_status: str
    identity_caveat: str | None
    movie_payload_sha256: str | None
    evidence_set_sha256: str | None
    aliases: tuple[PublicGraphAlias, ...]
    movie_payload: Mapping[str, object] | None
    poster_url: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "aliases", tuple(self.aliases))
        if self.movie_payload is not None:
            object.__setattr__(self, "movie_payload", _freeze_mapping(self.movie_payload))

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_id": self.projection_id,
            "projection_digest": self.projection_digest,
            "rag_release_id": self.rag_release_id,
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "canonical_label": self.canonical_label,
            "identity_status": self.identity_status,
            "identity_caveat": self.identity_caveat,
            "movie_payload_sha256": self.movie_payload_sha256,
            "evidence_set_sha256": self.evidence_set_sha256,
            "aliases": [item.to_dict() for item in self.aliases],
            "movie_payload": None if self.movie_payload is None else _json_copy(self.movie_payload),
            "poster_url": self.poster_url,
        }


@dataclass(frozen=True, slots=True)
class PublicGraphEdge:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    edge_id: str
    predicate: GraphPredicate
    subject_entity_id: str
    object_entity_id: str
    source_movie_id: str
    source_field: str
    source_value_sha256: str
    occurrence_count: int
    edge_payload_sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_id": self.projection_id,
            "projection_digest": self.projection_digest,
            "rag_release_id": self.rag_release_id,
            "edge_id": self.edge_id,
            "predicate": self.predicate,
            "subject_entity_id": self.subject_entity_id,
            "object_entity_id": self.object_entity_id,
            "source_movie_id": self.source_movie_id,
            "source_field": self.source_field,
            "source_value_sha256": self.source_value_sha256,
            "occurrence_count": self.occurrence_count,
            "edge_payload_sha256": self.edge_payload_sha256,
        }


@dataclass(frozen=True, slots=True)
class GraphSearchItem:
    entity: PublicGraphEntity
    match_kind: str
    matched_aliases: tuple[PublicGraphAlias, ...]
    simplified_collision: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "matched_aliases", tuple(self.matched_aliases))

    def to_dict(self) -> dict[str, object]:
        return {
            "entity": self.entity.to_dict(),
            "match_kind": self.match_kind,
            "matched_aliases": [item.to_dict() for item in self.matched_aliases],
            "simplified_collision": self.simplified_collision,
        }


@dataclass(frozen=True, slots=True)
class PublicGraphAdjacentGroup:
    entity: PublicGraphEntity
    edges: tuple[PublicGraphEdge, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "edges", tuple(self.edges))

    def to_dict(self) -> dict[str, object]:
        return {
            "entity": self.entity.to_dict(),
            "edges": [item.to_dict() for item in self.edges],
        }


@dataclass(frozen=True, slots=True)
class GraphSearchResponse:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    items: tuple[GraphSearchItem, ...]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))
        if type(self.has_more) is not bool or self.has_more != (self.next_cursor is not None):
            raise GraphQueryUnavailableError("graph query is unavailable")

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_id": self.projection_id,
            "projection_digest": self.projection_digest,
            "rag_release_id": self.rag_release_id,
            "items": [item.to_dict() for item in self.items],
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
        }


@dataclass(frozen=True, slots=True)
class GraphEntityDetailResponse:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    entity: PublicGraphEntity

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_id": self.projection_id,
            "projection_digest": self.projection_digest,
            "rag_release_id": self.rag_release_id,
            "entity": self.entity.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class GraphNeighborhoodResponse:
    projection_id: str
    projection_digest: str
    rag_release_id: str
    origin_entity_id: str
    expanded_entity_id: str
    groups: tuple[PublicGraphAdjacentGroup, ...]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "groups", tuple(self.groups))

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_id": self.projection_id,
            "projection_digest": self.projection_digest,
            "rag_release_id": self.rag_release_id,
            "origin_entity_id": self.origin_entity_id,
            "expanded_entity_id": self.expanded_entity_id,
            "groups": [item.to_dict() for item in self.groups],
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
        }


class _GraphRepository(Protocol):
    def search_entities(self, binding: GraphBinding, **kwargs: object) -> GraphSearchPage: ...

    def get_entity(self, binding: GraphBinding, entity_id: str) -> GraphEntitySnapshot | None: ...

    def load_path(
        self, binding: GraphBinding, entity_ids: Sequence[str], edge_ids: Sequence[str]
    ) -> GraphPathSnapshot: ...

    def neighborhood(
        self, binding: GraphBinding, expanded_entity_id: str, **kwargs: object
    ) -> GraphNeighborhoodPage: ...


class _PosterRepository(Protocol):
    def get_approved_poster_assets(self, release_id: str, movie_ids: Sequence[str]) -> object: ...


class GraphQueryService:
    """Validate and serve projection-bound graph data without any model dependency."""

    def __init__(
        self,
        *,
        binding: GraphBinding,
        repository: _GraphRepository,
        poster_repository: _PosterRepository,
        cursor_codec: GraphCursorCodec,
    ) -> None:
        if not isinstance(binding, GraphBinding):
            raise TypeError("graph binding is required")
        if not isinstance(cursor_codec, GraphCursorCodec):
            raise TypeError("graph cursor codec is required")
        self._binding = binding
        self._repository = repository
        self._poster_repository = poster_repository
        self._cursor_codec = cursor_codec
        try:
            policy_bytes = (
                files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
            )
            self._normalization_policy = load_graph_normalization_policy_bytes(policy_bytes)
        except Exception:  # noqa: BLE001 - packaged policy failures must stay redacted
            raise GraphQueryUnavailableError("graph query is unavailable") from None

    def search(self, request: GraphSearchRequest) -> GraphSearchResponse:
        if not isinstance(request, GraphSearchRequest):
            raise GraphQueryValidationError("graph search request is invalid")
        query_label = _search_query(request.query)
        entity_types = _search_entity_types(request.entity_types)
        limit = _bounded_int("search limit", request.limit, 1, 20)
        cursor = _cursor_value(request.cursor)
        try:
            exact_key = normalize_query_key(query_label)
            simplified_key = self._normalization_policy.simplified_query_key(query_label)
        except (TypeError, ValueError):
            raise GraphQueryValidationError("graph search query is invalid") from None
        fingerprint = _fingerprint(
            "hk-movie-kg/search-fingerprint/v1",
            {
                "endpoint": "search",
                "query": query_label,
                "exact_key": exact_key,
                "simplified_key": simplified_key,
                "entity_types": tuple(sorted(entity_types)),
            },
        )
        after: tuple[object, ...] | None = None
        if cursor is not None:
            after = _search_cursor_sort_key(
                self._cursor_codec.decode(
                    cursor,
                    endpoint="search",
                    projection_digest=self._binding.projection_digest,
                    query_fingerprint=fingerprint,
                    page_size=limit,
                )
            )
        try:
            page = self._repository.search_entities(
                self._binding,
                source_label=query_label,
                exact_key=exact_key,
                simplified_key=simplified_key,
                entity_types=entity_types,
                limit=limit,
                after=after,
            )
        except Exception:  # noqa: BLE001 - repository providers cross a redacted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        page = self._validate_search_page(
            page,
            limit,
            after,
            source_label=query_label,
            exact_key=exact_key,
            simplified_key=simplified_key,
        )
        poster_urls = self._poster_urls(tuple(item.entity for item in page.items))
        items = tuple(
            GraphSearchItem(
                entity=self._public_entity(item.entity, poster_urls),
                match_kind=item.match_kind,
                matched_aliases=tuple(_public_alias(alias) for alias in item.matched_aliases),
                simplified_collision=item.simplified_collision,
            )
            for item in page.items
        )
        next_cursor = (
            None
            if page.next_after is None
            else self._cursor_codec.encode(
                endpoint="search",
                projection_digest=self._binding.projection_digest,
                query_fingerprint=fingerprint,
                page_size=limit,
                last_sort_key=page.next_after,
            )
        )
        return GraphSearchResponse(
            *_binding_values(self._binding),
            items,
            next_cursor,
            page.next_after is not None,
        )

    def entity(self, entity_id: str) -> GraphEntityDetailResponse:
        safe_entity_id = _entity_id(entity_id)
        try:
            snapshot = self._repository.get_entity(self._binding, safe_entity_id)
        except Exception:  # noqa: BLE001 - repository providers cross a redacted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        if snapshot is None:
            raise GraphQueryNotFoundError("graph entity was not found")
        self._validate_entity(snapshot)
        poster_urls = self._poster_urls((snapshot,))
        return GraphEntityDetailResponse(
            *_binding_values(self._binding), self._public_entity(snapshot, poster_urls)
        )

    def neighborhood(self, request: GraphNeighborhoodRequest) -> GraphNeighborhoodResponse:
        validated = _neighborhood_request(request)
        origin_id, expanded_id, entity_ids, edge_ids, predicates, page_size, cursor = validated
        fingerprint = _fingerprint(
            "hk-movie-kg/neighborhood-fingerprint/v1",
            {
                "endpoint": "neighborhood",
                "origin_entity_id": origin_id,
                "expanded_entity_id": expanded_id,
                "entity_ids": entity_ids,
                "edge_ids": edge_ids,
                "predicates": tuple(sorted(predicates)),
            },
        )
        after: tuple[object, ...] | None = None
        if cursor is not None:
            after = _neighborhood_cursor_sort_key(
                self._cursor_codec.decode(
                    cursor,
                    endpoint="neighborhood",
                    projection_digest=self._binding.projection_digest,
                    query_fingerprint=fingerprint,
                    page_size=page_size,
                )
            )
        try:
            path = self._repository.load_path(self._binding, entity_ids, edge_ids)
        except Exception:  # noqa: BLE001 - repository providers cross a redacted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        self._validate_path(path, entity_ids, edge_ids)
        try:
            page = self._repository.neighborhood(
                self._binding,
                expanded_id,
                predicates=predicates,
                page_size=page_size,
                after=after,
            )
        except Exception:  # noqa: BLE001 - repository providers cross a redacted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        page = self._validate_neighborhood_page(page, expanded_id, predicates, page_size, after)
        poster_urls = self._poster_urls(tuple(group.entity for group in page.groups))
        groups = tuple(
            PublicGraphAdjacentGroup(
                self._public_entity(group.entity, poster_urls),
                tuple(self._public_edge(edge) for edge in group.edges),
            )
            for group in page.groups
        )
        next_cursor = (
            None
            if page.next_after is None
            else self._cursor_codec.encode(
                endpoint="neighborhood",
                projection_digest=self._binding.projection_digest,
                query_fingerprint=fingerprint,
                page_size=page_size,
                last_sort_key=page.next_after,
            )
        )
        return GraphNeighborhoodResponse(
            *_binding_values(self._binding),
            origin_id,
            expanded_id,
            groups,
            next_cursor,
            page.has_more,
        )

    def _validate_entity(self, value: object) -> GraphEntitySnapshot:
        try:
            if not isinstance(value, GraphEntitySnapshot):
                raise GraphQueryUnavailableError("graph query is unavailable")
            record = value.record
            if not isinstance(record, GraphEntityRecord):
                raise GraphQueryUnavailableError("graph query is unavailable")
            if (
                record.projection_id != self._binding.projection_id
                or value.rag_release_id != self._binding.rag_release_id
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            _entity_id(record.entity_id)
            if record.entity_type == "movie":
                if value.movie_payload is None:
                    raise GraphQueryUnavailableError("graph query is unavailable")
                payload = dict(value.movie_payload)
                if (
                    set(payload) != _MOVIE_PAYLOAD_KEYS
                    or payload.get("movie_id") != record.payload.get("movie_id")
                    or rag_movie_payload_sha256(payload) != record.movie_payload_sha256
                ):
                    raise GraphQueryUnavailableError("graph query is unavailable")
            elif value.movie_payload is not None:
                raise GraphQueryUnavailableError("graph query is unavailable")
            aliases = tuple(value.aliases)
            if any(
                not isinstance(alias, GraphAliasRecord)
                or alias.projection_id != self._binding.projection_id
                or alias.entity_id != record.entity_id
                for alias in aliases
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            alias_ids = {alias.alias_id for alias in aliases}
            if len(alias_ids) != len(aliases) or aliases != tuple(
                sorted(
                    aliases,
                    key=lambda alias: (alias.source_label.encode("utf-8"), alias.alias_id),
                )
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
        except GraphQueryUnavailableError:
            raise
        except Exception:  # noqa: BLE001 - repository snapshots are an untrusted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        return value

    def _validate_search_page(
        self,
        value: object,
        limit: int,
        after: tuple[object, ...] | None,
        *,
        source_label: str,
        exact_key: str,
        simplified_key: str,
    ) -> GraphSearchPage:
        if not isinstance(value, GraphSearchPage) or len(value.items) > limit:
            raise GraphQueryUnavailableError("graph query is unavailable")
        seen: set[str] = set()
        previous: tuple[int, str, bytes, str] | None = None
        after_order = None if after is None else _search_order(_search_cursor_sort_key(after))
        for item in value.items:
            if not isinstance(item, GraphSearchRow):
                raise GraphQueryUnavailableError("graph query is unavailable")
            self._validate_entity(item.entity)
            winning_rank, winning_aliases = _winning_search_aliases(
                item.entity.aliases,
                source_label=source_label,
                exact_key=exact_key,
                simplified_key=simplified_key,
            )
            expected_kind = (
                "exact_source_label",
                "query_key",
                "prefix",
                "contained",
            )[winning_rank]
            if item.match_kind != expected_kind or tuple(item.matched_aliases) != winning_aliases:
                raise GraphQueryUnavailableError("graph query is unavailable")
            if item.entity.record.entity_id in seen:
                raise GraphQueryUnavailableError("graph query is unavailable")
            seen.add(item.entity.record.entity_id)
            expected = (
                winning_rank,
                item.entity.record.entity_type,
                item.entity.record.canonical_label,
                item.entity.record.entity_id,
            )
            if tuple(item.sort_key) != expected or type(item.simplified_collision) is not bool:
                raise GraphQueryUnavailableError("graph query is unavailable")
            order = _search_order(expected)
            if (previous is not None and order <= previous) or (
                after_order is not None and order <= after_order
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            previous = order
            aliases = tuple(item.matched_aliases)
            available = {alias.alias_id: alias for alias in item.entity.aliases}
            if aliases != tuple(
                sorted(
                    aliases,
                    key=lambda alias: (
                        alias.source_label.encode("utf-8"),
                        alias.alias_id,
                    ),
                )
            ) or any(available.get(alias.alias_id) != alias for alias in aliases):
                raise GraphQueryUnavailableError("graph query is unavailable")
        if value.next_after is not None:
            try:
                next_after = _search_cursor_sort_key(value.next_after)
            except GraphCursorError:
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if not value.items or next_after != value.items[-1].sort_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
        return value

    def _validate_path(
        self,
        value: object,
        entity_ids: tuple[str, ...],
        edge_ids: tuple[str, ...],
    ) -> GraphPathSnapshot:
        if not isinstance(value, GraphPathSnapshot):
            raise GraphQueryUnavailableError("graph query is unavailable")
        if (
            tuple(item.record.entity_id for item in value.entities) != entity_ids
            or tuple(item.edge_id for item in value.edges) != edge_ids
        ):
            raise GraphQueryUnavailableError("graph query is unavailable")
        for entity in value.entities:
            self._validate_entity(entity)
        if len(set(entity_ids)) != len(entity_ids) or len(set(edge_ids)) != len(edge_ids):
            raise GraphQueryUnavailableError("graph query is unavailable")
        for index, edge in enumerate(value.edges):
            self._validate_edge(edge)
            if {edge.subject_entity_id, edge.object_entity_id} != {
                entity_ids[index],
                entity_ids[index + 1],
            }:
                raise GraphQueryUnavailableError("graph query is unavailable")
        return value

    def _validate_neighborhood_page(
        self,
        value: object,
        expanded_id: str,
        predicates: tuple[GraphPredicate, ...],
        page_size: int,
        after: tuple[object, ...] | None,
    ) -> GraphNeighborhoodPage:
        if not isinstance(value, GraphNeighborhoodPage) or len(value.groups) > page_size:
            raise GraphQueryUnavailableError("graph query is unavailable")
        seen_entities: set[str] = set()
        seen_edges: set[str] = set()
        total_edges = 0
        previous_key: tuple[int, int, int, str, str] | None = None
        after_key = None if after is None else _neighborhood_cursor_sort_key(after)
        for group in value.groups:
            if not isinstance(group, GraphAdjacentGroupSnapshot):
                raise GraphQueryUnavailableError("graph query is unavailable")
            self._validate_entity(group.entity)
            adjacent_id = group.entity.record.entity_id
            if adjacent_id in seen_entities:
                raise GraphQueryUnavailableError("graph query is unavailable")
            seen_entities.add(adjacent_id)
            expected_key = _expected_neighborhood_sort_key(group.entity)
            if tuple(group.sort_key) != expected_key or (
                previous_key is not None and expected_key <= previous_key
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            if after_key is not None and expected_key <= after_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
            previous_key = expected_key
            edges = tuple(group.edges)
            if not edges or edges != tuple(
                sorted(edges, key=lambda item: (item.predicate, item.edge_id))
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            for edge in edges:
                self._validate_edge(edge)
                if edge.edge_id in seen_edges or edge.predicate not in predicates:
                    raise GraphQueryUnavailableError("graph query is unavailable")
                if {expanded_id, adjacent_id} != {
                    edge.subject_entity_id,
                    edge.object_entity_id,
                }:
                    raise GraphQueryUnavailableError("graph query is unavailable")
                seen_edges.add(edge.edge_id)
            total_edges += len(edges)
        if total_edges > 120:
            raise GraphQueryUnavailableError("graph query is unavailable")
        if type(value.has_more) is not bool or value.has_more != (value.next_after is not None):
            raise GraphQueryUnavailableError("graph query is unavailable")
        if value.next_after is not None:
            try:
                next_after = _neighborhood_cursor_sort_key(value.next_after)
            except GraphCursorError:
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if not value.groups or next_after != value.groups[-1].sort_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
        return value

    def _validate_edge(self, edge: object) -> GraphEdgeRecord:
        if not isinstance(edge, GraphEdgeRecord) or (
            edge.projection_id,
            edge.rag_release_id,
        ) != (self._binding.projection_id, self._binding.rag_release_id):
            raise GraphQueryUnavailableError("graph query is unavailable")
        return edge

    def _public_entity(
        self, snapshot: GraphEntitySnapshot, poster_urls: Mapping[str, str | None]
    ) -> PublicGraphEntity:
        self._validate_entity(snapshot)
        record = snapshot.record
        bare_id = _bare_movie_id(snapshot)
        return PublicGraphEntity(
            *_binding_values(self._binding),
            entity_id=record.entity_id,
            entity_type=record.entity_type,
            canonical_label=record.canonical_label,
            identity_status=record.identity_status,
            identity_caveat=_PERSON_IDENTITY_CAVEAT if record.entity_type == "person" else None,
            movie_payload_sha256=record.movie_payload_sha256,
            evidence_set_sha256=record.evidence_set_sha256,
            aliases=tuple(_public_alias(item) for item in snapshot.aliases),
            movie_payload=snapshot.movie_payload,
            poster_url=None if bare_id is None else poster_urls.get(bare_id),
        )

    def _public_edge(self, edge: GraphEdgeRecord) -> PublicGraphEdge:
        self._validate_edge(edge)
        return PublicGraphEdge(
            *_binding_values(self._binding),
            edge_id=edge.edge_id,
            predicate=edge.predicate,
            subject_entity_id=edge.subject_entity_id,
            object_entity_id=edge.object_entity_id,
            source_movie_id=edge.source_movie_id,
            source_field=edge.source_field,
            source_value_sha256=edge.source_value_sha256,
            occurrence_count=edge.occurrence_count,
            edge_payload_sha256=edge.edge_payload_sha256,
        )

    def _poster_urls(self, snapshots: Sequence[GraphEntitySnapshot]) -> Mapping[str, str | None]:
        ordered: list[str] = []
        seen: set[str] = set()
        for snapshot in snapshots:
            self._validate_entity(snapshot)
            bare_id = _bare_movie_id(snapshot)
            if bare_id is not None and bare_id not in seen:
                seen.add(bare_id)
                ordered.append(bare_id)
        result: dict[str, str | None] = {movie_id: None for movie_id in ordered}
        for start in range(0, len(ordered), _POSTER_CHUNK_SIZE):
            chunk = tuple(ordered[start : start + _POSTER_CHUNK_SIZE])
            try:
                raw = self._poster_repository.get_approved_poster_assets(
                    self._binding.rag_release_id, chunk
                )
            except Exception:  # noqa: BLE001, S112 - poster lookup degrades to unavailable
                continue
            if not isinstance(raw, Mapping):
                continue
            try:
                items = list(raw.items())
            except Exception:  # noqa: BLE001, S112 - arbitrary mappings fail this chunk closed
                continue
            if any(not isinstance(key, str) or key not in chunk for key, _ in items):
                continue
            if len({key for key, _ in items}) != len(items):
                continue
            for movie_id, asset in items:
                try:
                    valid = _valid_poster_asset(movie_id, asset)
                except Exception:  # noqa: BLE001 - one hostile asset degrades independently
                    valid = False
                if valid:
                    result[movie_id] = f"/api/posters/{movie_id}"
        return MappingProxyType(result)


def _binding_values(binding: GraphBinding) -> tuple[str, str, str]:
    return binding.projection_id, binding.projection_digest, binding.rag_release_id


def _bounded_int(name: str, value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise GraphQueryValidationError(f"{name} is invalid")
    return value


def _search_query(value: object) -> str:
    if not isinstance(value, str):
        raise GraphQueryValidationError("graph search query is invalid")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphQueryValidationError("graph search query is invalid") from None
    normalized = unicodedata.normalize("NFC", value).strip()
    if not normalized or len(normalized) > 128:
        raise GraphQueryValidationError("graph search query is invalid")
    return normalized


def _search_entity_types(
    value: tuple[GraphEntityType, ...] | None,
) -> tuple[GraphEntityType, ...]:
    if value is None:
        return _ENTITY_TYPES
    if isinstance(value, (str, bytes)):
        raise GraphQueryValidationError("graph search entity types are invalid")
    result = tuple(value)
    if (
        not result
        or len(set(result)) != len(result)
        or any(item not in _ENTITY_TYPES for item in result)
    ):
        raise GraphQueryValidationError("graph search entity types are invalid")
    return result


def _cursor_value(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 1_024:
        raise GraphQueryValidationError("graph cursor is invalid")
    try:
        value.encode("ascii", errors="strict")
    except UnicodeEncodeError:
        raise GraphQueryValidationError("graph cursor is invalid") from None
    return value


def _entity_id(value: object) -> str:
    if not isinstance(value, str):
        raise GraphQueryValidationError("graph entity ID is invalid")
    try:
        kind = _entity_kind(value)
    except (TypeError, ValueError):
        raise GraphQueryValidationError("graph entity ID is invalid") from None
    if kind is None:
        raise GraphQueryValidationError("graph entity ID is invalid")
    return value


def _edge_id(value: object) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise GraphQueryValidationError("graph edge ID is invalid")
    return value


def _neighborhood_request(
    request: object,
) -> tuple[
    str,
    str,
    tuple[str, ...],
    tuple[str, ...],
    tuple[GraphPredicate, ...],
    int,
    str | None,
]:
    if not isinstance(request, GraphNeighborhoodRequest) or not isinstance(
        request.path, GraphPathSelection
    ):
        raise GraphQueryValidationError("graph neighborhood request is invalid")
    origin = _entity_id(request.origin_entity_id)
    expanded = _entity_id(request.expanded_entity_id)
    if isinstance(request.path.entity_ids, (str, bytes)) or isinstance(
        request.path.edge_ids, (str, bytes)
    ):
        raise GraphQueryValidationError("graph path selection is invalid")
    entity_ids = tuple(_entity_id(item) for item in request.path.entity_ids)
    edge_ids = tuple(_edge_id(item) for item in request.path.edge_ids)
    if (
        not 1 <= len(entity_ids) <= 3
        or len(edge_ids) != len(entity_ids) - 1
        or len(set(entity_ids)) != len(entity_ids)
        or len(set(edge_ids)) != len(edge_ids)
        or entity_ids[0] != origin
        or entity_ids[-1] != expanded
    ):
        raise GraphQueryValidationError("graph path selection is invalid")
    if isinstance(request.predicates, (str, bytes)):
        raise GraphQueryValidationError("graph predicates are invalid")
    predicates = tuple(request.predicates)
    if (
        not predicates
        or len(set(predicates)) != len(predicates)
        or any(item not in _PREDICATES for item in predicates)
    ):
        raise GraphQueryValidationError("graph predicates are invalid")
    return (
        origin,
        expanded,
        entity_ids,
        edge_ids,
        tuple(sorted(predicates)),
        _bounded_int("neighborhood page size", request.page_size, 1, 30),
        _cursor_value(request.cursor),
    )


def _winning_search_aliases(
    aliases: Sequence[GraphAliasRecord],
    *,
    source_label: str,
    exact_key: str,
    simplified_key: str,
) -> tuple[int, tuple[GraphAliasRecord, ...]]:
    ranked: list[tuple[int, GraphAliasRecord]] = []
    for alias in aliases:
        if alias.source_label == source_label:
            rank = 0
        elif (
            alias.normalized_exact_key == exact_key or alias.simplified_query_key == simplified_key
        ):
            rank = 1
        elif alias.normalized_exact_key.startswith(
            exact_key
        ) or alias.simplified_query_key.startswith(simplified_key):
            rank = 2
        elif (
            exact_key in alias.normalized_exact_key or simplified_key in alias.simplified_query_key
        ):
            rank = 3
        else:
            continue
        ranked.append((rank, alias))
    if not ranked:
        raise GraphQueryUnavailableError("graph query is unavailable")
    winning_rank = min(rank for rank, _ in ranked)
    winners = tuple(alias for rank, alias in ranked if rank == winning_rank)
    expected_order = tuple(
        sorted(winners, key=lambda alias: (alias.source_label.encode("utf-8"), alias.alias_id))
    )
    if winners != expected_order:
        raise GraphQueryUnavailableError("graph query is unavailable")
    return winning_rank, winners


def _search_cursor_sort_key(value: Sequence[object]) -> tuple[int, str, str, str]:
    return cast(tuple[int, str, str, str], validate_graph_cursor_sort_key("search", value))


def _search_order(value: tuple[int, str, str, str]) -> tuple[int, str, bytes, str]:
    return value[0], value[1], value[2].encode("utf-8"), value[3]


def _neighborhood_cursor_sort_key(
    value: Sequence[object],
) -> tuple[int, int, int, str, str]:
    return cast(
        tuple[int, int, int, str, str],
        validate_graph_cursor_sort_key("neighborhood", value),
    )


def _expected_neighborhood_sort_key(
    entity: GraphEntitySnapshot,
) -> tuple[int, int, int, str, str]:
    record = entity.record
    if record.entity_type == "movie":
        if entity.movie_payload is None:
            raise GraphQueryUnavailableError("graph query is unavailable")
        raw_date = entity.movie_payload.get("release_date")
        if raw_date in {None, ""}:
            return 0, 1, 0, "", record.entity_id
        if not isinstance(raw_date, str):
            raise GraphQueryUnavailableError("graph query is unavailable")
        try:
            parsed = date.fromisoformat(raw_date)
        except ValueError:
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        return (
            0,
            0,
            -(parsed.year * 10_000 + parsed.month * 100 + parsed.day),
            "",
            record.entity_id,
        )
    rank = 1 if record.entity_type == "person" else 2
    return rank, 0, 0, record.canonical_label, record.entity_id


def _fingerprint(domain: str, value: Mapping[str, object]) -> str:
    return hashlib.sha256(domain.encode("ascii") + b"\0" + canonical_json_bytes(value)).hexdigest()


def _public_alias(alias: GraphAliasRecord) -> PublicGraphAlias:
    return PublicGraphAlias(
        source_label=alias.source_label,
        source_fields=tuple(alias.source_fields),
        occurrence_count=alias.occurrence_count,
        source_movie_ids=tuple(
            dict.fromkeys(item.source_movie_id for item in alias.source_occurrences)
        ),
        evidence_set_sha256=alias.evidence_set_sha256,
    )


def _bare_movie_id(snapshot: GraphEntitySnapshot) -> str | None:
    if snapshot.record.entity_type != "movie":
        return None
    entity_id = snapshot.record.entity_id
    if not entity_id.startswith("movie:"):
        raise GraphQueryUnavailableError("graph query is unavailable")
    bare_id = entity_id.removeprefix("movie:")
    if (
        _MOVIE_BARE_ID_RE.fullmatch(bare_id) is None
        or snapshot.record.payload.get("movie_id") != bare_id
        or snapshot.movie_payload is None
        or snapshot.movie_payload.get("movie_id") != bare_id
    ):
        raise GraphQueryUnavailableError("graph query is unavailable")
    return bare_id


def _valid_poster_asset(movie_id: str, value: object) -> bool:
    if not isinstance(value, Mapping) or set(value) != {
        "asset_id",
        "movie_id",
        "derived_object_uri",
        "content_sha256",
        "derived_content_sha256",
        "derived_byte_length",
        "derived_mime_type",
        "quality_status",
        "rights_status",
    }:
        return False
    return bool(
        isinstance(value.get("asset_id"), str)
        and value.get("movie_id") == movie_id
        and value.get("derived_object_uri") == f"assets/posters/derived/{movie_id}.webp"
        and isinstance(value.get("content_sha256"), str)
        and _SHA256_RE.fullmatch(cast(str, value.get("content_sha256")))
        and isinstance(value.get("derived_content_sha256"), str)
        and _SHA256_RE.fullmatch(cast(str, value.get("derived_content_sha256")))
        and type(value.get("derived_byte_length")) is int
        and 1 <= cast(int, value.get("derived_byte_length")) <= _MAX_POSTER_BYTES
        and value.get("derived_mime_type") == "image/webp"
        and value.get("quality_status") in {"machine_passed", "manual_approved"}
        and value.get("rights_status") == "unknown"
    )


def _freeze_value(value: object) -> object:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (tuple, list)):
        return tuple(_freeze_value(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise GraphQueryUnavailableError("graph query is unavailable")


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    if any(not isinstance(key, str) for key in value):
        raise GraphQueryUnavailableError("graph query is unavailable")
    return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})


def _json_copy(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_copy(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_copy(item) for item in value]
    return value
