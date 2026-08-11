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

from .kg_canonical import (
    canonical_json_bytes,
    genre_entity_id,
    normalize_query_key,
    person_entity_id,
    source_value_sha256,
    split_source_value,
)
from .kg_cursor import (
    GraphCursorCodec,
    GraphCursorError,
    validate_graph_cursor_sort_key,
    validate_graph_entity_id,
)
from .kg_db import (
    GraphAdjacentGroupSnapshot,
    GraphBinding,
    GraphEntitySnapshot,
    GraphNeighborhoodPage,
    GraphPathSnapshot,
    GraphSearchMatchKind,
    GraphSearchPage,
    GraphSearchRow,
    validate_graph_alias_record,
    validate_graph_binding_values,
    validate_graph_edge_record,
    validate_graph_entity_snapshot,
)
from .kg_policy import load_graph_normalization_policy_bytes
from .kg_types import (
    GraphAliasRecord,
    GraphEdgeRecord,
    GraphEntityType,
    GraphPredicate,
)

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

    def __repr__(self) -> str:
        return "GraphSearchRequest(<redacted>)"


@dataclass(frozen=True, slots=True)
class GraphPathSelection:
    entity_ids: tuple[str, ...]
    edge_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.entity_ids, (str, bytes)):
            object.__setattr__(self, "entity_ids", tuple(self.entity_ids))
        if not isinstance(self.edge_ids, (str, bytes)):
            object.__setattr__(self, "edge_ids", tuple(self.edge_ids))

    def __repr__(self) -> str:
        return "GraphPathSelection(<redacted>)"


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

    def __repr__(self) -> str:
        return "GraphNeighborhoodRequest(<redacted>)"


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
        _validate_public_binding(self.projection_id, self.projection_digest, self.rag_release_id)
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

    def __post_init__(self) -> None:
        _validate_public_binding(self.projection_id, self.projection_digest, self.rag_release_id)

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
        _validate_public_binding(self.projection_id, self.projection_digest, self.rag_release_id)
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

    def __post_init__(self) -> None:
        _validate_public_binding(self.projection_id, self.projection_digest, self.rag_release_id)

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
        _validate_public_binding(self.projection_id, self.projection_digest, self.rag_release_id)
        object.__setattr__(self, "groups", tuple(self.groups))
        if type(self.has_more) is not bool or self.has_more != (self.next_cursor is not None):
            raise GraphQueryUnavailableError("graph query is unavailable")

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
        try:
            self._binding = GraphBinding(
                *validate_graph_binding_values(
                    binding.projection_id,
                    binding.projection_digest,
                    binding.rag_release_id,
                )
            )
        except Exception:  # noqa: BLE001 - compromised bindings stay redacted
            raise GraphQueryUnavailableError("graph query is unavailable") from None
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
            entity_types=entity_types,
        )
        poster_urls = self._poster_urls(tuple(item.entity for item in page.items))
        visible_query_key_count = sum(item.match_kind == "query_key" for item in page.items)
        items = tuple(
            GraphSearchItem(
                entity=self._public_entity(item.entity, poster_urls),
                match_kind=item.match_kind,
                matched_aliases=tuple(_public_alias(alias) for alias in item.matched_aliases),
                simplified_collision=(
                    item.collision_witness is not None or visible_query_key_count > 1
                )
                if item.match_kind == "query_key"
                else False,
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
        snapshot = self._validate_entity(snapshot)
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
        path = self._validate_path(path, entity_ids, edge_ids)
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
        page = self._validate_neighborhood_page(
            page,
            expanded_id,
            predicates,
            page_size,
            after,
            path.entities,
        )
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
            trusted = validate_graph_entity_snapshot(value, self._normalization_policy)
            if (
                trusted.record.projection_id != self._binding.projection_id
                or trusted.rag_release_id != self._binding.rag_release_id
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
        except GraphQueryUnavailableError:
            raise
        except Exception:  # noqa: BLE001 - repository snapshots are an untrusted boundary
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        return trusted

    def _validate_search_page(
        self,
        value: object,
        limit: int,
        after: tuple[object, ...] | None,
        *,
        source_label: str,
        exact_key: str,
        simplified_key: str,
        entity_types: tuple[GraphEntityType, ...],
    ) -> GraphSearchPage:
        if type(value) is not GraphSearchPage:
            raise GraphQueryUnavailableError("graph query is unavailable")
        raw_items = tuple(value.items)
        raw_next_after = value.next_after
        if len(raw_items) > limit:
            raise GraphQueryUnavailableError("graph query is unavailable")
        seen: set[str] = set()
        previous: tuple[int, str, bytes, str] | None = None
        after_order = None if after is None else _search_order(_search_cursor_sort_key(after))
        trusted_items: list[GraphSearchRow] = []
        for item in raw_items:
            if type(item) is not GraphSearchRow or type(item.match_kind) is not str:
                raise GraphQueryUnavailableError("graph query is unavailable")
            entity = self._validate_entity(item.entity)
            winning_rank, winning_aliases = _winning_search_aliases(
                entity.aliases,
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
            try:
                matched_aliases = tuple(
                    validate_graph_alias_record(
                        alias,
                        projection_id=self._binding.projection_id,
                        entity_id=entity.record.entity_id,
                        normalization_policy=self._normalization_policy,
                    )
                    for alias in tuple(item.matched_aliases)
                )
            except Exception:  # noqa: BLE001 - repository aliases are untrusted
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if item.match_kind != expected_kind or matched_aliases != winning_aliases:
                raise GraphQueryUnavailableError("graph query is unavailable")
            if entity.record.entity_id in seen:
                raise GraphQueryUnavailableError("graph query is unavailable")
            seen.add(entity.record.entity_id)
            expected = (
                winning_rank,
                entity.record.entity_type,
                entity.record.canonical_label,
                entity.record.entity_id,
            )
            try:
                supplied_sort_key = _search_cursor_sort_key(tuple(item.sort_key))
            except Exception:  # noqa: BLE001 - repository sort keys are untrusted
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if supplied_sort_key != expected:
                raise GraphQueryUnavailableError("graph query is unavailable")
            witness = item.collision_witness
            if winning_rank != 1 and witness is not None:
                raise GraphQueryUnavailableError("graph query is unavailable")
            trusted_witness: GraphAliasRecord | None = None
            if witness is not None:
                try:
                    witness_entity_id = validate_graph_entity_id(witness.entity_id)[0]
                    trusted_witness = validate_graph_alias_record(
                        witness,
                        projection_id=self._binding.projection_id,
                        entity_id=witness_entity_id,
                        normalization_policy=self._normalization_policy,
                    )
                    witness_kind = validate_graph_entity_id(witness_entity_id)[1]
                except Exception:  # noqa: BLE001 - repository witness is untrusted
                    raise GraphQueryUnavailableError("graph query is unavailable") from None
                if (
                    trusted_witness.entity_id == entity.record.entity_id
                    or witness_kind not in entity_types
                    or not (
                        trusted_witness.normalized_exact_key == exact_key
                        or trusted_witness.simplified_query_key == simplified_key
                    )
                ):
                    raise GraphQueryUnavailableError("graph query is unavailable")
            order = _search_order(expected)
            if (previous is not None and order <= previous) or (
                after_order is not None and order <= after_order
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            previous = order
            available = {alias.alias_id: alias for alias in entity.aliases}
            if matched_aliases != tuple(
                sorted(
                    matched_aliases,
                    key=lambda alias: (
                        alias.source_label.encode("utf-8"),
                        alias.alias_id,
                    ),
                )
            ) or any(available.get(alias.alias_id) != alias for alias in matched_aliases):
                raise GraphQueryUnavailableError("graph query is unavailable")
            trusted_items.append(
                GraphSearchRow(
                    entity=entity,
                    match_kind=cast(GraphSearchMatchKind, expected_kind),
                    matched_aliases=matched_aliases,
                    collision_witness=trusted_witness,
                    sort_key=expected,
                )
            )
        trusted_next_after: tuple[int, str, str, str] | None = None
        if raw_next_after is not None:
            if len(raw_items) != limit:
                raise GraphQueryUnavailableError("graph query is unavailable")
            try:
                trusted_next_after = _search_cursor_sort_key(raw_next_after)
            except GraphCursorError:
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if not trusted_items or trusted_next_after != trusted_items[-1].sort_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
        return GraphSearchPage(tuple(trusted_items), trusted_next_after)

    def _validate_path(
        self,
        value: object,
        entity_ids: tuple[str, ...],
        edge_ids: tuple[str, ...],
    ) -> GraphPathSnapshot:
        if type(value) is not GraphPathSnapshot:
            raise GraphQueryUnavailableError("graph query is unavailable")
        raw_entities = tuple(value.entities)
        raw_edges = tuple(value.edges)
        trusted_entities = tuple(self._validate_entity(entity) for entity in raw_entities)
        if tuple(item.record.entity_id for item in trusted_entities) != entity_ids or len(
            raw_edges
        ) != len(edge_ids):
            raise GraphQueryUnavailableError("graph query is unavailable")
        if len(set(entity_ids)) != len(entity_ids) or len(set(edge_ids)) != len(edge_ids):
            raise GraphQueryUnavailableError("graph query is unavailable")
        context = {entity.record.entity_id: entity for entity in trusted_entities}
        trusted_edges: list[GraphEdgeRecord] = []
        for index, raw_edge in enumerate(raw_edges):
            edge = self._validate_edge(raw_edge, context)
            if edge.edge_id != edge_ids[index] or {
                edge.subject_entity_id,
                edge.object_entity_id,
            } != {
                entity_ids[index],
                entity_ids[index + 1],
            }:
                raise GraphQueryUnavailableError("graph query is unavailable")
            trusted_edges.append(edge)
        return GraphPathSnapshot(trusted_entities, tuple(trusted_edges))

    def _validate_neighborhood_page(
        self,
        value: object,
        expanded_id: str,
        predicates: tuple[GraphPredicate, ...],
        page_size: int,
        after: tuple[object, ...] | None,
        path_entities: Sequence[GraphEntitySnapshot],
    ) -> GraphNeighborhoodPage:
        if type(value) is not GraphNeighborhoodPage:
            raise GraphQueryUnavailableError("graph query is unavailable")
        raw_groups = tuple(value.groups)
        raw_next_after = value.next_after
        raw_has_more = value.has_more
        if len(raw_groups) > page_size:
            raise GraphQueryUnavailableError("graph query is unavailable")
        seen_entities: set[str] = set()
        seen_edges: set[str] = set()
        total_edges = 0
        previous_key: tuple[int, int, int, str, str] | None = None
        after_key = None if after is None else _neighborhood_cursor_sort_key(after)
        path_context = {entity.record.entity_id: entity for entity in tuple(path_entities)}
        trusted_groups: list[GraphAdjacentGroupSnapshot] = []
        for raw_group in raw_groups:
            if type(raw_group) is not GraphAdjacentGroupSnapshot:
                raise GraphQueryUnavailableError("graph query is unavailable")
            entity = self._validate_entity(raw_group.entity)
            adjacent_id = entity.record.entity_id
            if adjacent_id in seen_entities:
                raise GraphQueryUnavailableError("graph query is unavailable")
            seen_entities.add(adjacent_id)
            expected_key = _expected_neighborhood_sort_key(entity)
            try:
                supplied_key = _neighborhood_cursor_sort_key(tuple(raw_group.sort_key))
            except Exception:  # noqa: BLE001 - repository sort keys are untrusted
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if supplied_key != expected_key or (
                previous_key is not None and expected_key <= previous_key
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
            if after_key is not None and expected_key <= after_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
            previous_key = expected_key
            raw_edges = tuple(raw_group.edges)
            if not raw_edges:
                raise GraphQueryUnavailableError("graph query is unavailable")
            context = {**path_context, adjacent_id: entity}
            edges = tuple(self._validate_edge(edge, context) for edge in raw_edges)
            if edges != tuple(sorted(edges, key=lambda item: (item.predicate, item.edge_id))):
                raise GraphQueryUnavailableError("graph query is unavailable")
            for edge in edges:
                if edge.edge_id in seen_edges or edge.predicate not in predicates:
                    raise GraphQueryUnavailableError("graph query is unavailable")
                if {expanded_id, adjacent_id} != {
                    edge.subject_entity_id,
                    edge.object_entity_id,
                }:
                    raise GraphQueryUnavailableError("graph query is unavailable")
                seen_edges.add(edge.edge_id)
            total_edges += len(edges)
            try:
                trusted_groups.append(GraphAdjacentGroupSnapshot(entity, edges, expected_key))
            except Exception:  # noqa: BLE001 - reconstructed pages stay redacted
                raise GraphQueryUnavailableError("graph query is unavailable") from None
        if total_edges > 120:
            raise GraphQueryUnavailableError("graph query is unavailable")
        if type(raw_has_more) is not bool or raw_has_more != (raw_next_after is not None):
            raise GraphQueryUnavailableError("graph query is unavailable")
        trusted_next_after: tuple[int, int, int, str, str] | None = None
        if raw_next_after is not None:
            try:
                trusted_next_after = _neighborhood_cursor_sort_key(raw_next_after)
            except GraphCursorError:
                raise GraphQueryUnavailableError("graph query is unavailable") from None
            if not trusted_groups or trusted_next_after != trusted_groups[-1].sort_key:
                raise GraphQueryUnavailableError("graph query is unavailable")
        try:
            return GraphNeighborhoodPage(tuple(trusted_groups), trusted_next_after, raw_has_more)
        except Exception:  # noqa: BLE001 - reconstructed pages stay redacted
            raise GraphQueryUnavailableError("graph query is unavailable") from None

    def _validate_edge(
        self,
        edge: object,
        entities: Mapping[str, GraphEntitySnapshot],
    ) -> GraphEdgeRecord:
        try:
            trusted_edge = validate_graph_edge_record(edge, self._binding)
            movie_entity_id = f"movie:{trusted_edge.source_movie_id}"
            movie = entities.get(movie_entity_id)
            if movie is None:
                raise GraphQueryUnavailableError("graph query is unavailable")
            movie = self._validate_entity(movie)
            if movie.movie_payload is None:
                raise GraphQueryUnavailableError("graph query is unavailable")
            raw_source = movie.movie_payload[trusted_edge.source_field]
            if type(raw_source) is not str:
                raise GraphQueryUnavailableError("graph query is unavailable")
            related_entity_id = (
                trusted_edge.object_entity_id
                if trusted_edge.subject_entity_id == movie_entity_id
                else trusted_edge.subject_entity_id
            )
            positions: list[int] = []
            for position, label in split_source_value(raw_source):
                if trusted_edge.source_field == "genre":
                    candidate = genre_entity_id(label)
                else:
                    candidate = person_entity_id(self._normalization_policy.equivalence_key(label))
                if candidate == related_entity_id:
                    positions.append(position)
            expected_positions = tuple(sorted(set(positions)))
            if (
                not expected_positions
                or trusted_edge.source_value_sha256 != source_value_sha256(raw_source)
                or trusted_edge.source_token_positions != expected_positions
                or trusted_edge.occurrence_count != len(positions)
            ):
                raise GraphQueryUnavailableError("graph query is unavailable")
        except GraphQueryUnavailableError:
            raise
        except Exception:  # noqa: BLE001 - repository edges are untrusted
            raise GraphQueryUnavailableError("graph query is unavailable") from None
        return trusted_edge

    def _public_entity(
        self, snapshot: GraphEntitySnapshot, poster_urls: Mapping[str, str | None]
    ) -> PublicGraphEntity:
        snapshot = self._validate_entity(snapshot)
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
        try:
            edge = validate_graph_edge_record(edge, self._binding)
        except Exception:  # noqa: BLE001 - public construction stays redacted
            raise GraphQueryUnavailableError("graph query is unavailable") from None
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
        for raw_snapshot in snapshots:
            snapshot = self._validate_entity(raw_snapshot)
            bare_id = _bare_movie_id(snapshot)
            if bare_id is not None and bare_id not in seen:
                seen.add(bare_id)
                ordered.append(bare_id)
        result: dict[str, str | None] = {movie_id: None for movie_id in ordered}
        for start in range(0, len(ordered), _POSTER_CHUNK_SIZE):
            chunk = tuple(ordered[start : start + _POSTER_CHUNK_SIZE])
            canonical_movie_ids = {movie_id: movie_id for movie_id in chunk}
            try:
                raw = self._poster_repository.get_approved_poster_assets(
                    self._binding.rag_release_id, chunk
                )
                if not isinstance(raw, Mapping):
                    continue
                items: list[tuple[str, object]] = []
                seen_keys: set[str] = set()
                for index, entry in enumerate(raw.items()):
                    if index >= len(chunk):
                        raise ValueError("poster mapping has too many entries")
                    entry_items = iter(entry)
                    key = next(entry_items)
                    asset = next(entry_items)
                    try:
                        next(entry_items)
                    except StopIteration:
                        pass
                    else:
                        raise ValueError("poster mapping entry is invalid")
                    if type(key) is not str or key in seen_keys:
                        raise ValueError("poster mapping key is invalid")
                    canonical_movie_id = canonical_movie_ids.get(key)
                    if canonical_movie_id is None:
                        raise ValueError("poster mapping key is invalid")
                    seen_keys.add(key)
                    items.append((canonical_movie_id, asset))
            except Exception:  # noqa: BLE001, S112 - arbitrary mappings fail this chunk closed
                continue
            for movie_id, asset in items:
                try:
                    valid = _valid_poster_asset(movie_id, asset)
                except Exception:  # noqa: BLE001 - one hostile asset degrades independently
                    valid = False
                if valid:
                    result[movie_id] = f"/api/posters/{movie_id}"
        return MappingProxyType(result)


def _validate_public_binding(
    projection_id: object, projection_digest: object, rag_release_id: object
) -> tuple[str, str, str]:
    try:
        return validate_graph_binding_values(projection_id, projection_digest, rag_release_id)
    except Exception:  # noqa: BLE001 - response construction is a redacted boundary
        raise GraphQueryUnavailableError("graph query is unavailable") from None


def _binding_values(binding: GraphBinding) -> tuple[str, str, str]:
    return _validate_public_binding(
        binding.projection_id, binding.projection_digest, binding.rag_release_id
    )


def _bounded_int(name: str, value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise GraphQueryValidationError(f"{name} is invalid")
    return value


def _search_query(value: object) -> str:
    if type(value) is not str:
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
    if type(value) is not str or not value or len(value) > 1_024:
        raise GraphQueryValidationError("graph cursor is invalid")
    try:
        value.encode("ascii", errors="strict")
    except UnicodeEncodeError:
        raise GraphQueryValidationError("graph cursor is invalid") from None
    return value


def _entity_id(value: object) -> str:
    try:
        return validate_graph_entity_id(value)[0]
    except GraphCursorError:
        raise GraphQueryValidationError("graph entity ID is invalid") from None


def _edge_id(value: object) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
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
    expected_keys = {
        "asset_id",
        "movie_id",
        "derived_object_uri",
        "content_sha256",
        "derived_content_sha256",
        "derived_byte_length",
        "derived_mime_type",
        "quality_status",
        "rights_status",
    }
    if type(movie_id) is not str or not isinstance(value, Mapping):
        return False
    materialized: dict[str, object] = {}
    for index, entry in enumerate(value.items()):
        if index >= len(expected_keys):
            return False
        entry_items = iter(entry)
        try:
            key = next(entry_items)
            item = next(entry_items)
        except StopIteration:
            return False
        try:
            next(entry_items)
        except StopIteration:
            pass
        else:
            return False
        if type(key) is not str or key in materialized:
            return False
        materialized[key] = item
    if set(materialized) != expected_keys:
        return False
    asset_id = materialized["asset_id"]
    asset_movie_id = materialized["movie_id"]
    derived_object_uri = materialized["derived_object_uri"]
    content_digest = materialized["content_sha256"]
    derived_content_digest = materialized["derived_content_sha256"]
    derived_byte_length = materialized["derived_byte_length"]
    derived_mime_type = materialized["derived_mime_type"]
    quality_status = materialized["quality_status"]
    rights_status = materialized["rights_status"]
    if (
        any(
            type(item) is not str
            for item in (
                asset_id,
                asset_movie_id,
                derived_object_uri,
                content_digest,
                derived_content_digest,
                derived_mime_type,
                quality_status,
                rights_status,
            )
        )
        or type(derived_byte_length) is not int
    ):
        return False
    return bool(
        asset_id == f"poster:{movie_id}:v1"
        and asset_movie_id == movie_id
        and derived_object_uri == f"assets/posters/derived/{movie_id}.webp"
        and _SHA256_RE.fullmatch(cast(str, content_digest))
        and _SHA256_RE.fullmatch(cast(str, derived_content_digest))
        and 1 <= cast(int, derived_byte_length) <= _MAX_POSTER_BYTES
        and derived_mime_type == "image/webp"
        and quality_status in {"machine_passed", "manual_approved"}
        and rights_status == "unknown"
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
