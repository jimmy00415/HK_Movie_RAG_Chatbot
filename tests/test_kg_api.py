"""Authenticated HTTP boundary contracts for the six Graph Atlas routes."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from hk_movie_rag.demo_api import DemoConfigurationError
from hk_movie_rag.kg_api import (
    GraphExplainRequest,
    GraphNeighborhoodRequest,
    GraphPathSelection,
    GraphPathsRequest,
    GraphRecommendationRequest,
    GraphSearchQuery,
    GraphServiceFacade,
    create_graph_router,
)
from hk_movie_rag.kg_db import GraphBinding
from hk_movie_rag.kg_grounding import GraphEdgeEvidence, GraphExplanation
from hk_movie_rag.kg_query import (
    GraphNeighborhoodRequest as QueryGraphNeighborhoodRequest,
)
from hk_movie_rag.kg_query import (
    GraphPathsRequest as QueryGraphPathsRequest,
)
from hk_movie_rag.kg_query import (
    GraphQueryNotFoundError,
    GraphQueryUnavailableError,
    GraphQueryValidationError,
)
from hk_movie_rag.kg_query import (
    GraphRecommendationRequest as QueryGraphRecommendationRequest,
)
from hk_movie_rag.kg_query import (
    GraphSearchRequest as QueryGraphSearchRequest,
)
from hk_movie_rag.kg_runtime import GraphRuntimeBinding
from hk_movie_rag.rag_payload import rag_movie_payload_sha256
from hk_movie_rag.rag_query import EvidencePassage

PROJECTION_ID = "v1.2-kg1"
RAG_RELEASE_ID = "v1.2-demo"
PROJECTION_DIGEST = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
MANIFEST_SHA256 = "33a76cf20bea22eb3b39a6752c3515ce2a31015a183d55c4469e2c1e366ff1e4"
ASSET_SHA256 = "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051"
MOVIE_ID = "movie:1978_ZQ_001"
OTHER_MOVIE_ID = "movie:1982_ZJPD_001"
PERSON_ID = f"person-name:{'1' * 64}"
GENRE_ID = "genre:%E5%8B%95%E4%BD%9C"
EDGE_ID = "2" * 64
EDGE_ID_2 = "3" * 64
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")

BINDING = GraphRuntimeBinding(
    projection_id=PROJECTION_ID,
    rag_release_id=RAG_RELEASE_ID,
    projection_digest=PROJECTION_DIGEST,
    manifest_file_sha256=MANIFEST_SHA256,
    graph_asset_sha256=ASSET_SHA256,
)


def _movie_payload(movie_id: str = "1978_ZQ_001") -> dict[str, str]:
    return {
        "record_kind": "movie",
        "movie_id": movie_id,
        "chinese_title": "醉拳",
        "english_title": "Drunken Master",
        "release_date": "1978-10-05",
        "production_region": "香港",
        "director": "袁和平",
        "screenwriter": "袁和平",
        "cast": "成龍、袁小田",
        "genre": "動作、喜劇",
        "runtime_minutes": "111",
        "production_company": "思遠影業公司",
        "data_source": "governed fixture",
    }


def _entity(
    entity_id: str = MOVIE_ID,
    *,
    entity_type: str = "movie",
    label: str = "醉拳",
) -> dict[str, object]:
    movie = entity_type == "movie"
    bare_movie_id = entity_id.removeprefix("movie:")
    movie_payload = _movie_payload(bare_movie_id) if movie else None
    return {
        "projection_id": PROJECTION_ID,
        "projection_digest": PROJECTION_DIGEST,
        "rag_release_id": RAG_RELEASE_ID,
        "entity_id": entity_id,
        "entity_type": entity_type,
        "canonical_label": label,
        "identity_status": "name_only" if entity_type == "person" else "authoritative",
        "identity_caveat": (
            "Matched by exact governed credit name within this Release; "
            "same-name people may be combined."
            if entity_type == "person"
            else None
        ),
        "movie_payload_sha256": (
            rag_movie_payload_sha256(movie_payload) if movie_payload is not None else None
        ),
        "evidence_set_sha256": None if movie else "5" * 64,
        "aliases": [],
        "movie_payload": movie_payload,
        "poster_url": f"/api/posters/{bare_movie_id}" if movie else None,
    }


def _edge(
    edge_id: str = EDGE_ID,
    *,
    subject: str = MOVIE_ID,
    object_: str = PERSON_ID,
    predicate: str = "DIRECTED_BY",
    source_field: str = "director",
) -> dict[str, object]:
    return {
        "projection_id": PROJECTION_ID,
        "projection_digest": PROJECTION_DIGEST,
        "rag_release_id": RAG_RELEASE_ID,
        "edge_id": edge_id,
        "predicate": predicate,
        "subject_entity_id": subject,
        "object_entity_id": object_,
        "source_movie_id": "1978_ZQ_001",
        "source_field": source_field,
        "source_value_sha256": "6" * 64,
        "occurrence_count": 1,
        "edge_payload_sha256": "7" * 64,
    }


def _recommendation_item() -> dict[str, object]:
    return {
        "entity": _entity(OTHER_MOVIE_ID, label="醉拳（續作）"),
        "graph_score": 5,
        "reasons": [
            {
                "component": "shared_director",
                "contributors": [
                    {
                        "entity": _entity(PERSON_ID, entity_type="person", label="袁和平"),
                        "anchor_edge_id": EDGE_ID,
                        "candidate_edge_id": EDGE_ID_2,
                    }
                ],
                "additional_shared_count": 0,
            }
        ],
        "semantic_distance": None,
    }


@dataclass
class Result:
    payload: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return self.payload


class ThrowingResult:
    def to_dict(self) -> dict[str, object]:
        raise RuntimeError("postgresql://private/result")


class NonMappingResult:
    def to_dict(self) -> list[object]:
        return []


@dataclass
class FakeGraphService:
    failure: Exception | None = None
    calls: list[tuple[str, object]] = field(default_factory=list)
    payload_mutator: Callable[[str, dict[str, object]], None] | None = None

    def _result(self, name: str, payload: dict[str, object]) -> Result:
        if self.failure is not None:
            raise self.failure
        self.calls.append((name, payload.copy()))
        if self.payload_mutator is not None:
            self.payload_mutator(name, payload)
        return Result(payload)

    def search(self, request: QueryGraphSearchRequest) -> Result:
        self.calls.append(("search_request", request))
        return self._result(
            "search",
            {
                "projection_id": PROJECTION_ID,
                "projection_digest": PROJECTION_DIGEST,
                "rag_release_id": RAG_RELEASE_ID,
                "items": [
                    {
                        "entity": _entity(),
                        "match_kind": "exact_source_label",
                        "matched_aliases": [],
                        "simplified_collision": False,
                    }
                ],
                "next_cursor": None,
                "has_more": False,
            },
        )

    def entity(self, entity_id: str) -> Result:
        return self._result(
            "entity",
            {
                "projection_id": PROJECTION_ID,
                "projection_digest": PROJECTION_DIGEST,
                "rag_release_id": RAG_RELEASE_ID,
                "entity": _entity(entity_id),
            },
        )

    def neighborhood(self, request: QueryGraphNeighborhoodRequest) -> Result:
        self.calls.append(("neighborhood_request", request))
        return self._result(
            "neighborhood",
            {
                "projection_id": PROJECTION_ID,
                "projection_digest": PROJECTION_DIGEST,
                "rag_release_id": RAG_RELEASE_ID,
                "origin_entity_id": request.origin_entity_id,
                "expanded_entity_id": request.expanded_entity_id,
                "groups": [
                    {
                        "entity": _entity(),
                        "edges": [_edge()],
                    }
                ],
                "next_cursor": None,
                "has_more": False,
            },
        )

    def paths(self, request: QueryGraphPathsRequest) -> Result:
        self.calls.append(("paths_request", request))
        return self._result(
            "paths",
            {
                "projection_id": PROJECTION_ID,
                "projection_digest": PROJECTION_DIGEST,
                "rag_release_id": RAG_RELEASE_ID,
                "source_entity_id": request.source_entity_id,
                "target_entity_id": request.target_entity_id,
                "paths": [
                    {
                        "entities": [
                            _entity(),
                            _entity(PERSON_ID, entity_type="person", label="袁和平"),
                        ],
                        "edges": [_edge()],
                    }
                ],
                "incomplete": False,
            },
        )

    def recommendations(self, request: QueryGraphRecommendationRequest) -> Result:
        self.calls.append(("recommendations_request", request))
        return self._result(
            "recommendations",
            {
                "projection_id": PROJECTION_ID,
                "projection_digest": PROJECTION_DIGEST,
                "rag_release_id": RAG_RELEASE_ID,
                "anchor_entity_id": request.anchor_entity_id,
                "items": [],
            },
        )

    def explain(
        self,
        question: str,
        path_entity_ids: tuple[str, ...],
        path_edge_ids: tuple[str, ...],
    ) -> GraphExplanation:
        if self.failure is not None:
            raise self.failure
        self.calls.append(("explain", (question, path_entity_ids, path_edge_ids)))
        graph = GraphEdgeEvidence(
            evidence_id=f"graph:{EDGE_ID}",
            edge_id=EDGE_ID,
            predicate="DIRECTED_BY",
            subject_entity_id=MOVIE_ID,
            subject_label="醉拳",
            object_entity_id=PERSON_ID,
            object_label="袁和平",
            source_movie_id="1978_ZQ_001",
            source_field="director",
            source_value_sha256="6" * 64,
        )
        passage = EvidencePassage(
            passage_id="pdf:drunken:p2",
            movie_id="1978_ZQ_001",
            source_kind="pdf_page",
            body="PRIVATE EVIDENCE BODY",
            page_number=2,
            source_filename="S 級港片-醉拳.pdf",
            movie={"movie_id": "1978_ZQ_001", "private_mapping": "MUST NOT LEAK"},
            poster_available=True,
            distance=0.01,
        )
        return GraphExplanation(
            answer_markdown=(f"醉拳由袁和平執導。[graph:{EDGE_ID}][pdf:drunken:p2]"),
            citation_ids=(f"graph:{EDGE_ID}", "pdf:drunken:p2"),
            citations=(graph, passage),
            path_entity_ids=path_entity_ids,
            path_edge_ids=path_edge_ids,
        )


@dataclass
class GateState:
    authenticated: bool = True
    binding: GraphRuntimeBinding | None = BINDING
    service: FakeGraphService | None = field(default_factory=FakeGraphService)
    binding_failure: Exception | None = None
    service_failure: Exception | None = None
    order: list[str] = field(default_factory=list)


def _client(state: GateState) -> TestClient:
    app = FastAPI()

    def require_session(_request: Request) -> object:
        state.order.append("auth")
        if not state.authenticated:
            raise HTTPException(status_code=401, detail="authentication required")
        return object()

    def get_binding(_session: object) -> GraphRuntimeBinding | None:
        state.order.append("binding")
        if state.binding_failure is not None:
            raise state.binding_failure
        return state.binding

    def get_service(_session: object) -> FakeGraphService | None:
        state.order.append("service")
        if state.service_failure is not None:
            raise state.service_failure
        return state.service

    app.include_router(
        create_graph_router(
            require_session=require_session,
            get_graph_service=get_service,
            get_graph_binding=get_binding,
        )
    )
    return TestClient(app, base_url="https://testserver")


def _assert_graph_error(
    response: Any,
    status_code: int,
    detail: str,
    *,
    bound: bool,
) -> dict[str, object]:
    assert response.status_code == status_code
    payload = response.json()
    expected = {"detail", "request_id"}
    if bound:
        expected.update({"projection_id", "projection_digest", "rag_release_id"})
    assert set(payload) == expected
    assert payload["detail"] == detail
    assert REQUEST_ID.fullmatch(payload["request_id"])
    if bound:
        assert payload["projection_id"] == PROJECTION_ID
        assert payload["projection_digest"] == PROJECTION_DIGEST
        assert payload["rag_release_id"] == RAG_RELEASE_ID
    return payload


def _valid_post_requests() -> dict[str, dict[str, object]]:
    return {
        "/api/graph/neighborhood": {
            "origin_entity_id": MOVIE_ID,
            "expanded_entity_id": PERSON_ID,
            "path": {"entity_ids": [MOVIE_ID, PERSON_ID], "edge_ids": [EDGE_ID]},
            "predicates": ["DIRECTED_BY", "ACTED_IN"],
            "page_size": 30,
            "cursor": None,
        },
        "/api/graph/paths": {
            "source_entity_id": MOVIE_ID,
            "target_entity_id": PERSON_ID,
            "max_depth": 3,
            "max_paths": 20,
        },
        "/api/graph/recommendations": {
            "anchor_entity_id": MOVIE_ID,
            "path": {"entity_ids": [MOVIE_ID, PERSON_ID], "edge_ids": [EDGE_ID]},
            "required_entity_ids": [PERSON_ID, GENRE_ID],
            "release_year_min": 1970,
            "release_year_max": 1990,
            "data_tiers": ["S", "A"],
            "preference": "動作喜劇",
            "limit": 8,
            "excluded_movie_entity_ids": [OTHER_MOVIE_ID],
        },
        "/api/graph/explain": {
            "question": "這段關係是什麼？",
            "path_entity_ids": [MOVIE_ID, PERSON_ID],
            "path_edge_ids": [EDGE_ID],
        },
    }


def test_router_registers_exactly_the_six_approved_methods_and_paths() -> None:
    state = GateState()
    router = create_graph_router(
        require_session=lambda _request: object(),
        get_graph_binding=lambda _session: state.binding,
        get_graph_service=lambda _session: state.service,
    )
    routes = {
        (frozenset(route.methods), route.path)
        for route in router.routes
        if hasattr(route, "path") and route.path.startswith("/api/graph/")
    }

    assert routes == {
        (frozenset({"GET"}), "/api/graph/search"),
        (frozenset({"GET"}), "/api/graph/entities/{entity_id}"),
        (frozenset({"POST"}), "/api/graph/neighborhood"),
        (frozenset({"POST"}), "/api/graph/paths"),
        (frozenset({"POST"}), "/api/graph/recommendations"),
        (frozenset({"POST"}), "/api/graph/explain"),
    }


def test_entity_route_rejects_unknown_query_keys_after_readiness() -> None:
    response = _client(GateState()).get(f"/api/graph/entities/{MOVIE_ID}?unexpected=1")

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/api/graph/search?unknown=1", {}),
        ("get", "/api/graph/entities/not-a-canonical-id", {}),
        (
            "post",
            "/api/graph/neighborhood",
            {"content": b"{broken", "headers": {"content-type": "application/json"}},
        ),
        ("post", "/api/graph/paths", {"json": {"max_depth": True}}),
        ("post", "/api/graph/recommendations", {"json": {"limit": 999}}),
        ("post", "/api/graph/explain", {"json": {"evidence": "attacker"}}),
    ],
)
def test_every_route_authenticates_before_parsing_or_graph_access(
    method: str,
    path: str,
    kwargs: dict[str, object],
) -> None:
    state = GateState(authenticated=False)
    client = _client(state)

    response = getattr(client, method)(path, **kwargs)

    _assert_graph_error(response, 401, "authentication required", bound=False)
    assert state.order == ["auth"]


def test_authenticated_disabled_graph_is_404_before_service_or_request_validation() -> None:
    state = GateState(binding=None)
    client = _client(state)

    response = client.post(
        "/api/graph/paths",
        content=b"{not-json",
        headers={"content-type": "text/plain"},
    )

    _assert_graph_error(response, 404, "graph not found", bound=False)
    assert state.order == ["auth", "binding"]


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/api/graph/search?unknown=1", {}),
        ("get", "/api/graph/entities/not-a-canonical-id", {}),
        ("post", "/api/graph/neighborhood", {"content": b"broken"}),
        ("post", "/api/graph/paths", {"json": {"max_depth": True}}),
        ("post", "/api/graph/recommendations", {"json": {"limit": 99}}),
        ("post", "/api/graph/explain", {"json": {"evidence": "forbidden"}}),
    ],
)
def test_disabled_gate_precedes_validation_on_every_exact_route(
    method: str,
    path: str,
    kwargs: dict[str, object],
) -> None:
    state = GateState(binding=None)

    response = getattr(_client(state), method)(path, **kwargs)

    _assert_graph_error(response, 404, "graph not found", bound=False)
    assert state.order == ["auth", "binding"]


def test_package_binding_failure_is_redacted_503_before_service_access() -> None:
    secret = "C:/private/graph-authority.json"
    state = GateState(binding_failure=DemoConfigurationError(secret))
    client = _client(state)

    response = client.get("/api/graph/search?q=醉拳")

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=False)
    assert secret not in response.text
    assert state.order == ["auth", "binding"]


def test_database_readiness_failure_is_bound_redacted_503_before_validation() -> None:
    state = GateState(service=None)
    client = _client(state)

    response = client.post("/api/graph/explain", json={"provider_payload": "secret"})

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert state.order == ["auth", "binding", "service"]


def test_search_parses_repeated_types_and_canonical_integer_after_all_gates() -> None:
    state = GateState()
    client = _client(state)

    response = client.get("/api/graph/search?q=醉拳&entity_type=movie&entity_type=person&limit=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["projection_id"] == PROJECTION_ID
    request = next(value for name, value in state.service.calls if name == "search_request")
    assert isinstance(request, QueryGraphSearchRequest)
    assert request.query == "醉拳"
    assert request.entity_types == ("movie", "person")
    assert request.limit == 2
    assert state.order == ["auth", "binding", "service"]


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?q=",
        "?q=醉拳&unknown=1",
        "?q=醉拳&q=袁和平",
        "?q=醉拳&limit=1&limit=2",
        "?q=醉拳&limit=+1",
        "?q=醉拳&limit=%2B1",
        "?q=醉拳&limit=01",
        "?q=醉拳&limit=%201",
        "?q=醉拳&limit=0",
        "?q=醉拳&limit=21",
        "?q=醉拳&limit=1.0",
        f"?q={'a' * 129}",
        "?q=醉拳&entity_type=movie&entity_type=movie",
        "?q=醉拳&entity_type=studio",
        f"?q=醉拳&cursor={'a' * 1025}",
        "?q=醉拳&cursor=醉拳",
    ],
)
def test_search_rejects_unknown_duplicate_noncanonical_and_bounded_query_values(
    query: str,
) -> None:
    response = _client(GateState()).get(f"/api/graph/search{query}")

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


@pytest.mark.parametrize(
    "entity_id",
    [
        "not-a-canonical-id",
        "movie:..",
        "movie:醉拳",
        f"movie:{'a' * 257}",
        "genre:..",
        "person-name:short",
    ],
)
def test_entity_route_rejects_noncanonical_path_and_storage_identifiers(entity_id: str) -> None:
    response = _client(GateState()).get("/api/graph/entities/" + entity_id)

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


@pytest.mark.parametrize("value", ["gs://private/graph", "C:/private/graph", "../graph"])
def test_slash_bearing_storage_paths_are_safe_framework_not_found(value: str) -> None:
    response = _client(GateState()).get("/api/graph/entities/" + value.replace("/", "%2F"))

    assert response.status_code == 404
    assert "private" not in response.text


def test_all_valid_post_arrays_are_explicitly_converted_to_immutable_tuples() -> None:
    state = GateState()
    client = _client(state)

    for path, body in _valid_post_requests().items():
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text

    requests = {name: value for name, value in state.service.calls if name.endswith("_request")}
    neighborhood = requests["neighborhood_request"]
    assert isinstance(neighborhood, QueryGraphNeighborhoodRequest)
    assert type(neighborhood.path.entity_ids) is tuple
    assert type(neighborhood.path.edge_ids) is tuple
    assert type(neighborhood.predicates) is tuple
    recommendations = requests["recommendations_request"]
    assert isinstance(recommendations, QueryGraphRecommendationRequest)
    assert type(recommendations.required_entity_ids) is tuple
    assert type(recommendations.data_tiers) is tuple
    explain_call = next(value for name, value in state.service.calls if name == "explain")
    assert type(explain_call[1]) is tuple
    assert type(explain_call[2]) is tuple


def test_api_models_themselves_convert_http_arrays_before_domain_construction() -> None:
    bodies = _valid_post_requests()
    neighborhood = GraphNeighborhoodRequest.model_validate(bodies["/api/graph/neighborhood"])
    recommendation = GraphRecommendationRequest.model_validate(bodies["/api/graph/recommendations"])
    explanation = GraphExplainRequest.model_validate(bodies["/api/graph/explain"])

    assert type(neighborhood.path.entity_ids) is tuple
    assert type(neighborhood.path.edge_ids) is tuple
    assert type(neighborhood.predicates) is tuple
    assert type(recommendation.required_entity_ids) is tuple
    assert type(recommendation.data_tiers) is tuple
    assert type(recommendation.excluded_movie_entity_ids) is tuple
    assert type(explanation.path_entity_ids) is tuple
    assert type(explanation.path_edge_ids) is tuple


@pytest.mark.parametrize("path", list(_valid_post_requests()))
@pytest.mark.parametrize("content_type", ["text/plain", "application/xml", "text/json", ""])
def test_post_routes_accept_only_json_after_auth_and_readiness(
    path: str,
    content_type: str,
) -> None:
    headers = {} if not content_type else {"content-type": content_type}
    response = _client(GateState()).post(
        path,
        content=b"{}",
        headers=headers,
    )

    _assert_graph_error(response, 415, "unsupported graph media type", bound=True)


@pytest.mark.parametrize("path", list(_valid_post_requests()))
def test_authenticated_enabled_post_routes_reject_malformed_json(path: str) -> None:
    response = _client(GateState()).post(
        path,
        content=b"{malformed",
        headers={"content-type": "application/json"},
    )

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


def test_post_routes_accept_application_json_with_normal_charset_parameter() -> None:
    response = _client(GateState()).post(
        "/api/graph/paths",
        content=(
            '{"source_entity_id":"movie:1978_ZQ_001",'
            f'"target_entity_id":"{PERSON_ID}","max_depth":3,"max_paths":20}}'
        ).encode(),
        headers={"content-type": "application/json; charset=utf-8"},
    )

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("path", "mutate"),
    [
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("page_size", True),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("page_size", 0),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("page_size", 31),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("predicates", ["DIRECTED_BY", "DIRECTED_BY"]),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body["path"].__setitem__("edge_ids", []),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("origin_entity_id", OTHER_MOVIE_ID),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("expanded_entity_id", GENRE_ID),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("predicates", []),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("predicates", ["UNKNOWN"]),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body.__setitem__("cursor", "醉拳"),
        ),
        (
            "/api/graph/neighborhood",
            lambda body: body["path"].__setitem__("unknown", True),
        ),
        ("/api/graph/paths", lambda body: body.__setitem__("max_depth", 4)),
        ("/api/graph/paths", lambda body: body.__setitem__("max_depth", 0)),
        ("/api/graph/paths", lambda body: body.__setitem__("max_paths", 0)),
        ("/api/graph/paths", lambda body: body.__setitem__("max_paths", 21)),
        ("/api/graph/paths", lambda body: body.__setitem__("max_paths", "2")),
        (
            "/api/graph/paths",
            lambda body: body.__setitem__("target_entity_id", MOVIE_ID),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("anchor_entity_id", PERSON_ID),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body["path"].__setitem__("entity_ids", [OTHER_MOVIE_ID, PERSON_ID]),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("required_entity_ids", [MOVIE_ID]),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("release_year_min", 1991),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("data_tiers", ["S", "S"]),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("release_year_min", "1970"),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("limit", True),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("limit", 0),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("limit", 9),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("preference", "a" * 501),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__("required_entity_ids", [PERSON_ID] * 9),
        ),
        (
            "/api/graph/recommendations",
            lambda body: body.__setitem__(
                "excluded_movie_entity_ids", [f"movie:{index}" for index in range(33)]
            ),
        ),
        ("/api/graph/explain", lambda body: body.__setitem__("question", "")),
        ("/api/graph/explain", lambda body: body.__setitem__("question", "a" * 1001)),
        (
            "/api/graph/explain",
            lambda body: body.__setitem__("path_entity_ids", [MOVIE_ID]),
        ),
        (
            "/api/graph/explain",
            lambda body: body.__setitem__("path_edge_ids", [EDGE_ID, EDGE_ID_2]),
        ),
        (
            "/api/graph/explain",
            lambda body: body.__setitem__(
                "path_entity_ids", [MOVIE_ID, PERSON_ID, GENRE_ID, OTHER_MOVIE_ID, MOVIE_ID]
            ),
        ),
        (
            "/api/graph/explain",
            lambda body: body.__setitem__("path_entity_ids", [MOVIE_ID, MOVIE_ID]),
        ),
        (
            "/api/graph/explain",
            lambda body: body.__setitem__("citation_ids", ["attacker"]),
        ),
    ],
)
def test_post_models_reject_wrong_types_bounds_duplicates_cross_field_and_smuggling(
    path: str,
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    body = _valid_post_requests()[path]
    mutate(body)

    response = _client(GateState()).post(path, json=body)

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


@pytest.mark.parametrize("path", list(_valid_post_requests()))
def test_every_post_model_rejects_unknown_top_level_fields(path: str) -> None:
    body = _valid_post_requests()[path]
    body["unknown"] = "forbidden"

    response = _client(GateState()).post(path, json=body)

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


def test_valid_maximum_cardinalities_are_accepted_without_coercion() -> None:
    body = _valid_post_requests()["/api/graph/recommendations"]
    body["required_entity_ids"] = [f"person-name:{index:064x}" for index in range(1, 9)]
    body["excluded_movie_entity_ids"] = [f"movie:{index}" for index in range(32)]

    response = _client(GateState()).post("/api/graph/recommendations", json=body)

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "model",
    [
        GraphSearchQuery,
        GraphPathSelection,
        GraphNeighborhoodRequest,
        GraphPathsRequest,
        GraphRecommendationRequest,
        GraphExplainRequest,
    ],
)
def test_all_public_request_models_are_strict_and_forbid_extra_fields(model: type[Any]) -> None:
    assert model.model_config["strict"] is True
    assert model.model_config["extra"] == "forbid"


@pytest.mark.parametrize(
    ("failure", "status_code", "detail"),
    [
        (GraphQueryValidationError("secret request"), 422, "invalid graph request"),
        (GraphQueryNotFoundError("secret row"), 404, "graph entity not found"),
        (GraphQueryUnavailableError("postgresql://secret"), 503, "graph temporarily unavailable"),
        (TimeoutError("private host"), 503, "graph temporarily unavailable"),
        (RuntimeError("gs://private-bucket/graph"), 503, "graph temporarily unavailable"),
    ],
)
def test_service_failures_map_to_fixed_bound_errors_without_internal_text(
    failure: Exception,
    status_code: int,
    detail: str,
) -> None:
    service = FakeGraphService(failure=failure)
    response = _client(GateState(service=service)).get("/api/graph/entities/" + MOVIE_ID)

    _assert_graph_error(response, status_code, detail, bound=True)
    assert str(failure) not in response.text


def test_explanation_failure_uses_distinct_fixed_safe_error() -> None:
    service = FakeGraphService(failure=RuntimeError("provider payload secret"))
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )
    assert "provider payload secret" not in response.text


def test_explanation_rejects_escaped_lone_surrogate_as_caller_invalid_utf8() -> None:
    body = (
        '{"question":"\\ud800","path_entity_ids":["'
        + MOVIE_ID
        + '","'
        + PERSON_ID
        + '"],"path_edge_ids":["'
        + EDGE_ID
        + '"]}'
    ).encode("ascii")

    response = _client(GateState()).post(
        "/api/graph/explain",
        content=body,
        headers={"content-type": "application/json"},
    )

    _assert_graph_error(response, 422, "invalid graph request", bound=True)


@pytest.mark.parametrize("field", ["projection_id", "projection_digest", "rag_release_id"])
def test_service_response_must_match_the_validated_runtime_binding(field: str) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload[field] = "0" * 64 if "digest" in field else "foreign"

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize(
    ("path", "field", "value"),
    [
        ("/api/graph/search?q=醉拳", "sql", "SELECT * FROM secrets"),
        ("/api/graph/entities/" + MOVIE_ID, "gcs_uri", "gs://private/graph"),
        ("/api/graph/paths", "provider_payload", {"secret": True}),
        ("/api/graph/recommendations", "filesystem_path", "C:/private/graph"),
    ],
)
def test_strict_endpoint_response_models_reject_extra_or_path_smuggling(
    path: str,
    field: str,
    value: object,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload[field] = value

    service = FakeGraphService(payload_mutator=mutate)
    client = _client(GateState(service=service))
    response = (
        client.get(path)
        if path.startswith("/api/graph/search") or "/entities/" in path
        else client.post(path, json=_valid_post_requests()[path])
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert str(value) not in response.text


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload["items"][0]["entity"].__setitem__("extra", "secret"),
        lambda payload: payload["items"][0]["entity"].__setitem__("projection_digest", "0" * 64),
        lambda payload: payload["items"][0]["entity"].__setitem__(
            "canonical_label", "gs://private-bucket/object"
        ),
        lambda payload: payload.__setitem__("has_more", 1),
        lambda payload: payload["items"][0].__setitem__("simplified_collision", 1),
    ],
)
def test_nested_response_binding_extra_path_and_strict_scalar_smuggling_is_rejected(
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    def apply(_name: str, payload: dict[str, object]) -> None:
        mutate(payload)

    response = _client(GateState(service=FakeGraphService(payload_mutator=apply))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert "private-bucket" not in response.text


def test_movie_payload_digest_is_recomputed_before_response_serialization() -> None:
    expected_digest = rag_movie_payload_sha256(_movie_payload())

    def mutate(_name: str, payload: dict[str, object]) -> None:
        entity = payload["items"][0]["entity"]
        assert entity["movie_payload_sha256"] == expected_digest
        entity["movie_payload"]["english_title"] = "Tampered title"

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("bad_result", [ThrowingResult(), NonMappingResult()])
def test_to_dict_exception_or_nonmapping_is_a_redacted_unavailable_response(
    bad_result: object,
) -> None:
    service = FakeGraphService()
    service.search = lambda _request: bad_result  # type: ignore[method-assign]

    response = _client(GateState(service=service)).get("/api/graph/search?q=醉拳")

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert "postgresql" not in response.text


def test_paths_response_must_echo_validated_request_endpoints() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["source_entity_id"] = OTHER_MOVIE_ID

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=_valid_post_requests()["/api/graph/paths"]
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_neighborhood_response_must_echo_validated_origin_and_terminal() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["expanded_entity_id"] = GENRE_ID

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_entity_response_nested_identity_must_match_requested_entity_id() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["entity"] = _entity(OTHER_MOVIE_ID)

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/entities/" + MOVIE_ID
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_search_response_respects_requested_entity_type_filter() -> None:
    response = _client(GateState()).get("/api/graph/search?q=醉拳&entity_type=person")

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_neighborhood_response_respects_requested_predicate_filter() -> None:
    body = _valid_post_requests()["/api/graph/neighborhood"]
    body["predicates"] = ["ACTED_IN"]
    response = _client(GateState()).post("/api/graph/neighborhood", json=body)

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize(
    "defect",
    ["one_node", "too_deep", "wrong_endpoint", "disconnected_edge", "duplicate_entity"],
)
def test_paths_response_rejects_schema_shaped_but_semantically_invalid_paths(
    defect: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        path = payload["paths"][0]
        if defect == "one_node":
            path["entities"] = [_entity()]
            path["edges"] = []
        elif defect == "too_deep":
            intermediates = [
                _entity(f"person-name:{index:064x}", entity_type="person", label=f"人物{index}")
                for index in range(10, 13)
            ]
            path["entities"] = [
                _entity(),
                *intermediates,
                _entity(PERSON_ID, entity_type="person", label="袁和平"),
            ]
            path["edges"] = [
                _edge(f"{index:064x}", subject=left["entity_id"], object_=right["entity_id"])
                for index, (left, right) in enumerate(
                    zip(path["entities"], path["entities"][1:]), start=20
                )
            ]
        elif defect == "wrong_endpoint":
            path["entities"][0] = _entity(OTHER_MOVIE_ID)
            path["edges"][0] = _edge(subject=OTHER_MOVIE_ID)
        elif defect == "disconnected_edge":
            path["edges"][0] = _edge(object_=GENRE_ID)
        else:
            path["entities"] = [
                _entity(),
                _entity(),
                _entity(PERSON_ID, entity_type="person", label="袁和平"),
            ]
            path["edges"] = [
                _edge(subject=MOVIE_ID, object_=MOVIE_ID),
                _edge(EDGE_ID_2, subject=MOVIE_ID, object_=PERSON_ID),
            ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=_valid_post_requests()["/api/graph/paths"]
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("defect", ["empty_incomplete", "underfilled_incomplete"])
def test_paths_response_rejects_false_truncation_claims(defect: str) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        if defect == "empty_incomplete":
            payload["paths"] = []
        payload["incomplete"] = True

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=_valid_post_requests()["/api/graph/paths"]
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("defect", ["mixed_depth", "descending_edge_sequence"])
def test_paths_response_rejects_non_global_shortest_or_noncanonical_order(defect: str) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        if defect == "descending_edge_sequence":
            original = payload["paths"][0]
            high = {
                "entities": original["entities"],
                "edges": [_edge("9" * 64)],
            }
            low = {
                "entities": original["entities"],
                "edges": [_edge("1" * 64)],
            }
            payload["paths"] = [high, low]
            return

        direct = {
            "entities": [
                _entity(),
                _entity(PERSON_ID, entity_type="person", label="袁和平"),
            ],
            "edges": [_edge("1" * 64)],
        }
        genre = _entity(GENRE_ID, entity_type="genre", label="動作")
        other_movie = _entity(OTHER_MOVIE_ID, label="醉拳（續作）")
        second = _edge(
            "2" * 64,
            subject=OTHER_MOVIE_ID,
            object_=GENRE_ID,
            predicate="HAS_GENRE",
            source_field="genre",
        )
        second["source_movie_id"] = OTHER_MOVIE_ID.removeprefix("movie:")
        third = _edge(
            "3" * 64,
            subject=OTHER_MOVIE_ID,
            object_=PERSON_ID,
        )
        third["source_movie_id"] = OTHER_MOVIE_ID.removeprefix("movie:")
        longer = {
            "entities": [direct["entities"][0], genre, other_movie, direct["entities"][1]],
            "edges": [
                _edge(
                    "0" * 64,
                    subject=MOVIE_ID,
                    object_=GENRE_ID,
                    predicate="HAS_GENRE",
                    source_field="genre",
                ),
                second,
                third,
            ],
        }
        payload["paths"] = [direct, longer]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=_valid_post_requests()["/api/graph/paths"]
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_paths_response_accepts_exactly_filled_incomplete_canonical_set() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        original = payload["paths"][0]
        payload["paths"] = [
            {"entities": original["entities"], "edges": [_edge("1" * 64)]},
            {"entities": original["entities"], "edges": [_edge("9" * 64)]},
        ]
        payload["incomplete"] = True

    body = _valid_post_requests()["/api/graph/paths"]
    body["max_paths"] = 2
    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=body
    )

    assert response.status_code == 200
    assert response.json()["incomplete"] is True
    assert len(response.json()["paths"]) == 2


@pytest.mark.parametrize("defect", ["field", "direction", "source_movie"])
def test_public_edges_require_canonical_predicate_direction_and_movie_binding(
    defect: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        edge = payload["groups"][0]["edges"][0]
        if defect == "field":
            edge["source_field"] = "cast"
        elif defect == "direction":
            edge["subject_entity_id"], edge["object_entity_id"] = (
                edge["object_entity_id"],
                edge["subject_entity_id"],
            )
        else:
            edge["source_movie_id"] = "1982_ZJPD_001"

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_public_edge_accepts_authoritative_acted_in_person_to_movie_direction() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        edge = payload["groups"][0]["edges"][0]
        edge.update(
            {
                "predicate": "ACTED_IN",
                "subject_entity_id": PERSON_ID,
                "object_entity_id": MOVIE_ID,
                "source_movie_id": "1978_ZQ_001",
                "source_field": "cast",
            }
        )

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    assert response.status_code == 200
    edge = response.json()["groups"][0]["edges"][0]
    assert (edge["subject_entity_id"], edge["object_entity_id"]) == (PERSON_ID, MOVIE_ID)


def test_public_edge_rejects_reversed_acted_in_movie_to_person_direction() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        edge = payload["groups"][0]["edges"][0]
        edge.update({"predicate": "ACTED_IN", "source_field": "cast"})

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("defect", ["disconnected", "duplicate_group", "duplicate_edge"])
def test_neighborhood_rejects_disconnected_or_duplicate_groups_and_edges(
    defect: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        if defect == "disconnected":
            payload["groups"][0]["entity"] = _entity(OTHER_MOVIE_ID)
        elif defect == "duplicate_group":
            payload["groups"] = payload["groups"] * 2
        else:
            payload["groups"].append({"entity": _entity(OTHER_MOVIE_ID), "edges": [_edge()]})

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("route", ["search", "paths"])
def test_query_responses_reject_duplicate_entity_or_path_identities(route: str) -> None:
    def mutate(name: str, payload: dict[str, object]) -> None:
        key = "items" if name == "search" else "paths"
        payload[key] = payload[key] * 2

    service = FakeGraphService(payload_mutator=mutate)
    if route == "search":
        response = _client(GateState(service=service)).get("/api/graph/search?q=醉拳")
    else:
        response = _client(GateState(service=service)).post(
            "/api/graph/paths", json=_valid_post_requests()["/api/graph/paths"]
        )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize(
    "defect",
    [
        "nonmovie",
        "duplicate_candidate",
        "empty_reasons",
        "duplicate_reason",
        "duplicate_contributor",
        "duplicate_edge_ids",
        "distance",
        "score",
        "contributor_cap",
        "preference_distance",
    ],
)
def test_recommendation_response_rejects_malformed_or_stale_candidates(
    defect: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        item = _recommendation_item()
        if defect == "nonmovie":
            item["entity"] = _entity(PERSON_ID, entity_type="person", label="袁和平")
        elif defect == "empty_reasons":
            item["reasons"] = []
        elif defect == "duplicate_reason":
            item["reasons"] = item["reasons"] * 2
        elif defect == "duplicate_contributor":
            item["reasons"][0]["contributors"] *= 2
        elif defect == "duplicate_edge_ids":
            item["reasons"][0]["contributors"][0]["candidate_edge_id"] = EDGE_ID
        elif defect == "distance":
            item["semantic_distance"] = 2.1
        elif defect == "score":
            item["graph_score"] = 4
        elif defect == "contributor_cap":
            extra = item["reasons"][0]["contributors"][0].copy()
            extra["entity"] = _entity(
                f"person-name:{'8' * 64}", entity_type="person", label="另一人物"
            )
            extra["anchor_edge_id"] = "8" * 64
            extra["candidate_edge_id"] = "9" * 64
            item["reasons"][0]["contributors"].append(extra)
        payload["items"] = [item, item] if defect == "duplicate_candidate" else [item]

    body = _valid_post_requests()["/api/graph/recommendations"]
    body["excluded_movie_entity_ids"] = []
    body["preference"] = ""
    if defect == "preference_distance":
        body["preference"] = "動作"
    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/recommendations", json=body
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("forbidden", ["anchor", "explicit_exclusion", "selected_path_movie"])
def test_recommendations_reject_every_request_forbidden_movie(forbidden: str) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        item = _recommendation_item()
        if forbidden == "anchor":
            item["entity"] = _entity()
        payload["items"] = [item]

    body = _valid_post_requests()["/api/graph/recommendations"]
    body["excluded_movie_entity_ids"] = []
    body["preference"] = ""
    if forbidden == "explicit_exclusion":
        body["excluded_movie_entity_ids"] = [OTHER_MOVIE_ID]
    elif forbidden == "selected_path_movie":
        body["path"] = {
            "entity_ids": [MOVIE_ID, PERSON_ID, OTHER_MOVIE_ID],
            "edge_ids": [EDGE_ID, EDGE_ID_2],
        }

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/recommendations", json=body
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize(
    ("route", "collection", "count"),
    [
        ("search", "items", 21),
        ("neighborhood", "groups", 31),
        ("paths", "paths", 21),
        ("recommendations", "items", 9),
    ],
)
def test_response_collections_cannot_exceed_public_operation_budgets(
    route: str,
    collection: str,
    count: int,
) -> None:
    def mutate(name: str, payload: dict[str, object]) -> None:
        if name == route:
            if route == "recommendations":
                payload[collection] = [
                    {
                        "entity": _entity(),
                        "graph_score": 1,
                        "reasons": [],
                        "semantic_distance": None,
                    }
                ]
            payload[collection] = payload[collection] * count

    client = _client(GateState(service=FakeGraphService(payload_mutator=mutate)))
    if route == "search":
        response = client.get("/api/graph/search?q=醉拳")
    else:
        path = f"/api/graph/{route}"
        response = client.post(path, json=_valid_post_requests()[path])

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("route", ["search", "neighborhood", "paths", "recommendations"])
def test_service_response_cardinality_cannot_exceed_validated_request_cap(
    route: str,
) -> None:
    def mutate(name: str, payload: dict[str, object]) -> None:
        if name != route:
            return
        collection = (
            "groups"
            if route == "neighborhood"
            else "items"
            if route in {"search", "recommendations"}
            else "paths"
        )
        if route == "recommendations":
            payload[collection] = [
                {
                    "entity": _entity(),
                    "graph_score": 1,
                    "reasons": [],
                    "semantic_distance": None,
                }
            ]
        payload[collection] = payload[collection] * 2

    client = _client(GateState(service=FakeGraphService(payload_mutator=mutate)))
    if route == "search":
        response = client.get("/api/graph/search?q=醉拳&limit=1")
    else:
        path = f"/api/graph/{route}"
        body = _valid_post_requests()[path]
        body[
            {"neighborhood": "page_size", "paths": "max_paths", "recommendations": "limit"}[route]
        ] = 1
        response = client.post(path, json=body)

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_paths_response_depth_cannot_exceed_validated_request_max_depth() -> None:
    intermediate_1 = f"person-name:{'8' * 64}"
    intermediate_2 = f"person-name:{'9' * 64}"

    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["paths"][0] = {
            "entities": [
                _entity(),
                _entity(intermediate_1, entity_type="person", label="中介一"),
                _entity(intermediate_2, entity_type="person", label="中介二"),
                _entity(PERSON_ID, entity_type="person", label="袁和平"),
            ],
            "edges": [
                _edge("a" * 64, subject=MOVIE_ID, object_=intermediate_1),
                _edge("b" * 64, subject=intermediate_1, object_=intermediate_2),
                _edge("c" * 64, subject=intermediate_2, object_=PERSON_ID),
            ],
        }

    body = _valid_post_requests()["/api/graph/paths"]
    body["max_depth"] = 1
    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).post(
        "/api/graph/paths", json=body
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_oversized_public_entity_label_is_rejected() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["canonical_label"] = "字" * 257

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("leaked_path", ["/private/secret", "foo/../secret"])
def test_allowed_public_fields_reject_posix_absolute_or_relative_path_leakage(
    leaked_path: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["canonical_label"] = leaked_path

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert leaked_path not in response.text


@pytest.mark.parametrize("governed_title", ["1/2段情", "1/2次同牀", "少年15/16時"])
def test_governed_slash_titles_remain_valid_public_labels(governed_title: str) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["canonical_label"] = governed_title

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["entity"]["canonical_label"] == governed_title


@pytest.mark.parametrize(
    "source_fields",
    [
        ["chinese_title"],
        ["english_title"],
        ["chinese_title", "english_title"],
    ],
)
def test_search_accepts_governed_movie_title_aliases_from_query_results(
    source_fields: list[str],
) -> None:
    alias = {
        "source_label": "醉拳",
        "source_fields": source_fields,
        "occurrence_count": len(source_fields),
        "source_movie_ids": ["1978_ZQ_001"],
        "evidence_set_sha256": "9" * 64,
    }

    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["aliases"] = [alias]
        payload["items"][0]["matched_aliases"] = [alias]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["entity"]["aliases"][0]["source_fields"] == source_fields
    assert item["matched_aliases"][0]["source_fields"] == source_fields


@pytest.mark.parametrize("target", ["entity_aliases", "matched_aliases"])
@pytest.mark.parametrize(
    ("entity_id", "entity_type", "label", "valid_fields", "cross_type_fields"),
    [
        (MOVIE_ID, "movie", "醉拳", ["chinese_title"], ["director"]),
        (PERSON_ID, "person", "袁和平", ["director"], ["chinese_title"]),
        (GENRE_ID, "genre", "動作", ["genre"], ["cast"]),
    ],
)
def test_search_rejects_cross_type_aliases_in_entity_and_match_payloads(
    target: str,
    entity_id: str,
    entity_type: str,
    label: str,
    valid_fields: list[str],
    cross_type_fields: list[str],
) -> None:
    def alias(source_fields: list[str]) -> dict[str, object]:
        return {
            "source_label": label,
            "source_fields": source_fields,
            "occurrence_count": len(source_fields),
            "source_movie_ids": ["1978_ZQ_001"],
            "evidence_set_sha256": "9" * 64,
        }

    def mutate(_name: str, payload: dict[str, object]) -> None:
        item = payload["items"][0]
        item["entity"] = _entity(entity_id, entity_type=entity_type, label=label)
        item["entity"]["aliases"] = [
            alias(cross_type_fields if target == "entity_aliases" else valid_fields)
        ]
        item["matched_aliases"] = [
            alias(cross_type_fields if target == "matched_aliases" else valid_fields)
        ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("target", ["entity_aliases", "matched_aliases"])
def test_search_rejects_duplicate_movie_alias_fields(target: str) -> None:
    valid_alias = {
        "source_label": "醉拳",
        "source_fields": ["chinese_title"],
        "occurrence_count": 1,
        "source_movie_ids": ["1978_ZQ_001"],
        "evidence_set_sha256": "9" * 64,
    }
    duplicate_alias = {
        **valid_alias,
        "source_fields": ["chinese_title", "chinese_title"],
        "occurrence_count": 2,
    }

    def mutate(_name: str, payload: dict[str, object]) -> None:
        item = payload["items"][0]
        item["entity"]["aliases"] = [duplicate_alias if target == "entity_aliases" else valid_alias]
        item["matched_aliases"] = [duplicate_alias if target == "matched_aliases" else valid_alias]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize(
    "leaked_path",
    [
        "assets/posters/derived/1978_ZQ_001.webp",
        "src/hk_movie_rag/static/a.js",
        "private/data.json",
        "tmp/file.txt",
        "folder\\file.txt",
    ],
)
def test_relative_object_or_filesystem_paths_are_rejected_without_title_false_positives(
    leaked_path: str,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["canonical_label"] = leaked_path

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)
    assert leaked_path not in response.text


@pytest.mark.parametrize("movie_count", [676, 1_149, 1_230])
def test_governed_high_frequency_alias_movie_ids_fit_frozen_movie_universe(
    movie_count: int,
) -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"] = _entity(GENRE_ID, entity_type="genre", label="動作")
        payload["items"][0]["entity"]["aliases"] = [
            {
                "source_label": "動作",
                "source_fields": ["genre"],
                "occurrence_count": movie_count,
                "source_movie_ids": [f"movie-{index}" for index in range(movie_count)],
                "evidence_set_sha256": "9" * 64,
            }
        ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    assert response.status_code == 200, response.text
    assert (
        len(response.json()["items"][0]["entity"]["aliases"][0]["source_movie_ids"]) == movie_count
    )


def test_alias_movie_ids_cannot_exceed_frozen_movie_universe() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"] = _entity(GENRE_ID, entity_type="genre", label="動作")
        payload["items"][0]["entity"]["aliases"] = [
            {
                "source_label": "動作",
                "source_fields": ["genre"],
                "occurrence_count": 4_659,
                "source_movie_ids": [f"movie-{index}" for index in range(4_659)],
                "evidence_set_sha256": "9" * 64,
            }
        ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


@pytest.mark.parametrize("bad_movie_id", ["not a movie id", ".", "..", "x" * 251])
def test_query_responses_reject_noncanonical_or_oversized_bare_movie_ids(
    bad_movie_id: str,
) -> None:
    def alias_mutation(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["aliases"] = [
            {
                "source_label": "動作",
                "source_fields": ["genre"],
                "occurrence_count": 1,
                "source_movie_ids": [bad_movie_id],
                "evidence_set_sha256": "9" * 64,
            }
        ]

    def edge_mutation(_name: str, payload: dict[str, object]) -> None:
        payload["groups"][0]["edges"][0]["source_movie_id"] = bad_movie_id

    alias = _client(GateState(service=FakeGraphService(payload_mutator=alias_mutation))).get(
        "/api/graph/search?q=醉拳"
    )
    edge = _client(GateState(service=FakeGraphService(payload_mutator=edge_mutation))).post(
        "/api/graph/neighborhood",
        json=_valid_post_requests()["/api/graph/neighborhood"],
    )

    _assert_graph_error(alias, 503, "graph temporarily unavailable", bound=True)
    _assert_graph_error(edge, 503, "graph temporarily unavailable", bound=True)


def test_alias_response_rejects_duplicate_source_movie_ids() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["aliases"] = [
            {
                "source_label": "動作",
                "source_fields": ["genre"],
                "occurrence_count": 2,
                "source_movie_ids": ["1978_ZQ_001", "1978_ZQ_001"],
                "evidence_set_sha256": "9" * 64,
            }
        ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_arbitrary_precision_response_integer_is_redacted_before_json_encoding() -> None:
    def mutate(_name: str, payload: dict[str, object]) -> None:
        payload["items"][0]["entity"]["aliases"] = [
            {
                "source_label": "動作",
                "source_fields": ["genre"],
                "occurrence_count": 10**100_000,
                "source_movie_ids": ["1978_ZQ_001"],
                "evidence_set_sha256": "9" * 64,
            }
        ]

    response = _client(GateState(service=FakeGraphService(payload_mutator=mutate))).get(
        "/api/graph/search?q=醉拳"
    )

    _assert_graph_error(response, 503, "graph temporarily unavailable", bound=True)


def test_explanation_uses_exact_discriminated_public_citation_union_without_evidence_bodies() -> (
    None
):
    response = _client(GateState()).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {
        "projection_id",
        "projection_digest",
        "rag_release_id",
        "answer_markdown",
        "citation_ids",
        "citations",
        "path_entity_ids",
        "path_edge_ids",
    }
    assert payload["citation_ids"] == [f"graph:{EDGE_ID}", "pdf:drunken:p2"]
    assert payload["path_entity_ids"] == [MOVIE_ID, PERSON_ID]
    assert payload["path_edge_ids"] == [EDGE_ID]
    assert payload["citations"] == [
        {
            "citation_id": f"graph:{EDGE_ID}",
            "source_kind": "graph_edge",
            "edge_id": EDGE_ID,
            "predicate": "DIRECTED_BY",
            "subject_entity_id": MOVIE_ID,
            "subject_label": "醉拳",
            "object_entity_id": PERSON_ID,
            "object_label": "袁和平",
            "source_movie_id": "1978_ZQ_001",
            "source_field": "director",
            "source_value_sha256": "6" * 64,
        },
        {
            "citation_id": "pdf:drunken:p2",
            "source_kind": "pdf_page",
            "movie_id": "1978_ZQ_001",
            "page_number": 2,
            "source_filename": "S 級港片-醉拳.pdf",
        },
    ]
    serialized = response.text
    for forbidden in (
        "PRIVATE EVIDENCE BODY",
        "private_mapping",
        "MUST NOT LEAK",
        "distance",
        "poster_available",
        "provider_payload",
        "gs://",
    ):
        assert forbidden not in serialized


@pytest.mark.parametrize("defect", ["markdown_path", "path_identity", "citation_identity"])
def test_malicious_explanation_path_markdown_or_citation_identity_is_rejected(
    defect: str,
) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        if defect == "markdown_path":
            object.__setattr__(result, "answer_markdown", "gs://private-bucket/evidence")
        elif defect == "path_identity":
            object.__setattr__(result, "path_entity_ids", (MOVIE_ID, GENRE_ID))
        else:
            object.__setattr__(result, "citation_ids", ("graph:" + EDGE_ID_2,))
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )
    assert "private-bucket" not in response.text


@pytest.mark.parametrize(
    "defect",
    ["edge_id", "endpoints", "direction", "source_movie", "missing_graph_citation"],
)
def test_explanation_graph_citations_are_bound_to_selected_path_in_order(
    defect: str,
) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        graph = result.citations[0]
        passage = result.citations[1]
        if defect == "edge_id":
            object.__setattr__(graph, "edge_id", EDGE_ID_2)
            object.__setattr__(graph, "evidence_id", f"graph:{EDGE_ID_2}")
            object.__setattr__(result, "citation_ids", (f"graph:{EDGE_ID_2}", passage.passage_id))
        elif defect == "endpoints":
            object.__setattr__(graph, "object_entity_id", GENRE_ID)
        elif defect == "direction":
            original_subject = graph.subject_entity_id
            object.__setattr__(graph, "subject_entity_id", graph.object_entity_id)
            object.__setattr__(graph, "object_entity_id", original_subject)
        elif defect == "source_movie":
            object.__setattr__(graph, "source_movie_id", "1982_ZJPD_001")
        else:
            object.__setattr__(result, "citations", (passage,))
            object.__setattr__(result, "citation_ids", (passage.passage_id,))
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )


def test_graph_citation_accepts_authoritative_acted_in_person_to_movie_direction() -> None:
    service = FakeGraphService()
    original = service.explain

    def authoritative(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        graph = result.citations[0]
        object.__setattr__(graph, "predicate", "ACTED_IN")
        object.__setattr__(graph, "subject_entity_id", PERSON_ID)
        object.__setattr__(graph, "subject_label", "袁和平")
        object.__setattr__(graph, "object_entity_id", MOVIE_ID)
        object.__setattr__(graph, "object_label", "醉拳")
        object.__setattr__(graph, "source_field", "cast")
        return result

    service.explain = authoritative  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    assert response.status_code == 200
    citation = response.json()["citations"][0]
    assert (citation["subject_entity_id"], citation["object_entity_id"]) == (
        PERSON_ID,
        MOVIE_ID,
    )


def test_graph_citation_rejects_reversed_acted_in_movie_to_person_direction() -> None:
    service = FakeGraphService()
    original = service.explain

    def reversed_direction(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        graph = result.citations[0]
        object.__setattr__(graph, "predicate", "ACTED_IN")
        object.__setattr__(graph, "source_field", "cast")
        return result

    service.explain = reversed_direction  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )


@pytest.mark.parametrize("defect", ["raw_html", "uncited", "citation_id", "field"])
def test_explanation_revalidates_markdown_and_graph_evidence_internals(
    defect: str,
) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        graph = result.citations[0]
        if defect == "raw_html":
            object.__setattr__(
                result, "answer_markdown", f"<script>x</script>[graph:{EDGE_ID}][pdf:drunken:p2]"
            )
        elif defect == "uncited":
            object.__setattr__(result, "answer_markdown", "這是一段沒有引用的聲明。")
        elif defect == "citation_id":
            object.__setattr__(graph, "evidence_id", "graph:arbitrary")
            object.__setattr__(result, "citation_ids", ("graph:arbitrary", "pdf:drunken:p2"))
            object.__setattr__(
                result, "answer_markdown", "錯誤證據。[graph:arbitrary][pdf:drunken:p2]"
            )
        else:
            object.__setattr__(graph, "source_field", "cast")
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )


@pytest.mark.parametrize("defect", ["pdf_page", "pdf_filename", "metadata_page", "foreign_movie"])
def test_explanation_passage_discriminator_semantics_are_revalidated(defect: str) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        passage = result.citations[1]
        if defect == "pdf_page":
            object.__setattr__(passage, "page_number", 0)
        elif defect == "pdf_filename":
            object.__setattr__(passage, "source_filename", "")
        elif defect == "foreign_movie":
            object.__setattr__(passage, "movie_id", "1982_ZJPD_001")
            object.__setattr__(passage, "movie", {"movie_id": "1982_ZJPD_001"})
        else:
            object.__setattr__(passage, "source_kind", "movie_metadata")
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )


@pytest.mark.parametrize(
    "source_filename", ["/private/secret.pdf", "folder/secret.pdf", "foo/../secret.pdf"]
)
def test_explanation_passage_filename_must_be_a_safe_basename(source_filename: str) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        object.__setattr__(result.citations[1], "source_filename", source_filename)
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )
    assert source_filename not in response.text


@pytest.mark.parametrize("citation_index", [0, 1])
@pytest.mark.parametrize("bad_movie_id", ["not a movie id", ".", "..", "x" * 251])
def test_explanation_citations_reject_noncanonical_or_oversized_bare_movie_ids(
    citation_index: int,
    bad_movie_id: str,
) -> None:
    service = FakeGraphService()
    original = service.explain

    def compromised(*args: Any, **kwargs: Any) -> GraphExplanation:
        result = original(*args, **kwargs)
        object.__setattr__(
            result.citations[citation_index],
            "source_movie_id" if citation_index == 0 else "movie_id",
            bad_movie_id,
        )
        return result

    service.explain = compromised  # type: ignore[method-assign]
    response = _client(GateState(service=service)).post(
        "/api/graph/explain", json=_valid_post_requests()["/api/graph/explain"]
    )

    _assert_graph_error(
        response,
        503,
        "graph explanation temporarily unavailable",
        bound=True,
    )


def test_graph_service_facade_delegates_each_operation_without_reimplementing_domain_logic() -> (
    None
):
    calls: list[tuple[str, object]] = []

    class Query:
        def search(self, value: object) -> object:
            calls.append(("search", value))
            return "search-result"

        def entity(self, value: object) -> object:
            calls.append(("entity", value))
            return "entity-result"

        def neighborhood(self, value: object) -> object:
            calls.append(("neighborhood", value))
            return "neighborhood-result"

        def paths(self, value: object) -> object:
            calls.append(("paths", value))
            return "paths-result"

        def recommendations(self, value: object) -> object:
            calls.append(("recommendations", value))
            return "recommendations-result"

    class Explanation:
        def explain(
            self, question: str, entities: tuple[str, ...], edges: tuple[str, ...]
        ) -> object:
            calls.append(("explain", (question, entities, edges)))
            return "explain-result"

    facade = GraphServiceFacade(Query(), Explanation())
    values = [object() for _ in range(5)]

    assert facade.search(values[0]) == "search-result"
    assert facade.entity(values[1]) == "entity-result"
    assert facade.neighborhood(values[2]) == "neighborhood-result"
    assert facade.paths(values[3]) == "paths-result"
    assert facade.recommendations(values[4]) == "recommendations-result"
    assert facade.explain("q", (MOVIE_ID, PERSON_ID), (EDGE_ID,)) == "explain-result"
    assert calls == [
        ("search", values[0]),
        ("entity", values[1]),
        ("neighborhood", values[2]),
        ("paths", values[3]),
        ("recommendations", values[4]),
        ("explain", ("q", (MOVIE_ID, PERSON_ID), (EDGE_ID,))),
    ]


def test_graph_errors_receive_fresh_request_ids() -> None:
    client = _client(GateState(authenticated=False))

    first = client.get("/api/graph/search?q=醉拳").json()["request_id"]
    second = client.get("/api/graph/search?q=醉拳").json()["request_id"]

    assert first != second
    assert REQUEST_ID.fullmatch(first)
    assert REQUEST_ID.fullmatch(second)


def test_graph_success_payload_never_contains_raw_storage_or_filesystem_paths() -> None:
    state = GateState()
    client = _client(state)

    responses = [
        client.get("/api/graph/search?q=醉拳"),
        client.get("/api/graph/entities/" + MOVIE_ID),
        *(client.post(path, json=body) for path, body in _valid_post_requests().items()),
    ]

    assert all(response.status_code == 200 for response in responses)
    combined = "".join(response.text for response in responses)
    assert "gs://" not in combined
    assert "gcs://" not in combined
    assert "C:/" not in combined
    assert "postgresql://" not in combined


def test_runtime_to_query_binding_conversion_uses_semantic_keyword_order() -> None:
    converted = BINDING.as_graph_binding()

    assert converted == GraphBinding(
        projection_id=PROJECTION_ID,
        projection_digest=PROJECTION_DIGEST,
        rag_release_id=RAG_RELEASE_ID,
    )


def test_sync_graph_service_execution_is_dispatched_off_the_asgi_event_loop() -> None:
    observed: list[bool] = []

    class ThreadProbeService(FakeGraphService):
        def search(self, request: QueryGraphSearchRequest) -> Result:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                observed.append(False)
            else:
                observed.append(True)
            return super().search(request)

    response = _client(GateState(service=ThreadProbeService())).get("/api/graph/search?q=醉拳")

    assert response.status_code == 200
    assert observed == [False]
