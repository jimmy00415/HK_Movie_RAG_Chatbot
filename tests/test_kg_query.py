from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import inspect
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import FrozenInstanceError, dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import cast

import pytest

import hk_movie_rag.kg_cursor as kg_cursor_module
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
PREDICATES = ("ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY")
CURSOR_KEY = bytes.fromhex("22" * 32)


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
            repository=repository,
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
                repository=repository,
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


def test_task6_modules_have_no_ai_vector_or_fuzzy_import_reachability() -> None:
    imported: set[str] = set()
    for path in (
        Path("src/hk_movie_rag/kg_cursor.py"),
        Path("src/hk_movie_rag/kg_query.py"),
        Path("src/hk_movie_rag/kg_db.py"),
    ):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.casefold() for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module is not None:
                    imported.add(node.module.casefold())
                imported.update(alias.name.casefold() for alias in node.names)
    forbidden = (
        "vertex",
        "gemini",
        "embed",
        "embedding",
        "generate",
        "generation",
        "vector",
        "fuzzy",
    )

    assert all(not any(word in name for word in forbidden) for name in imported)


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

    assert tuple(inspect.signature(GraphQueryService).parameters) == (
        "binding",
        "repository",
        "poster_repository",
        "cursor_codec",
    )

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
