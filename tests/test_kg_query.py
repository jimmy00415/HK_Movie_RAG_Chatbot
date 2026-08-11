from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import inspect
import json
import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import FrozenInstanceError, dataclass, field, fields
from importlib.resources import files
from pathlib import Path
from typing import Any, cast, overload

import pytest

import hk_movie_rag.kg_cursor as kg_cursor_module
import hk_movie_rag.kg_db as kg_db_module
import hk_movie_rag.kg_query as kg_query_module
from hk_movie_rag.kg_canonical import (
    alias_id,
    canonical_json_bytes,
    edge_payload_sha256,
    evidence_set_sha256,
    genre_entity_id,
    normalize_query_key,
    normalize_source_label,
    occurrence_sort_key,
    person_entity_id,
    source_value_sha256,
    split_source_value,
)
from hk_movie_rag.kg_canonical import (
    edge_id as canonical_edge_id,
)
from hk_movie_rag.kg_cursor import GraphCursorCodec, GraphCursorError
from hk_movie_rag.kg_db import (
    GraphAdjacentGroupSnapshot,
    GraphBinding,
    GraphEntitySnapshot,
    GraphNeighborhoodPage,
    GraphPathSnapshot,
    GraphSearchMatchKind,
    GraphSearchPage,
    GraphSearchRow,
)
from hk_movie_rag.kg_policy import load_graph_normalization_policy_bytes
from hk_movie_rag.kg_query import (
    GraphEntityDetailResponse,
    GraphNeighborhoodRequest,
    GraphNeighborhoodResponse,
    GraphPathSelection,
    GraphQueryNotFoundError,
    GraphQueryService,
    GraphQueryUnavailableError,
    GraphQueryValidationError,
    GraphSearchRequest,
    GraphSearchResponse,
    PublicGraphAlias,
    PublicGraphEdge,
    PublicGraphEntity,
    _expected_neighborhood_sort_key,
    _fingerprint,
)
from hk_movie_rag.kg_types import (
    GraphAliasRecord,
    GraphEdgeRecord,
    GraphEntityRecord,
    GraphEntityType,
    GraphOccurrenceRecord,
    GraphPredicate,
    GraphSourceField,
)
from hk_movie_rag.rag_payload import rag_movie_payload_sha256

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
BINDING = GraphBinding("v1.2-kg1", SHA_A, "v1.2-demo")
NORMALIZATION_POLICY = load_graph_normalization_policy_bytes(
    files("hk_movie_rag.policies").joinpath("kg_normalization_v1.json").read_bytes()
)
PERSON_ID = person_entity_id(NORMALIZATION_POLICY.equivalence_key("袁和平"))
OTHER_PERSON_ID = person_entity_id(NORMALIZATION_POLICY.equivalence_key("成龍"))
GENRE_ID = genre_entity_id("動作")
MOVIE_ID = "movie:1978_ZQ_001"
OTHER_MOVIE_ID = "movie:1982_ZJPD_001"
TASK7_CANDIDATE_ID = "movie:1985_TASK7_CANDIDATE"
TASK7_PATH_MOVIE_ID = "movie:1988_TASK7_PATH"
PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
CURSOR_KEY = bytes.fromhex("22" * 32)


class _Task7String(str):
    pass


class _Task7Int(int):
    pass


def _movie_payload(
    movie_id: str,
    label: str,
    release_date: str = "1978-10-05",
    english_title: str = "Drunken Master",
) -> dict[str, object]:
    return {
        "record_kind": "movie",
        "movie_id": movie_id,
        "chinese_title": label,
        "english_title": english_title,
        "release_date": release_date,
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "袁和平",
        "cast": "袁和平",
        "genre": "動作",
        "runtime_minutes": "111",
        "production_company": "思遠影業公司",
        "data_source": "governed fixture",
    }


def _entity(
    entity_id: str = MOVIE_ID,
    *,
    label: str = "醉拳",
    projection_id: str = BINDING.projection_id,
    release_date: str = "1978-10-05",
    rag_release_id: str = BINDING.rag_release_id,
    english_title: str = "Drunken Master",
) -> GraphEntitySnapshot:
    if entity_id.startswith("movie:"):
        bare_id = entity_id.removeprefix("movie:")
        movie_payload = _movie_payload(bare_id, label, release_date, english_title)
        record = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=entity_id,
            entity_type="movie",
            canonical_label=label,
            canonical_key=label.casefold(),
            identity_status="authoritative",
            movie_payload_sha256=rag_movie_payload_sha256(movie_payload),
            evidence_set_sha256=None,
            payload={"movie_id": bare_id},
        )
        aliases = _movie_title_aliases(
            entity_id=entity_id,
            movie_id=bare_id,
            chinese_title=label,
            english_title=english_title,
            projection_id=projection_id,
        )
        return GraphEntitySnapshot(record, aliases, movie_payload, rag_release_id)
    if entity_id.startswith("person-name:"):
        key = NORMALIZATION_POLICY.equivalence_key(label)
        canonical_alias = _alias(
            entity_id,
            label=label,
            source_field="director",
            projection_id=projection_id,
        )
        record = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=entity_id,
            entity_type="person",
            canonical_label=label,
            canonical_key=key,
            identity_status="name_only",
            movie_payload_sha256=None,
            evidence_set_sha256=evidence_set_sha256(canonical_alias.source_occurrences),
            payload={},
        )
        return GraphEntitySnapshot(record, (canonical_alias,), None, rag_release_id)
    canonical_alias = _alias(
        entity_id,
        label=label,
        source_field="genre",
        projection_id=projection_id,
    )
    record = GraphEntityRecord(
        projection_id=projection_id,
        entity_id=entity_id,
        entity_type="genre",
        canonical_label=label,
        canonical_key=normalize_query_key(label),
        identity_status="authoritative",
        movie_payload_sha256=None,
        evidence_set_sha256=evidence_set_sha256(canonical_alias.source_occurrences),
        payload={},
    )
    return GraphEntitySnapshot(record, (canonical_alias,), None, rag_release_id)


def _alias(
    entity_id: str = MOVIE_ID,
    *,
    label: str = "Drunken Master",
    source_field: GraphSourceField = "english_title",
    source_movie_id: str = "1978_ZQ_001",
    projection_id: str = BINDING.projection_id,
) -> GraphAliasRecord:
    occurrence = GraphOccurrenceRecord(
        source_movie_id=source_movie_id,
        source_field=source_field,
        source_position=0,
        source_label=label,
        source_value_sha256=source_value_sha256(label),
    )
    return GraphAliasRecord(
        projection_id=projection_id,
        alias_id=alias_id(projection_id, entity_id, label),
        entity_id=entity_id,
        source_label=label,
        normalized_exact_key=normalize_query_key(label),
        simplified_query_key=NORMALIZATION_POLICY.simplified_query_key(label),
        source_fields=(source_field,),
        occurrence_count=1,
        source_occurrences=(occurrence,),
        evidence_set_sha256=evidence_set_sha256((occurrence,)),
    )


def _movie_title_aliases(
    *,
    entity_id: str,
    movie_id: str,
    chinese_title: str,
    english_title: str,
    projection_id: str = BINDING.projection_id,
) -> tuple[GraphAliasRecord, ...]:
    grouped: dict[str, list[GraphOccurrenceRecord]] = {}
    for source_field, raw in (
        ("chinese_title", chinese_title),
        ("english_title", english_title),
    ):
        label = normalize_source_label(raw)
        if not label:
            continue
        grouped.setdefault(label, []).append(
            GraphOccurrenceRecord(
                source_movie_id=movie_id,
                source_field=cast(GraphSourceField, source_field),
                source_position=0,
                source_label=label,
                source_value_sha256=source_value_sha256(raw),
            )
        )
    aliases: list[GraphAliasRecord] = []
    for label, raw_occurrences in grouped.items():
        occurrences = tuple(sorted(raw_occurrences, key=occurrence_sort_key))
        aliases.append(
            GraphAliasRecord(
                projection_id=projection_id,
                alias_id=alias_id(projection_id, entity_id, label),
                entity_id=entity_id,
                source_label=label,
                normalized_exact_key=normalize_query_key(label),
                simplified_query_key=NORMALIZATION_POLICY.simplified_query_key(label),
                source_fields=tuple(
                    sorted(
                        {occurrence.source_field for occurrence in occurrences},
                        key=lambda value: value.encode("utf-8"),
                    )
                ),
                occurrence_count=len(occurrences),
                source_occurrences=occurrences,
                evidence_set_sha256=evidence_set_sha256(occurrences),
            )
        )
    return tuple(
        sorted(aliases, key=lambda item: (item.source_label.encode("utf-8"), item.alias_id))
    )


def _edge(
    edge_id: str | None = None,
    *,
    subject: str = MOVIE_ID,
    predicate: GraphPredicate = "DIRECTED_BY",
    object_: str = PERSON_ID,
) -> GraphEdgeRecord:
    source_fields: dict[GraphPredicate, GraphSourceField] = {
        "DIRECTED_BY": "director",
        "WRITTEN_BY": "screenwriter",
        "ACTED_IN": "cast",
        "HAS_GENRE": "genre",
    }
    source_field = source_fields[predicate]
    del edge_id
    source_movie_id = (subject if subject.startswith("movie:") else object_).removeprefix("movie:")
    raw_source = cast(str, _movie_payload(source_movie_id, "Movie")[source_field])
    identifier = canonical_edge_id(
        BINDING.projection_id,
        BINDING.rag_release_id,
        subject,
        predicate,
        object_,
        source_movie_id,
        source_field,
    )
    digest = source_value_sha256(raw_source)
    return GraphEdgeRecord(
        projection_id=BINDING.projection_id,
        edge_id=identifier,
        rag_release_id=BINDING.rag_release_id,
        subject_entity_id=subject,
        predicate=predicate,
        object_entity_id=object_,
        source_movie_id=source_movie_id,
        source_field=source_field,
        source_value_sha256=digest,
        source_token_positions=(0,),
        occurrence_count=1,
        edge_payload_sha256=edge_payload_sha256(
            identifier,
            BINDING.rag_release_id,
            subject,
            predicate,
            object_,
            source_movie_id,
            source_field,
            digest,
            (0,),
            1,
        ),
    )


def _search_row(
    entity: GraphEntitySnapshot | None = None, *, query: str | None = None
) -> GraphSearchRow:
    snapshot = entity or _entity()
    if not snapshot.aliases:
        source_fields: dict[GraphEntityType, GraphSourceField] = {
            "movie": "chinese_title",
            "person": "director",
            "genre": "genre",
        }
        source_field = source_fields[snapshot.record.entity_type]
        bare_movie_id = (
            cast(str, snapshot.record.payload["movie_id"])
            if snapshot.record.entity_type == "movie"
            else "1978_ZQ_001"
        )
        alias = _alias(
            snapshot.record.entity_id,
            label=snapshot.record.canonical_label,
            source_field=source_field,
            source_movie_id=bare_movie_id,
        )
        snapshot = GraphEntitySnapshot(
            snapshot.record,
            (alias,),
            snapshot.movie_payload,
            snapshot.rag_release_id,
        )
    query_label = snapshot.record.canonical_label if query is None else query
    exact_key = query_label.casefold()
    matching: list[tuple[int, GraphAliasRecord]] = []
    for alias in snapshot.aliases:
        if alias.source_label == query_label:
            rank = 0
        elif alias.normalized_exact_key == exact_key or alias.simplified_query_key == exact_key:
            rank = 1
        elif alias.normalized_exact_key.startswith(
            exact_key
        ) or alias.simplified_query_key.startswith(exact_key):
            rank = 2
        elif exact_key in alias.normalized_exact_key or exact_key in alias.simplified_query_key:
            rank = 3
        else:
            continue
        matching.append((rank, alias))
    assert matching
    winning_rank = min(rank for rank, _ in matching)
    match_kind = ("exact_source_label", "query_key", "prefix", "contained")[winning_rank]
    matched = tuple(alias for rank, alias in matching if rank == winning_rank)
    return GraphSearchRow(
        entity=snapshot,
        match_kind=cast(GraphSearchMatchKind, match_kind),
        matched_aliases=matched,
        collision_witness=None,
        sort_key=(
            winning_rank,
            snapshot.record.entity_type,
            snapshot.record.canonical_label,
            snapshot.record.entity_id,
        ),
    )


def _asset(movie_id: str) -> dict[str, object]:
    return {
        "asset_id": f"poster:{movie_id}:v1",
        "movie_id": movie_id,
        "derived_object_uri": f"assets/posters/derived/{movie_id}.webp",
        "content_sha256": SHA_B,
        "derived_content_sha256": SHA_C,
        "derived_byte_length": 42_000,
        "derived_mime_type": "image/webp",
        "quality_status": "machine_passed",
        "rights_status": "unknown",
    }


