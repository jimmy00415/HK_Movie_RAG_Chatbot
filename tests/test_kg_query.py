from __future__ import annotations

import ast
import base64
import hashlib
import hmac
from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError, dataclass, field
from pathlib import Path
from typing import cast

import pytest

from hk_movie_rag.kg_canonical import canonical_json_bytes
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
from hk_movie_rag.kg_query import (
    GraphNeighborhoodRequest,
    GraphPathSelection,
    GraphQueryNotFoundError,
    GraphQueryService,
    GraphQueryUnavailableError,
    GraphQueryValidationError,
    GraphSearchRequest,
    PublicGraphAlias,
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
PERSON_ID = f"person-name:{'1' * 64}"
OTHER_PERSON_ID = f"person-name:{'2' * 64}"
GENRE_ID = "genre:Action"
MOVIE_ID = "movie:1978_ZQ_001"
OTHER_MOVIE_ID = "movie:1982_ZJPD_001"
PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
CURSOR_KEY = bytes.fromhex("22" * 32)


def _movie_payload(
    movie_id: str, label: str, release_date: str = "1978-10-05"
) -> dict[str, object]:
    return {
        "record_kind": "movie",
        "movie_id": movie_id,
        "chinese_title": label,
        "english_title": "Drunken Master",
        "release_date": release_date,
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "吳思遠",
        "cast": "成龍",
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
) -> GraphEntitySnapshot:
    if entity_id.startswith("movie:"):
        bare_id = entity_id.removeprefix("movie:")
        movie_payload = _movie_payload(bare_id, label, release_date)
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
        return GraphEntitySnapshot(record, (), movie_payload, rag_release_id)
    if entity_id.startswith("person-name:"):
        record = GraphEntityRecord(
            projection_id=projection_id,
            entity_id=entity_id,
            entity_type="person",
            canonical_label=label,
            canonical_key=label.casefold(),
            identity_status="name_only",
            movie_payload_sha256=None,
            evidence_set_sha256=SHA_B,
            payload={},
        )
        return GraphEntitySnapshot(record, (), None, rag_release_id)
    record = GraphEntityRecord(
        projection_id=projection_id,
        entity_id=entity_id,
        entity_type="genre",
        canonical_label=label,
        canonical_key=label.casefold(),
        identity_status="authoritative",
        movie_payload_sha256=None,
        evidence_set_sha256=SHA_B,
        payload={},
    )
    return GraphEntitySnapshot(record, (), None, rag_release_id)


def _alias(
    entity_id: str = MOVIE_ID,
    *,
    label: str = "Drunken Master",
    source_field: GraphSourceField = "english_title",
    source_movie_id: str = "1978_ZQ_001",
) -> GraphAliasRecord:
    occurrence = GraphOccurrenceRecord(
        source_movie_id=source_movie_id,
        source_field=source_field,
        source_position=0,
        source_label=label,
        source_value_sha256=SHA_B,
    )
    return GraphAliasRecord(
        projection_id=BINDING.projection_id,
        alias_id=hashlib.sha256(f"{entity_id}:{label}".encode()).hexdigest(),
        entity_id=entity_id,
        source_label=label,
        normalized_exact_key=label.casefold(),
        simplified_query_key=label.casefold(),
        source_fields=(source_field,),
        occurrence_count=1,
        source_occurrences=(occurrence,),
        evidence_set_sha256=SHA_C,
    )


def _edge(
    edge_id: str = SHA_B,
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
    return GraphEdgeRecord(
        projection_id=BINDING.projection_id,
        edge_id=edge_id,
        rag_release_id=BINDING.rag_release_id,
        subject_entity_id=subject,
        predicate=predicate,
        object_entity_id=object_,
        source_movie_id=(subject if subject.startswith("movie:") else object_).removeprefix(
            "movie:"
        ),
        source_field=source_field,
        source_value_sha256=SHA_C,
        source_token_positions=(0,),
        occurrence_count=1,
        edge_payload_sha256=hashlib.sha256(edge_id.encode()).hexdigest(),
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
        simplified_collision=False,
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
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = field(default_factory=list)
    failure: Exception | None = None

    def _record(self, name: str, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        self.calls.append((name, args, kwargs))
        if self.failure is not None:
            raise self.failure

    def search_entities(self, *args: object, **kwargs: object) -> GraphSearchPage:
        self._record("search_entities", args, dict(kwargs))
        return self.search_page

    def get_entity(self, *args: object, **kwargs: object) -> GraphEntitySnapshot | None:
        self._record("get_entity", args, dict(kwargs))
        return self.entity_snapshot

    def load_path(self, *args: object, **kwargs: object) -> GraphPathSnapshot:
        self._record("load_path", args, dict(kwargs))
        assert self.path_snapshot is not None
        return self.path_snapshot

    def neighborhood(self, *args: object, **kwargs: object) -> GraphNeighborhoodPage:
        self._record("neighborhood", args, dict(kwargs))
        return self.neighborhood_page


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
        repository=repository,
        poster_repository=posters or FakePosterRepository(),
        cursor_codec=GraphCursorCodec(CURSOR_KEY, clock=lambda: now),
    )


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
    alias = _alias()
    entity = _entity()
    entity = GraphEntitySnapshot(
        entity.record, (alias,), entity.movie_payload, entity.rag_release_id
    )
    row = GraphSearchRow(
        entity=entity,
        match_kind="query_key",
        matched_aliases=(alias,),
        simplified_collision=True,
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
    assert value["items"][0]["simplified_collision"] is True  # type: ignore[index]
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
        False,
        (3, "movie", "醉拳", MOVIE_ID),
    )
    empty_matches = GraphSearchRow(
        valid.entity,
        "exact_source_label",
        (),
        False,
        (0, "movie", "醉拳", MOVIE_ID),
    )
    unrelated = _search_row(_entity(label="Not Related"))

    for row in (wrong_kind, empty_matches, unrelated):
        repository = FakeGraphRepository(search_page=GraphSearchPage((row,), None))
        with pytest.raises(GraphQueryUnavailableError):
            _service(repository).search(GraphSearchRequest("醉拳"))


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


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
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
    ["../secret", "gs://bucket/object", "movie:has space", "ｍｏｖｉｅ:x", "x" * 257],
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
        path=GraphPathSelection((MOVIE_ID, PERSON_ID), (SHA_B,)),
        predicates=("ACTED_IN", "DIRECTED_BY"),
        page_size=30,
    )

    response = _service(repository).neighborhood(request)

    assert [call[0] for call in repository.calls] == ["load_path", "neighborhood"]
    assert MOVIE_ID in {group.entity.entity_id for group in response.groups}
    repeated = next(group for group in response.groups if group.entity.entity_id == MOVIE_ID)
    assert repeated.edges[0].edge_id == SHA_B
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

    assert [edge.edge_id for edge in response.groups[0].edges] == ["3" * 64, "4" * 64]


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
                    _edge(
                        hashlib.sha256(f"{index}:{edge_index}".encode()).hexdigest(),
                        subject=PERSON_ID,
                        predicate="ACTED_IN",
                        object_=movie_id,
                    )
                    for edge_index in range(4)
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


def test_neighborhood_30_groups_120_edges_uses_four_poster_chunks() -> None:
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
            ("ACTED_IN",),
            30,
        )
    )

    assert len(response.groups) == 30
    assert sum(len(group.edges) for group in response.groups) == 120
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


def test_query_module_has_no_ai_vector_or_fuzzy_reachability() -> None:
    source = Path("src/hk_movie_rag/kg_query.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name.casefold()
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    forbidden = ("vertex", "gemini", "embedding", "vector", "fuzzy")

    assert all(not any(word in name for word in forbidden) for name in imported)