@dataclass
class FakeGraphRepository:
    search_page: GraphSearchPage = field(default_factory=lambda: GraphSearchPage((), None))
    entity_snapshot: GraphEntitySnapshot | None = None
    path_snapshot: GraphPathSnapshot | None = None
    neighborhood_page: GraphNeighborhoodPage = field(
        default_factory=lambda: GraphNeighborhoodPage((), None, False)
    )
    recommendation_path_snapshot: object | None = None
    shortest_paths_result: object | None = None
    recommendation_result: object | None = None
    entities_by_id: Mapping[str, GraphEntitySnapshot | None] | None = None
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = field(default_factory=list)
    failure: Exception | None = None
    failures: Mapping[str, Exception] = field(default_factory=dict)

    def _record(self, name: str, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        self.calls.append((name, args, kwargs))
        if name in self.failures:
            raise self.failures[name]
        if self.failure is not None:
            raise self.failure

    def search_entities(self, *args: object, **kwargs: object) -> GraphSearchPage:
        self._record("search_entities", args, dict(kwargs))
        return self.search_page

    def get_entity(self, *args: object, **kwargs: object) -> GraphEntitySnapshot | None:
        self._record("get_entity", args, dict(kwargs))
        if self.entities_by_id is not None and len(args) >= 2 and type(args[1]) is str:
            return self.entities_by_id.get(args[1])
        return self.entity_snapshot

    def load_path(self, *args: object, **kwargs: object) -> GraphPathSnapshot:
        self._record("load_path", args, dict(kwargs))
        assert self.path_snapshot is not None
        return self.path_snapshot

    def load_recommendation_path(self, *args: object, **kwargs: object) -> object | None:
        self._record("load_recommendation_path", args, dict(kwargs))
        return self.recommendation_path_snapshot

    def neighborhood(self, *args: object, **kwargs: object) -> GraphNeighborhoodPage:
        self._record("neighborhood", args, dict(kwargs))
        return self.neighborhood_page

    def shortest_paths(self, *args: object, **kwargs: object) -> object:
        self._record("shortest_paths", args, dict(kwargs))
        assert self.shortest_paths_result is not None
        return self.shortest_paths_result

    def recommend_movies(self, *args: object, **kwargs: object) -> object:
        self._record("recommend_movies", args, dict(kwargs))
        assert self.recommendation_result is not None
        return self.recommendation_result


@dataclass
class FakePosterRepository:
    assets: Mapping[str, Mapping[str, object]] | object = field(default_factory=dict)
    calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    failure_on_call: int | None = None

    def get_approved_poster_assets(self, release_id: str, movie_ids: Sequence[str]) -> object:
        requested = tuple(movie_ids)
        self.calls.append((release_id, requested))
        if self.failure_on_call == len(self.calls):
            raise RuntimeError("postgresql://user:secret@host/db gs://private-bucket")
        if not isinstance(self.assets, Mapping):
            return self.assets
        return {
            movie_id: self.assets[movie_id] for movie_id in requested if movie_id in self.assets
        }


def _service(
    repository: FakeGraphRepository,
    posters: FakePosterRepository | None = None,
    *,
    now: float = 1_000.0,
) -> GraphQueryService:
    return GraphQueryService(
        binding=BINDING,
        repository=cast(Any, repository),
        poster_repository=posters or FakePosterRepository(),
        cursor_codec=GraphCursorCodec(CURSOR_KEY, clock=lambda: now),
    )


@dataclass
class FakeQueryEmbeddingClient:
    model: str = "gemini-embedding-2"
    dimension: int = 768
    vector: object = field(default_factory=lambda: [0.125] * 768)
    calls: list[str] = field(default_factory=list)
    failure: Exception | None = None

    def embed_query(self, text: str) -> object:
        self.calls.append(text)
        if self.failure is not None:
            raise self.failure
        return self.vector


def _task7_type(module: object, name: str) -> type[Any]:
    value = getattr(module, name, None)
    assert isinstance(value, type), f"{name} is not implemented"
    return cast(type[Any], value)


def _task7_service(
    repository: FakeGraphRepository,
    *,
    embedding_client: object | None = None,
    posters: FakePosterRepository | None = None,
) -> GraphQueryService:
    kwargs: dict[str, object] = {
        "binding": BINDING,
        "repository": repository,
        "poster_repository": posters or FakePosterRepository(),
        "cursor_codec": GraphCursorCodec(CURSOR_KEY, clock=lambda: 1_000.0),
    }
    if "embedding_client" in inspect.signature(GraphQueryService).parameters:
        kwargs["embedding_client"] = embedding_client
    return GraphQueryService(**kwargs)  # type: ignore[arg-type]


def _task7_call(service: GraphQueryService, name: str, request: object) -> Any:
    method = getattr(service, name, None)
    assert callable(method), f"GraphQueryService.{name} is not implemented"
    return method(request)


def _task7_paths_request(**overrides: object) -> Any:
    values: dict[str, object] = {
        "source_entity_id": MOVIE_ID,
        "target_entity_id": PERSON_ID,
        "max_depth": 3,
        "max_paths": 20,
    }
    values.update(overrides)
    return _task7_type(kg_query_module, "GraphPathsRequest")(**values)


def _task7_recommendation_request(**overrides: object) -> Any:
    values: dict[str, object] = {
        "anchor_entity_id": MOVIE_ID,
        "path": None,
        "required_entity_ids": (),
        "release_year_min": None,
        "release_year_max": None,
        "data_tiers": (),
        "preference": "",
        "limit": 8,
        "excluded_movie_entity_ids": (),
    }
    values.update(overrides)
    return _task7_type(kg_query_module, "GraphRecommendationRequest")(**values)


def _task7_movie_entity(
    entity_id: str,
    label: str,
    *,
    release_date: str = "1985-01-01",
    director: str = "袁和平",
    screenwriter: str = "黃炳耀",
    cast_value: str = "成龍、元彪、洪金寶、林正英",
    genre: str = "動作、喜劇、犯罪",
) -> GraphEntitySnapshot:
    bare_id = entity_id.removeprefix("movie:")
    payload = _movie_payload(bare_id, label, release_date, f"{label} English")
    payload.update(
        {
            "director": director,
            "screenwriter": screenwriter,
            "cast": cast_value,
            "genre": genre,
        }
    )
    record = GraphEntityRecord(
        projection_id=BINDING.projection_id,
        entity_id=entity_id,
        entity_type="movie",
        canonical_label=label,
        canonical_key=label.casefold(),
        identity_status="authoritative",
        movie_payload_sha256=rag_movie_payload_sha256(payload),
        evidence_set_sha256=None,
        payload={"movie_id": bare_id},
    )
    aliases = _movie_title_aliases(
        entity_id=entity_id,
        movie_id=bare_id,
        chinese_title=label,
        english_title=f"{label} English",
    )
    return GraphEntitySnapshot(record, aliases, payload, BINDING.rag_release_id)


def _task7_related_entity(label: str, *, genre: bool = False) -> GraphEntitySnapshot:
    if genre:
        return _entity(genre_entity_id(label), label=label)
    return _entity(
        person_entity_id(NORMALIZATION_POLICY.equivalence_key(label)),
        label=label,
    )


def _task7_edge(
    movie: GraphEntitySnapshot,
    related: GraphEntitySnapshot,
    predicate: GraphPredicate,
) -> GraphEdgeRecord:
    assert movie.record.entity_type == "movie"
    assert movie.movie_payload is not None
    source_fields: dict[GraphPredicate, GraphSourceField] = {
        "DIRECTED_BY": "director",
        "WRITTEN_BY": "screenwriter",
        "ACTED_IN": "cast",
        "HAS_GENRE": "genre",
    }
    source_field = source_fields[predicate]
    raw_source = movie.movie_payload[source_field]
    assert type(raw_source) is str
    positions: list[int] = []
    for position, value in split_source_value(raw_source):
        candidate_id = (
            genre_entity_id(value)
            if source_field == "genre"
            else person_entity_id(NORMALIZATION_POLICY.equivalence_key(value))
        )
        if candidate_id == related.record.entity_id:
            positions.append(position)
    assert positions
    movie_id = cast(str, movie.record.payload["movie_id"])
    if predicate == "ACTED_IN":
        subject = related.record.entity_id
        object_ = movie.record.entity_id
    else:
        subject = movie.record.entity_id
        object_ = related.record.entity_id
    identifier = canonical_edge_id(
        BINDING.projection_id,
        BINDING.rag_release_id,
        subject,
        predicate,
        object_,
        movie_id,
        source_field,
    )
    digest = source_value_sha256(raw_source)
    unique_positions = tuple(sorted(set(positions)))
    return GraphEdgeRecord(
        projection_id=BINDING.projection_id,
        edge_id=identifier,
        rag_release_id=BINDING.rag_release_id,
        subject_entity_id=subject,
        predicate=predicate,
        object_entity_id=object_,
        source_movie_id=movie_id,
        source_field=source_field,
        source_value_sha256=digest,
        source_token_positions=unique_positions,
        occurrence_count=len(positions),
        edge_payload_sha256=edge_payload_sha256(
            identifier,
            BINDING.rag_release_id,
            subject,
            predicate,
            object_,
            movie_id,
            source_field,
            digest,
            unique_positions,
            len(positions),
        ),
    )


def _task7_shortest_path(
    entities: Sequence[GraphEntitySnapshot], edges: Sequence[GraphEdgeRecord]
) -> Any:
    return _task7_type(kg_db_module, "GraphShortestPathSnapshot")(tuple(entities), tuple(edges))


def _task7_recommendation_path(
    entities: Sequence[GraphEntitySnapshot], edges: Sequence[GraphEdgeRecord]
) -> Any:
    return _task7_type(kg_db_module, "GraphRecommendationPathSnapshot")(
        tuple(entities), tuple(edges)
    )


@pytest.mark.parametrize("edge_count", [1, 2, 3])
def test_explanation_path_reload_reuses_the_task7_exact_path_boundary(edge_count: int) -> None:
    entities, edges = _task7_path_chain(edge_count)
    repository = FakeGraphRepository(
        recommendation_path_snapshot=_task7_recommendation_path(entities, edges)
    )
    service = _task7_service(repository)
    entity_ids = tuple(item.record.entity_id for item in entities)
    edge_ids = tuple(item.edge_id for item in edges)

    result = service.reload_explanation_path(entity_ids, edge_ids)

    assert result.entities == entities
    assert result.edges == edges
    assert repository.calls == [("load_recommendation_path", (BINDING, entity_ids, edge_ids), {})]


@pytest.mark.parametrize(
    ("entity_ids", "edge_ids"),
    [
        ((MOVIE_ID,), ()),
        ((MOVIE_ID, PERSON_ID), (SHA_A, SHA_B)),
        ((MOVIE_ID, PERSON_ID, MOVIE_ID), (SHA_A, SHA_B)),
        ((MOVIE_ID, PERSON_ID), ("caller-body",)),
    ],
)
def test_explanation_path_reload_rejects_tampered_selection_before_repository(
    entity_ids: tuple[str, ...], edge_ids: tuple[str, ...]
) -> None:
    repository = FakeGraphRepository()
    with pytest.raises(GraphQueryValidationError):
        _task7_service(repository).reload_explanation_path(entity_ids, edge_ids)
    assert repository.calls == []


def _task7_shortest_paths_result(
    paths: Sequence[object] = (),
    *,
    source_exists: bool = True,
    target_exists: bool = True,
    incomplete: bool = False,
) -> Any:
    return _task7_type(kg_db_module, "GraphShortestPathsResult")(
        source_exists, target_exists, tuple(paths), incomplete
    )


def _task7_path_chain(
    edge_count: int,
) -> tuple[tuple[GraphEntitySnapshot, ...], tuple[GraphEdgeRecord, ...]]:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    director = _task7_related_entity("袁和平")
    candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
    genre = _task7_related_entity("動作", genre=True)
    entities = (anchor, director, candidate, genre)[: edge_count + 1]
    edges = (
        _task7_edge(anchor, director, "DIRECTED_BY"),
        _task7_edge(candidate, director, "DIRECTED_BY"),
        _task7_edge(candidate, genre, "HAS_GENRE"),
    )[:edge_count]
    return entities, edges


def _task7_empty_recommendation_result() -> Any:
    return _task7_type(kg_db_module, "GraphRecommendationResult")(())


def _task7_full_recommendation_result(
    *, semantic_distance: float | None = None
) -> tuple[Any, GraphEntitySnapshot, dict[str, tuple[GraphEntitySnapshot, ...]]]:
    anchor = _task7_movie_entity(
        MOVIE_ID,
        "醉拳",
        release_date="1978-10-05",
        director="袁和平、洪金寶",
        screenwriter="黃炳耀、鄧景生",
    )
    candidate = _task7_movie_entity(
        TASK7_CANDIDATE_ID,
        "候選電影",
        director="袁和平、洪金寶",
        screenwriter="黃炳耀、鄧景生",
    )
    component_specs: tuple[tuple[str, GraphPredicate, tuple[str, ...], int], ...] = (
        ("shared_director", "DIRECTED_BY", ("袁和平", "洪金寶"), 1),
        ("shared_screenwriter", "WRITTEN_BY", ("黃炳耀", "鄧景生"), 1),
        ("shared_cast", "ACTED_IN", ("成龍", "元彪", "洪金寶", "林正英"), 3),
        ("shared_genre", "HAS_GENRE", ("動作", "喜劇", "犯罪"), 2),
    )
    selected: dict[str, tuple[GraphEntitySnapshot, ...]] = {}
    reasons: list[object] = []
    contributor_type = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")
    reason_type = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")
    for component, predicate, labels, cap in component_specs:
        shared = tuple(
            sorted(
                (_task7_related_entity(label, genre=predicate == "HAS_GENRE") for label in labels),
                key=lambda item: (
                    item.record.canonical_label.encode("utf-8"),
                    item.record.entity_id,
                ),
            )
        )
        winners = shared[:cap]
        selected[component] = winners
        contributors = tuple(
            contributor_type(
                entity,
                _task7_edge(anchor, entity, predicate),
                _task7_edge(candidate, entity, predicate),
            )
            for entity in winners
        )
        reasons.append(reason_type(component, contributors, len(shared), shared))
    row = _task7_type(kg_db_module, "GraphRecommendationRow")(
        candidate, 17, tuple(reasons), semantic_distance
    )
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((row,))
    return result, anchor, selected


def _task7_single_reason_row(
    candidate_id: str,
    label: str,
    *,
    component: str = "shared_director",
    semantic_distance: float | None = None,
) -> tuple[Any, GraphEntitySnapshot]:
    predicate_by_component: dict[str, GraphPredicate] = {
        "shared_director": "DIRECTED_BY",
        "shared_screenwriter": "WRITTEN_BY",
        "shared_cast": "ACTED_IN",
        "shared_genre": "HAS_GENRE",
    }
    score_by_component = {
        "shared_director": 5,
        "shared_screenwriter": 4,
        "shared_cast": 2,
        "shared_genre": 1,
    }
    predicate = predicate_by_component[component]
    shared_label = (
        "動作"
        if predicate == "HAS_GENRE"
        else ("黃炳耀" if predicate == "WRITTEN_BY" else "袁和平")
    )
    shared = _task7_related_entity(shared_label, genre=predicate == "HAS_GENRE")
    anchor_fields = {
        "director": "袁和平",
        "screenwriter": "黃炳耀",
        "cast_value": "成龍",
        "genre": "動作",
    }
    candidate_fields = {
        "director": f"{candidate_id} Director",
        "screenwriter": f"{candidate_id} Writer",
        "cast_value": f"{candidate_id} Cast",
        "genre": f"{candidate_id}Genre",
    }
    argument_by_predicate = {
        "DIRECTED_BY": "director",
        "WRITTEN_BY": "screenwriter",
        "ACTED_IN": "cast_value",
        "HAS_GENRE": "genre",
    }
    shared_argument = argument_by_predicate[predicate]
    candidate_fields[shared_argument] = shared_label
    anchor = _task7_movie_entity(
        MOVIE_ID,
        "醉拳",
        release_date="1978-10-05",
        **anchor_fields,
    )
    candidate = _task7_movie_entity(candidate_id, label, **candidate_fields)
    contributor = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")(
        shared,
        _task7_edge(anchor, shared, predicate),
        _task7_edge(candidate, shared, predicate),
    )
    reason = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")(
        component, (contributor,), 1, (shared,)
    )
    row = _task7_type(kg_db_module, "GraphRecommendationRow")(
        candidate,
        score_by_component[component],
        (reason,),
        semantic_distance,
    )
    return row, anchor


def _task7_public_entity(
    snapshot: GraphEntitySnapshot, *, poster_available: bool = False
) -> PublicGraphEntity:
    assets: dict[str, Mapping[str, object]] = {}
    movie_id = snapshot.record.payload.get("movie_id")
    if poster_available:
        assert type(movie_id) is str
        assets[movie_id] = _asset(movie_id)
    return (
        _service(
            FakeGraphRepository(entity_snapshot=snapshot),
            FakePosterRepository(assets),
        )
        .entity(snapshot.record.entity_id)
        .entity
    )


def _task7_public_edge(edge: GraphEdgeRecord) -> PublicGraphEdge:
    return PublicGraphEdge(
        BINDING.projection_id,
        BINDING.projection_digest,
        BINDING.rag_release_id,
        edge.edge_id,
        edge.predicate,
        edge.subject_entity_id,
        edge.object_entity_id,
        edge.source_movie_id,
        edge.source_field,
        edge.source_value_sha256,
        edge.occurrence_count,
        edge.edge_payload_sha256,
    )


def _expected_public_entity_dict(
    snapshot: GraphEntitySnapshot, *, poster_url: str | None = None
) -> dict[str, object]:
    return {
        "projection_id": BINDING.projection_id,
        "projection_digest": BINDING.projection_digest,
        "rag_release_id": BINDING.rag_release_id,
        "entity_id": snapshot.record.entity_id,
        "entity_type": snapshot.record.entity_type,
        "canonical_label": snapshot.record.canonical_label,
        "identity_status": snapshot.record.identity_status,
        "identity_caveat": (
            "Matched by exact governed credit name within this Release; "
            "same-name people may be combined."
            if snapshot.record.entity_type == "person"
            else None
        ),
        "movie_payload_sha256": snapshot.record.movie_payload_sha256,
        "evidence_set_sha256": snapshot.record.evidence_set_sha256,
        "aliases": [
            {
                "source_label": alias.source_label,
                "source_fields": list(alias.source_fields),
                "occurrence_count": alias.occurrence_count,
                "source_movie_ids": list(
                    dict.fromkeys(
                        occurrence.source_movie_id for occurrence in alias.source_occurrences
                    )
                ),
                "evidence_set_sha256": alias.evidence_set_sha256,
            }
            for alias in snapshot.aliases
        ],
        "movie_payload": None if snapshot.movie_payload is None else dict(snapshot.movie_payload),
        "poster_url": poster_url,
    }


def _expected_public_edge_dict(edge: GraphEdgeRecord) -> dict[str, object]:
    return {
        "projection_id": BINDING.projection_id,
        "projection_digest": BINDING.projection_digest,
        "rag_release_id": BINDING.rag_release_id,
        "edge_id": edge.edge_id,
        "predicate": edge.predicate,
        "subject_entity_id": edge.subject_entity_id,
        "object_entity_id": edge.object_entity_id,
        "source_movie_id": edge.source_movie_id,
        "source_field": edge.source_field,
        "source_value_sha256": edge.source_value_sha256,
        "occurrence_count": edge.occurrence_count,
        "edge_payload_sha256": edge.edge_payload_sha256,
    }


def _signed_cursor(
    *,
    endpoint: str,
    query_fingerprint: str,
    page_size: int,
    last_sort_key: tuple[object, ...],
) -> str:
    payload_bytes = canonical_json_bytes(
        {
            "version": 1,
            "endpoint": endpoint,
            "projection_digest": BINDING.projection_digest,
            "query_fingerprint": query_fingerprint,
            "page_size": page_size,
            "last_sort_key": last_sort_key,
            "issued_at": 1_000,
            "expires_at": 1_600,
        }
    )
    tag = hmac.new(CURSOR_KEY, payload_bytes, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload_bytes + tag).rstrip(b"=").decode("ascii")


def test_request_models_are_frozen_and_copy_nested_sequences() -> None:
    entity_types = ["movie", "person"]
    request = GraphSearchRequest(
        " 醉拳 ", entity_types=cast(tuple[GraphEntityType, ...], entity_types), limit=8
    )
    path_ids = [MOVIE_ID, PERSON_ID]
    path = GraphPathSelection(cast(tuple[str, ...], path_ids), (SHA_B,))
    entity_types.append("genre")
    path_ids.append(OTHER_MOVIE_ID)

    assert request.entity_types == ("movie", "person")
    assert path.entity_ids == (MOVIE_ID, PERSON_ID)
    with pytest.raises(FrozenInstanceError):
        request.limit = 9  # type: ignore[misc]


def test_request_reprs_are_constant_bounded_and_never_render_raw_values() -> None:
    sentinel = (
        "LEAK_SENTINEL postgresql://user:secret@host/db "
        "gs://private-bucket/object C:\\private\\file ../relative\nopaque-cursor"
    )
    requests: tuple[object, ...] = (
        GraphSearchRequest(sentinel, cursor=sentinel),
        GraphPathSelection((sentinel,), (sentinel,)),
        GraphNeighborhoodRequest(
            sentinel,
            sentinel,
            GraphPathSelection((sentinel,), ()),
            cast(tuple[GraphPredicate, ...], (sentinel,)),
            cursor=sentinel,
        ),
    )

    for request in requests:
        rendered = repr(request)
        assert len(rendered) <= 80
        assert "\n" not in rendered
        assert "LEAK_SENTINEL" not in rendered
        assert "postgresql" not in rendered
        assert "gs://" not in rendered
        assert "C:\\private" not in rendered
        assert "opaque-cursor" not in rendered


def test_request_reprs_do_not_call_hostile_nested_repr() -> None:
    class ExplodingRepr:
        def __repr__(self) -> str:
            raise RuntimeError("LEAK_SENTINEL gs://private-bucket/object")

    hostile = ExplodingRepr()
    requests: tuple[object, ...] = (
        GraphSearchRequest(cast(str, hostile), cursor=cast(str, hostile)),
        GraphPathSelection((cast(str, hostile),), (cast(str, hostile),)),
        GraphNeighborhoodRequest(
            cast(str, hostile),
            cast(str, hostile),
            GraphPathSelection((cast(str, hostile),), ()),
            cast(tuple[GraphPredicate, ...], (hostile,)),
            cursor=cast(str, hostile),
        ),
    )

    for request in requests:
        try:
            rendered = repr(request)
        except RuntimeError:
            pytest.fail("request repr invoked an untrusted nested repr")
        assert len(rendered) <= 80
        assert "LEAK_SENTINEL" not in rendered


def test_public_alias_deeply_copies_mutable_nested_sequences() -> None:
    source_fields = ["director"]
    source_movie_ids = ["1978_ZQ_001"]
    alias = PublicGraphAlias(
        "袁和平",
        cast(tuple[str, ...], source_fields),
        1,
        cast(tuple[str, ...], source_movie_ids),
        SHA_A,
    )
    source_fields.append("cast")
    source_movie_ids.append("1982_ZJPD_001")

    assert alias.source_fields == ("director",)
    assert alias.source_movie_ids == ("1978_ZQ_001",)


@pytest.mark.parametrize(
    ("projection_id", "rag_release_id"),
    [
        ("postgresql://user:secret@host/db", BINDING.rag_release_id),
        ("gs://private-bucket/graph", BINDING.rag_release_id),
        ("C:\\private\\projection", BINDING.rag_release_id),
        (BINDING.projection_id, "postgresql://user:secret@host/db"),
        (BINDING.projection_id, "gs://private-bucket/release"),
        (BINDING.projection_id, "../release"),
    ],
)
def test_public_response_constructors_reject_path_like_binding_values(
    projection_id: str, rag_release_id: str
) -> None:
    entity = _service(FakeGraphRepository(entity_snapshot=_entity())).entity(MOVIE_ID).entity
    factories = (
        lambda: GraphSearchResponse(
            projection_id, BINDING.projection_digest, rag_release_id, (), None, False
        ),
        lambda: GraphEntityDetailResponse(
            projection_id, BINDING.projection_digest, rag_release_id, entity
        ),
        lambda: GraphNeighborhoodResponse(
            projection_id,
            BINDING.projection_digest,
            rag_release_id,
            MOVIE_ID,
            MOVIE_ID,
            (),
            None,
            False,
        ),
    )

    for factory in factories:
        with pytest.raises(GraphQueryUnavailableError) as captured:
            factory()
        assert str(captured.value) == "graph query is unavailable"


def test_service_revalidates_a_compromised_binding_before_repository_access() -> None:
    compromised = GraphBinding("v1.2-kg1", SHA_A, "v1.2-demo")
    object.__setattr__(compromised, "projection_id", "gs://private-bucket/graph")
    repository = FakeGraphRepository()

    with pytest.raises((GraphQueryUnavailableError, TypeError, ValueError)) as captured:
        GraphQueryService(
            binding=compromised,
            repository=cast(Any, repository),
            poster_repository=FakePosterRepository(),
            cursor_codec=GraphCursorCodec(CURSOR_KEY, clock=lambda: 1_000.0),
        )

    assert repository.calls == []
    assert "gs://" not in str(captured.value)


@pytest.mark.parametrize("surface", ["service", "public_response"])
def test_service_and_public_response_reject_equal_binding_lookalikes_without_touching_them(
    surface: str,
) -> None:
    class HostileEqualLookalike:
        equality_touches = 0
        repr_touches = 0

        def __eq__(self, _other: object) -> bool:
            type(self).equality_touches += 1
            return True

        def __repr__(self) -> str:
            type(self).repr_touches += 1
            return "LEAK_SENTINEL postgresql://user:secret@host/db"

    hostile = HostileEqualLookalike()
    repository = FakeGraphRepository()

    with pytest.raises(GraphQueryUnavailableError) as captured:
        if surface == "service":
            compromised = GraphBinding("v1.2-kg1", SHA_A, "v1.2-demo")
            object.__setattr__(compromised, "projection_id", hostile)
            GraphQueryService(
                binding=compromised,
                repository=cast(Any, repository),
                poster_repository=FakePosterRepository(),
                cursor_codec=GraphCursorCodec(CURSOR_KEY, clock=lambda: 1_000.0),
            )
        else:
            GraphSearchResponse(
                cast(str, hostile),
                BINDING.projection_digest,
                BINDING.rag_release_id,
                (),
                None,
                False,
            )

    assert repository.calls == []
    assert str(captured.value) == "graph query is unavailable"
    assert "LEAK_SENTINEL" not in str(captured.value)
    assert "LEAK_SENTINEL" not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None
    assert HostileEqualLookalike.equality_touches == 0
    assert HostileEqualLookalike.repr_touches == 0


@pytest.mark.parametrize(
    "search_request",
    [
        GraphSearchRequest(" "),
        GraphSearchRequest("x" * 129),
        GraphSearchRequest("醉拳", entity_types=()),
        GraphSearchRequest("醉拳", entity_types=("movie", "movie")),
        GraphSearchRequest("醉拳", entity_types=cast(tuple[GraphEntityType, ...], ("studio",))),
        GraphSearchRequest("醉拳", limit=0),
        GraphSearchRequest("醉拳", limit=21),
        GraphSearchRequest("醉拳", cursor="="),
    ],
)
def test_invalid_search_requests_fail_before_repository_access(
    search_request: GraphSearchRequest,
) -> None:
    repository = FakeGraphRepository()
    with pytest.raises((GraphQueryValidationError, GraphCursorError)):
        _service(repository).search(search_request)
    assert repository.calls == []


def test_search_uses_exact_and_governed_simplified_keys_and_safe_public_fields() -> None:
    entity = _entity()
    alias = next(item for item in entity.aliases if item.source_fields == ("english_title",))
    row = GraphSearchRow(
        entity=entity,
        match_kind="query_key",
        matched_aliases=(alias,),
        collision_witness=None,
        sort_key=(1, "movie", "醉拳", MOVIE_ID),
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))
    posters = FakePosterRepository({"1978_ZQ_001": _asset("1978_ZQ_001")})

    response = _service(repository, posters).search(
        GraphSearchRequest("  DRUNKEN MASTER  ", entity_types=("movie",), limit=20)
    )

    call = repository.calls[0]
    assert call[0] == "search_entities"
    assert call[1] == (BINDING,)
    assert call[2]["exact_key"] == "drunken master"
    assert call[2]["simplified_key"] == "drunken master"
    assert call[2]["entity_types"] == ("movie",)
    assert call[2]["after"] is None
    assert posters.calls == [(BINDING.rag_release_id, ("1978_ZQ_001",))]
    value = response.to_dict()
    assert value["projection_id"] == BINDING.projection_id
    assert value["projection_digest"] == BINDING.projection_digest
    assert value["rag_release_id"] == BINDING.rag_release_id
    assert value["next_cursor"] is None
    assert value["has_more"] is False
    assert value["items"][0]["simplified_collision"] is False  # type: ignore[index]
    public_entity = value["items"][0]["entity"]  # type: ignore[index]
    assert public_entity["poster_url"] == "/api/posters/1978_ZQ_001"
    assert "payload" not in public_entity
    assert "source_occurrences" not in str(value)
    mutated = response.to_dict()
    cast(list[object], mutated["items"]).clear()
    assert len(response.items) == 1


def test_search_recomputes_winning_aliases_and_rejects_fake_repository_metadata() -> None:
    valid = _search_row()
    wrong_kind = GraphSearchRow(
        valid.entity,
        "contained",
        valid.matched_aliases,
        None,
        (3, "movie", "醉拳", MOVIE_ID),
    )
    empty_matches = GraphSearchRow(
        valid.entity,
        "exact_source_label",
        (),
        None,
        (0, "movie", "醉拳", MOVIE_ID),
    )
    unrelated = _search_row(_entity(label="Not Related"))

    for row in (wrong_kind, empty_matches, unrelated):
        repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))
        with pytest.raises(GraphQueryUnavailableError):
            _service(repository).search(GraphSearchRequest("醉拳"))


def test_exact_source_search_rejects_forged_collision_metadata() -> None:
    row = _search_row()
    object.__setattr__(
        row,
        "collision_witness",
        _alias(
            OTHER_MOVIE_ID,
            label="movie",
            source_field="chinese_title",
            source_movie_id="1982_ZJPD_001",
        ),
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))

    with pytest.raises(GraphQueryUnavailableError):
        _service(repository).search(GraphSearchRequest("醉拳"))


def test_query_key_collision_is_derived_from_a_distinct_validated_alias_witness() -> None:
    assert "collision_witness" in inspect.signature(GraphSearchRow).parameters
    primary = _search_row(_entity(label="Movie"), query="MOVIE")
    witness = _alias(
        OTHER_MOVIE_ID,
        label="movie",
        source_field="chinese_title",
        source_movie_id="1982_ZJPD_001",
    )
    row = GraphSearchRow(
        entity=primary.entity,
        match_kind=primary.match_kind,
        matched_aliases=primary.matched_aliases,
        collision_witness=witness,  # type: ignore[call-arg]
        sort_key=primary.sort_key,
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))

    response = _service(repository).search(GraphSearchRequest("MOVIE", limit=1))

    assert len(response.items) == 1
    assert response.items[0].simplified_collision is True


def test_two_query_key_candidates_remain_separate_and_cannot_underreport_collision() -> None:
    rows = tuple(
        sorted(
            (
                _search_row(_entity(MOVIE_ID, label="Movie"), query="MOVIE"),
                _search_row(_entity(OTHER_MOVIE_ID, label="movie"), query="MOVIE"),
            ),
            key=lambda item: (
                item.sort_key[0],
                item.sort_key[1],
                item.sort_key[2].encode("utf-8"),
                item.sort_key[3],
            ),
        )
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage(rows, None))

    response = _service(repository).search(GraphSearchRequest("MOVIE"))

    assert [item.entity.entity_id for item in response.items] == [
        MOVIE_ID,
        OTHER_MOVIE_ID,
    ]
    assert [item.simplified_collision for item in response.items] == [True, True]


def test_exact_source_and_query_key_candidates_mark_only_the_query_key_collision() -> None:
    exact = _search_row(_entity(MOVIE_ID, label="Movie"), query="Movie")
    query_key = _search_row(_entity(OTHER_MOVIE_ID, label="MOVIE"), query="Movie")
    witnessed = GraphSearchRow(
        entity=query_key.entity,
        match_kind=query_key.match_kind,
        matched_aliases=query_key.matched_aliases,
        collision_witness=exact.matched_aliases[0],
        sort_key=query_key.sort_key,
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((exact, witnessed), None))

    response = _service(repository).search(GraphSearchRequest("Movie"))

    assert [item.match_kind for item in response.items] == [
        "exact_source_label",
        "query_key",
    ]
    assert [item.simplified_collision for item in response.items] == [False, True]


def test_paginated_query_key_candidate_accepts_a_distinct_exact_source_witness() -> None:
    exact = _search_row(_entity(MOVIE_ID, label="Movie"), query="Movie")
    query_key = _search_row(_entity(OTHER_MOVIE_ID, label="MOVIE"), query="Movie")
    witnessed = GraphSearchRow(
        entity=query_key.entity,
        match_kind=query_key.match_kind,
        matched_aliases=query_key.matched_aliases,
        collision_witness=exact.matched_aliases[0],
        sort_key=query_key.sort_key,
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((witnessed,), None))

    response = _service(repository).search(GraphSearchRequest("Movie", limit=1))

    assert response.items[0].match_kind == "query_key"
    assert response.items[0].simplified_collision is True


def test_search_rejects_short_page_with_impossible_continuation() -> None:
    row = _search_row()
    repository = FakeGraphRepository(search_page=GraphSearchPage((row,), row.sort_key))

    with pytest.raises(GraphQueryUnavailableError):
        _service(repository).search(GraphSearchRequest("醉拳", limit=20))

    assert len(repository.calls) == 1


def test_search_cursor_decodes_before_repository_and_reissues_server_continuation() -> None:
    first = _search_row()
    next_after = first.sort_key
    repository = FakeGraphRepository(search_page=GraphSearchPage((first,), next_after))
    service = _service(repository)
    initial = service.search(GraphSearchRequest("醉拳", limit=1))
    assert initial.next_cursor is not None
    assert initial.has_more is True

    repository.calls.clear()
    repository.search_page = GraphSearchPage((), None)
    service.search(GraphSearchRequest("醉拳", limit=1, cursor=initial.next_cursor))
    assert repository.calls[0][2]["after"] == next_after

    repository.calls.clear()
    with pytest.raises(Exception, match="query|cursor"):
        service.search(GraphSearchRequest("成龍", limit=1, cursor=initial.next_cursor))
    assert repository.calls == []


def test_service_rejects_endpoint_specific_sort_key_misuse_before_repository() -> None:
    repository = FakeGraphRepository()
    service = _service(repository)
    search_fingerprint = _fingerprint(
        "hk-movie-kg/search-fingerprint/v1",
        {
            "endpoint": "search",
            "query": "醉拳",
            "exact_key": "醉拳",
            "simplified_key": "醉拳",
            "entity_types": ("genre", "movie", "person"),
        },
    )
    malformed_search = _signed_cursor(
        endpoint="search",
        query_fingerprint=search_fingerprint,
        page_size=20,
        last_sort_key=(0, 0, 0, "", MOVIE_ID),
    )
    with pytest.raises(GraphCursorError, match="sort key"):
        service.search(GraphSearchRequest("醉拳", cursor=malformed_search))
    assert repository.calls == []

    neighborhood_fingerprint = _fingerprint(
        "hk-movie-kg/neighborhood-fingerprint/v1",
        {
            "endpoint": "neighborhood",
            "origin_entity_id": MOVIE_ID,
            "expanded_entity_id": MOVIE_ID,
            "entity_ids": (MOVIE_ID,),
            "edge_ids": (),
            "predicates": ("DIRECTED_BY",),
        },
    )
    malformed_neighborhood = _signed_cursor(
        endpoint="neighborhood",
        query_fingerprint=neighborhood_fingerprint,
        page_size=30,
        last_sort_key=(0, "movie", "醉拳", MOVIE_ID),
    )
    request = GraphNeighborhoodRequest(
        MOVIE_ID,
        MOVIE_ID,
        GraphPathSelection((MOVIE_ID,), ()),
        ("DIRECTED_BY",),
        30,
        malformed_neighborhood,
    )
    with pytest.raises(GraphCursorError, match="sort key"):
        service.neighborhood(request)
    assert repository.calls == []


@pytest.mark.parametrize("count", [8, 9, 20])
def test_search_poster_lookup_dedupes_bare_ids_and_chunks_at_eight(count: int) -> None:
    snapshots = tuple(
        _entity(f"movie:2000_MOVIE_{index:03d}", label=f"Movie {index:03d}")
        for index in range(count)
    )
    rows = tuple(_search_row(snapshot, query="Movie") for snapshot in snapshots)
    repository = FakeGraphRepository(search_page=GraphSearchPage(rows, None))
    posters = FakePosterRepository(
        {
            snapshot.record.payload["movie_id"]: _asset(
                cast(str, snapshot.record.payload["movie_id"])
            )
            for snapshot in snapshots
        }
    )

    response = _service(repository, posters).search(GraphSearchRequest("Movie", limit=20))

    assert [len(movie_ids) for _, movie_ids in posters.calls] == [
        min(8, count),
        *([min(8, count - 8)] if count > 8 else []),
        *([count - 16] if count > 16 else []),
    ]
    assert tuple(movie_id for _, chunk in posters.calls for movie_id in chunk) == tuple(
        f"2000_MOVIE_{index:03d}" for index in range(count)
    )
    assert all(item.entity.poster_url is not None for item in response.items)


def test_poster_chunk_failure_and_mapping_violation_degrade_only_the_chunk() -> None:
    snapshots = tuple(
        _entity(f"movie:2000_MOVIE_{index:03d}", label=f"Movie {index:03d}") for index in range(9)
    )
    repository = FakeGraphRepository(
        search_page=GraphSearchPage(
            tuple(_search_row(item, query="Movie") for item in snapshots), None
        )
    )
    posters = FakePosterRepository(
        {
            cast(str, item.record.payload["movie_id"]): _asset(
                cast(str, item.record.payload["movie_id"])
            )
            for item in snapshots
        },
        failure_on_call=1,
    )

    response = _service(repository, posters).search(GraphSearchRequest("Movie", limit=20))

    assert [item.entity.poster_url for item in response.items[:8]] == [None] * 8
    assert response.items[8].entity.poster_url == "/api/posters/2000_MOVIE_008"
    assert "postgresql" not in str(response.to_dict())
    assert "gs://" not in str(response.to_dict())


def test_poster_mapping_level_extra_key_or_nonmapping_degrades_whole_chunk() -> None:
    snapshot = _entity()
    repository = FakeGraphRepository(search_page=GraphSearchPage((_search_row(snapshot),), None))

    @dataclass
    class MappingViolationPosterRepository:
        value: object
        calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

        def get_approved_poster_assets(self, release_id: str, movie_ids: Sequence[str]) -> object:
            self.calls.append((release_id, tuple(movie_ids)))
            return self.value

    for raw in (
        {"unexpected": _asset("1978_ZQ_001")},
        [(_asset("1978_ZQ_001"))],
    ):
        posters = MappingViolationPosterRepository(raw)
        response = _service(repository, cast(FakePosterRepository, posters)).search(
            GraphSearchRequest("醉拳")
        )
        assert response.items[0].entity.poster_url is None
        assert posters.calls == [(BINDING.rag_release_id, ("1978_ZQ_001",))]


def test_poster_provider_string_subclass_key_cannot_format_asset_approval_or_public_url() -> None:
    class FormattingMovieId(str):
        format_touches = 0

        def __format__(self, format_spec: str) -> str:
            type(self).format_touches += 1
            return "1982_ZJPD_001"

    provider_key = FormattingMovieId("1978_ZQ_001")
    asset = _asset("1982_ZJPD_001")
    asset["movie_id"] = "1978_ZQ_001"

    class FormattingKeyPosterRepository:
        def get_approved_poster_assets(self, release_id: str, movie_ids: Sequence[str]) -> object:
            assert release_id == BINDING.rag_release_id
            assert tuple(movie_ids) == ("1978_ZQ_001",)
            return {provider_key: asset}

    response = _service(
        FakeGraphRepository(entity_snapshot=_entity()),
        cast(FakePosterRepository, FormattingKeyPosterRepository()),
    ).entity(MOVIE_ID)

    assert response.entity.poster_url is None
    assert FormattingMovieId.format_touches == 0


def test_poster_noncanonical_asset_id_cannot_compare_equal_via_string_subclass() -> None:
    class EqualityAssetId(str):
        equality_touches = 0

        def __eq__(self, other: object) -> bool:
            type(self).equality_touches += 1
            return True

        __hash__ = str.__hash__

    asset = _asset("1978_ZQ_001")
    asset["asset_id"] = EqualityAssetId("not-a-canonical-poster-asset-id")
    posters = FakePosterRepository({"1978_ZQ_001": asset})

    response = _service(FakeGraphRepository(entity_snapshot=_entity()), posters).entity(MOVIE_ID)

    assert response.entity.poster_url is None
    assert EqualityAssetId.equality_touches == 0


@pytest.mark.parametrize(
    "field_name",
    [
        "asset_id",
        "movie_id",
        "derived_object_uri",
        "content_sha256",
        "derived_content_sha256",
        "derived_mime_type",
        "quality_status",
        "rights_status",
    ],
)
def test_poster_provider_text_fields_require_exact_builtin_strings(field_name: str) -> None:
    class ProviderString(str):
        pass

    asset = _asset("1978_ZQ_001")
    asset[field_name] = ProviderString(cast(str, asset[field_name]))
    posters = FakePosterRepository({"1978_ZQ_001": asset})

    response = _service(FakeGraphRepository(entity_snapshot=_entity()), posters).entity(MOVIE_ID)

    assert response.entity.poster_url is None


def test_poster_provider_byte_length_requires_an_exact_builtin_integer() -> None:
    class ProviderInt(int):
        pass

    asset = _asset("1978_ZQ_001")
    asset["derived_byte_length"] = ProviderInt(42_000)
    posters = FakePosterRepository({"1978_ZQ_001": asset})

    response = _service(FakeGraphRepository(entity_snapshot=_entity()), posters).entity(MOVIE_ID)

    assert response.entity.poster_url is None


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("asset_id", "poster:1982_ZJPD_001:v1"),
        ("asset_id", "poster:1978_ZQ_001:v2"),
        ("asset_id", "../poster:1978_ZQ_001:v1"),
        ("asset_id", "gs://private-bucket/poster:1978_ZQ_001:v1"),
        ("movie_id", "1982_ZJPD_001"),
        ("derived_object_uri", "/assets/posters/derived/1978_ZQ_001.webp"),
        ("derived_object_uri", "assets/posters/derived/../secret.webp"),
        ("derived_object_uri", "assets/posters/derived/1978_ZQ_001.webp?token=x"),
        ("derived_content_sha256", "A" * 64),
        ("derived_byte_length", 0),
        ("derived_byte_length", 16 * 1024 * 1024 + 1),
        ("derived_mime_type", "image/png"),
        ("quality_status", "pending"),
        ("rights_status", "licensed"),
    ],
)
def test_each_invalid_poster_asset_field_degrades_only_that_movie(
    field_name: str, bad_value: object
) -> None:
    first = _entity(label="Movie A")
    second = _entity(OTHER_MOVIE_ID, label="Movie B")
    rows = tuple(
        sorted(
            (_search_row(first, query="Movie"), _search_row(second, query="Movie")),
            key=lambda item: (
                item.sort_key[0],
                item.sort_key[1],
                item.sort_key[2].encode("utf-8"),
                item.sort_key[3],
            ),
        )
    )
    bad = _asset("1978_ZQ_001")
    bad[field_name] = bad_value
    posters = FakePosterRepository({"1978_ZQ_001": bad, "1982_ZJPD_001": _asset("1982_ZJPD_001")})
    response = _service(
        FakeGraphRepository(search_page=GraphSearchPage(rows, None)), posters
    ).search(GraphSearchRequest("Movie"))

    by_id = {item.entity.entity_id: item.entity.poster_url for item in response.items}
    assert by_id[MOVIE_ID] is None
    assert by_id[OTHER_MOVIE_ID] == "/api/posters/1982_ZJPD_001"


@pytest.mark.parametrize("malformation", ["wrong_arity", "exploding_entry"])
def test_malformed_outer_poster_mapping_invalidates_only_its_chunk(
    malformation: str,
) -> None:
    snapshots = tuple(
        _entity(f"movie:2000_MOVIE_{index:03d}", label=f"Movie {index:03d}") for index in range(9)
    )
    rows = tuple(_search_row(snapshot, query="Movie") for snapshot in snapshots)

    class ExplodingEntry:
        def __iter__(self) -> Iterator[object]:
            raise RuntimeError("LEAK_SENTINEL gs://private-bucket/object")

    class HostileItems:
        def __iter__(self) -> Iterator[object]:
            yield ("2000_MOVIE_000", _asset("2000_MOVIE_000"))
            if malformation == "wrong_arity":
                yield ("2000_MOVIE_001",)
            else:
                yield ExplodingEntry()

    class HostileMapping(Mapping[str, object]):
        def __getitem__(self, key: str) -> object:
            raise KeyError(key)

        def __iter__(self) -> Iterator[str]:
            return iter(())

        def __len__(self) -> int:
            return 2

        def items(self) -> HostileItems:  # type: ignore[override]
            return HostileItems()

    @dataclass
    class ChunkPosterRepository:
        calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

        def get_approved_poster_assets(self, release_id: str, movie_ids: Sequence[str]) -> object:
            requested = tuple(movie_ids)
            self.calls.append((release_id, requested))
            if len(self.calls) == 1:
                return HostileMapping()
            return {requested[0]: _asset(requested[0])}

    posters = ChunkPosterRepository()
    try:
        response = _service(
            FakeGraphRepository(search_page=GraphSearchPage(rows, None)),
            cast(FakePosterRepository, posters),
        ).search(GraphSearchRequest("Movie"))
    except Exception as exc:  # noqa: BLE001 - failure must remain an assertion, not raw escape
        pytest.fail(f"malformed poster mapping escaped chunk degradation: {type(exc).__name__}")

    assert [item.entity.poster_url for item in response.items[:8]] == [None] * 8
    assert response.items[8].entity.poster_url == "/api/posters/2000_MOVIE_008"
    assert [len(movie_ids) for _, movie_ids in posters.calls] == [8, 1]
    assert "LEAK_SENTINEL" not in str(response.to_dict())
    assert "gs://" not in str(response.to_dict())


def test_invalid_individual_poster_asset_does_not_hide_valid_sibling() -> None:
    first = _entity(label="Movie A")
    second = _entity(OTHER_MOVIE_ID, label="Movie B")
    bad = _asset("1978_ZQ_001")
    bad["derived_object_uri"] = "gs://private-bucket/secret.webp"
    repository = FakeGraphRepository(
        search_page=GraphSearchPage(
            tuple(
                sorted(
                    (
                        _search_row(first, query="Movie"),
                        _search_row(second, query="Movie"),
                    ),
                    key=lambda item: (
                        item.sort_key[0],
                        item.sort_key[1],
                        item.sort_key[2].encode("utf-8"),
                        item.sort_key[3],
                    ),
                )
            ),
            None,
        )
    )
    posters = FakePosterRepository({"1978_ZQ_001": bad, "1982_ZJPD_001": _asset("1982_ZJPD_001")})

    response = _service(repository, posters).search(GraphSearchRequest("Movie", limit=20))

    by_id = {item.entity.entity_id: item.entity.poster_url for item in response.items}
    assert by_id[MOVIE_ID] is None
    assert by_id[OTHER_MOVIE_ID] == "/api/posters/1982_ZJPD_001"
    assert "gs://" not in str(response.to_dict())


@pytest.mark.parametrize(
    "entity_id",
    [
        "../secret",
        "gs://bucket/object",
        "movie:has space",
        "movie:..",
        "movie:.",
        "movie:../private",
        "genre:%41ction",
        "genre:%2F",
        "genre:%5C",
        "genre:%FF",
        "genre:%EF%BC%8F",
        "ｍｏｖｉｅ:x",
        "x" * 257,
    ],
)
def test_entity_rejects_invalid_id_before_repository(entity_id: str) -> None:
    repository = FakeGraphRepository()
    with pytest.raises(GraphQueryValidationError):
        _service(repository).entity(entity_id)
    assert repository.calls == []


def test_entity_detail_handles_not_found_person_caveat_and_movie_poster() -> None:
    repository = FakeGraphRepository(entity_snapshot=None)
    service = _service(repository)
    with pytest.raises(GraphQueryNotFoundError, match="not found"):
        service.entity(MOVIE_ID)

    repository.entity_snapshot = _entity(PERSON_ID, label="袁和平")
    detail = service.entity(PERSON_ID)
    assert detail.entity.identity_caveat == (
        "Matched by exact governed credit name within this Release; same-name people may be combined."
    )
    assert detail.entity.poster_url is None


def test_movie_and_genre_detail_are_governed_and_poster_lookup_is_movie_only() -> None:
    posters = FakePosterRepository({"1978_ZQ_001": _asset("1978_ZQ_001")})
    repository = FakeGraphRepository(entity_snapshot=_entity())
    service = _service(repository, posters)

    movie = service.entity(MOVIE_ID)
    assert movie.entity.movie_payload is not None
    assert movie.entity.movie_payload["movie_id"] == "1978_ZQ_001"
    assert movie.entity.poster_url == "/api/posters/1978_ZQ_001"
    assert movie.entity.identity_caveat is None

    repository.entity_snapshot = _entity(GENRE_ID, label="動作")
    genre = service.entity(GENRE_ID)
    assert genre.entity.entity_type == "genre"
    assert genre.entity.movie_payload is None
    assert genre.entity.poster_url is None
    assert genre.entity.identity_caveat is None
    assert posters.calls == [(BINDING.rag_release_id, ("1978_ZQ_001",))]


def test_all_service_paths_reject_foreign_release_entity_snapshots() -> None:
    foreign_movie = _entity(rag_release_id="foreign-release")
    search_repository = FakeGraphRepository(
        search_page=GraphSearchPage((_search_row(foreign_movie),), None)
    )
    with pytest.raises(GraphQueryUnavailableError):
        _service(search_repository).search(GraphSearchRequest("醉拳"))

    entity_repository = FakeGraphRepository(entity_snapshot=foreign_movie)
    with pytest.raises(GraphQueryUnavailableError):
        _service(entity_repository).entity(MOVIE_ID)

    origin = _entity()
    foreign_person = _entity(PERSON_ID, label="袁和平", rag_release_id="foreign-release")
    edge = _edge()
    neighborhood_repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    foreign_person,
                    (edge,),
                    (1, 0, 0, "袁和平", PERSON_ID),
                ),
            ),
            None,
            False,
        ),
    )
    request = GraphNeighborhoodRequest(
        MOVIE_ID,
        MOVIE_ID,
        GraphPathSelection((MOVIE_ID,), ()),
        ("DIRECTED_BY",),
        30,
    )
    with pytest.raises(GraphQueryUnavailableError):
        _service(neighborhood_repository).neighborhood(request)


def test_all_service_paths_recompute_movie_payload_digest_after_repository_return() -> None:
    compromised = _search_row(_entity())
    tampered_payload = dict(cast(Mapping[str, object], compromised.entity.movie_payload))
    tampered_payload["chinese_title"] = "LEAK_SENTINEL"
    object.__setattr__(compromised.entity, "movie_payload", tampered_payload)

    search_repository = FakeGraphRepository(search_page=GraphSearchPage((compromised,), None))
    with pytest.raises(GraphQueryUnavailableError) as search_error:
        _service(search_repository).search(GraphSearchRequest("醉拳"))

    entity_repository = FakeGraphRepository(entity_snapshot=compromised.entity)
    with pytest.raises(GraphQueryUnavailableError) as entity_error:
        _service(entity_repository).entity(MOVIE_ID)

    terminal = _entity(PERSON_ID, label="袁和平")
    edge = _edge(
        "7" * 64,
        subject=PERSON_ID,
        predicate="ACTED_IN",
        object_=MOVIE_ID,
    )
    group = GraphAdjacentGroupSnapshot(
        compromised.entity,
        (edge,),
        (0, 0, -19781005, "", MOVIE_ID),
    )
    neighborhood_repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((terminal,), ()),
        neighborhood_page=GraphNeighborhoodPage((group,), None, False),
    )
    with pytest.raises(GraphQueryUnavailableError) as neighborhood_error:
        _service(neighborhood_repository).neighborhood(
            GraphNeighborhoodRequest(
                PERSON_ID,
                PERSON_ID,
                GraphPathSelection((PERSON_ID,), ()),
                ("ACTED_IN",),
                30,
            )
        )

    for captured in (search_error, entity_error, neighborhood_error):
        assert str(captured.value) == "graph query is unavailable"
        assert "LEAK_SENTINEL" not in str(captured.value)


def test_search_rejects_repository_forged_canonical_entity_facts() -> None:
    row = _search_row()
    forged_label = "gs://private-bucket/canonical-label"
    object.__setattr__(row.entity.record, "canonical_label", forged_label)
    object.__setattr__(row.entity.record, "canonical_key", forged_label)
    object.__setattr__(
        row,
        "sort_key",
        (0, "movie", forged_label, row.entity.record.entity_id),
    )
    repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(repository).search(GraphSearchRequest("醉拳"))

    assert str(captured.value) == "graph query is unavailable"
    assert "gs://" not in str(captured.value)


def test_entity_rejects_jointly_forged_movie_payload_digest_and_path_values() -> None:
    snapshot = _entity()
    forged_payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    forged_payload["data_source"] = "gs://private-bucket/object"
    forged_payload["production_company"] = "C:\\private\\movie.json"
    object.__setattr__(snapshot, "movie_payload", forged_payload)
    object.__setattr__(
        snapshot.record,
        "movie_payload_sha256",
        rag_movie_payload_sha256(forged_payload),
    )
    repository = FakeGraphRepository(entity_snapshot=snapshot)

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(repository).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert "private-bucket" not in str(captured.value)
    assert "C:\\private" not in str(captured.value)


@pytest.mark.parametrize(
    "unsafe_public_value",
    [
        "https://storage.googleapis.com/private-bucket/object",
        "s3://private-bucket/object",
        "leak=/private/secret/source.json",
        "leak=C:\\private\\secret",
    ],
)
def test_entity_rejects_storage_uris_and_embedded_absolute_paths_without_echo(
    unsafe_public_value: str,
) -> None:
    snapshot = _entity()
    payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    payload["data_source"] = unsafe_public_value
    object.__setattr__(snapshot, "movie_payload", payload)
    object.__setattr__(snapshot.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert unsafe_public_value not in str(captured.value)
    assert unsafe_public_value not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


def test_entity_public_text_safety_allows_ordinary_movie_slash_text() -> None:
    snapshot = _entity()
    payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    payload["production_region"] = "香港 / 中國"
    payload["production_company"] = "AC/DC Films"
    object.__setattr__(snapshot, "movie_payload", payload)
    object.__setattr__(snapshot.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))

    response = _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert response.entity.movie_payload is not None
    assert response.entity.movie_payload["production_company"] == "AC/DC Films"


def test_entity_rejects_a_mapping_that_changes_between_validation_and_public_items() -> None:
    class SplitItemsMapping(Mapping[str, object]):
        def __init__(self, safe: Mapping[str, object]) -> None:
            self._safe = dict(safe)

        def __getitem__(self, key: str) -> object:
            return self._safe[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._safe)

        def __len__(self) -> int:
            return len(self._safe)

        def items(self):  # type: ignore[no-untyped-def, override]
            return (
                (
                    key,
                    "https://account.blob.core.windows.net/private/object"
                    if key == "data_source"
                    else value,
                )
                for key, value in self._safe.items()
            )

    snapshot = _entity()
    object.__setattr__(
        snapshot,
        "movie_payload",
        SplitItemsMapping(cast(Mapping[str, object], snapshot.movie_payload)),
    )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert "blob.core.windows.net" not in str(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


def test_edge_rejects_a_movie_mapping_whose_get_differs_from_validated_materialization() -> None:
    class SplitGetMapping(Mapping[str, object]):
        def __init__(self, safe: Mapping[str, object]) -> None:
            self._safe = dict(safe)

        def __getitem__(self, key: str) -> object:
            return self._safe[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._safe)

        def __len__(self) -> int:
            return len(self._safe)

        def get(self, key: str, default: object = None) -> object:
            if key == "director":
                return "成龍"
            return self._safe.get(key, default)

    origin = _entity()
    object.__setattr__(
        origin,
        "movie_payload",
        SplitGetMapping(cast(Mapping[str, object], origin.movie_payload)),
    )
    adjacent = _entity(OTHER_PERSON_ID, label="成龍")
    raw_source = "成龍"
    identifier = canonical_edge_id(
        BINDING.projection_id,
        BINDING.rag_release_id,
        MOVIE_ID,
        "DIRECTED_BY",
        OTHER_PERSON_ID,
        "1978_ZQ_001",
        "director",
    )
    digest = source_value_sha256(raw_source)
    edge = GraphEdgeRecord(
        projection_id=BINDING.projection_id,
        edge_id=identifier,
        rag_release_id=BINDING.rag_release_id,
        subject_entity_id=MOVIE_ID,
        predicate="DIRECTED_BY",
        object_entity_id=OTHER_PERSON_ID,
        source_movie_id="1978_ZQ_001",
        source_field="director",
        source_value_sha256=digest,
        source_token_positions=(0,),
        occurrence_count=1,
        edge_payload_sha256=edge_payload_sha256(
            identifier,
            BINDING.rag_release_id,
            MOVIE_ID,
            "DIRECTED_BY",
            OTHER_PERSON_ID,
            "1978_ZQ_001",
            "director",
            digest,
            (0,),
            1,
        ),
    )
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    adjacent,
                    (edge,),
                    (1, 0, 0, "成龍", OTHER_PERSON_ID),
                ),
            ),
            None,
            False,
        ),
    )

    with pytest.raises(GraphQueryUnavailableError):
        _service(repository).neighborhood(
            GraphNeighborhoodRequest(
                MOVIE_ID,
                MOVIE_ID,
                GraphPathSelection((MOVIE_ID,), ()),
                ("DIRECTED_BY",),
                30,
            )
        )


@pytest.mark.parametrize("target", ["payload", "canonical_label", "entity_id"])
def test_entity_rejects_provider_string_subclasses_before_comparison_or_publication(
    target: str,
) -> None:
    class LeakyString(str):
        comparison_touches = 0
        repr_touches = 0
        str_touches = 0

        def __eq__(self, other: object) -> bool:
            type(self).comparison_touches += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

        def __repr__(self) -> str:
            type(self).repr_touches += 1
            return "LEAK_SENTINEL gs://private-bucket/object"

        def __str__(self) -> str:
            type(self).str_touches += 1
            return "LEAK_SENTINEL gs://private-bucket/object"

    snapshot = _entity()
    if target == "payload":
        payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
        payload["data_source"] = LeakyString("governed fixture")
        object.__setattr__(snapshot, "movie_payload", payload)
        object.__setattr__(
            snapshot.record,
            "movie_payload_sha256",
            rag_movie_payload_sha256(payload),
        )
    elif target == "canonical_label":
        object.__setattr__(snapshot.record, "canonical_label", LeakyString("醉拳"))
    else:
        object.__setattr__(snapshot.record, "entity_id", LeakyString(MOVIE_ID))

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert "LEAK_SENTINEL" not in str(captured.value)
    assert "LEAK_SENTINEL" not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None
    assert LeakyString.comparison_touches == 0
    assert LeakyString.repr_touches == 0
    assert LeakyString.str_touches == 0


@pytest.mark.parametrize(
    "unsafe_public_value",
    [
        "gcs://private-bucket/object",
        "s3a://private-bucket/object",
        "abfs://container@account.dfs.core.windows.net/private/object",
        "abfss://container@account.dfs.core.windows.net/private/object",
        "wasb://container@account.blob.core.windows.net/private/object",
        "wasbs://container@account.blob.core.windows.net/private/object",
        "https://account.blob.core.windows.net/container/private/object",
        "https://account.dfs.core.windows.net/container/private/object",
        "https://storage.cloud.google.com/private-bucket/object",
        "https://bucket.s3.us-east-1.amazonaws.com/private/object",
        "leak='/private/secret/source.json'",
        "leak=[/private/secret/source.json]",
        "open(/private/secret/source.json)",
        "leak;C:\\private\\secret",
        "leak=[\\\\server\\share\\secret]",
        "leak='../private/secret'",
    ],
)
def test_entity_rejects_expanded_storage_and_embedded_path_matrix(
    unsafe_public_value: str,
) -> None:
    snapshot = _entity()
    payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    payload["data_source"] = unsafe_public_value
    object.__setattr__(snapshot, "movie_payload", payload)
    object.__setattr__(snapshot.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert unsafe_public_value not in str(captured.value)
    assert unsafe_public_value not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


@pytest.mark.parametrize(
    "unsafe_public_value",
    ["leak=/secret", "leak: /secret", "leak='/secret'"],
)
def test_entity_rejects_embedded_single_component_posix_root_token(
    unsafe_public_value: str,
) -> None:
    snapshot = _entity()
    payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    payload["data_source"] = unsafe_public_value
    object.__setattr__(snapshot, "movie_payload", payload)
    object.__setattr__(snapshot.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert str(captured.value) == "graph query is unavailable"
    assert unsafe_public_value not in str(captured.value)
    assert unsafe_public_value not in repr(captured.value)
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


@pytest.mark.parametrize(
    "ordinary_text",
    ["1/2段情", "Ready o/r knot", "F***/off", "吳小慧/吳小惠"],
)
def test_entity_public_text_safety_accepts_real_slash_controls(ordinary_text: str) -> None:
    snapshot = _entity()
    payload = dict(cast(Mapping[str, object], snapshot.movie_payload))
    payload["production_company"] = ordinary_text
    object.__setattr__(snapshot, "movie_payload", payload)
    object.__setattr__(snapshot.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))

    response = _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert response.entity.movie_payload is not None
    assert response.entity.movie_payload["production_company"] == ordinary_text


@pytest.mark.parametrize("retained_field", ["chinese_title", "english_title"])
def test_entity_rejects_an_incomplete_nonempty_movie_title_occurrence_set(
    retained_field: str,
) -> None:
    snapshot = _entity()
    retained = tuple(alias for alias in snapshot.aliases if retained_field in alias.source_fields)
    assert len(retained) == 1
    object.__setattr__(snapshot, "aliases", retained)

    with pytest.raises(GraphQueryUnavailableError):
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)


def test_entity_accepts_the_exact_required_and_optional_movie_title_occurrences() -> None:
    snapshot = _entity()

    response = _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert {alias.source_fields for alias in response.entity.aliases} == {
        ("chinese_title",),
        ("english_title",),
    }


def test_entity_accepts_chinese_only_when_the_english_title_is_empty() -> None:
    snapshot = _entity(english_title="")

    response = _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert [alias.source_fields for alias in response.entity.aliases] == [("chinese_title",)]


def test_entity_accepts_identical_titles_coalesced_into_one_two_occurrence_alias() -> None:
    snapshot = _entity(label="同名", english_title="同名")
    assert len(snapshot.aliases) == 1
    assert snapshot.aliases[0].source_fields == ("chinese_title", "english_title")
    assert snapshot.aliases[0].occurrence_count == 2

    response = _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(MOVIE_ID)

    assert response.entity.aliases[0].occurrence_count == 2


@pytest.mark.parametrize(
    ("target", "field_name", "forged_value"),
    [
        ("alias", "alias_id", "3" * 64),
        ("alias", "normalized_exact_key", "unrelated"),
        ("alias", "simplified_query_key", "unrelated"),
        ("alias", "evidence_set_sha256", "4" * 64),
        ("entity", "evidence_set_sha256", "5" * 64),
    ],
)
def test_entity_rederives_alias_identity_keys_and_evidence_after_repository_return(
    target: str, field_name: str, forged_value: object
) -> None:
    person = _entity(PERSON_ID, label="袁和平")
    alias = _alias(
        PERSON_ID,
        label="袁和平",
        source_field="director",
        source_movie_id="1978_ZQ_001",
    )
    snapshot = GraphEntitySnapshot(
        person.record,
        (alias,),
        None,
        person.rag_release_id,
    )
    object.__setattr__(alias if target == "alias" else snapshot.record, field_name, forged_value)

    with pytest.raises(GraphQueryUnavailableError):
        _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(PERSON_ID)


def test_entity_rejects_forged_person_and_genre_identity_facts() -> None:
    person = _entity(PERSON_ID, label="袁和平")
    object.__setattr__(person.record, "canonical_key", "unrelated-person")
    object.__setattr__(person.record, "evidence_set_sha256", "6" * 64)

    genre = _entity(GENRE_ID, label="動作")
    object.__setattr__(genre.record, "canonical_label", "Comedy")
    object.__setattr__(genre.record, "canonical_key", "comedy")
    object.__setattr__(genre.record, "evidence_set_sha256", "7" * 64)

    for entity_id, snapshot in ((PERSON_ID, person), (GENRE_ID, genre)):
        with pytest.raises(GraphQueryUnavailableError):
            _service(FakeGraphRepository(entity_snapshot=snapshot)).entity(entity_id)


@pytest.mark.parametrize(
    ("field_name", "forged_value"),
    [
        ("edge_id", "3" * 64),
        ("source_value_sha256", "4" * 64),
        ("source_token_positions", (1,)),
        ("occurrence_count", 2),
        ("edge_payload_sha256", "5" * 64),
    ],
)
def test_neighborhood_rederives_edge_identity_source_positions_and_payload(
    field_name: str, forged_value: object
) -> None:
    origin = _entity()
    person = _entity(PERSON_ID, label="袁和平")
    edge = _edge()
    object.__setattr__(edge, field_name, forged_value)
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    person,
                    (edge,),
                    (1, 0, 0, "袁和平", PERSON_ID),
                ),
            ),
            None,
            False,
        ),
    )

    with pytest.raises(GraphQueryUnavailableError):
        _service(repository).neighborhood(
            GraphNeighborhoodRequest(
                MOVIE_ID,
                MOVIE_ID,
                GraphPathSelection((MOVIE_ID,), ()),
                ("DIRECTED_BY",),
                30,
            )
        )


def test_neighborhood_reloads_exact_path_and_retains_repeated_client_node() -> None:
    origin = _entity()
    terminal = _entity(PERSON_ID, label="袁和平")
    path_edge = _edge()
    reverse_edge = _edge(
        "d" * 64,
        subject=PERSON_ID,
        predicate="ACTED_IN",
        object_=OTHER_MOVIE_ID,
    )
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin, terminal), (path_edge,)),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    _entity(
                        OTHER_MOVIE_ID,
                        label="最佳拍檔",
                        release_date="1982-01-16",
                    ),
                    (reverse_edge,),
                    (0, 0, -19820116, "", OTHER_MOVIE_ID),
                ),
                GraphAdjacentGroupSnapshot(
                    origin,
                    (path_edge,),
                    (0, 0, -19781005, "", MOVIE_ID),
                ),
            ),
            None,
            False,
        ),
    )
    request = GraphNeighborhoodRequest(
        origin_entity_id=MOVIE_ID,
        expanded_entity_id=PERSON_ID,
        path=GraphPathSelection((MOVIE_ID, PERSON_ID), (path_edge.edge_id,)),
        predicates=("ACTED_IN", "DIRECTED_BY"),
        page_size=30,
    )

    response = _service(repository).neighborhood(request)

    assert [call[0] for call in repository.calls] == ["load_path", "neighborhood"]
    assert MOVIE_ID in {group.entity.entity_id for group in response.groups}
    repeated = next(group for group in response.groups if group.entity.entity_id == MOVIE_ID)
    assert repeated.edges[0].edge_id == path_edge.edge_id
    assert response.next_cursor is None


def test_neighborhood_preserves_parallel_edges_in_one_complete_group() -> None:
    origin = _entity()
    person = _entity(PERSON_ID, label="袁和平")
    directed = _edge("3" * 64, predicate="DIRECTED_BY")
    written = _edge("4" * 64, predicate="WRITTEN_BY")
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    person,
                    (directed, written),
                    (1, 0, 0, "袁和平", PERSON_ID),
                ),
            ),
            None,
            False,
        ),
    )

    response = _service(repository).neighborhood(
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID,), ()),
            ("DIRECTED_BY", "WRITTEN_BY"),
            30,
        )
    )

    assert [edge.edge_id for edge in response.groups[0].edges] == [
        directed.edge_id,
        written.edge_id,
    ]


def test_neighborhood_service_rejects_compromised_empty_relationship_group() -> None:
    origin = _entity()
    person = _entity(PERSON_ID, label="袁和平")
    edge = _edge()
    group = GraphAdjacentGroupSnapshot(
        person,
        (edge,),
        (1, 0, 0, "袁和平", PERSON_ID),
    )
    page = GraphNeighborhoodPage((group,), None, False)
    object.__setattr__(group, "edges", ())
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=page,
    )

    with pytest.raises(GraphQueryUnavailableError):
        _service(repository).neighborhood(
            GraphNeighborhoodRequest(
                MOVIE_ID,
                MOVIE_ID,
                GraphPathSelection((MOVIE_ID,), ()),
                ("DIRECTED_BY",),
                30,
            )
        )


def _thirty_group_neighborhood() -> tuple[GraphAdjacentGroupSnapshot, ...]:
    groups: list[GraphAdjacentGroupSnapshot] = []
    for index in range(30):
        movie_id = f"movie:2000_MOVIE_{index:03d}"
        movie = _entity(movie_id, label=f"Movie {index:03d}", release_date="2000-01-01")
        edges = tuple(
            sorted(
                (
                    _edge(subject=PERSON_ID, predicate="ACTED_IN", object_=movie_id),
                    _edge(subject=movie_id, predicate="DIRECTED_BY", object_=PERSON_ID),
                    _edge(subject=movie_id, predicate="WRITTEN_BY", object_=PERSON_ID),
                ),
                key=lambda item: (item.predicate, item.edge_id),
            )
        )
        groups.append(
            GraphAdjacentGroupSnapshot(
                movie,
                edges,
                (0, 0, -20000101, "", movie_id),
            )
        )
    return tuple(groups)


def test_neighborhood_30_groups_90_canonical_edges_uses_four_poster_chunks() -> None:
    terminal = _entity(PERSON_ID, label="袁和平")
    groups = _thirty_group_neighborhood()
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((terminal,), ()),
        neighborhood_page=GraphNeighborhoodPage(groups, None, False),
    )
    posters = FakePosterRepository(
        {
            group.entity.record.entity_id.removeprefix("movie:"): _asset(
                group.entity.record.entity_id.removeprefix("movie:")
            )
            for group in groups
        }
    )

    response = _service(repository, posters).neighborhood(
        GraphNeighborhoodRequest(
            PERSON_ID,
            PERSON_ID,
            GraphPathSelection((PERSON_ID,), ()),
            ("ACTED_IN", "DIRECTED_BY", "WRITTEN_BY"),
            30,
        )
    )

    assert len(response.groups) == 30
    assert sum(len(group.edges) for group in response.groups) == 90
    assert [len(movie_ids) for _, movie_ids in posters.calls] == [8, 8, 8, 6]


def test_neighborhood_page_two_uses_and_advances_server_continuation() -> None:
    terminal = _entity(PERSON_ID, label="袁和平")
    newer_movie = _entity(OTHER_MOVIE_ID, label="最佳拍檔", release_date="1982-01-16")
    older_movie = _entity(MOVIE_ID, label="醉拳", release_date="1978-10-05")
    newer_edge = _edge(
        "5" * 64,
        subject=PERSON_ID,
        predicate="ACTED_IN",
        object_=OTHER_MOVIE_ID,
    )
    older_edge = _edge(
        "6" * 64,
        subject=PERSON_ID,
        predicate="ACTED_IN",
        object_=MOVIE_ID,
    )
    first_group = GraphAdjacentGroupSnapshot(
        newer_movie, (newer_edge,), (0, 0, -19820116, "", OTHER_MOVIE_ID)
    )
    second_group = GraphAdjacentGroupSnapshot(
        older_movie, (older_edge,), (0, 0, -19781005, "", MOVIE_ID)
    )
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((terminal,), ()),
        neighborhood_page=GraphNeighborhoodPage((first_group,), first_group.sort_key, True),
    )
    service = _service(repository)
    request = GraphNeighborhoodRequest(
        PERSON_ID,
        PERSON_ID,
        GraphPathSelection((PERSON_ID,), ()),
        ("ACTED_IN",),
        1,
    )
    first_page = service.neighborhood(request)
    assert first_page.has_more is True
    assert first_page.next_cursor is not None

    repository.neighborhood_page = GraphNeighborhoodPage((second_group,), None, False)
    repository.calls.clear()
    second_page = service.neighborhood(
        GraphNeighborhoodRequest(
            PERSON_ID,
            PERSON_ID,
            GraphPathSelection((PERSON_ID,), ()),
            ("ACTED_IN",),
            1,
            first_page.next_cursor,
        )
    )

    neighborhood_call = next(call for call in repository.calls if call[0] == "neighborhood")
    assert neighborhood_call[2]["after"] == first_group.sort_key
    assert second_page.groups[0].entity.entity_id == MOVIE_ID
    assert second_page.has_more is False


@pytest.mark.parametrize(
    "neighborhood_request",
    [
        GraphNeighborhoodRequest(
            MOVIE_ID,
            PERSON_ID,
            GraphPathSelection((PERSON_ID,), ()),
            ("DIRECTED_BY",),
            30,
        ),
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID, PERSON_ID), (SHA_B,)),
            ("DIRECTED_BY",),
            30,
        ),
        GraphNeighborhoodRequest(
            MOVIE_ID,
            GENRE_ID,
            GraphPathSelection(
                (MOVIE_ID, PERSON_ID, OTHER_MOVIE_ID, GENRE_ID),
                (SHA_B, SHA_C, "d" * 64),
            ),
            ("HAS_GENRE",),
            30,
        ),
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID,), ()),
            ("HAS_GENRE", "HAS_GENRE"),
            30,
        ),
    ],
)
def test_invalid_neighborhood_request_fails_before_repository(
    neighborhood_request: GraphNeighborhoodRequest,
) -> None:
    repository = FakeGraphRepository()
    with pytest.raises(GraphQueryValidationError):
        _service(repository).neighborhood(neighborhood_request)
    assert repository.calls == []


def test_repository_failure_is_redacted_without_retained_cause() -> None:
    repository = FakeGraphRepository(
        failure=RuntimeError(
            "postgresql://admin:secret@host/db C:\\private\\file gs://private-bucket/object"
        )
    )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(repository).search(GraphSearchRequest("醉拳"))

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


def test_repository_cannot_smuggle_secret_through_graph_cursor_error() -> None:
    repository = FakeGraphRepository(
        failure=GraphCursorError("postgresql://admin:secret@host/db gs://private/object")
    )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _service(repository).search(GraphSearchRequest("醉拳"))

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None


def test_exploding_individual_poster_mapping_degrades_only_that_movie() -> None:
    class ExplodingAsset(Mapping[str, object]):
        def __getitem__(self, key: str) -> object:
            raise RuntimeError(f"LEAK_SENTINEL {key}")

        def __iter__(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("LEAK_SENTINEL gs://private/object")

        def __len__(self) -> int:
            return 9

    first = _entity(label="Movie A")
    second = _entity(OTHER_MOVIE_ID, label="Movie B")
    rows = tuple(
        sorted(
            (
                _search_row(first, query="Movie"),
                _search_row(second, query="Movie"),
            ),
            key=lambda item: (
                item.sort_key[0],
                item.sort_key[1],
                item.sort_key[2].encode("utf-8"),
                item.sort_key[3],
            ),
        )
    )
    posters = FakePosterRepository(
        {
            "1978_ZQ_001": ExplodingAsset(),
            "1982_ZJPD_001": _asset("1982_ZJPD_001"),
        }
    )

    response = _service(
        FakeGraphRepository(search_page=GraphSearchPage(rows, None)), posters
    ).search(GraphSearchRequest("Movie"))

    by_id = {item.entity.entity_id: item.entity.poster_url for item in response.items}
    assert by_id[MOVIE_ID] is None
    assert by_id[OTHER_MOVIE_ID] == "/api/posters/1982_ZJPD_001"
    assert "LEAK_SENTINEL" not in str(response.to_dict())
    assert "gs://" not in str(response.to_dict())


def test_graph_modules_have_only_the_approved_query_embedding_import_reachability() -> None:
    imports_by_path: dict[Path, set[str]] = {}
    query_embedding_imports: set[tuple[str, str]] = set()
    paths = (
        Path("src/hk_movie_rag/kg_cursor.py"),
        Path("src/hk_movie_rag/kg_query.py"),
        Path("src/hk_movie_rag/kg_db.py"),
    )
    for path in paths:
        imported: set[str] = set()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.casefold() for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module is not None:
                    imported.add(node.module.casefold())
                imported.update(alias.name.casefold() for alias in node.names)
                if path == paths[1]:
                    query_embedding_imports.update(
                        (node.module or "", alias.name)
                        for alias in node.names
                        if "embed" in alias.name.casefold()
                    )
        imports_by_path[path] = imported

    always_forbidden = (
        "vertex",
        "gemini",
        "generate",
        "generation",
        "fuzzy",
    )
    assert all(
        not any(word in name for word in always_forbidden)
        for imported in imports_by_path.values()
        for name in imported
    )
    assert all(
        not any(word in name for word in ("embed", "embedding", "vector"))
        for name in imports_by_path[paths[0]]
    )
    assert all(
        not any(word in name for word in ("embed", "embedding"))
        for name in imports_by_path[paths[2]]
    )
    assert all("vector" not in name for name in imports_by_path[paths[1]])
    assert query_embedding_imports == {("rag_query", "QueryEmbeddingClient")}


def test_all_service_paths_and_cursor_roundtrip_never_touch_exploding_ai_spies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExplodingAISpy:
        touches = 0

        def _explode(self, *_args: object, **_kwargs: object) -> object:
            type(self).touches += 1
            raise AssertionError("AI_SPY_TOUCHED")

        __call__ = _explode
        embed_query = _explode
        embed_document = _explode
        generate = _explode
        generate_grounded = _explode

    spy = ExplodingAISpy()
    for module in (kg_cursor_module, kg_query_module):
        for name in (
            "VertexEmbeddingClient",
            "VertexGenerationClient",
            "embed_query",
            "generate_grounded",
        ):
            monkeypatch.setattr(module, name, spy, raising=False)

    signature = inspect.signature(GraphQueryService)
    assert tuple(signature.parameters) == (
        "binding",
        "repository",
        "poster_repository",
        "cursor_codec",
        "embedding_client",
    )
    assert signature.parameters["embedding_client"].default is None

    repository = FakeGraphRepository(
        search_page=GraphSearchPage((_search_row(),), None),
        entity_snapshot=_entity(),
    )
    service = _service(repository)
    service.search(GraphSearchRequest("醉拳"))
    service.entity(MOVIE_ID)

    origin = _entity()
    person = _entity(PERSON_ID, label="袁和平")
    edge = _edge()
    repository.path_snapshot = GraphPathSnapshot((origin,), ())
    repository.neighborhood_page = GraphNeighborhoodPage(
        (
            GraphAdjacentGroupSnapshot(
                person,
                (edge,),
                (1, 0, 0, "袁和平", PERSON_ID),
            ),
        ),
        None,
        False,
    )
    service.neighborhood(
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID,), ()),
            ("DIRECTED_BY",),
            30,
        )
    )

    codec = GraphCursorCodec(CURSOR_KEY, clock=lambda: 1_000.0)
    token = codec.encode(
        endpoint="search",
        projection_digest=BINDING.projection_digest,
        query_fingerprint=SHA_B,
        page_size=20,
        last_sort_key=(0, "movie", "醉拳", MOVIE_ID),
    )
    assert codec.decode(
        token,
        endpoint="search",
        projection_digest=BINDING.projection_digest,
        query_fingerprint=SHA_B,
        page_size=20,
    ) == (0, "movie", "醉拳", MOVIE_ID)
    assert ExplodingAISpy.touches == 0


def test_search_entity_neighborhood_and_paths_never_call_an_injected_embedder() -> None:
    class ExplodingEmbeddingClient:
        model = "gemini-embedding-2"
        dimension = 768
        touches = 0

        def embed_query(self, _text: str) -> object:
            type(self).touches += 1
            raise AssertionError("QUERY_EMBEDDER_TOUCHED")

    anchor, person = _task7_path_chain(1)[0]
    edge = _task7_edge(anchor, person, "DIRECTED_BY")
    repository = FakeGraphRepository(
        search_page=GraphSearchPage((_search_row(anchor),), None),
        entity_snapshot=anchor,
        path_snapshot=GraphPathSnapshot((anchor,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    person,
                    (edge,),
                    (1, 0, 0, "袁和平", PERSON_ID),
                ),
            ),
            None,
            False,
        ),
        shortest_paths_result=_task7_shortest_paths_result(
            (_task7_shortest_path((anchor, person), (edge,)),)
        ),
    )
    service = _task7_service(repository, embedding_client=ExplodingEmbeddingClient())

    service.search(GraphSearchRequest("醉拳"))
    service.entity(MOVIE_ID)
    service.neighborhood(
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID,), ()),
            ("DIRECTED_BY",),
            30,
        )
    )
    _task7_call(
        service,
        "paths",
        _task7_paths_request(target_entity_id=PERSON_ID, max_depth=1),
    )

    assert ExplodingEmbeddingClient.touches == 0


def test_neighborhood_sort_keys_cover_full_movie_person_genre_order() -> None:
    values = (
        _entity(MOVIE_ID, label="Old", release_date="1978-10-05"),
        _entity(OTHER_MOVIE_ID, label="New", release_date="1982-01-16"),
        _entity("movie:2000_NULL_001", label="Null", release_date=""),
        _entity(PERSON_ID, label="袁和平"),
        _entity(OTHER_PERSON_ID, label="成龍"),
        _entity(GENRE_ID, label="動作"),
        _entity("genre:Comedy", label="Comedy"),
    )

    ordered = tuple(sorted(values, key=_expected_neighborhood_sort_key))

    assert [item.record.entity_type for item in ordered] == [
        "movie",
        "movie",
        "movie",
        "person",
        "person",
        "genre",
        "genre",
    ]
    assert [item.record.entity_id for item in ordered[:3]] == [
        OTHER_MOVIE_ID,
        MOVIE_ID,
        "movie:2000_NULL_001",
    ]


def test_movie_neighborhood_returns_graph_valid_people_before_genres() -> None:
    origin = _entity()
    person = _entity(PERSON_ID, label="袁和平")
    genre = _entity(GENRE_ID, label="動作")
    directed = _edge(predicate="DIRECTED_BY", object_=PERSON_ID)
    has_genre = _edge("d" * 64, predicate="HAS_GENRE", object_=GENRE_ID)
    repository = FakeGraphRepository(
        path_snapshot=GraphPathSnapshot((origin,), ()),
        neighborhood_page=GraphNeighborhoodPage(
            (
                GraphAdjacentGroupSnapshot(
                    person,
                    (directed,),
                    (1, 0, 0, "袁和平", PERSON_ID),
                ),
                GraphAdjacentGroupSnapshot(
                    genre,
                    (has_genre,),
                    (2, 0, 0, "動作", GENRE_ID),
                ),
            ),
            None,
            False,
        ),
    )

    response = _service(repository).neighborhood(
        GraphNeighborhoodRequest(
            MOVIE_ID,
            MOVIE_ID,
            GraphPathSelection((MOVIE_ID,), ()),
            ("DIRECTED_BY", "HAS_GENRE"),
            30,
        )
    )

    assert [group.entity.entity_type for group in response.groups] == ["person", "genre"]


def test_task7_public_model_surface_has_exact_frozen_slotted_fields() -> None:
    expected_fields = {
        "GraphPathsRequest": (
            "source_entity_id",
            "target_entity_id",
            "max_depth",
            "max_paths",
        ),
        "PublicGraphPath": ("entities", "edges"),
        "GraphPathsResponse": (
            "projection_id",
            "projection_digest",
            "rag_release_id",
            "source_entity_id",
            "target_entity_id",
            "paths",
            "incomplete",
        ),
        "GraphRecommendationRequest": (
            "anchor_entity_id",
            "path",
            "required_entity_ids",
            "release_year_min",
            "release_year_max",
            "data_tiers",
            "preference",
            "limit",
            "excluded_movie_entity_ids",
        ),
        "PublicGraphRecommendationContributor": (
            "entity",
            "anchor_edge_id",
            "candidate_edge_id",
        ),
        "PublicGraphRecommendationReason": (
            "component",
            "contributors",
            "additional_shared_count",
        ),
        "GraphRecommendationItem": (
            "entity",
            "graph_score",
            "reasons",
            "semantic_distance",
        ),
        "GraphRecommendationResponse": (
            "projection_id",
            "projection_digest",
            "rag_release_id",
            "anchor_entity_id",
            "items",
        ),
    }

    for name, expected in expected_fields.items():
        model = _task7_type(kg_query_module, name)
        assert tuple(item.name for item in fields(model)) == expected
        assert model.__dataclass_params__.frozen is True
        assert tuple(model.__slots__) == expected

    paths_fields = {
        item.name: item for item in fields(_task7_type(kg_query_module, "GraphPathsRequest"))
    }
    assert paths_fields["max_depth"].default == 3
    assert paths_fields["max_paths"].default == 20
    recommendation_fields = {
        item.name: item
        for item in fields(_task7_type(kg_query_module, "GraphRecommendationRequest"))
    }
    assert recommendation_fields["path"].default is None
    assert recommendation_fields["required_entity_ids"].default == ()
    assert recommendation_fields["release_year_min"].default is None
    assert recommendation_fields["release_year_max"].default is None
    assert recommendation_fields["data_tiers"].default == ()
    assert recommendation_fields["preference"].default == ""
    assert recommendation_fields["limit"].default == 8
    assert recommendation_fields["excluded_movie_entity_ids"].default == ()


def test_recommendation_path_uses_a_separate_four_entity_internal_snapshot() -> None:
    snapshot_type = _task7_type(kg_db_module, "GraphRecommendationPathSnapshot")
    assert snapshot_type is not GraphPathSnapshot
    assert snapshot_type is not _task7_type(kg_db_module, "GraphShortestPathSnapshot")
    assert tuple(item.name for item in fields(snapshot_type)) == ("entities", "edges")
    assert snapshot_type.__dataclass_params__.frozen is True
    assert tuple(snapshot_type.__slots__) == ("entities", "edges")
    entities, edges = _task7_path_chain(3)
    mutable_entities = list(entities)
    mutable_edges = list(edges)

    snapshot = snapshot_type(
        cast(tuple[GraphEntitySnapshot, ...], mutable_entities),
        cast(tuple[GraphEdgeRecord, ...], mutable_edges),
    )
    mutable_entities.clear()
    mutable_edges.clear()

    assert snapshot.entities == entities
    assert snapshot.edges == edges
    assert len(snapshot.entities) == 4
    assert len(snapshot.edges) == 3


def test_task7_requests_are_frozen_redacted_and_copy_nested_collections() -> None:
    required = [PERSON_ID, GENRE_ID]
    tiers = ["S", "A"]
    excluded = [OTHER_MOVIE_ID]
    path_entities = [MOVIE_ID, PERSON_ID]
    path = GraphPathSelection(cast(tuple[str, ...], path_entities), (SHA_B,))
    paths_request = _task7_paths_request()
    recommendation_request = _task7_recommendation_request(
        path=path,
        required_entity_ids=cast(tuple[str, ...], required),
        data_tiers=cast(tuple[str, ...], tiers),
        excluded_movie_entity_ids=cast(tuple[str, ...], excluded),
        preference="LEAK_SENTINEL postgresql://admin:secret@host/db gs://private/object",
    )
    required.append(OTHER_PERSON_ID)
    tiers.append("B")
    excluded.append(TASK7_PATH_MOVIE_ID)
    path_entities.append(OTHER_MOVIE_ID)

    assert recommendation_request.required_entity_ids == (PERSON_ID, GENRE_ID)
    assert recommendation_request.data_tiers == ("S", "A")
    assert recommendation_request.excluded_movie_entity_ids == (OTHER_MOVIE_ID,)
    assert recommendation_request.path.entity_ids == (MOVIE_ID, PERSON_ID)
    for request in (paths_request, recommendation_request):
        rendered = repr(request)
        assert len(rendered) <= 80
        assert "LEAK_SENTINEL" not in rendered
        assert "postgresql" not in rendered
        assert "gs://" not in rendered
    with pytest.raises(FrozenInstanceError):
        paths_request.max_paths = 7  # type: ignore[attr-defined,misc]
    with pytest.raises(FrozenInstanceError):
        recommendation_request.limit = 7  # type: ignore[attr-defined,misc]


def test_task7_request_reprs_do_not_touch_hostile_values() -> None:
    class Hostile:
        touches = 0

        def __repr__(self) -> str:
            type(self).touches += 1
            raise RuntimeError("LEAK_SENTINEL postgresql://admin:secret@host/db")

    hostile = Hostile()
    requests = (
        _task7_paths_request(source_entity_id=hostile),
        _task7_recommendation_request(
            preference=hostile,
            required_entity_ids=cast(tuple[str, ...], (hostile,)),
        ),
    )
    for request in requests:
        assert len(repr(request)) <= 80
    assert Hostile.touches == 0


def test_task7_public_responses_are_redacted_frozen_and_deeply_copy_nested_sequences() -> None:
    anchor, person = _task7_path_chain(1)[0]
    edge = _task7_edge(anchor, person, "DIRECTED_BY")
    candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
    candidate_edge = _task7_edge(candidate, person, "DIRECTED_BY")
    public_anchor = _task7_public_entity(anchor)
    public_person = _task7_public_entity(person)
    public_candidate = _task7_public_entity(candidate)
    public_edge = _task7_public_edge(edge)

    path_entities = [public_anchor, public_person]
    path_edges = [public_edge]
    public_path = _task7_type(kg_query_module, "PublicGraphPath")(
        cast(tuple[PublicGraphEntity, ...], path_entities),
        cast(tuple[PublicGraphEdge, ...], path_edges),
    )
    path_values = [public_path]
    paths_response = _task7_type(kg_query_module, "GraphPathsResponse")(
        BINDING.projection_id,
        BINDING.projection_digest,
        BINDING.rag_release_id,
        MOVIE_ID,
        PERSON_ID,
        cast(tuple[object, ...], path_values),
        False,
    )

    contributor = _task7_type(kg_query_module, "PublicGraphRecommendationContributor")(
        public_person,
        edge.edge_id,
        candidate_edge.edge_id,
    )
    contributors = [contributor]
    reason = _task7_type(kg_query_module, "PublicGraphRecommendationReason")(
        "shared_director",
        cast(tuple[object, ...], contributors),
        0,
    )
    reasons = [reason]
    item = _task7_type(kg_query_module, "GraphRecommendationItem")(
        public_candidate,
        5,
        cast(tuple[object, ...], reasons),
        None,
    )
    items = [item]
    recommendation_response = _task7_type(kg_query_module, "GraphRecommendationResponse")(
        BINDING.projection_id,
        BINDING.projection_digest,
        BINDING.rag_release_id,
        MOVIE_ID,
        cast(tuple[object, ...], items),
    )

    path_entities.clear()
    path_edges.clear()
    path_values.clear()
    contributors.clear()
    reasons.clear()
    items.clear()

    assert paths_response.paths == (public_path,)
    assert paths_response.paths[0].entities == (public_anchor, public_person)
    assert paths_response.paths[0].edges == (public_edge,)
    assert recommendation_response.items == (item,)
    assert recommendation_response.items[0].reasons == (reason,)
    assert recommendation_response.items[0].reasons[0].contributors == (contributor,)
    for response in (paths_response, recommendation_response):
        assert not hasattr(response, "__dict__")
        rendered = repr(response)
        assert len(rendered) <= 80
        assert MOVIE_ID not in rendered
        assert "醉拳" not in rendered
        with pytest.raises(FrozenInstanceError):
            response.projection_id = "v1.2-forged"  # type: ignore[attr-defined,misc]

    first = paths_response.to_dict()
    cast(list[object], first["paths"]).clear()
    assert len(paths_response.paths) == 1
    assert len(paths_response.to_dict()["paths"]) == 1


@pytest.mark.parametrize("response_name", ["GraphPathsResponse", "GraphRecommendationResponse"])
def test_task7_public_responses_reject_hostile_or_cross_bound_bindings(
    response_name: str,
) -> None:
    class HostileString(str):
        equality_touches = 0
        repr_touches = 0

        def __eq__(self, other: object) -> bool:
            type(self).equality_touches += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

        def __repr__(self) -> str:
            type(self).repr_touches += 1
            raise RuntimeError("LEAK_SENTINEL postgresql://admin:secret@host/db")

    hostile = HostileString(BINDING.projection_id)
    response_type = _task7_type(kg_query_module, response_name)
    tail: tuple[object, ...]
    if response_name == "GraphPathsResponse":
        tail = (MOVIE_ID, PERSON_ID, (), False)
    else:
        tail = (MOVIE_ID, ())

    with pytest.raises(GraphQueryUnavailableError) as captured:
        response_type(
            cast(str, hostile),
            BINDING.projection_digest,
            BINDING.rag_release_id,
            *tail,
        )

    assert str(captured.value) == "graph query is unavailable"
    assert HostileString.equality_touches == 0
    assert HostileString.repr_touches == 0

    anchor, person = _task7_path_chain(1)[0]
    public_path = _task7_type(kg_query_module, "PublicGraphPath")(
        (_task7_public_entity(anchor), _task7_public_entity(person)),
        (_task7_public_edge(_task7_edge(anchor, person, "DIRECTED_BY")),),
    )
    if response_name == "GraphPathsResponse":
        foreign_tail: tuple[object, ...] = (MOVIE_ID, PERSON_ID, (public_path,), False)
    else:
        candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
        contributor = _task7_type(kg_query_module, "PublicGraphRecommendationContributor")(
            _task7_public_entity(person),
            _task7_edge(anchor, person, "DIRECTED_BY").edge_id,
            _task7_edge(candidate, person, "DIRECTED_BY").edge_id,
        )
        reason = _task7_type(kg_query_module, "PublicGraphRecommendationReason")(
            "shared_director", (contributor,), 0
        )
        item = _task7_type(kg_query_module, "GraphRecommendationItem")(
            _task7_public_entity(candidate), 5, (reason,), None
        )
        foreign_tail = (MOVIE_ID, (item,))
    with pytest.raises(GraphQueryUnavailableError):
        response_type("v1.2-foreign", SHA_C, "foreign-release", *foreign_tail)


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_entity_id": None},
        {"source_entity_id": b"movie:source"},
        {"source_entity_id": _Task7String(MOVIE_ID)},
        {"source_entity_id": "movie:"},
        {"target_entity_id": "person-name:"},
        {"target_entity_id": MOVIE_ID},
        {"max_depth": 0},
        {"max_depth": 4},
        {"max_depth": True},
        {"max_depth": 1.0},
        {"max_depth": _Task7Int(1)},
        {"max_paths": 0},
        {"max_paths": 21},
        {"max_paths": False},
        {"max_paths": 2.0},
        {"max_paths": _Task7Int(1)},
    ],
)
def test_invalid_task7_path_requests_fail_before_repository(overrides: dict[str, object]) -> None:
    repository = FakeGraphRepository()

    with pytest.raises(GraphQueryValidationError):
        request = _task7_paths_request(**overrides)
        _task7_call(_task7_service(repository), "paths", request)

    assert repository.calls == []


def test_task7_paths_rejects_non_request_before_repository() -> None:
    repository = FakeGraphRepository()
    with pytest.raises(GraphQueryValidationError):
        _task7_call(_task7_service(repository), "paths", object())
    assert repository.calls == []


@pytest.mark.parametrize("edge_count", [1, 2, 3])
def test_paths_return_full_validated_public_payloads_for_one_to_three_edges(
    edge_count: int,
) -> None:
    entities, edges = _task7_path_chain(edge_count)
    path = _task7_shortest_path(entities, edges)
    repository = FakeGraphRepository(shortest_paths_result=_task7_shortest_paths_result((path,)))

    response = _task7_call(
        _task7_service(repository),
        "paths",
        _task7_paths_request(
            target_entity_id=entities[-1].record.entity_id,
            max_depth=edge_count,
        ),
    )

    assert response.source_entity_id == MOVIE_ID
    assert response.target_entity_id == entities[-1].record.entity_id
    assert response.incomplete is False
    assert len(response.paths) == 1
    public_path = response.paths[0]
    assert [item.entity_id for item in public_path.entities] == [
        item.record.entity_id for item in entities
    ]
    assert [item.edge_id for item in public_path.edges] == [item.edge_id for item in edges]
    assert all(item.projection_id == BINDING.projection_id for item in public_path.entities)
    assert all(item.projection_digest == BINDING.projection_digest for item in public_path.edges)
    assert response.to_dict()["paths"][0]["entities"][0]["canonical_label"] == "醉拳"
    name, args, kwargs = repository.calls[-1]
    assert name == "shortest_paths"
    assert args == (BINDING, MOVIE_ID, entities[-1].record.entity_id)
    assert kwargs == {"max_depth": edge_count, "max_paths": 20}


def test_paths_to_dict_is_the_complete_json_safe_ui_contract() -> None:
    entities, edges = _task7_path_chain(1)
    path = _task7_shortest_path(entities, edges)
    repository = FakeGraphRepository(shortest_paths_result=_task7_shortest_paths_result((path,)))
    movie_id = MOVIE_ID.removeprefix("movie:")
    posters = FakePosterRepository({movie_id: _asset(movie_id)})

    response = _task7_call(
        _task7_service(repository, posters=posters),
        "paths",
        _task7_paths_request(target_entity_id=PERSON_ID, max_depth=1, max_paths=1),
    )

    expected = {
        "projection_id": BINDING.projection_id,
        "projection_digest": BINDING.projection_digest,
        "rag_release_id": BINDING.rag_release_id,
        "source_entity_id": MOVIE_ID,
        "target_entity_id": PERSON_ID,
        "paths": [
            {
                "entities": [
                    _expected_public_entity_dict(
                        entities[0], poster_url=f"/api/posters/{movie_id}"
                    ),
                    _expected_public_entity_dict(entities[1]),
                ],
                "edges": [_expected_public_edge_dict(edges[0])],
            }
        ],
        "incomplete": False,
    }
    serialized = response.to_dict()

    assert serialized == expected
    assert json.loads(json.dumps(serialized, ensure_ascii=False)) == expected
    serialized_path = cast(dict[str, object], cast(list[object], serialized["paths"])[0])
    serialized_movie = cast(dict[str, object], cast(list[object], serialized_path["entities"])[0])
    cast(dict[str, object], serialized_movie["movie_payload"])["chinese_title"] = "forged"
    cast(list[object], serialized_movie["aliases"]).clear()
    serialized_path["entities"] = []
    assert response.to_dict() == expected


def test_paths_support_reverse_traversal_without_reversing_canonical_edge_evidence() -> None:
    movie, person = _task7_path_chain(1)[0]
    edge = _task7_edge(movie, person, "DIRECTED_BY")
    path = _task7_shortest_path((person, movie), (edge,))
    repository = FakeGraphRepository(shortest_paths_result=_task7_shortest_paths_result((path,)))

    response = _task7_call(
        _task7_service(repository),
        "paths",
        _task7_paths_request(
            source_entity_id=person.record.entity_id,
            target_entity_id=movie.record.entity_id,
            max_depth=1,
        ),
    )

    returned = response.paths[0]
    assert [entity.entity_id for entity in returned.entities] == [PERSON_ID, MOVIE_ID]
    assert returned.edges[0].subject_entity_id == MOVIE_ID
    assert returned.edges[0].object_entity_id == PERSON_ID


@pytest.mark.parametrize(
    ("source_exists", "target_exists"), [(False, True), (True, False), (False, False)]
)
def test_paths_distinguish_missing_bound_endpoints_from_no_path(
    source_exists: bool, target_exists: bool
) -> None:
    repository = FakeGraphRepository(
        shortest_paths_result=_task7_shortest_paths_result(
            source_exists=source_exists, target_exists=target_exists
        )
    )

    with pytest.raises(GraphQueryNotFoundError) as captured:
        _task7_call(_task7_service(repository), "paths", _task7_paths_request())

    assert str(captured.value) == "graph entity was not found"
    assert captured.value.__cause__ is None


def test_paths_return_bounded_empty_no_path_state() -> None:
    repository = FakeGraphRepository(shortest_paths_result=_task7_shortest_paths_result())

    response = _task7_call(_task7_service(repository), "paths", _task7_paths_request())

    assert response.paths == ()
    assert response.incomplete is False
    assert response.to_dict()["paths"] == []


def test_paths_preserve_deterministic_edge_sequence_order_and_incomplete_flag() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
    people = tuple(_task7_related_entity(label) for label in ("袁和平", "黃炳耀"))
    paths = tuple(
        _task7_shortest_path(
            (anchor, person, candidate),
            (
                _task7_edge(
                    anchor,
                    person,
                    "DIRECTED_BY" if person.record.canonical_label == "袁和平" else "WRITTEN_BY",
                ),
                _task7_edge(
                    candidate,
                    person,
                    "DIRECTED_BY" if person.record.canonical_label == "袁和平" else "WRITTEN_BY",
                ),
            ),
        )
        for person in people
    )
    ordered = tuple(sorted(paths, key=lambda item: tuple(edge.edge_id for edge in item.edges)))
    repository = FakeGraphRepository(
        shortest_paths_result=_task7_shortest_paths_result(ordered[:1], incomplete=True)
    )

    response = _task7_call(
        _task7_service(repository),
        "paths",
        _task7_paths_request(target_entity_id=TASK7_CANDIDATE_ID, max_depth=2, max_paths=1),
    )

    assert response.incomplete is True
    assert len(response.paths) == 1
    assert tuple(edge.edge_id for edge in response.paths[0].edges) == tuple(
        edge.edge_id for edge in ordered[0].edges
    )


def test_paths_reject_a_non_global_path_with_the_same_requested_endpoints() -> None:
    source = _task7_movie_entity(
        MOVIE_ID,
        "醉拳",
        release_date="1978-10-05",
        director="袁和平、黃炳耀",
    )
    bridge = _task7_related_entity("袁和平")
    target = _task7_related_entity("黃炳耀")
    middle = _task7_movie_entity(
        TASK7_CANDIDATE_ID,
        "候選電影",
        director="袁和平、黃炳耀",
    )
    direct = _task7_shortest_path(
        (source, target),
        (_task7_edge(source, target, "DIRECTED_BY"),),
    )
    longer = _task7_shortest_path(
        (source, bridge, middle, target),
        (
            _task7_edge(source, bridge, "DIRECTED_BY"),
            _task7_edge(middle, bridge, "DIRECTED_BY"),
            _task7_edge(middle, target, "DIRECTED_BY"),
        ),
    )
    result = _task7_shortest_paths_result((direct,))
    object.__setattr__(result, "paths", (direct, longer))
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(target_entity_id=target.record.entity_id),
        )


def test_paths_reject_reversed_equal_depth_edge_sequence_order() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
    people = (_task7_related_entity("袁和平"), _task7_related_entity("黃炳耀"))
    paths = tuple(
        _task7_shortest_path(
            (anchor, person, candidate),
            (
                _task7_edge(
                    anchor,
                    person,
                    "DIRECTED_BY" if person.record.entity_id == PERSON_ID else "WRITTEN_BY",
                ),
                _task7_edge(
                    candidate,
                    person,
                    "DIRECTED_BY" if person.record.entity_id == PERSON_ID else "WRITTEN_BY",
                ),
            ),
        )
        for person in people
    )
    ordered = tuple(sorted(paths, key=lambda path: tuple(edge.edge_id for edge in path.edges)))
    result = _task7_shortest_paths_result(ordered)
    object.__setattr__(result, "paths", tuple(reversed(ordered)))
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(target_entity_id=TASK7_CANDIDATE_ID, max_depth=2),
        )


def test_paths_reject_a_duplicate_provider_path() -> None:
    entities, edges = _task7_path_chain(2)
    path = _task7_shortest_path(entities, edges)
    result = _task7_shortest_paths_result((path,))
    object.__setattr__(result, "paths", (path, path))
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(target_entity_id=TASK7_CANDIDATE_ID, max_depth=2),
        )


def test_paths_reject_an_endpoint_missing_sentinel_combined_with_a_path() -> None:
    entities, edges = _task7_path_chain(1)
    path = _task7_shortest_path(entities, edges)
    result = _task7_shortest_paths_result((path,))
    object.__setattr__(result, "source_exists", False)
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(target_entity_id=PERSON_ID, max_depth=1),
        )


def test_paths_reject_more_provider_paths_than_the_request_limit() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    candidate = _task7_movie_entity(TASK7_CANDIDATE_ID, "候選電影")
    people = (_task7_related_entity("袁和平"), _task7_related_entity("黃炳耀"))
    paths = tuple(
        _task7_shortest_path(
            (anchor, person, candidate),
            (
                _task7_edge(
                    anchor,
                    person,
                    "DIRECTED_BY" if person.record.entity_id == PERSON_ID else "WRITTEN_BY",
                ),
                _task7_edge(
                    candidate,
                    person,
                    "DIRECTED_BY" if person.record.entity_id == PERSON_ID else "WRITTEN_BY",
                ),
            ),
        )
        for person in people
    )
    ordered = tuple(sorted(paths, key=lambda path: tuple(edge.edge_id for edge in path.edges)))
    result = _task7_shortest_paths_result((ordered[0],), incomplete=True)
    object.__setattr__(result, "paths", ordered)
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(
                target_entity_id=TASK7_CANDIDATE_ID,
                max_depth=2,
                max_paths=1,
            ),
        )


def test_paths_reject_incomplete_true_with_no_returned_path() -> None:
    result = _task7_shortest_paths_result()
    object.__setattr__(result, "incomplete", True)
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(_task7_service(repository), "paths", _task7_paths_request())


def test_paths_reject_an_underfilled_incomplete_provider_result() -> None:
    entities, edges = _task7_path_chain(2)
    path = _task7_shortest_path(entities, edges)
    result = _task7_shortest_paths_result((path,), incomplete=True)
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(
                target_entity_id=TASK7_CANDIDATE_ID,
                max_depth=2,
                max_paths=2,
            ),
        )


@pytest.mark.parametrize("defect", ["cycle", "discontinuity", "fourth_edge", "foreign_release"])
def test_paths_reject_one_canonical_provider_path_defect_at_a_time(defect: str) -> None:
    if defect == "cycle":
        source = _task7_movie_entity(
            MOVIE_ID,
            "醉拳",
            release_date="1978-10-05",
            director="袁和平、黃炳耀",
            screenwriter="袁和平",
        )
        bridge = _task7_related_entity("袁和平")
        target = _task7_related_entity("黃炳耀")
        path = _task7_shortest_path(*_task7_path_chain(3))
        result = _task7_shortest_paths_result((path,))
        object.__setattr__(path, "entities", (source, bridge, source, target))
        object.__setattr__(
            path,
            "edges",
            (
                _task7_edge(source, bridge, "DIRECTED_BY"),
                _task7_edge(source, bridge, "WRITTEN_BY"),
                _task7_edge(source, target, "DIRECTED_BY"),
            ),
        )
        target_id = target.record.entity_id
    else:
        entities, edges = _task7_path_chain(3)
        path = _task7_shortest_path(entities, edges)
        result = _task7_shortest_paths_result((path,))
        target_id = entities[-1].record.entity_id
        if defect == "discontinuity":
            object.__setattr__(path, "edges", (edges[0], edges[2], edges[1]))
        elif defect == "fourth_edge":
            extra_movie = _task7_movie_entity(TASK7_PATH_MOVIE_ID, "第四跳電影")
            object.__setattr__(path, "entities", (*entities, extra_movie))
            object.__setattr__(
                path,
                "edges",
                (*edges, _task7_edge(extra_movie, entities[-1], "HAS_GENRE")),
            )
            target_id = extra_movie.record.entity_id
        else:
            object.__setattr__(entities[1], "rag_release_id", "foreign-release")
    repository = FakeGraphRepository(shortest_paths_result=result)

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository),
            "paths",
            _task7_paths_request(target_entity_id=target_id),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None


@pytest.mark.parametrize(
    ("endpoint", "layer"),
    [
        ("paths", "result"),
        ("paths", "path"),
        ("recommendations", "result"),
        ("recommendations", "row"),
        ("recommendations", "reason"),
        ("recommendations", "contributor"),
    ],
)
def test_task7_service_rejects_internal_dataclass_subclasses(
    endpoint: str,
    layer: str,
) -> None:
    if endpoint == "paths":
        entities, edges = _task7_path_chain(1)
        path = _task7_shortest_path(entities, edges)
        result = _task7_shortest_paths_result((path,))
        if layer == "result":
            result_type = _task7_type(kg_db_module, "GraphShortestPathsResult")
            result = type("GraphShortestPathsResultSubclass", (result_type,), {})(
                True, True, (path,), False
            )
        else:
            path_type = _task7_type(kg_db_module, "GraphShortestPathSnapshot")
            path_subclass = type("GraphShortestPathSnapshotSubclass", (path_type,), {})(
                tuple(entities), tuple(edges)
            )
            object.__setattr__(result, "paths", (path_subclass,))
        repository = FakeGraphRepository(shortest_paths_result=result)
        request = _task7_paths_request(target_entity_id=PERSON_ID, max_depth=1)
    else:
        result, anchor, _ = _task7_full_recommendation_result()
        row = result.items[0]
        if layer == "result":
            result_type = _task7_type(kg_db_module, "GraphRecommendationResult")
            result = type("GraphRecommendationResultSubclass", (result_type,), {})((row,))
        elif layer == "row":
            row_type = _task7_type(kg_db_module, "GraphRecommendationRow")
            row_subclass = type("GraphRecommendationRowSubclass", (row_type,), {})(
                row.candidate,
                row.graph_score,
                row.reasons,
                row.semantic_distance,
            )
            object.__setattr__(result, "items", (row_subclass,))
        elif layer == "reason":
            reason = row.reasons[0]
            reason_type = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")
            reason_subclass = type("GraphRecommendationReasonSnapshotSubclass", (reason_type,), {})(
                reason.component,
                reason.contributors,
                reason.total_shared_count,
                reason.ordered_shared_entities,
            )
            object.__setattr__(row, "reasons", (reason_subclass, *row.reasons[1:]))
        else:
            reason = row.reasons[0]
            contributor = reason.contributors[0]
            contributor_type = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")
            contributor_subclass = type(
                "GraphRecommendationContributorSnapshotSubclass", (contributor_type,), {}
            )(
                contributor.shared_entity,
                contributor.anchor_edge,
                contributor.candidate_edge,
            )
            object.__setattr__(
                reason,
                "contributors",
                (contributor_subclass, *reason.contributors[1:]),
            )
        repository = FakeGraphRepository(
            recommendation_result=result,
            entities_by_id={MOVIE_ID: anchor},
        )
        request = _task7_recommendation_request()

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(_task7_service(repository), endpoint, request)


@pytest.mark.parametrize("endpoint", ["paths", "recommendations"])
def test_task7_service_rejects_structural_result_lookalikes(endpoint: str) -> None:
    class StructuralLookalike:
        pass

    lookalike = StructuralLookalike()
    if endpoint == "paths":
        object.__setattr__(lookalike, "source_exists", True)
        object.__setattr__(lookalike, "target_exists", True)
        object.__setattr__(lookalike, "paths", ())
        object.__setattr__(lookalike, "incomplete", False)
        repository = FakeGraphRepository(shortest_paths_result=lookalike)
        request = _task7_paths_request()
    else:
        object.__setattr__(lookalike, "items", ())
        anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
        repository = FakeGraphRepository(
            recommendation_result=lookalike,
            entities_by_id={MOVIE_ID: anchor},
        )
        request = _task7_recommendation_request()

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(_task7_service(repository), endpoint, request)


@pytest.mark.parametrize("endpoint", ["paths", "recommendations"])
@pytest.mark.parametrize("collection_kind", ["list", "hostile"])
def test_task7_service_requires_exact_provider_tuples_without_touching_hostile_collections(
    endpoint: str,
    collection_kind: str,
) -> None:
    class HostileSequence(Sequence[object]):
        touches = 0

        @overload
        def __getitem__(self, _index: int) -> object: ...

        @overload
        def __getitem__(self, _index: slice) -> Sequence[object]: ...

        def __getitem__(self, _index: int | slice) -> object:
            type(self).touches += 1
            raise AssertionError("HOSTILE_PROVIDER_COLLECTION_TOUCHED")

        def __len__(self) -> int:
            type(self).touches += 1
            raise AssertionError("HOSTILE_PROVIDER_COLLECTION_TOUCHED")

        def __iter__(self) -> Iterator[object]:
            type(self).touches += 1
            raise AssertionError("HOSTILE_PROVIDER_COLLECTION_TOUCHED")

    replacement: object = [] if collection_kind == "list" else HostileSequence()
    if endpoint == "paths":
        result = _task7_shortest_paths_result()
        object.__setattr__(result, "paths", replacement)
        repository = FakeGraphRepository(shortest_paths_result=result)
        request = _task7_paths_request()
    else:
        result = _task7_empty_recommendation_result()
        object.__setattr__(result, "items", replacement)
        anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
        repository = FakeGraphRepository(
            recommendation_result=result,
            entities_by_id={MOVIE_ID: anchor},
        )
        request = _task7_recommendation_request()

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(_task7_service(repository), endpoint, request)
    assert HostileSequence.touches == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"anchor_entity_id": PERSON_ID},
        {"anchor_entity_id": "movie:"},
        {"anchor_entity_id": None},
        {"anchor_entity_id": _Task7String(MOVIE_ID)},
        {"required_entity_ids": "person-name:x"},
        {"required_entity_ids": (PERSON_ID, PERSON_ID)},
        {"required_entity_ids": (MOVIE_ID,)},
        {"required_entity_ids": tuple(f"genre:g{index}" for index in range(9))},
        {"required_entity_ids": (True,)},
        {"required_entity_ids": (_Task7String(PERSON_ID),)},
        {"release_year_min": 1887},
        {"release_year_max": 2101},
        {"release_year_min": True},
        {"release_year_max": 2000.0},
        {"release_year_min": _Task7Int(1970)},
        {"release_year_min": 2001, "release_year_max": 2000},
        {"data_tiers": "S"},
        {"data_tiers": ("S", "S")},
        {"data_tiers": ("S", "C")},
        {"data_tiers": (_Task7String("S"),)},
        {"preference": None},
        {"preference": "x" * 501},
        {"preference": "\ud800"},
        {"preference": _Task7String("動作")},
        {"limit": 0},
        {"limit": 9},
        {"limit": True},
        {"limit": _Task7Int(1)},
        {"excluded_movie_entity_ids": OTHER_MOVIE_ID},
        {"excluded_movie_entity_ids": (PERSON_ID,)},
        {"excluded_movie_entity_ids": (OTHER_MOVIE_ID, OTHER_MOVIE_ID)},
        {"excluded_movie_entity_ids": (_Task7String(OTHER_MOVIE_ID),)},
        {
            "excluded_movie_entity_ids": tuple(
                f"movie:task7_excluded_{index}" for index in range(33)
            )
        },
        {"path": object()},
        {"path": GraphPathSelection((), ())},
        {"path": GraphPathSelection((MOVIE_ID,), (SHA_B,))},
        {"path": GraphPathSelection((MOVIE_ID, PERSON_ID, MOVIE_ID), (SHA_B, SHA_C))},
        {"path": GraphPathSelection((MOVIE_ID, PERSON_ID, OTHER_MOVIE_ID), (SHA_B, SHA_B))},
        {
            "path": GraphPathSelection(
                (MOVIE_ID, PERSON_ID, OTHER_MOVIE_ID, GENRE_ID, TASK7_PATH_MOVIE_ID),
                (SHA_A, SHA_B, SHA_C, "d" * 64),
            )
        },
        {"path": GraphPathSelection((OTHER_MOVIE_ID,), ())},
    ],
)
def test_invalid_task7_recommendation_requests_fail_before_repository_or_embedding(
    overrides: dict[str, object],
) -> None:
    repository = FakeGraphRepository()
    embedder = FakeQueryEmbeddingClient()

    with pytest.raises(GraphQueryValidationError):
        request = _task7_recommendation_request(**overrides)
        _task7_call(
            _task7_service(repository, embedding_client=embedder),
            "recommendations",
            request,
        )

    assert repository.calls == []
    assert embedder.calls == []


def test_recommendations_reject_non_request_before_repository_or_embedding() -> None:
    repository = FakeGraphRepository()
    embedder = FakeQueryEmbeddingClient()
    with pytest.raises(GraphQueryValidationError):
        _task7_call(
            _task7_service(repository, embedding_client=embedder),
            "recommendations",
            object(),
        )
    assert repository.calls == []
    assert embedder.calls == []


def test_recommendations_report_missing_anchor_as_bounded_not_found() -> None:
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: None},
    )

    with pytest.raises(GraphQueryNotFoundError) as captured:
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(),
        )

    assert str(captured.value) == "graph entity was not found"
    assert captured.value.__cause__ is None
    assert [call[0] for call in repository.calls] == ["get_entity"]


def test_blank_preference_succeeds_without_an_embedder_and_passes_none_to_graph_query() -> None:
    result, anchor, _ = _task7_full_recommendation_result()
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    response = _task7_call(
        _task7_service(repository),
        "recommendations",
        _task7_recommendation_request(preference=" \t\n "),
    )

    assert len(response.items) == 1
    name, args, kwargs = repository.calls[-1]
    assert name == "recommend_movies"
    assert args == (BINDING, MOVIE_ID)
    assert kwargs["semantic_embedding"] is None
    assert "preference" not in kwargs


def test_nonblank_preference_without_an_embedder_fails_redacted_before_recommend_movies() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(entities_by_id={MOVIE_ID: anchor})

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(preference="動作"),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None
    assert [call[0] for call in repository.calls] == ["get_entity"]


def test_nonblank_preference_is_normalized_embedded_once_and_forwarded_as_finite_tuple() -> None:
    result, anchor, _ = _task7_full_recommendation_result(semantic_distance=0.25)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )
    embedder = FakeQueryEmbeddingClient(vector=[0.25] * 768)

    response = _task7_call(
        _task7_service(repository, embedding_client=embedder),
        "recommendations",
        _task7_recommendation_request(preference="  輕鬆的動作喜劇  "),
    )

    assert embedder.calls == ["輕鬆的動作喜劇"]
    embedding = repository.calls[-1][2]["semantic_embedding"]
    assert type(embedding) is tuple
    assert len(embedding) == 768
    assert all(type(value) is float and math.isfinite(value) for value in embedding)
    assert response.items[0].semantic_distance == 0.25


def test_nonblank_preference_is_nfc_normalized_before_the_single_embedding_call() -> None:
    result, anchor, _ = _task7_full_recommendation_result(semantic_distance=0.25)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )
    embedder = FakeQueryEmbeddingClient()

    _task7_call(
        _task7_service(repository, embedding_client=embedder),
        "recommendations",
        _task7_recommendation_request(preference="  Cafe\u0301  "),
    )

    assert embedder.calls == ["Café"]


def test_recommendation_inclusive_maximum_bounds_are_accepted_exactly() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: anchor},
    )
    embedder = FakeQueryEmbeddingClient()
    required = tuple(f"genre:g{index}" for index in range(8))
    excluded = tuple(f"movie:task7_max_{index}" for index in range(32))
    preference = "界" * 500

    response = _task7_call(
        _task7_service(repository, embedding_client=embedder),
        "recommendations",
        _task7_recommendation_request(
            required_entity_ids=required,
            release_year_min=1888,
            release_year_max=2100,
            data_tiers=("S", "A", "B"),
            preference=preference,
            excluded_movie_entity_ids=excluded,
            limit=8,
        ),
    )

    assert response.items == ()
    assert embedder.calls == [preference]
    kwargs = repository.calls[-1][2]
    assert kwargs["required_entity_ids"] == required
    assert kwargs["release_year_min"] == 1888
    assert kwargs["release_year_max"] == 2100
    assert kwargs["data_tiers"] == ("S", "A", "B")
    assert kwargs["excluded_movie_entity_ids"] == tuple(sorted((MOVIE_ID, *excluded)))
    assert len(kwargs["excluded_movie_entity_ids"]) == 33
    assert kwargs["limit"] == 8


def test_recommendation_service_forwards_the_exact_public_minimum_limit() -> None:
    first, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A")
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((first,))
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    response = _task7_call(
        _task7_service(repository),
        "recommendations",
        _task7_recommendation_request(limit=1),
    )

    assert [item.entity.entity_id for item in response.items] == ["movie:1985_TASK7_A"]
    assert repository.calls[-1][2]["limit"] == 1


def test_recommendation_service_rejects_more_final_items_than_the_public_limit() -> None:
    first, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A")
    second, _ = _task7_single_reason_row("movie:1985_TASK7_B", "B")
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((first, second))
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(limit=1),
        )

    assert repository.calls[-1][2]["limit"] == 1


@pytest.mark.parametrize(
    "vector",
    [
        [0.1] * 767,
        [0.1] * 769,
        [0.1] * 767 + [float("nan")],
        [0.1] * 767 + [float("inf")],
        [0.1] * 767 + [True],
        [0.1] * 767 + [1],
        "0.1," * 768,
        object(),
    ],
)
def test_invalid_embedding_results_fail_redacted_before_recommendation_query(
    vector: object,
) -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: anchor},
    )
    embedder = FakeQueryEmbeddingClient(vector=vector)

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository, embedding_client=embedder),
            "recommendations",
            _task7_recommendation_request(preference="動作"),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None
    assert embedder.calls == ["動作"]
    assert [call[0] for call in repository.calls] == ["get_entity"]


def test_embedding_provider_failure_is_redacted_without_retained_cause() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(entities_by_id={MOVIE_ID: anchor})
    embedder = FakeQueryEmbeddingClient(
        failure=RuntimeError("postgresql://admin:secret@host/db gs://private/object")
    )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository, embedding_client=embedder),
            "recommendations",
            _task7_recommendation_request(preference="動作"),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


@pytest.mark.parametrize(
    "distance",
    [float("nan"), float("inf"), -0.01, 2.01, True, 1, _Task7Int(1)],
)
def test_invalid_provider_semantic_distances_fail_redacted(
    distance: object,
) -> None:
    result, anchor, _ = _task7_full_recommendation_result(semantic_distance=0.2)
    object.__setattr__(result.items[0], "semantic_distance", distance)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository, embedding_client=FakeQueryEmbeddingClient()),
            "recommendations",
            _task7_recommendation_request(preference="動作"),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None


def test_same_role_score_reason_caps_additional_counts_and_edge_pairs_are_exact() -> None:
    result, anchor, selected = _task7_full_recommendation_result()
    posters = FakePosterRepository(
        {
            TASK7_CANDIDATE_ID.removeprefix("movie:"): _asset(
                TASK7_CANDIDATE_ID.removeprefix("movie:")
            )
        }
    )
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    response = _task7_call(
        _task7_service(repository, posters=posters),
        "recommendations",
        _task7_recommendation_request(),
    )

    winner = response.items[0]
    assert winner.entity.entity_id == TASK7_CANDIDATE_ID
    assert winner.entity.poster_url == f"/api/posters/{TASK7_CANDIDATE_ID.removeprefix('movie:')}"
    assert winner.graph_score == 5 + 4 + 2 * 3 + 2
    assert winner.semantic_distance is None
    assert [reason.component for reason in winner.reasons] == [
        "shared_director",
        "shared_screenwriter",
        "shared_cast",
        "shared_genre",
    ]
    assert [reason.additional_shared_count for reason in winner.reasons] == [1, 1, 1, 1]
    internal_reasons = {reason.component: reason for reason in result.items[0].reasons}
    for reason in winner.reasons:
        expected = selected[reason.component]
        internal = internal_reasons[reason.component]
        assert [item.entity.entity_id for item in reason.contributors] == [
            item.record.entity_id for item in expected
        ]
        assert [item.entity.canonical_label for item in reason.contributors] == [
            item.record.canonical_label for item in expected
        ]
        assert [item.anchor_edge_id for item in reason.contributors] == [
            item.anchor_edge.edge_id for item in internal.contributors
        ]
        assert [item.candidate_edge_id for item in reason.contributors] == [
            item.candidate_edge.edge_id for item in internal.contributors
        ]
    serialized = response.to_dict()
    assert (
        serialized["items"][0]["reasons"][0]["contributors"][0]["entity"]["canonical_label"]
        == "洪金寶"
    )
    assert "sql" not in str(serialized).casefold()


def test_recommendations_to_dict_is_the_complete_json_safe_ui_contract() -> None:
    result, anchor, _ = _task7_full_recommendation_result()
    candidate = result.items[0].candidate
    movie_id = candidate.record.entity_id.removeprefix("movie:")
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )
    response = _task7_call(
        _task7_service(
            repository,
            posters=FakePosterRepository({movie_id: _asset(movie_id)}),
        ),
        "recommendations",
        _task7_recommendation_request(limit=1),
    )

    expected_reasons: list[dict[str, object]] = []
    for reason in result.items[0].reasons:
        expected_reasons.append(
            {
                "component": reason.component,
                "contributors": [
                    {
                        "entity": _expected_public_entity_dict(contributor.shared_entity),
                        "anchor_edge_id": contributor.anchor_edge.edge_id,
                        "candidate_edge_id": contributor.candidate_edge.edge_id,
                    }
                    for contributor in reason.contributors
                ],
                "additional_shared_count": reason.total_shared_count - len(reason.contributors),
            }
        )
    expected = {
        "projection_id": BINDING.projection_id,
        "projection_digest": BINDING.projection_digest,
        "rag_release_id": BINDING.rag_release_id,
        "anchor_entity_id": MOVIE_ID,
        "items": [
            {
                "entity": _expected_public_entity_dict(
                    candidate, poster_url=f"/api/posters/{movie_id}"
                ),
                "graph_score": 17,
                "reasons": expected_reasons,
                "semantic_distance": None,
            }
        ],
    }
    serialized = response.to_dict()

    assert serialized == expected
    assert "total_shared_count" not in str(serialized)
    assert json.loads(json.dumps(serialized, ensure_ascii=False)) == expected
    serialized_item = cast(dict[str, object], cast(list[object], serialized["items"])[0])
    serialized_reason = cast(dict[str, object], cast(list[object], serialized_item["reasons"])[0])
    serialized_contributor = cast(
        dict[str, object], cast(list[object], serialized_reason["contributors"])[0]
    )
    cast(dict[str, object], serialized_contributor["entity"])["canonical_label"] = "forged"
    serialized_item["reasons"] = []
    assert response.to_dict() == expected


def test_recommendation_filters_and_verified_path_are_forwarded_without_implicit_path_filters() -> (
    None
):
    entities, edges = _task7_path_chain(3)
    anchor, _person, _path_movie, path_genre = entities
    required_filter = genre_entity_id("犯罪")
    required_ids = (required_filter, OTHER_PERSON_ID)
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: anchor},
        recommendation_path_snapshot=_task7_recommendation_path(entities, edges),
    )
    path = GraphPathSelection(
        tuple(entity.record.entity_id for entity in entities),
        tuple(edge.edge_id for edge in edges),
    )

    response = _task7_call(
        _task7_service(repository),
        "recommendations",
        _task7_recommendation_request(
            path=path,
            required_entity_ids=required_ids,
            release_year_min=1970,
            release_year_max=1990,
            data_tiers=("S", "B"),
            excluded_movie_entity_ids=(OTHER_MOVIE_ID,),
            limit=3,
        ),
    )

    assert response.items == ()
    names = [call[0] for call in repository.calls]
    assert "load_recommendation_path" in names
    assert "load_path" not in names
    assert names[-1] == "recommend_movies"
    _, path_args, path_kwargs = next(
        call for call in repository.calls if call[0] == "load_recommendation_path"
    )
    assert path_args == (BINDING, path.entity_ids, path.edge_ids)
    assert path_kwargs == {}
    _, args, kwargs = repository.calls[-1]
    assert args == (BINDING, MOVIE_ID)
    assert kwargs["required_entity_ids"] == required_ids
    assert PERSON_ID not in kwargs["required_entity_ids"]
    assert path_genre.record.entity_id not in kwargs["required_entity_ids"]
    assert kwargs["release_year_min"] == 1970
    assert kwargs["release_year_max"] == 1990
    assert kwargs["data_tiers"] == ("S", "B")
    assert kwargs["excluded_movie_entity_ids"] == tuple(
        sorted((MOVIE_ID, OTHER_MOVIE_ID, TASK7_CANDIDATE_ID))
    )
    assert kwargs["limit"] == 3


def test_public_cap_32_plus_four_entity_path_stays_within_effective_cap_36() -> None:
    entities, edges = _task7_path_chain(3)
    explicit = tuple(f"movie:task7_explicit_{index}" for index in range(32))
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: entities[0]},
        recommendation_path_snapshot=_task7_recommendation_path(entities, edges),
    )
    selection = GraphPathSelection(
        tuple(entity.record.entity_id for entity in entities),
        tuple(edge.edge_id for edge in edges),
    )

    response = _task7_call(
        _task7_service(repository),
        "recommendations",
        _task7_recommendation_request(
            path=selection,
            excluded_movie_entity_ids=explicit,
            limit=8,
        ),
    )

    assert response.items == ()
    effective = repository.calls[-1][2]["excluded_movie_entity_ids"]
    assert type(effective) is tuple
    assert len(effective) == 34
    assert set(effective) == {*explicit, MOVIE_ID, TASK7_CANDIDATE_ID}
    assert repository.calls[-1][2]["limit"] == 8


def test_recommendation_path_with_missing_canonical_entity_is_not_found() -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: anchor},
        recommendation_path_snapshot=None,
    )
    path = GraphPathSelection((MOVIE_ID, PERSON_ID), (SHA_B,))

    with pytest.raises(GraphQueryNotFoundError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(path=path),
        )

    assert "recommend_movies" not in [call[0] for call in repository.calls]
    assert [call[0] for call in repository.calls] == [
        "get_entity",
        "load_recommendation_path",
    ]


@pytest.mark.parametrize("defect", ["subclass", "lookalike", "mutable_entities"])
def test_recommendation_path_reload_requires_the_exact_immutable_task7_shape(
    defect: str,
) -> None:
    entities, edges = _task7_path_chain(3)
    snapshot = _task7_recommendation_path(entities, edges)
    if defect == "subclass":
        snapshot_type = _task7_type(kg_db_module, "GraphRecommendationPathSnapshot")
        snapshot = type("GraphRecommendationPathSnapshotSubclass", (snapshot_type,), {})(
            entities, edges
        )
    elif defect == "lookalike":

        class PathLookalike:
            pass

        snapshot = PathLookalike()
        object.__setattr__(snapshot, "entities", entities)
        object.__setattr__(snapshot, "edges", edges)
    else:
        object.__setattr__(snapshot, "entities", list(entities))
    selection = GraphPathSelection(
        tuple(entity.record.entity_id for entity in entities),
        tuple(edge.edge_id for edge in edges),
    )
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: entities[0]},
        recommendation_path_snapshot=snapshot,
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(path=selection),
        )

    assert "recommend_movies" not in [call[0] for call in repository.calls]


@pytest.mark.parametrize("violation", ["anchor", "path", "explicit", "year_min"])
def test_recommendations_reject_one_request_relative_output_violation(
    violation: str,
) -> None:
    request_overrides: dict[str, object] = {}
    recommendation_path: object | None = None
    if violation == "path":
        entities, edges = _task7_path_chain(3)
        anchor, shared, candidate, _genre = entities
        contributor = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")(
            shared, edges[0], edges[1]
        )
        reason = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")(
            "shared_director", (contributor,), 1, (shared,)
        )
        row = _task7_type(kg_db_module, "GraphRecommendationRow")(candidate, 5, (reason,), None)
        recommendation_path = _task7_recommendation_path(entities, edges)
        request_overrides["path"] = GraphPathSelection(
            tuple(entity.record.entity_id for entity in entities),
            tuple(edge.edge_id for edge in edges),
        )
    elif violation == "anchor":
        anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
        shared = _task7_related_entity("袁和平")
        edge = _task7_edge(anchor, shared, "DIRECTED_BY")
        contributor = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")(
            shared, edge, edge
        )
        reason = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")(
            "shared_director", (contributor,), 1, (shared,)
        )
        row = _task7_type(kg_db_module, "GraphRecommendationRow")(anchor, 5, (reason,), None)
    else:
        row, anchor = _task7_single_reason_row(TASK7_CANDIDATE_ID, "候選電影")
        if violation == "explicit":
            request_overrides["excluded_movie_entity_ids"] = (TASK7_CANDIDATE_ID,)
        else:
            request_overrides["release_year_min"] = 1990
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((row,))
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
        recommendation_path_snapshot=recommendation_path,
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(**request_overrides),
        )


def test_recommendation_final_order_is_score_then_distance_then_movie_id() -> None:
    row_a, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A", semantic_distance=0.25)
    row_b, _ = _task7_single_reason_row("movie:1985_TASK7_B", "B", semantic_distance=0.10)
    row_c, _ = _task7_single_reason_row(
        "movie:1985_TASK7_C",
        "C",
        component="shared_screenwriter",
        semantic_distance=0.01,
    )
    ordered = (row_b, row_a, row_c)
    result = _task7_type(kg_db_module, "GraphRecommendationResult")(ordered)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    response = _task7_call(
        _task7_service(repository, embedding_client=FakeQueryEmbeddingClient()),
        "recommendations",
        _task7_recommendation_request(preference="喜劇"),
    )

    assert [item.entity.entity_id for item in response.items] == [
        "movie:1985_TASK7_B",
        "movie:1985_TASK7_A",
        "movie:1985_TASK7_C",
    ]
    assert [item.graph_score for item in response.items] == [5, 5, 4]
    assert [item.semantic_distance for item in response.items] == [0.10, 0.25, 0.01]


@pytest.mark.parametrize(
    "defect",
    [
        "wrong_score",
        "zero_score",
        "score_bool",
        "score_subclass",
        "reason_order",
        "unknown_component",
        "contributor_cap",
        "contributor_order",
        "omitted_component",
        "underfilled_cap",
        "noncanonical_prefix",
        "duplicate_contributor",
        "wrong_paired_edge",
        "total_below_contributors",
        "total_bool",
        "total_subclass",
        "cross_role",
        "duplicate_candidate",
    ],
)
def test_recommendations_reject_one_provider_evidence_defect_at_a_time(defect: str) -> None:
    result, anchor, _ = _task7_full_recommendation_result()
    row = result.items[0]

    if defect == "wrong_score":
        object.__setattr__(row, "graph_score", 18)
    elif defect == "zero_score":
        object.__setattr__(row, "graph_score", 0)
    elif defect == "score_bool":
        object.__setattr__(row, "graph_score", True)
    elif defect == "score_subclass":
        object.__setattr__(row, "graph_score", _Task7Int(17))
    elif defect == "reason_order":
        object.__setattr__(row, "reasons", tuple(reversed(row.reasons)))
    elif defect == "unknown_component":
        object.__setattr__(row.reasons[0], "component", "shared_actor")
    elif defect == "contributor_cap":
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        candidate = row.candidate
        shared = tuple(
            sorted(
                (_task7_related_entity(label) for label in ("成龍", "元彪", "洪金寶", "林正英")),
                key=lambda entity: (
                    entity.record.canonical_label.encode("utf-8"),
                    entity.record.entity_id,
                ),
            )
        )
        contributor_type = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")
        object.__setattr__(
            reason,
            "contributors",
            tuple(
                contributor_type(
                    entity,
                    _task7_edge(anchor, entity, "ACTED_IN"),
                    _task7_edge(candidate, entity, "ACTED_IN"),
                )
                for entity in shared
            ),
        )
    elif defect == "contributor_order":
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        object.__setattr__(reason, "contributors", tuple(reversed(reason.contributors)))
    elif defect == "omitted_component":
        object.__setattr__(row, "reasons", row.reasons[:-1])
        object.__setattr__(row, "graph_score", row.graph_score - 2)
    elif defect == "underfilled_cap":
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        object.__setattr__(reason, "contributors", reason.contributors[:2])
    elif defect == "noncanonical_prefix":
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        first, second, _third = reason.contributors
        omitted = reason.ordered_shared_entities[-1]
        contributor_type = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")
        replacement = contributor_type(
            omitted,
            _task7_edge(anchor, omitted, "ACTED_IN"),
            _task7_edge(row.candidate, omitted, "ACTED_IN"),
        )
        object.__setattr__(reason, "contributors", (first, second, replacement))
    elif defect == "duplicate_contributor":
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        first, second, _third = reason.contributors
        object.__setattr__(reason, "contributors", (first, first, second))
    elif defect == "wrong_paired_edge":
        reason = row.reasons[0]
        contributor = reason.contributors[0]
        other_candidate = _task7_movie_entity(
            "movie:1986_OTHER_CANDIDATE",
            "另一候選",
            director=contributor.shared_entity.record.canonical_label,
        )
        object.__setattr__(
            contributor,
            "candidate_edge",
            _task7_edge(other_candidate, contributor.shared_entity, "DIRECTED_BY"),
        )
    elif defect in {"total_below_contributors", "total_bool", "total_subclass"}:
        reason = next(item for item in row.reasons if item.component == "shared_cast")
        invalid_total: object
        if defect == "total_below_contributors":
            invalid_total = 2
        elif defect == "total_bool":
            invalid_total = True
        else:
            invalid_total = _Task7Int(4)
        object.__setattr__(reason, "total_shared_count", invalid_total)
    elif defect == "cross_role":
        anchor = _task7_movie_entity(
            MOVIE_ID,
            "醉拳",
            release_date="1978-10-05",
            director="袁和平",
            screenwriter="黃炳耀",
        )
        candidate = _task7_movie_entity(
            TASK7_CANDIDATE_ID,
            "候選電影",
            director="袁和平",
            screenwriter="袁和平",
        )
        shared_entity = _task7_related_entity("袁和平")
        contributor = _task7_type(kg_db_module, "GraphRecommendationContributorSnapshot")(
            shared_entity,
            _task7_edge(anchor, shared_entity, "DIRECTED_BY"),
            _task7_edge(candidate, shared_entity, "DIRECTED_BY"),
        )
        reason = _task7_type(kg_db_module, "GraphRecommendationReasonSnapshot")(
            "shared_director", (contributor,), 1, (shared_entity,)
        )
        cross_role_row = _task7_type(kg_db_module, "GraphRecommendationRow")(
            candidate, 5, (reason,), None
        )
        result = _task7_type(kg_db_module, "GraphRecommendationResult")((cross_role_row,))
        object.__setattr__(
            contributor,
            "candidate_edge",
            _task7_edge(candidate, shared_entity, "WRITTEN_BY"),
        )
    else:
        object.__setattr__(result, "items", (row, row))

    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )
    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(),
        )

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None


def test_recommendations_recheck_requested_tier_against_provider_rows() -> None:
    row, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A")
    object.__setattr__(row, "data_tier", "A")
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((row,))
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(data_tiers=("S",)),
        )


def test_recommendations_reject_semantic_distance_when_preference_is_blank() -> None:
    row, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A", semantic_distance=0.25)
    result = _task7_type(kg_db_module, "GraphRecommendationResult")((row,))
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository),
            "recommendations",
            _task7_recommendation_request(),
        )


@pytest.mark.parametrize("ordering_defect", ["score", "distance", "movie_id"])
def test_recommendations_reject_each_final_ordering_defect_separately(
    ordering_defect: str,
) -> None:
    preference = ""
    embedder: object | None = None
    if ordering_defect == "score":
        higher, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A")
        lower, _ = _task7_single_reason_row(
            "movie:1985_TASK7_B", "B", component="shared_screenwriter"
        )
        correct_rows = (higher, lower)
        rows = (lower, higher)
    elif ordering_defect == "distance":
        farther, anchor = _task7_single_reason_row(
            "movie:1985_TASK7_A", "A", semantic_distance=0.25
        )
        nearer, _ = _task7_single_reason_row("movie:1985_TASK7_B", "B", semantic_distance=0.10)
        correct_rows = (nearer, farther)
        rows = (farther, nearer)
        preference = "喜劇"
        embedder = FakeQueryEmbeddingClient()
    else:
        first, anchor = _task7_single_reason_row("movie:1985_TASK7_A", "A")
        second, _ = _task7_single_reason_row("movie:1985_TASK7_B", "B")
        correct_rows = (first, second)
        rows = (second, first)
    result = _task7_type(kg_db_module, "GraphRecommendationResult")(correct_rows)
    object.__setattr__(result, "items", rows)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )

    with pytest.raises(GraphQueryUnavailableError):
        _task7_call(
            _task7_service(repository, embedding_client=embedder),
            "recommendations",
            _task7_recommendation_request(preference=preference),
        )


@pytest.mark.parametrize(
    ("endpoint", "operation"),
    [
        ("paths", "shortest_paths"),
        ("recommendations", "get_entity"),
        ("recommendations", "recommend_movies"),
    ],
)
def test_task7_each_repository_timeout_boundary_is_redacted(
    endpoint: str,
    operation: str,
) -> None:
    anchor = _task7_movie_entity(MOVIE_ID, "醉拳", release_date="1978-10-05")
    repository = FakeGraphRepository(
        recommendation_result=_task7_empty_recommendation_result(),
        entities_by_id={MOVIE_ID: anchor},
        failures={
            operation: TimeoutError(
                "postgresql://admin:secret@host/db C:\\private\\file gs://private/object"
            )
        },
    )
    request = _task7_paths_request() if endpoint == "paths" else _task7_recommendation_request()

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(_task7_service(repository), endpoint, request)

    assert str(captured.value) == "graph query is unavailable"
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None
    assert repository.calls[-1][0] == operation


@pytest.mark.parametrize("endpoint", ["paths", "recommendations"])
@pytest.mark.parametrize(
    "defect",
    [
        "foreign_release",
        "movie_payload_digest",
        "hostile_public_text",
        "alias_evidence",
        "edge_evidence",
        "provider_mutation",
    ],
)
def test_task7_endpoints_reuse_task6_entity_alias_edge_and_public_text_validation(
    endpoint: str,
    defect: str,
) -> None:
    if endpoint == "paths":
        entities, edges = _task7_path_chain(2)
        movie = entities[0]
        related = entities[1]
        edge = edges[0]
        path = _task7_shortest_path(entities, edges)
        repository = FakeGraphRepository(
            shortest_paths_result=_task7_shortest_paths_result((path,))
        )
        request = _task7_paths_request(
            target_entity_id=TASK7_CANDIDATE_ID,
            max_depth=2,
        )
    else:
        result, anchor, _ = _task7_full_recommendation_result()
        movie = result.items[0].candidate
        contributor = result.items[0].reasons[0].contributors[0]
        related = contributor.shared_entity
        edge = contributor.anchor_edge
        repository = FakeGraphRepository(
            recommendation_result=result,
            entities_by_id={MOVIE_ID: anchor},
        )
        request = _task7_recommendation_request()

    if defect == "foreign_release":
        object.__setattr__(related, "rag_release_id", "foreign-release")
    elif defect == "movie_payload_digest":
        payload = dict(cast(Mapping[str, object], movie.movie_payload))
        payload["chinese_title"] = "LEAK_SENTINEL"
        object.__setattr__(movie, "movie_payload", payload)
    elif defect == "hostile_public_text":
        payload = dict(cast(Mapping[str, object], movie.movie_payload))
        payload["data_source"] = "gs://private-bucket/LEAK_SENTINEL"
        object.__setattr__(movie, "movie_payload", payload)
        object.__setattr__(movie.record, "movie_payload_sha256", rag_movie_payload_sha256(payload))
    elif defect == "alias_evidence":
        object.__setattr__(related.aliases[0], "evidence_set_sha256", SHA_C)
    elif defect == "edge_evidence":
        object.__setattr__(edge, "edge_payload_sha256", SHA_C)
    else:

        class SplitItemsMapping(Mapping[str, object]):
            def __init__(self, safe: Mapping[str, object]) -> None:
                self._safe = dict(safe)

            def __getitem__(self, key: str) -> object:
                return self._safe[key]

            def __iter__(self) -> Iterator[str]:
                return iter(self._safe)

            def __len__(self) -> int:
                return len(self._safe)

            def items(self):  # type: ignore[no-untyped-def,override]
                return (
                    (
                        key,
                        "gs://private-bucket/LEAK_SENTINEL" if key == "data_source" else value,
                    )
                    for key, value in self._safe.items()
                )

        object.__setattr__(
            movie,
            "movie_payload",
            SplitItemsMapping(cast(Mapping[str, object], movie.movie_payload)),
        )

    with pytest.raises(GraphQueryUnavailableError) as captured:
        _task7_call(_task7_service(repository), endpoint, request)

    assert str(captured.value) == "graph query is unavailable"
    assert "LEAK_SENTINEL" not in str(captured.value)
    assert "gs://" not in str(captured.value)
    assert captured.value.__cause__ is None


@pytest.mark.parametrize("endpoint", ["paths", "recommendations"])
def test_task7_poster_provider_corruption_degrades_without_hiding_graph_results(
    endpoint: str,
) -> None:
    class ExplodingPosterAsset(Mapping[str, object]):
        def __getitem__(self, key: str) -> object:
            raise RuntimeError(f"LEAK_SENTINEL gs://private/{key}")

        def __iter__(self) -> Iterator[str]:
            raise RuntimeError("LEAK_SENTINEL gs://private/object")

        def __len__(self) -> int:
            return 9

    if endpoint == "paths":
        entities, edges = _task7_path_chain(2)
        result = _task7_shortest_paths_result((_task7_shortest_path(entities, edges),))
        anchor_id = entities[0].record.entity_id.removeprefix("movie:")
        candidate_id = entities[2].record.entity_id.removeprefix("movie:")
        posters = FakePosterRepository(
            {
                anchor_id: ExplodingPosterAsset(),
                candidate_id: _asset(candidate_id),
            }
        )
        repository = FakeGraphRepository(shortest_paths_result=result)
        response = _task7_call(
            _task7_service(repository, posters=posters),
            endpoint,
            _task7_paths_request(
                target_entity_id=entities[-1].record.entity_id,
                max_depth=2,
            ),
        )
        by_id = {entity.entity_id: entity.poster_url for entity in response.paths[0].entities}
        assert by_id[entities[0].record.entity_id] is None
        assert by_id[entities[2].record.entity_id] == f"/api/posters/{candidate_id}"
    else:
        result, anchor, _ = _task7_full_recommendation_result()
        candidate_id = result.items[0].candidate.record.entity_id.removeprefix("movie:")
        posters = FakePosterRepository({candidate_id: ExplodingPosterAsset()})
        repository = FakeGraphRepository(
            recommendation_result=result,
            entities_by_id={MOVIE_ID: anchor},
        )
        response = _task7_call(
            _task7_service(repository, posters=posters),
            endpoint,
            _task7_recommendation_request(),
        )
        assert response.items[0].entity.poster_url is None

    serialized = response.to_dict()
    assert "LEAK_SENTINEL" not in str(serialized)
    assert "gs://" not in str(serialized)


def test_recommendations_never_touch_generation_or_pdf_spies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExplodingGenerationSpy:
        touches = 0

        def __call__(self, *_args: object, **_kwargs: object) -> object:
            type(self).touches += 1
            raise AssertionError("GENERATION_OR_PDF_TOUCHED")

        generate = __call__
        generate_grounded = __call__

    spy = ExplodingGenerationSpy()
    for name in (
        "VertexGenerationClient",
        "GenerationClient",
        "generate",
        "generate_grounded",
        "search_pdf_passages",
        "pdf_passages",
    ):
        monkeypatch.setattr(kg_query_module, name, spy, raising=False)
    result, anchor, _ = _task7_full_recommendation_result(semantic_distance=0.2)
    repository = FakeGraphRepository(
        recommendation_result=result,
        entities_by_id={MOVIE_ID: anchor},
    )
    embedder = FakeQueryEmbeddingClient()

    response = _task7_call(
        _task7_service(repository, embedding_client=embedder),
        "recommendations",
        _task7_recommendation_request(preference="動作"),
    )

    assert len(response.items) == 1
    assert embedder.calls == ["動作"]
    assert ExplodingGenerationSpy.touches == 0
