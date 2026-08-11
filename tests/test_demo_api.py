"""HTTP and browser-facing contracts for the restricted RAG demo."""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import sys
import traceback
from dataclasses import dataclass, field, replace
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hk_movie_rag import demo_api, rag_db
from hk_movie_rag.demo_api import (
    DemoConfigurationError,
    DemoSettings,
    GcsPosterStorage,
    PosterContent,
    PosterNotFoundError,
    create_app,
    create_offline_app,
)
from hk_movie_rag.demo_auth import SessionAuth
from hk_movie_rag.kg_runtime import GraphRuntimeBinding
from hk_movie_rag.poster_authority import PosterAuthorityError
from hk_movie_rag.rag_db import FacetStats, RagDatabaseError, ReleaseState, ReleaseStats
from hk_movie_rag.rag_payload import rag_movie_payload_sha256
from hk_movie_rag.rag_query import ChatAnswer, Citation, GroundingError, MovieCard
from hk_movie_rag.relevance import load_general_relevance_policy
from hk_movie_rag.retrieval import ConversationExchange

_ACCESS_CODE = "correct-demo-code"
_POSTER_BYTES = b"RIFF\x0c\x00\x00\x00WEBPVP8 "
_POSTER_SHA256 = hashlib.sha256(_POSTER_BYTES).hexdigest()
_ORIGINAL_POSTER_SHA256 = hashlib.sha256(b"different original image bytes").hexdigest()
_POSTER_AUTHORITY_SHA256 = "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
_GRAPH_PROJECTION_SHA256 = "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
_GRAPH_MANIFEST_SHA256 = "33a76cf20bea22eb3b39a6752c3515ce2a31015a183d55c4469e2c1e366ff1e4"
_GRAPH_ASSET_SHA256 = "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051"
_GRAPH_BINDING = GraphRuntimeBinding(
    projection_id="v1.2-kg1",
    rag_release_id="v1.2-demo",
    projection_digest=_GRAPH_PROJECTION_SHA256,
    manifest_file_sha256=_GRAPH_MANIFEST_SHA256,
    graph_asset_sha256=_GRAPH_ASSET_SHA256,
)


@dataclass(frozen=True)
class QueryCall:
    question: str
    history: tuple[ConversationExchange, ...]


def _poster_asset(
    movie_id: str,
    *,
    quality_status: str = "machine_passed",
    derived_object_uri: str | None = None,
    content_sha256: str = _ORIGINAL_POSTER_SHA256,
    derived_content_sha256: str = _POSTER_SHA256,
    derived_byte_length: int = len(_POSTER_BYTES),
    derived_mime_type: str = "image/webp",
    rights_status: str | None = "unknown",
) -> dict[str, object]:
    asset: dict[str, object] = {
        "asset_id": f"poster:{movie_id}:v1",
        "movie_id": movie_id,
        "derived_object_uri": (
            f"assets/posters/derived/{movie_id}.webp"
            if derived_object_uri is None
            else derived_object_uri
        ),
        "content_sha256": content_sha256,
        "derived_content_sha256": derived_content_sha256,
        "derived_byte_length": derived_byte_length,
        "derived_mime_type": derived_mime_type,
        "quality_status": quality_status,
    }
    if rights_status is not None:
        asset["rights_status"] = rights_status
    return asset


@dataclass
class FakeQueryService:
    """External query work is replaced; route validation and serialization stay real."""

    failure: Exception | None = None
    questions: list[str] = field(default_factory=list)
    calls: list[QueryCall] = field(default_factory=list)

    def answer(self, question: str, history: tuple[ConversationExchange, ...] = ()) -> ChatAnswer:
        if self.failure is not None:
            raise self.failure
        self.questions.append(question)
        self.calls.append(QueryCall(question, history))
        return ChatAnswer(
            answer_markdown="《醉拳》的動作設計把喜劇節奏融入打鬥。[pdf:drunken:p2]",
            citations=(
                Citation(
                    citation_id="pdf:drunken:p2",
                    movie_id="1978_ZQ_001",
                    movie_title="醉拳",
                    source_kind="pdf_page",
                    page_number=2,
                    source_filename="S 級港⽚-醉拳.pdf",
                    excerpt="第二頁的受控分析摘錄。",
                ),
            ),
            movies=(
                MovieCard(
                    movie_id="1978_ZQ_001",
                    chinese_title="醉拳",
                    english_title="Drunken Master",
                    release_date="1978-10-05",
                    director="袁和平",
                    cast="成龍、袁小田",
                    genre="動作、喜劇",
                    tier="S",
                    pilot_movie=True,
                    poster_url="/api/posters/1978_ZQ_001",
                ),
            ),
        )


@dataclass
class FakeRepository:
    assets: dict[str, dict[str, object] | None] = field(default_factory=dict)
    readiness_failure: Exception | None = None
    readiness_calls: list[str] = field(default_factory=list)
    operation_order: list[str] = field(default_factory=list)

    def assert_query_ready(self, release_id: str) -> None:
        self.operation_order.append("assert_query_ready")
        self.readiness_calls.append(release_id)
        if self.readiness_failure is not None:
            raise self.readiness_failure

    def release_state(self, release_id: str) -> ReleaseState:
        self.operation_order.append("release_state")
        assert release_id == "v1.2-demo"
        return ReleaseState("active", "gemini-embedding-2", 768, 4664)

    def release_stats(self, release_id: str) -> ReleaseStats:
        self.operation_order.append("release_stats")
        assert release_id == "v1.2-demo"
        return ReleaseStats(4658, 4658, 4658, 2, 6, 4664)

    def facet_stats(self, release_id: str) -> FacetStats:
        self.operation_order.append("facet_stats")
        assert release_id == "v1.2-demo"
        return FacetStats(4658, 50, 313, 4295, 24)

    def get_poster_asset(self, release_id: str, movie_id: str) -> dict[str, object] | None:
        self.operation_order.append("get_poster_asset")
        assert release_id == "v1.2-demo"
        return self.assets.get(movie_id)


@dataclass
class FakePosterStorage:
    calls: list[tuple[str, str, str, int, str, int]] = field(default_factory=list)

    def open_object(
        self,
        bucket_name: str,
        object_name: str,
        *,
        expected_sha256: str,
        expected_size: int,
        expected_mime_type: str,
        max_bytes: int,
    ) -> PosterContent:
        self.calls.append(
            (
                bucket_name,
                object_name,
                expected_sha256,
                expected_size,
                expected_mime_type,
                max_bytes,
            )
        )
        return PosterContent(
            stream=BytesIO(_POSTER_BYTES),
            size=len(_POSTER_BYTES),
            content_type="image/webp",
            etag='"poster-etag"',
            content_sha256=_POSTER_SHA256,
        )


@pytest.fixture
def settings() -> DemoSettings:
    policy_sha256 = load_general_relevance_policy().artifact_sha256
    return DemoSettings(
        project_id="motionexpaiweb",
        vertex_location="global",
        release_id="v1.2-demo",
        embedding_model="gemini-embedding-2",
        embedding_dimension=768,
        generation_model="gemini-3.5-flash-lite",
        poster_bucket="private-demo-bucket",
        relevance_policy_sha256=policy_sha256,
        poster_authority_sha256=_POSTER_AUTHORITY_SHA256,
        serving_revision="hk-movie-rag-demo-00010-abc",
        image_digest=f"sha256:{'1' * 64}",
        access_key=_ACCESS_CODE,
        session_ttl_seconds=3600,
    )


@pytest.fixture
def repository() -> FakeRepository:
    return FakeRepository(
        assets={
            "1978_ZQ_001": _poster_asset("1978_ZQ_001"),
            "1982_ZJPD_001": _poster_asset("1982_ZJPD_001"),
            "manual_movie": _poster_asset(
                "manual_movie",
                quality_status="manual_approved",
            ),
            "rights_restricted": _poster_asset("rights_restricted", rights_status="restricted"),
            "rights_cleared": _poster_asset("rights_cleared", rights_status="cleared"),
            "rights_forbidden": _poster_asset("rights_forbidden", rights_status="forbidden"),
            "rights_empty": _poster_asset("rights_empty", rights_status=""),
            "rights_missing": _poster_asset("rights_missing", rights_status=None),
            "conflicted_movie": _poster_asset(
                "conflicted_movie", quality_status="content_conflict"
            ),
            "wrong_hash": _poster_asset("wrong_hash", derived_content_sha256="0" * 64),
            "wrong_length": _poster_asset("wrong_length", derived_byte_length=999),
            "wrong_mime": _poster_asset("wrong_mime", derived_mime_type="image/jpeg"),
            "absolute_gs": _poster_asset(
                "absolute_gs",
                derived_object_uri=(
                    "gs://private-demo-bucket/assets/posters/derived/absolute_gs.webp"
                ),
            ),
            "absolute_path": _poster_asset(
                "absolute_path",
                derived_object_uri="/assets/posters/derived/absolute_path.webp",
            ),
            "parent_path": _poster_asset(
                "parent_path",
                derived_object_uri="assets/posters/derived/../parent_path.webp",
            ),
            "alternate_prefix": _poster_asset(
                "alternate_prefix",
                derived_object_uri="posters/alternate_prefix.webp",
            ),
            "wrong_movie": _poster_asset(
                "wrong_movie",
                derived_object_uri="assets/posters/derived/1978_ZQ_001.webp",
            ),
            "wrong_extension": _poster_asset(
                "wrong_extension",
                derived_object_uri="assets/posters/derived/wrong_extension.png",
            ),
            "query_key": _poster_asset(
                "query_key",
                derived_object_uri="assets/posters/derived/query_key.webp?download=1",
            ),
            "fragment_key": _poster_asset(
                "fragment_key",
                derived_object_uri="assets/posters/derived/fragment_key.webp#other",
            ),
            "redirect_uri": _poster_asset(
                "redirect_uri",
                derived_object_uri="https://example.invalid/redirect_uri.webp",
            ),
        }
    )


@pytest.fixture
def query_service() -> FakeQueryService:
    return FakeQueryService()


@pytest.fixture
def storage() -> FakePosterStorage:
    return FakePosterStorage()


@pytest.fixture
def client(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> TestClient:
    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=repository,
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        yield test_client


@pytest.fixture
def login(client: TestClient) -> Any:
    def perform(code: str = _ACCESS_CODE) -> Any:
        return client.post("/api/session", json={"access_code": code})

    return perform


def test_public_health_and_ui_do_not_expose_runtime_configuration(client: TestClient) -> None:
    """Breaks if liveness or static UI leaks project, bucket, model, or demo secrets."""
    health = client.get("/health")
    reserved_legacy_health = client.get("/healthz")
    page = client.get("/")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert reserved_legacy_health.status_code == 404
    assert page.status_code == 200
    assert "restricted technical demo" in page.text
    assert "poster rights not cleared for public publication" in page.text
    assert 'for="access-code"' in page.text
    combined = health.text + page.text
    assert _ACCESS_CODE not in combined
    assert "private-demo-bucket" not in combined
    assert "motionexpaiweb" not in combined


def test_static_csp_allows_only_the_observed_cytoscape_inline_style_hash(
    client: TestClient,
) -> None:
    """Breaks if Cytoscape styles are blocked or inline styling is broadly enabled."""
    response = client.get("/")
    directives = {
        parts[0]: parts[1:]
        for directive in response.headers["content-security-policy"].split(";")
        if (parts := directive.split())
    }

    assert directives["style-src"] == [
        "'self'",
        "'sha256-pgvDUBa4IjFA2yuSJ2cqcyxmNYJMborsd0ORcRv9vw8='",
    ]
    assert "'unsafe-inline'" not in response.headers["content-security-policy"]


def test_public_favicon_is_empty_204_with_static_security_headers(client: TestClient) -> None:
    """Breaks if the browser favicon probe logs a 404 or loses the static security policy."""
    page = client.get("/")
    response = client.get("/favicon.ico")

    assert response.status_code == 204
    assert response.content == b""
    assert response.headers["content-security-policy"] == page.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    ("path", "resource_name", "content_type", "content_prefix", "expected_size", "sha256"),
    [
        (
            "/static/cytoscape-3.34.0.esm.min.mjs",
            "cytoscape-3.34.0.esm.min.mjs",
            "text/javascript; charset=utf-8",
            b"function e(e,t){",
            433_927,
            "6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051",
        ),
        (
            "/static/cytoscape-3.34.0.LICENSE.txt",
            "cytoscape-3.34.0.LICENSE.txt",
            "text/plain; charset=utf-8",
            b"Copyright (c) 2016-2026, The Cytoscape Consortium.",
            1_082,
            "eb319c6e6f233607f71e8e2f450391751883cfc0eeb3ca7ef574c13d1d9c2203",
        ),
    ],
)
def test_reviewed_graph_assets_are_same_origin_with_exact_mime_and_csp(
    client: TestClient,
    path: str,
    resource_name: str,
    content_type: str,
    content_prefix: bytes,
    expected_size: int,
    sha256: str,
) -> None:
    """Breaks if reviewed bytes are missing, mislabeled, or permitted remote script sources."""
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.content.startswith(content_prefix)
    assert len(response.content) == expected_size
    assert hashlib.sha256(response.content).hexdigest() == sha256
    committed = (
        Path(__file__).resolve().parents[1] / "src" / "hk_movie_rag" / "static" / resource_name
    ).read_bytes()
    assert response.content == committed
    assert response.headers["x-content-type-options"] == "nosniff"
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert "http://" not in csp
    assert "https://" not in csp


@pytest.mark.parametrize(
    "filename",
    [
        "api.js",
        "chat.js",
        "graph-state.js",
        "graph-canvas.js",
        "graph-atlas.js",
    ],
)
def test_task11_graph_modules_are_served_from_committed_same_origin_bytes(
    client: TestClient, filename: str
) -> None:
    """Breaks if a Task 11 module is missing, aliased, or remotely executable."""
    response = client.get(f"/static/{filename}")
    committed = (
        Path(__file__).resolve().parents[1] / "src" / "hk_movie_rag" / "static" / filename
    ).read_bytes()

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"
    assert response.content == committed
    assert hashlib.sha256(response.content).digest() == hashlib.sha256(committed).digest()
    assert response.headers["x-content-type-options"] == "nosniff"
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert "http://" not in csp
    assert "https://" not in csp


@pytest.mark.parametrize(
    "filename",
    [
        "graph-inspector.js",
        "graph-explanation.js",
    ],
)
def test_task12_graph_modules_are_served_from_exact_committed_same_origin_bytes(
    client: TestClient, filename: str
) -> None:
    """Breaks if a Task 12 module is absent, aliased, or remotely executable."""
    response = client.get(f"/static/{filename}")
    committed_path = (
        Path(__file__).resolve().parents[1] / "src" / "hk_movie_rag" / "static" / filename
    )

    assert response.status_code == 200
    assert committed_path.is_file()
    committed = committed_path.read_bytes()
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"
    assert response.content == committed
    assert hashlib.sha256(response.content).digest() == hashlib.sha256(committed).digest()
    assert response.headers["x-content-type-options"] == "nosniff"
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert "http://" not in csp
    assert "https://" not in csp


@pytest.mark.parametrize(
    "filename",
    [
        "api.js",
        "chat.js",
        "graph-state.js",
        "graph-canvas.js",
        "graph-atlas.js",
        "graph-inspector.js",
        "graph-explanation.js",
    ],
)
def test_planned_graph_module_route_binds_the_same_literal_filename_and_js_mime(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
) -> None:
    """Breaks if a future module route aliases another resource or non-JavaScript MIME."""
    captured: list[tuple[str, str]] = []

    def sentinel_static_response(resource_name: str, media_type: str) -> demo_api.Response:
        captured.append((resource_name, media_type))
        return demo_api.Response(content=b"route-sentinel", media_type=media_type)

    monkeypatch.setattr(demo_api, "_static_response", sentinel_static_response)

    response = client.get(f"/static/{filename}")

    assert response.status_code == 200
    assert response.content == b"route-sentinel"
    assert captured == [(filename, "text/javascript; charset=utf-8")]


@pytest.mark.parametrize(
    "path",
    [
        "/static/not-allowlisted.js",
        "/static/nested/graph-atlas.js",
        "/static/graph-atlas.js%2Fextra.js",
        "/static/graph-atlas.js%5Cextra.js",
        "/static/graph-atlas.js%252Fextra.js",
        "/static/graph-atlas.js%255Cextra.js",
        "/static/nested%5Cgraph-atlas.js",
        "/static/%2e%2e/demo_api.py",
        "/static/%2e%2e%5Cdemo_api.py",
        "/static/%252e%252e%252fdemo_api.py",
    ],
)
def test_static_asset_route_rejects_unknown_nested_encoded_and_traversal_paths(
    client: TestClient, path: str
) -> None:
    """Breaks if an attacker can turn the filename allowlist into filesystem access."""
    response = client.get(path)

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("resource_name", "media_type"),
    [
        ("../demo_api.py", "text/plain"),
        ("..\\demo_api.py", "text/plain"),
        ("cytoscape-3.34.0.LICENSE.txt", "text/plain"),
    ],
)
def test_static_route_query_cannot_override_literal_resource_or_mime(
    client: TestClient, resource_name: str, media_type: str
) -> None:
    """Breaks if FastAPI exposes closure captures as attacker-controlled query parameters."""
    baseline = client.get("/static/app.js")
    attempted_override = client.get(
        "/static/app.js",
        params={"resource_name": resource_name, "media_type": media_type},
    )

    assert baseline.status_code == 200
    assert attempted_override.status_code == 200
    assert attempted_override.content == baseline.content
    assert attempted_override.headers["content-type"] == "text/javascript; charset=utf-8"


def test_session_cookie_is_signed_secure_http_only_strict_and_path_scoped(
    client: TestClient,
) -> None:
    """Breaks if browser credentials become script-readable, cross-site, or unsigned."""
    rejected = client.post("/api/session", json={"access_code": "wrong"})
    accepted = client.post("/api/session", json={"access_code": _ACCESS_CODE})

    assert rejected.status_code == 401
    assert accepted.status_code == 204
    cookie = accepted.headers["set-cookie"]
    assert "rag_demo_session=" in cookie
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    assert _ACCESS_CODE not in cookie
    assert _ACCESS_CODE not in accepted.text


def test_expired_and_tampered_session_tokens_are_rejected() -> None:
    """Breaks if a copied or edited access session survives expiry/signature validation."""
    clock = [1_000]
    auth = SessionAuth(_ACCESS_CODE, ttl_seconds=10, now=lambda: clock[0])
    token = auth.issue_token()

    assert auth.is_valid_token(token)
    changed = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert not auth.is_valid_token(changed)
    clock[0] = 1_011
    assert not auth.is_valid_token(token)
    assert _ACCESS_CODE not in token
    assert _ACCESS_CODE not in repr(auth)


def test_malformed_unicode_session_token_is_rejected_without_an_exception() -> None:
    """Breaks if attacker-controlled cookie text can escape the auth boundary as a 500."""
    auth = SessionAuth(_ACCESS_CODE)
    signature = auth.issue_token().split(".", 1)[1]

    assert not auth.is_valid_token(f"☃.{signature}")


def test_chat_config_and_poster_require_demo_session(
    client: TestClient, repository: FakeRepository
) -> None:
    """Breaks if any data-bearing route becomes reachable without the access gate."""
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/chat", json={"question": "醉拳導演是誰？"}).status_code == 401
    assert client.get("/api/posters/1978_ZQ_001").status_code == 401
    assert repository.readiness_calls == []
    assert repository.operation_order == []


def test_authenticated_config_returns_active_counts_without_infrastructure_or_secrets(
    client: TestClient, login: Any, repository: FakeRepository
) -> None:
    """Breaks if config omits the active release proof or serializes deployment secrets."""
    assert login().status_code == 204

    response = client.get("/api/config")

    assert response.status_code == 200
    assert response.json() == {
        "access_mode": "restricted_demo",
        "rag_release_id": "v1.2-demo",
        "status": "active",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimension": 768,
        "generation_model": "gemini-3.5-flash-lite",
        "relevance_policy_sha256": load_general_relevance_policy().artifact_sha256,
        "poster_authority_sha256": _POSTER_AUTHORITY_SHA256,
        "serving_revision": "hk-movie-rag-demo-00010-abc",
        "image_digest": f"sha256:{'1' * 64}",
        "graph_enabled": False,
        "facets": {
            "total": 4658,
            "tier_s": 50,
            "tier_a": 313,
            "tier_b": 4295,
            "pilot_movies": 24,
        },
        "counts": {
            "movies": 4658,
            "media_assets": 4658,
            "metadata_passages": 4658,
            "movie_documents": 2,
            "pdf_passages": 6,
            "embeddings": 4664,
        },
    }
    assert _ACCESS_CODE not in response.text
    assert "private-demo-bucket" not in response.text
    assert "motionexpaiweb" not in response.text
    assert repository.readiness_calls == ["v1.2-demo"]
    assert repository.operation_order == [
        "assert_query_ready",
        "release_state",
        "release_stats",
        "facet_stats",
    ]


def test_config_shared_readiness_failure_is_controlled_and_redacted(
    client: TestClient,
    login: Any,
    repository: FakeRepository,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if config skips the query gate or exposes repository failure details."""
    secret = "postgresql://rag_user:secret@private-host/rag"
    repository.readiness_failure = RagDatabaseError(secret)
    login()

    with caplog.at_level(logging.WARNING):
        response = client.get("/api/config")

    assert response.status_code == 503
    assert response.json() == {"detail": "configuration temporarily unavailable"}
    assert repository.readiness_calls == ["v1.2-demo"]
    assert secret not in response.text
    assert secret not in caplog.text


def test_config_refuses_an_inactive_or_model_mismatched_release(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    """Breaks if the UI advertises a loading release or a different vector contract as usable."""

    class InactiveRepository(FakeRepository):
        def release_state(self, release_id: str) -> ReleaseState:
            del release_id
            return ReleaseState("loading", "gemini-embedding-001", 768, 3)

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=InactiveRepository(assets=repository.assets),
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/config")

    assert response.status_code == 503
    assert response.json() == {"detail": "configuration temporarily unavailable"}


def test_config_refuses_active_label_with_incomplete_literal_demo_counts(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    """Breaks if an incompletely ingested release can be presented as a usable demo."""

    class IncompleteRepository(FakeRepository):
        def release_state(self, release_id: str) -> ReleaseState:
            del release_id
            return ReleaseState("active", "gemini-embedding-2", 768, 4663)

        def release_stats(self, release_id: str) -> ReleaseStats:
            del release_id
            return ReleaseStats(4658, 4658, 4657, 2, 6, 4663)

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=IncompleteRepository(assets=repository.assets),
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/config")

    assert response.status_code == 503
    assert response.json() == {"detail": "configuration temporarily unavailable"}


def test_authenticated_chat_returns_citations_and_same_origin_poster(
    client: TestClient, login: Any
) -> None:
    """Breaks if grounded service output loses citations or lets the model choose a poster URL."""
    login()

    response = client.post("/api/chat", json={"question": "醉拳的視覺美學？"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["answer_markdown"].endswith("[pdf:drunken:p2]")
    assert payload["citations"] == [
        {
            "citation_id": "pdf:drunken:p2",
            "movie_id": "1978_ZQ_001",
            "movie_title": "醉拳",
            "source_kind": "pdf_page",
            "page_number": 2,
            "source_filename": "S 級港⽚-醉拳.pdf",
            "excerpt": "第二頁的受控分析摘錄。",
        }
    ]
    assert payload["movies"][0]["poster_url"] == "/api/posters/1978_ZQ_001"


def test_chat_passes_bounded_history_and_returns_facet_cards(
    client: TestClient, login: Any, query_service: FakeQueryService
) -> None:
    """Breaks if the chat route drops typed history or hides governed card facets."""
    login()

    response = client.post(
        "/api/chat",
        json={
            "question": "還有別的嗎？",
            "history": [{"question": "推薦喜劇", "answer": "三部。", "movie_ids": ["a", "b", "c"]}],
        },
    )

    assert response.status_code == 200
    assert query_service.calls == [
        QueryCall("還有別的嗎？", (ConversationExchange("推薦喜劇", "三部。", ("a", "b", "c")),))
    ]
    assert response.json()["movies"][0]["tier"] == "S"
    assert response.json()["movies"][0]["pilot_movie"] is True


def test_chat_rejects_fifth_history_exchange(client: TestClient, login: Any) -> None:
    """Breaks if the API silently truncates a client history beyond the four-turn contract."""
    login()
    exchanges = [
        {"question": f"問題 {index}", "answer": "答案", "movie_ids": [f"movie_{index}"]}
        for index in range(5)
    ]

    response = client.post("/api/chat", json={"question": "下一部", "history": exchanges})

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid request"}


@pytest.mark.parametrize(
    "history",
    [
        [{"question": "問題", "answer": "答案", "movie_ids": ["valid"], "extra": "nope"}],
        [{"question": "問題", "answer": "答案"}],
        [
            {
                "question": "問題",
                "answer": "答案",
                "movie_ids": [f"movie_{index}" for index in range(9)],
            }
        ],
        [{"question": "問題", "answer": "答" * 12_001, "movie_ids": []}],
    ],
)
def test_chat_rejects_history_outside_the_strict_public_contract(
    client: TestClient, login: Any, history: list[dict[str, object]]
) -> None:
    """Breaks if oversized or unrecognized anonymous history reaches the query service."""
    login()

    response = client.post("/api/chat", json={"question": "下一部", "history": history})

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid request"}


def test_config_refuses_incomplete_facet_health(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    """Breaks if a release with a missing tier/pilot facet can be advertised as healthy."""

    class IncompleteFacetRepository(FakeRepository):
        def facet_stats(self, release_id: str) -> FacetStats:
            del release_id
            return FacetStats(4658, 50, 313, 4294, 24)

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=IncompleteFacetRepository(assets=repository.assets),
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        assert (
            test_client.post("/api/session", json={"access_code": _ACCESS_CODE}).status_code == 204
        )
        response = test_client.get("/api/config")

    assert response.status_code == 503
    assert response.json() == {"detail": "configuration temporarily unavailable"}


def _runtime_environ() -> dict[str, str]:
    return {
        "GOOGLE_CLOUD_PROJECT": "motionexpaiweb",
        "VERTEX_LOCATION": "global",
        "RAG_RELEASE_ID": "v1.2-demo",
        "RAG_EMBEDDING_MODEL": "gemini-embedding-2",
        "RAG_EMBEDDING_DIMENSION": "768",
        "RAG_GENERATION_MODEL": "gemini-3.5-flash-lite",
        "RAG_RELEASE_BUCKET": "private-demo-bucket",
        "RAG_RELEVANCE_POLICY_SHA256": load_general_relevance_policy().artifact_sha256,
        "RAG_POSTER_AUTHORITY_SHA256": _POSTER_AUTHORITY_SHA256,
        "K_REVISION": "hk-movie-rag-demo-00010-abc",
        "RAG_IMAGE_DIGEST": f"sha256:{'1' * 64}",
        "RAG_DEMO_ACCESS_KEY": _ACCESS_CODE,
        "DB_NAME": "rag",
        "DB_USER": "rag_user",
        "DB_PASSWORD": "runtime-db-secret",
        "INSTANCE_CONNECTION_NAME": "project:region:instance",
    }


@pytest.mark.parametrize("configured", [None, "0" * 64])
def test_demo_settings_require_exact_packaged_relevance_policy_digest(
    configured: str | None,
) -> None:
    """Breaks if a revision can serve with a missing or unreviewed relevance policy."""
    environ = _runtime_environ()
    if configured is None:
        environ.pop("RAG_RELEVANCE_POLICY_SHA256")
    else:
        environ["RAG_RELEVANCE_POLICY_SHA256"] = configured

    with pytest.raises(DemoConfigurationError, match="relevance policy"):
        DemoSettings.from_env(environ)


@pytest.mark.parametrize("configured", [None, "0" * 64, _POSTER_AUTHORITY_SHA256.upper()])
def test_demo_settings_require_exact_lowercase_poster_authority_digest(
    configured: str | None,
) -> None:
    """Breaks if a revision can start without the exact reviewed poster authority."""
    environ = _runtime_environ()
    if configured is None:
        environ.pop("RAG_POSTER_AUTHORITY_SHA256")
    else:
        environ["RAG_POSTER_AUTHORITY_SHA256"] = configured

    with pytest.raises(DemoConfigurationError, match="poster authority"):
        DemoSettings.from_env(environ)


@pytest.mark.parametrize(
    ("field_name", "configured"),
    (
        ("K_REVISION", None),
        ("K_REVISION", "latest"),
        ("RAG_IMAGE_DIGEST", None),
        ("RAG_IMAGE_DIGEST", "sha256:short"),
        ("RAG_IMAGE_DIGEST", f"sha256:{'A' * 64}"),
    ),
)
def test_demo_settings_require_exact_serving_identity(
    field_name: str, configured: str | None
) -> None:
    """Breaks if a revision can conceal which image actually served a smoke request."""
    environ = _runtime_environ()
    if configured is None:
        environ.pop(field_name)
    else:
        environ[field_name] = configured

    with pytest.raises(DemoConfigurationError, match="serving identity"):
        DemoSettings.from_env(environ)


@pytest.mark.parametrize("configured", [None, "0" * 64, _POSTER_AUTHORITY_SHA256.upper()])
def test_invalid_poster_authority_refuses_lifespan_before_external_factories(
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
) -> None:
    """Breaks if invalid authority opens DB, GCS, or Vertex resources before refusal."""
    environ = _runtime_environ()
    if configured is None:
        environ.pop("RAG_POSTER_AUTHORITY_SHA256")
    else:
        environ["RAG_POSTER_AUTHORITY_SHA256"] = configured
    calls: list[str] = []

    class Pool:
        def close(self) -> None:
            calls.append("pool_close")

    monkeypatch.setattr(
        demo_api,
        "create_db_pool",
        lambda *_args: calls.append("db_pool") or Pool(),
    )
    monkeypatch.setattr(
        demo_api.storage,
        "Client",
        lambda **_kwargs: calls.append("gcs") or object(),
    )
    monkeypatch.setattr(
        demo_api,
        "VertexEmbeddingClient",
        lambda *_args: calls.append("embedding") or object(),
    )
    monkeypatch.setattr(
        demo_api,
        "VertexGenerationClient",
        lambda *_args: calls.append("generation") or object(),
    )
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: object())

    application = create_app(environ=environ)
    with (
        pytest.raises(DemoConfigurationError, match="poster authority"),
        TestClient(application, base_url="https://testserver"),
    ):
        pass

    assert calls == []


def test_tampered_packaged_authority_refuses_lifespan_before_database_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a configured digest can self-approve a changed packaged authority."""
    calls: list[str] = []
    monkeypatch.setattr(
        demo_api,
        "load_poster_serving_authority",
        lambda: (_ for _ in ()).throw(PosterAuthorityError("tampered-secret-detail")),
        raising=False,
    )
    monkeypatch.setattr(
        demo_api,
        "create_db_pool",
        lambda *_args: calls.append("db_pool") or object(),
    )

    application = create_app(environ=_runtime_environ())
    with (
        pytest.raises(DemoConfigurationError, match="poster authority") as raised,
        TestClient(application, base_url="https://testserver"),
    ):
        pass

    assert calls == []
    assert "tampered-secret-detail" not in str(raised.value)


def test_runtime_lifespan_uses_pooled_repository_and_closes_pool_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
) -> None:
    """Breaks if runtime retains a shared connection or lifespan leaks its opened pool."""

    class Pool:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    pool = Pool()
    observed: dict[str, object] = {}

    def from_pool(cls: type[object], received_pool: object) -> FakeRepository:
        observed["repository_class"] = cls
        observed["pool"] = received_pool
        return repository

    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: pool, raising=False)
    monkeypatch.setattr(demo_api.RagRepository, "from_pool", classmethod(from_pool), raising=False)
    monkeypatch.setattr(demo_api, "VertexEmbeddingClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "VertexGenerationClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())

    application = create_app(environ=_runtime_environ())
    with TestClient(application, base_url="https://testserver") as test_client:
        assert test_client.get("/health").json() == {"status": "ok"}
        services = application.state.demo_services
        assert services.repository is repository
        assert services.query_service is query_service
        assert services.closeable is pool
        assert pool.close_calls == 0

    assert observed == {"repository_class": demo_api.RagRepository, "pool": pool}
    assert pool.close_calls == 1


def test_runtime_service_construction_failure_closes_pool_and_redacts_error(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
) -> None:
    """Breaks if startup after pool readiness leaks the pool or dependency details."""

    class Pool:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    pool = Pool()
    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: pool, raising=False)
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(lambda _cls, _pool: repository),
        raising=False,
    )

    def fail_embedding(*_args: object) -> object:
        raise RuntimeError("postgresql://rag_user:runtime-db-secret@cloudsql/rag")

    monkeypatch.setattr(demo_api, "VertexEmbeddingClient", fail_embedding)

    with pytest.raises(RagDatabaseError, match="runtime service startup failed") as raised:
        demo_api._runtime_services(_runtime_environ())

    formatted = "".join(traceback.format_exception(raised.value))
    assert pool.close_calls == 1
    assert "runtime-db-secret" not in str(raised.value)
    assert "postgresql" not in str(raised.value)
    assert "runtime-db-secret" not in formatted
    assert "postgresql" not in formatted


def _assert_redacted_stage_log(
    caplog: pytest.LogCaptureFixture, *, stage: str, exception_type: str, secret: str
) -> None:
    messages = [
        record.getMessage() for record in caplog.records if record.name == "hk_movie_rag.demo_api"
    ]
    assert messages == [f"stage={stage} exception_type={exception_type}"]
    assert secret not in caplog.text
    assert "postgresql" not in caplog.text


def test_pool_checkout_timeout_is_controlled_503_with_redacted_config_db_log(
    settings: DemoSettings,
    query_service: FakeQueryService,
    storage: FakePosterStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if pool pressure becomes a 500 or exposes checkout/connection details."""
    secret = "postgresql://rag_user:checkout-secret@cloudsql/rag"

    class TimeoutPool:
        def connection(self, *, timeout: float) -> object:
            assert 0 < timeout <= 30
            raise TimeoutError(secret)

    repository = rag_db.RagRepository.from_pool(TimeoutPool())
    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=repository,
        poster_storage=storage,
    )
    caplog.set_level(logging.WARNING, logger="hk_movie_rag.demo_api")
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/config")

    assert response.status_code == 503
    assert response.json() == {"detail": "configuration temporarily unavailable"}
    assert "checkout-secret" not in response.text
    _assert_redacted_stage_log(
        caplog, stage="config_db", exception_type="RagDatabaseError", secret="checkout-secret"
    )


def test_chat_backend_failure_logs_only_stage_and_exception_type(
    settings: DemoSettings,
    repository: FakeRepository,
    storage: FakePosterStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "postgresql://rag_user:chat-secret@cloudsql/rag"
    application = create_app(
        settings=settings,
        query_service=FakeQueryService(failure=GroundingError(secret)),
        repository=repository,
        poster_storage=storage,
    )
    caplog.set_level(logging.WARNING, logger="hk_movie_rag.demo_api")
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.post("/api/chat", json={"question": "醉拳的美學？"})

    assert response.status_code == 503
    _assert_redacted_stage_log(
        caplog, stage="chat_backend", exception_type="GroundingError", secret="chat-secret"
    )


def test_poster_database_failure_logs_only_stage_and_exception_type(
    settings: DemoSettings,
    query_service: FakeQueryService,
    storage: FakePosterStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "postgresql://rag_user:poster-db-secret@cloudsql/rag"

    class FailingRepository(FakeRepository):
        def get_poster_asset(self, release_id: str, movie_id: str) -> dict[str, object] | None:
            del release_id, movie_id
            raise RuntimeError(secret)

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=FailingRepository(),
        poster_storage=storage,
    )
    caplog.set_level(logging.WARNING, logger="hk_movie_rag.demo_api")
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/posters/1978_ZQ_001")

    assert response.status_code == 503
    _assert_redacted_stage_log(
        caplog, stage="poster_db", exception_type="RuntimeError", secret="poster-db-secret"
    )


def test_poster_storage_failure_logs_only_stage_and_exception_type(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "gs://private-demo-bucket/poster-storage-secret.webp"

    class FailingStorage:
        def open_object(self, *_args: object, **_kwargs: object) -> PosterContent:
            raise RuntimeError(secret)

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=repository,
        poster_storage=FailingStorage(),
    )
    caplog.set_level(logging.WARNING, logger="hk_movie_rag.demo_api")
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/posters/1978_ZQ_001")

    assert response.status_code == 503
    _assert_redacted_stage_log(
        caplog,
        stage="poster_storage",
        exception_type="RuntimeError",
        secret="poster-storage-secret",
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"question": "   "},
        {"question": "問題", "unexpected": "field"},
        {"question": "問" * 1001},
    ],
)
def test_chat_rejects_malformed_or_out_of_bounds_input_with_controlled_error(
    client: TestClient, login: Any, body: dict[str, object]
) -> None:
    """Breaks if malformed JSON reaches Vertex or framework validation details escape."""
    login()

    response = client.post("/api/chat", json=body)

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid request"}


def test_chat_dependency_failure_does_not_leak_stack_or_dependency_message(
    settings: DemoSettings,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    """Breaks if a DB/Vertex exception body reaches the browser."""
    query = FakeQueryService(failure=GroundingError("postgresql://user:secret@host/db"))
    application = create_app(
        settings=settings,
        query_service=query,
        repository=repository,
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.post("/api/chat", json={"question": "醉拳的美學？"})

    assert response.status_code == 503
    assert response.json() == {"detail": "chat temporarily unavailable"}
    assert "secret" not in response.text
    assert "postgresql" not in response.text


def test_chat_rejects_non_same_origin_movie_media_even_if_a_dependency_regresses(
    settings: DemoSettings,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    """Breaks if an upstream regression can serialize a model-controlled external poster URL."""

    class UnsafeQueryService:
        def answer(
            self, question: str, history: tuple[ConversationExchange, ...] = ()
        ) -> ChatAnswer:
            del question, history
            return ChatAnswer(
                answer_markdown="受控答案。[metadata:movie]",
                citations=(
                    Citation(
                        citation_id="metadata:movie",
                        movie_id="movie",
                        movie_title="電影",
                        source_kind="movie_metadata",
                        page_number=None,
                        source_filename=None,
                        excerpt="資料",
                    ),
                ),
                movies=(
                    MovieCard(
                        movie_id="movie",
                        chinese_title="電影",
                        english_title="Movie",
                        release_date="2000",
                        director="導演",
                        cast="演員",
                        genre="類型",
                        tier="S",
                        pilot_movie=False,
                        poster_url="https://untrusted.invalid/poster.jpg",
                    ),
                ),
            )

    application = create_app(
        settings=settings,
        query_service=UnsafeQueryService(),
        repository=repository,
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.post("/api/chat", json={"question": "電影資料？"})

    assert response.status_code == 503
    assert response.json() == {"detail": "chat temporarily unavailable"}
    assert "untrusted.invalid" not in response.text


@pytest.mark.parametrize("movie_id", ["1978_ZQ_001", "1982_ZJPD_001", "manual_movie"])
def test_poster_proxy_streams_only_approved_exact_db_object_with_private_headers(
    client: TestClient,
    login: Any,
    storage: FakePosterStorage,
    repository: FakeRepository,
    movie_id: str,
) -> None:
    """Breaks if approved private poster bytes, MIME, ETag, rights, or exact key drift."""
    login()

    response = client.get(f"/api/posters/{movie_id}")

    assert response.status_code == 200
    assert response.content == _POSTER_BYTES
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["etag"] == '"poster-etag"'
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-rag-rights-status"] == "unknown"
    expected_name = f"assets/posters/derived/{movie_id}.webp"
    assert storage.calls[-1] == (
        "private-demo-bucket",
        expected_name,
        _POSTER_SHA256,
        len(_POSTER_BYTES),
        "image/webp",
        16 * 1024 * 1024,
    )
    asset = repository.assets[movie_id]
    assert asset is not None
    assert asset["content_sha256"] == _ORIGINAL_POSTER_SHA256
    assert asset["derived_content_sha256"] == _POSTER_SHA256
    assert "gs://" not in str(response.headers)


@pytest.mark.parametrize(
    "rights_status", ["missing", "empty", "restricted", "cleared", "forbidden"]
)
def test_poster_proxy_rejects_every_non_unknown_rights_status_before_storage(
    client: TestClient,
    login: Any,
    storage: FakePosterStorage,
    rights_status: str,
) -> None:
    """Breaks if a header-safe but unauthorized source-rights state can serve bytes."""
    login()

    response = client.get(f"/api/posters/rights_{rights_status}")

    assert response.status_code == 404
    assert response.json() == {"detail": "poster not found"}
    assert storage.calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/posters/conflicted_movie",
        "/api/posters/missing_movie",
        "/api/posters/wrong_hash",
        "/api/posters/wrong_length",
        "/api/posters/wrong_mime",
        "/api/posters/absolute_gs",
        "/api/posters/absolute_path",
        "/api/posters/parent_path",
        "/api/posters/alternate_prefix",
        "/api/posters/wrong_movie",
        "/api/posters/wrong_extension",
        "/api/posters/query_key",
        "/api/posters/fragment_key",
        "/api/posters/redirect_uri",
        "/api/posters/%2E%2E%2Fsecret",
        "/api/posters/bad%00id",
    ],
)
def test_poster_proxy_rejects_conflict_missing_tampering_and_never_accepts_object_path(
    client: TestClient, login: Any, path: str
) -> None:
    """Breaks if a caller can select an object path or bypass governed poster state."""
    login()

    response = client.get(path)

    assert response.status_code in {404, 422}
    assert "gs://" not in response.text


def test_all_113_nonapproved_release_rows_are_unavailable_without_storage_reads(
    settings: DemoSettings,
    query_service: FakeQueryService,
    storage: FakePosterStorage,
) -> None:
    """Breaks if missing/conflict/placeholder rows enter the 4,545-object allowlist."""
    statuses = ("content_conflict", "missing", "placeholder")
    assets = {
        f"unavailable_{index:03d}": _poster_asset(
            f"unavailable_{index:03d}", quality_status=statuses[index % len(statuses)]
        )
        for index in range(113)
    }
    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=FakeRepository(assets=assets),
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        statuses_seen = [
            test_client.get(f"/api/posters/{movie_id}").status_code for movie_id in assets
        ]

    assert statuses_seen == [404] * 113
    assert storage.calls == []


@pytest.mark.parametrize(
    "missing_field",
    ["derived_content_sha256", "derived_byte_length", "derived_mime_type"],
)
def test_incomplete_derived_identity_is_rejected_before_storage(
    settings: DemoSettings,
    query_service: FakeQueryService,
    missing_field: str,
) -> None:
    """Breaks if the proxy falls back to the original hash or guesses WebP metadata."""
    asset = _poster_asset("incomplete_movie")
    del asset[missing_field]
    storage = FakePosterStorage()
    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=FakeRepository(assets={"incomplete_movie": asset}),
        poster_storage=storage,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/posters/incomplete_movie")

    assert response.status_code == 404
    assert storage.calls == []


def test_invalid_storage_adapter_result_returns_controlled_poster_error(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
) -> None:
    """Breaks if a regressed storage adapter turns poster validation into an uncontrolled 500."""

    class InvalidPosterStorage:
        def open_object(self, *_args: object, **_kwargs: object) -> object:
            return object()

    application = create_app(
        settings=settings,
        query_service=query_service,
        repository=repository,
        poster_storage=InvalidPosterStorage(),  # type: ignore[arg-type]
    )
    with TestClient(
        application, base_url="https://testserver", raise_server_exceptions=False
    ) as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        response = test_client.get("/api/posters/1978_ZQ_001")

    assert response.status_code == 404
    assert response.json() == {"detail": "poster not found"}


def test_logout_deletes_session_and_relocks_data_routes(client: TestClient, login: Any) -> None:
    """Breaks if logout leaves a usable session cookie in the browser."""
    login()
    assert client.get("/api/config").status_code == 200

    response = client.delete("/api/session")

    assert response.status_code == 204
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert client.get("/api/config").status_code == 401


def test_explicit_offline_factory_runs_same_auth_chat_and_poster_contract_without_cloud() -> None:
    """Breaks if local browser smoke needs DB, GCS, or Vertex credentials."""
    application = create_offline_app(
        environ={"RAG_DEMO_OFFLINE": "1", "RAG_DEMO_ACCESS_KEY": "local-only-code"}
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        assert test_client.post("/api/chat", json={"question": "醉拳？"}).status_code == 401
        assert (
            test_client.post("/api/session", json={"access_code": "local-only-code"}).status_code
            == 204
        )
        answer = test_client.post("/api/chat", json={"question": "醉拳的視覺美學？"})
        config = test_client.get("/api/config")
        drunken_poster = test_client.get("/api/posters/1978_ZQ_001")
        aces_poster = test_client.get("/api/posters/1982_ZJPD_001")
        unavailable = test_client.get("/api/posters/unavailable_movie")

    assert answer.status_code == 200
    assert config.status_code == 200
    assert config.json()["poster_authority_sha256"] == _POSTER_AUTHORITY_SHA256
    assert config.json()["graph_enabled"] is False
    assert answer.json()["citations"][0]["page_number"] == 2
    assert drunken_poster.status_code == 200
    assert aces_poster.status_code == 200
    assert drunken_poster.headers["content-type"].startswith("image/")
    assert aces_poster.headers["content-type"].startswith("image/")
    assert unavailable.status_code == 404


def test_offline_factory_refuses_cloud_run_environment() -> None:
    """Breaks if a deployment can accidentally start fake/offline data on Cloud Run."""
    with pytest.raises(DemoConfigurationError, match="offline demo is local-only"):
        create_offline_app(
            environ={
                "RAG_DEMO_OFFLINE": "1",
                "RAG_DEMO_ACCESS_KEY": "local-only-code",
                "K_SERVICE": "hk-movie-rag-demo",
            }
        )


def test_disabled_config_omits_every_graph_binding_key_and_routes_remain_controlled(
    client: TestClient,
    login: Any,
) -> None:
    login()

    config = client.get("/api/config")
    graph = client.get("/api/graph/search?q=醉拳")

    assert config.status_code == 200
    assert config.json()["graph_enabled"] is False
    assert "graph_projection_id" not in config.json()
    assert "graph_projection_sha256" not in config.json()
    assert "graph_asset_sha256" not in config.json()
    assert graph.status_code == 404
    assert graph.json()["detail"] == "graph not found"
    assert re.fullmatch(r"[0-9a-f]{32}", graph.json()["request_id"])


@pytest.mark.parametrize(
    ("method", "path", "status_code", "detail"),
    [
        ("get", "/api/graph/not-a-route", 404, "graph not found"),
        ("put", "/api/graph/search", 405, "invalid graph request"),
        (
            "get",
            "/api/graph/entities/gs:%2F%2Fprivate-bucket%2Fgraph",
            404,
            "graph not found",
        ),
    ],
)
def test_graph_framework_404_and_405_use_safe_request_id_envelopes(
    client: TestClient,
    method: str,
    path: str,
    status_code: int,
    detail: str,
) -> None:
    response = getattr(client, method)(path)

    assert response.status_code == status_code
    assert response.json()["detail"] == detail
    assert re.fullmatch(r"[0-9a-f]{32}", response.json()["request_id"])
    assert "private-bucket" not in response.text


def test_graphical_prefix_is_not_treated_as_graph_namespace(client: TestClient) -> None:
    response = client.get("/api/graphical")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert "request_id" not in response.text


def test_enabled_config_uses_only_validated_dynamic_binding_values(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    enabled = replace(
        settings,
        graph_enabled=True,
        graph_projection_sha256=_GRAPH_PROJECTION_SHA256,
    )
    application = create_app(
        settings=enabled,
        query_service=query_service,
        repository=repository,
        poster_storage=storage,
        graph_binding=_GRAPH_BINDING,
        graph_service=object(),
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        assert (
            test_client.post("/api/session", json={"access_code": _ACCESS_CODE}).status_code == 204
        )
        response = test_client.get("/api/config")

    assert response.status_code == 200
    payload = response.json()
    assert payload["graph_enabled"] is True
    assert payload["graph_asset_sha256"] == _GRAPH_BINDING.graph_asset_sha256
    assert payload["graph_projection_id"] == _GRAPH_BINDING.projection_id
    assert payload["graph_projection_sha256"] == _GRAPH_BINDING.projection_digest
    assert _GRAPH_MANIFEST_SHA256 not in response.text


def test_enabled_but_database_not_ready_isolated_to_graph_config_and_routes(
    settings: DemoSettings,
    query_service: FakeQueryService,
    repository: FakeRepository,
    storage: FakePosterStorage,
) -> None:
    enabled = replace(
        settings,
        graph_enabled=True,
        graph_projection_sha256=_GRAPH_PROJECTION_SHA256,
    )
    application = create_app(
        settings=enabled,
        query_service=query_service,
        repository=repository,
        poster_storage=storage,
        graph_binding=_GRAPH_BINDING,
        graph_service=None,
    )
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": _ACCESS_CODE})
        config = test_client.get("/api/config")
        graph = test_client.get("/api/graph/search?q=醉拳")
        chat = test_client.post("/api/chat", json={"question": "醉拳？"})
        poster = test_client.get("/api/posters/1978_ZQ_001")

    assert config.status_code == 503
    assert config.json() == {"detail": "configuration temporarily unavailable"}
    assert graph.status_code == 503
    assert graph.json()["projection_id"] == "v1.2-kg1"
    assert chat.status_code == 200
    assert poster.status_code == 200


def test_matching_graph_package_is_proven_before_pool_and_reuses_runtime_clients(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
) -> None:
    events: list[object] = []

    class Pool:
        def close(self) -> None:
            events.append("pool_close")

    pool = Pool()

    class ReadyGraphRepository:
        def assert_projection_ready(self, *args: object) -> None:
            events.append(("graph_ready", args))

    graph_repository = ReadyGraphRepository()
    embedding = object()
    generation = object()
    graph_query = object()
    graph_explanation = object()
    graph_facade = object()

    monkeypatch.setattr(
        demo_api,
        "load_packaged_graph_binding",
        lambda: events.append("load_binding") or _GRAPH_BINDING,
    )
    monkeypatch.setattr(
        demo_api,
        "create_db_pool",
        lambda _settings: events.append("pool") or pool,
    )
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(
            lambda _cls, received: events.append(("rag_repository", received)) or repository
        ),
    )

    class GraphRepositoryFactory:
        @classmethod
        def from_pool(cls, received: object) -> object:
            del cls
            events.append(("graph_repository", received))
            return graph_repository

    monkeypatch.setattr(demo_api, "GraphRepository", GraphRepositoryFactory)
    monkeypatch.setattr(
        demo_api,
        "VertexEmbeddingClient",
        lambda *_args: events.append("embedding") or embedding,
    )
    monkeypatch.setattr(
        demo_api,
        "VertexGenerationClient",
        lambda *_args: events.append("generation") or generation,
    )
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(
        demo_api,
        "GraphQueryService",
        lambda **kwargs: events.append(("graph_query", kwargs)) or graph_query,
    )
    monkeypatch.setattr(
        demo_api,
        "GraphExplanationService",
        lambda **kwargs: events.append(("graph_explanation", kwargs)) or graph_explanation,
    )
    monkeypatch.setattr(
        demo_api,
        "GraphServiceFacade",
        lambda query, explanation: events.append(("facade", query, explanation)) or graph_facade,
    )
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())
    environ = _runtime_environ()
    environ.update(
        RAG_GRAPH_ENABLED="true",
        RAG_GRAPH_PROJECTION_SHA256=_GRAPH_PROJECTION_SHA256,
    )

    services = demo_api._runtime_services(environ)

    assert events.index("load_binding") < events.index("pool")
    assert events.count("embedding") == 1
    assert events.count("generation") == 1
    assert services.graph_binding is _GRAPH_BINDING
    assert services.graph_service is graph_facade
    readiness = next(
        item for item in events if isinstance(item, tuple) and item[0] == "graph_ready"
    )
    assert readiness[1] == (
        "v1.2-kg1",
        _GRAPH_PROJECTION_SHA256,
        "v1.2-demo",
    )
    assert events.index(readiness) < next(
        index
        for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "graph_query"
    )
    graph_query_kwargs = next(
        item[1] for item in events if isinstance(item, tuple) and item[0] == "graph_query"
    )
    assert graph_query_kwargs["binding"].projection_id == "v1.2-kg1"
    assert graph_query_kwargs["binding"].projection_digest == _GRAPH_PROJECTION_SHA256
    assert graph_query_kwargs["binding"].rag_release_id == "v1.2-demo"
    assert graph_query_kwargs["repository"] is graph_repository
    assert graph_query_kwargs["poster_repository"] is repository
    assert graph_query_kwargs["embedding_client"] is embedding
    graph_explanation_kwargs = next(
        item[1] for item in events if isinstance(item, tuple) and item[0] == "graph_explanation"
    )
    assert graph_explanation_kwargs["path_reloader"] is graph_query
    assert graph_explanation_kwargs["generator"] is generation
    assert graph_explanation_kwargs["rag_repository"] is repository
    assert graph_explanation_kwargs["embedding_client"] is embedding


def test_syntactically_valid_graph_digest_mismatch_refuses_before_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        demo_api,
        "load_packaged_graph_binding",
        lambda: events.append("binding") or _GRAPH_BINDING,
    )
    monkeypatch.setattr(
        demo_api,
        "create_db_pool",
        lambda _settings: events.append("pool") or object(),
    )
    environ = _runtime_environ()
    environ.update(RAG_GRAPH_ENABLED="true", RAG_GRAPH_PROJECTION_SHA256="0" * 64)

    with pytest.raises(DemoConfigurationError, match="graph configuration"):
        demo_api._runtime_services(environ)

    assert events == ["binding"]


def test_disabled_runtime_never_reads_or_constructs_graph_dependencies_and_reuses_one_client_pair(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
) -> None:
    events: list[str] = []

    class Pool:
        def close(self) -> None:
            events.append("close")

    class ForbiddenGraphRepository:
        @classmethod
        def from_pool(cls, _pool: object) -> object:
            raise AssertionError("graph repository constructed while disabled")

    monkeypatch.setattr(
        demo_api,
        "load_packaged_graph_binding",
        lambda: (_ for _ in ()).throw(AssertionError("graph authority read while disabled")),
    )
    monkeypatch.setattr(demo_api, "GraphRepository", ForbiddenGraphRepository)
    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: Pool())
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(lambda _cls, _pool: repository),
    )
    monkeypatch.setattr(
        demo_api,
        "VertexEmbeddingClient",
        lambda *_args: events.append("embedding") or object(),
    )
    monkeypatch.setattr(
        demo_api,
        "VertexGenerationClient",
        lambda *_args: events.append("generation") or object(),
    )
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())

    services = demo_api._runtime_services(_runtime_environ())

    assert events == ["embedding", "generation"]
    assert services.graph_binding is None
    assert services.graph_service is None


@pytest.mark.parametrize(
    "readiness_error",
    [demo_api.GraphNotReadyError, demo_api.GraphDatabaseError],
)
def test_runtime_graph_readiness_failure_keeps_legacy_services_and_bound_unavailable_capability(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
    readiness_error: type[Exception],
) -> None:
    secret = "postgresql://runtime-secret@private/graph"
    events: list[object] = []

    class Pool:
        def close(self) -> None:
            events.append("close")

    class NotReadyGraphRepository:
        @classmethod
        def from_pool(cls, received: object) -> NotReadyGraphRepository:
            events.append(("graph_repository", received))
            return cls()

        def assert_projection_ready(self, *args: object) -> None:
            events.append(("readiness", args))
            raise readiness_error(secret)

    monkeypatch.setattr(demo_api, "load_packaged_graph_binding", lambda: _GRAPH_BINDING)
    monkeypatch.setattr(demo_api, "GraphRepository", NotReadyGraphRepository)
    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: Pool())
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(lambda _cls, _pool: repository),
    )
    monkeypatch.setattr(demo_api, "VertexEmbeddingClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "VertexGenerationClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())
    environ = _runtime_environ()
    environ.update(
        RAG_GRAPH_ENABLED="true",
        RAG_GRAPH_PROJECTION_SHA256=_GRAPH_PROJECTION_SHA256,
    )

    services = demo_api._runtime_services(environ)

    assert services.query_service is query_service
    assert services.repository is repository
    assert services.graph_binding is _GRAPH_BINDING
    assert services.graph_service is None
    assert ("readiness", ("v1.2-kg1", _GRAPH_PROJECTION_SHA256, "v1.2-demo")) in events
    assert "close" not in events


def test_runtime_graph_constructor_failure_blocks_startup_and_closes_pool(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
) -> None:
    events: list[object] = []

    class Pool:
        def close(self) -> None:
            events.append("close")

    class ReadyGraphRepository:
        @classmethod
        def from_pool(cls, received: object) -> ReadyGraphRepository:
            events.append(("graph_repository", received))
            return cls()

        def assert_projection_ready(self, *args: object) -> None:
            events.append(("readiness", args))

    monkeypatch.setattr(demo_api, "load_packaged_graph_binding", lambda: _GRAPH_BINDING)
    monkeypatch.setattr(demo_api, "GraphRepository", ReadyGraphRepository)
    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: Pool())
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(lambda _cls, _pool: repository),
    )
    monkeypatch.setattr(demo_api, "VertexEmbeddingClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "VertexGenerationClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())
    monkeypatch.setattr(
        demo_api,
        "GraphQueryService",
        lambda **_kwargs: (_ for _ in ()).throw(
            RuntimeError("missing packaged graph normalization policy")
        ),
    )
    environ = _runtime_environ()
    environ.update(
        RAG_GRAPH_ENABLED="true",
        RAG_GRAPH_PROJECTION_SHA256=_GRAPH_PROJECTION_SHA256,
    )

    with pytest.raises(RagDatabaseError, match="runtime service startup failed"):
        demo_api._runtime_services(environ)

    assert "close" in events
    assert any(isinstance(item, tuple) and item[0] == "readiness" for item in events)


@pytest.mark.parametrize("failure_stage", ["repository", "readiness"])
def test_unexpected_graph_repository_failure_is_redacted_and_closes_pool(
    monkeypatch: pytest.MonkeyPatch,
    repository: FakeRepository,
    query_service: FakeQueryService,
    failure_stage: str,
) -> None:
    secret = "postgresql://operator:secret@private/graph"
    events: list[str] = []

    class Pool:
        def close(self) -> None:
            events.append("close")

    class UnexpectedGraphRepository:
        @classmethod
        def from_pool(cls, _received: object) -> UnexpectedGraphRepository:
            if failure_stage == "repository":
                raise RuntimeError(secret)
            return cls()

        def assert_projection_ready(self, *_args: object) -> None:
            raise ValueError(secret)

    monkeypatch.setattr(demo_api, "load_packaged_graph_binding", lambda: _GRAPH_BINDING)
    monkeypatch.setattr(demo_api, "GraphRepository", UnexpectedGraphRepository)
    monkeypatch.setattr(demo_api, "create_db_pool", lambda _settings: Pool())
    monkeypatch.setattr(
        demo_api.RagRepository,
        "from_pool",
        classmethod(lambda _cls, _pool: repository),
    )
    monkeypatch.setattr(demo_api, "VertexEmbeddingClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "VertexGenerationClient", lambda *_args: object())
    monkeypatch.setattr(demo_api, "QueryService", lambda *_args: query_service)
    monkeypatch.setattr(demo_api.storage, "Client", lambda **_kwargs: object())
    environ = _runtime_environ()
    environ.update(
        RAG_GRAPH_ENABLED="true",
        RAG_GRAPH_PROJECTION_SHA256=_GRAPH_PROJECTION_SHA256,
    )

    with pytest.raises(RagDatabaseError) as caught:
        demo_api._runtime_services(environ)

    assert str(caught.value) == "runtime service startup failed"
    assert secret not in str(caught.value)
    assert events == ["close"]


def test_production_import_and_rejected_offline_guard_never_import_graph_fixture(
    tmp_path: Path,
) -> None:
    script = """
import builtins
real_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'hk_movie_rag.kg_demo' or name.endswith('.kg_demo'):
        raise AssertionError('offline fixture imported')
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded
from hk_movie_rag.demo_api import DemoConfigurationError, create_app, create_offline_app
create_app()
try:
    create_offline_app({'RAG_DEMO_OFFLINE':'1','RAG_DEMO_ACCESS_KEY':'x','K_SERVICE':'cloud'})
except DemoConfigurationError:
    print('guarded')
"""
    executed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert executed.returncode == 0, executed.stdout + executed.stderr
    assert executed.stdout.strip() == "guarded"


def test_offline_movie_entities_bind_their_canonical_payload_digest() -> None:
    application = create_offline_app(
        environ={
            "RAG_DEMO_OFFLINE": "1",
            "RAG_DEMO_ACCESS_KEY": "local-only-code",
            "RAG_GRAPH_ENABLED": "true",
            "RAG_GRAPH_PROJECTION_SHA256": _GRAPH_PROJECTION_SHA256,
        }
    )

    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": "local-only-code"})
        responses = [
            test_client.get(f"/api/graph/entities/movie:{movie_id}")
            for movie_id in ("1978_ZQ_001", "1982_ZJPD_001", "offline_unavailable")
        ]

    for response in responses:
        assert response.status_code == 200
        entity = response.json()["entity"]
        assert entity["movie_payload_sha256"] == rag_movie_payload_sha256(entity["movie_payload"])


@pytest.mark.parametrize(
    "query",
    [
        "海報不可用示範",
        "movie:offline_unavailable",
        "Unavailable Poster Fixture",
    ],
)
def test_offline_unavailable_poster_entity_is_reachable_only_by_its_exact_fixture_queries(
    query: str,
) -> None:
    """Breaks if browser acceptance cannot explicitly reach the null-poster fixture."""
    application = create_offline_app(
        environ={
            "RAG_DEMO_OFFLINE": "1",
            "RAG_DEMO_ACCESS_KEY": "local-only-code",
            "RAG_GRAPH_ENABLED": "true",
            "RAG_GRAPH_PROJECTION_SHA256": _GRAPH_PROJECTION_SHA256,
        }
    )

    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": "local-only-code"})
        response = test_client.get(
            "/api/graph/search",
            params={"q": query, "entity_type": "movie"},
        )

    assert response.status_code == 200
    assert [item["entity"]["entity_id"] for item in response.json()["items"]] == [
        "movie:offline_unavailable"
    ]
    assert response.json()["items"][0]["entity"]["poster_url"] is None
    assert response.json()["has_more"] is False
    assert response.json()["next_cursor"] is None


def test_offline_fixture_serves_deterministic_graph_only_after_guard() -> None:
    application = create_offline_app(
        environ={
            "RAG_DEMO_OFFLINE": "1",
            "RAG_DEMO_ACCESS_KEY": "local-only-code",
            "RAG_GRAPH_ENABLED": "true",
            "RAG_GRAPH_PROJECTION_SHA256": _GRAPH_PROJECTION_SHA256,
        }
    )
    person_id = f"person-name:{'1' * 64}"
    genre_id = "genre:%E5%8B%95%E4%BD%9C"
    edge_director = "2" * 64
    edge_writer = "3" * 64
    edge_cast = "4" * 64
    edge_genre = "5" * 64
    with TestClient(application, base_url="https://testserver") as test_client:
        test_client.post("/api/session", json={"access_code": "local-only-code"})
        config = test_client.get("/api/config")
        search = test_client.get("/api/graph/search?q=醉拳")
        search_page_1 = test_client.get("/api/graph/search?q=醉拳&limit=1")
        search_page_2 = test_client.get(
            "/api/graph/search?q=醉拳&limit=1&cursor=offline-search-page-2"
        )
        person_search = test_client.get("/api/graph/search?q=袁和平&entity_type=person")
        entity = test_client.get("/api/graph/entities/movie:1978_ZQ_001")
        person_entity = test_client.get(f"/api/graph/entities/{person_id}")
        genre_entity = test_client.get(f"/api/graph/entities/{genre_id}")
        unavailable_entity = test_client.get("/api/graph/entities/movie:offline_unavailable")
        neighborhood = test_client.post(
            "/api/graph/neighborhood",
            json={
                "origin_entity_id": "movie:1978_ZQ_001",
                "expanded_entity_id": person_id,
                "path": {
                    "entity_ids": ["movie:1978_ZQ_001", person_id],
                    "edge_ids": [edge_director],
                },
                "predicates": ["DIRECTED_BY", "WRITTEN_BY", "ACTED_IN"],
                "page_size": 30,
                "cursor": None,
            },
        )
        movie_neighborhood = test_client.post(
            "/api/graph/neighborhood",
            json={
                "origin_entity_id": "movie:1978_ZQ_001",
                "expanded_entity_id": "movie:1978_ZQ_001",
                "path": {
                    "entity_ids": ["movie:1978_ZQ_001"],
                    "edge_ids": [],
                },
                "predicates": ["DIRECTED_BY", "WRITTEN_BY"],
                "page_size": 30,
                "cursor": None,
            },
        )
        person_page_1 = test_client.post(
            "/api/graph/neighborhood",
            json={
                "origin_entity_id": "movie:1978_ZQ_001",
                "expanded_entity_id": person_id,
                "path": {
                    "entity_ids": ["movie:1978_ZQ_001", person_id],
                    "edge_ids": [edge_director],
                },
                "predicates": ["DIRECTED_BY", "WRITTEN_BY", "ACTED_IN"],
                "page_size": 1,
                "cursor": None,
            },
        )
        person_page_2 = test_client.post(
            "/api/graph/neighborhood",
            json={
                "origin_entity_id": "movie:1978_ZQ_001",
                "expanded_entity_id": person_id,
                "path": {
                    "entity_ids": ["movie:1978_ZQ_001", person_id],
                    "edge_ids": [edge_director],
                },
                "predicates": ["DIRECTED_BY", "WRITTEN_BY", "ACTED_IN"],
                "page_size": 1,
                "cursor": "offline-neighborhood-page-2",
            },
        )
        second_movie_neighborhood = test_client.post(
            "/api/graph/neighborhood",
            json={
                "origin_entity_id": "movie:1978_ZQ_001",
                "expanded_entity_id": "movie:1982_ZJPD_001",
                "path": {
                    "entity_ids": [
                        "movie:1978_ZQ_001",
                        person_id,
                        "movie:1982_ZJPD_001",
                    ],
                    "edge_ids": [edge_director, edge_cast],
                },
                "predicates": ["ACTED_IN", "HAS_GENRE"],
                "page_size": 30,
                "cursor": None,
            },
        )
        paths = test_client.post(
            "/api/graph/paths",
            json={
                "source_entity_id": "movie:1978_ZQ_001",
                "target_entity_id": genre_id,
                "max_depth": 3,
                "max_paths": 20,
            },
        )
        recommendations = test_client.post(
            "/api/graph/recommendations",
            json={
                "anchor_entity_id": "movie:1978_ZQ_001",
                "path": None,
                "required_entity_ids": [],
                "release_year_min": None,
                "release_year_max": None,
                "data_tiers": [],
                "preference": "",
                "limit": 8,
                "excluded_movie_entity_ids": [],
            },
        )
        explanation = test_client.post(
            "/api/graph/explain",
            json={
                "question": "醉拳和袁和平有什麼關係？",
                "path_entity_ids": ["movie:1978_ZQ_001", person_id],
                "path_edge_ids": [edge_director],
            },
        )
        long_explanation = test_client.post(
            "/api/graph/explain",
            json={
                "question": "這條三段關係是什麼？",
                "path_entity_ids": [
                    "movie:1978_ZQ_001",
                    person_id,
                    "movie:1982_ZJPD_001",
                    genre_id,
                ],
                "path_edge_ids": [edge_director, edge_cast, edge_genre],
            },
        )
        unavailable = test_client.get("/api/posters/offline_unavailable")

    assert config.status_code == 200
    assert config.json()["graph_enabled"] is True
    assert config.json()["graph_asset_sha256"] == _GRAPH_ASSET_SHA256
    assert search.status_code == 200
    assert search.json()["items"][0]["entity"]["canonical_label"] == "醉拳"
    assert search.json()["projection_id"] == "v1.2-kg1"
    assert len(search.json()["items"]) >= 2
    assert search_page_1.json()["has_more"] is True
    assert search_page_1.json()["next_cursor"] == "offline-search-page-2"
    assert search_page_2.json()["items"][0]["entity"]["entity_id"] == "movie:1982_ZJPD_001"
    assert person_search.status_code == 200
    assert person_search.json()["items"][0]["entity"]["canonical_label"] == "袁和平"
    assert entity.status_code == 200
    assert entity.json()["entity"]["poster_url"] == "/api/posters/1978_ZQ_001"
    assert person_entity.status_code == 200
    assert person_entity.json()["entity"]["entity_type"] == "person"
    assert person_entity.json()["entity"]["identity_caveat"] == (
        "Matched by exact governed credit name within this Release; "
        "same-name people may be combined."
    )
    assert genre_entity.status_code == 200
    assert genre_entity.json()["entity"]["entity_type"] == "genre"
    assert unavailable_entity.status_code == 200
    assert unavailable_entity.json()["entity"]["poster_url"] is None
    assert neighborhood.status_code == 200
    parallel = next(
        group
        for group in neighborhood.json()["groups"]
        if group["entity"]["entity_id"] == "movie:1978_ZQ_001"
    )
    assert [edge["edge_id"] for edge in parallel["edges"]] == [edge_director, edge_writer]
    assert movie_neighborhood.status_code == 200
    assert movie_neighborhood.json()["groups"][0]["entity"]["entity_id"] == person_id
    assert person_page_1.json()["has_more"] is True
    assert person_page_1.json()["next_cursor"] == "offline-neighborhood-page-2"
    assert person_page_2.json()["groups"][0]["entity"]["entity_id"] == "movie:1982_ZJPD_001"
    offline_cast_edge = person_page_2.json()["groups"][0]["edges"][0]
    assert any(
        group["entity"]["entity_id"] == genre_id
        for group in second_movie_neighborhood.json()["groups"]
    )
    assert paths.status_code == 200
    assert len(paths.json()["paths"]) >= 2
    assert [edge["edge_id"] for edge in paths.json()["paths"][0]["edges"]] == [
        edge_director,
        edge_cast,
        edge_genre,
    ]
    path_cast_edge = paths.json()["paths"][0]["edges"][1]
    assert recommendations.status_code == 200
    assert recommendations.json()["items"][0]["entity"]["entity_id"] == "movie:1982_ZJPD_001"
    assert explanation.status_code == 200
    assert explanation.json()["citation_ids"] == [f"graph:{edge_director}"]
    assert long_explanation.status_code == 200
    assert long_explanation.json()["citation_ids"] == [
        f"graph:{edge_director}",
        f"graph:{edge_cast}",
        f"graph:{edge_genre}",
    ]
    cast_citation = long_explanation.json()["citations"][1]
    for acted_in in (offline_cast_edge, path_cast_edge, cast_citation):
        assert (
            acted_in["predicate"],
            acted_in["subject_entity_id"],
            acted_in["object_entity_id"],
            acted_in["source_movie_id"],
            acted_in["source_field"],
        ) == (
            "ACTED_IN",
            person_id,
            "movie:1982_ZJPD_001",
            "1982_ZJPD_001",
            "cast",
        )
    assert unavailable.status_code == 404


@dataclass
class _StorageBlob:
    body: bytes
    content_type: str = "image/webp"
    etag: str = '"gcs-etag"'
    declared_size: int | None = None

    @property
    def size(self) -> int:
        return len(self.body) if self.declared_size is None else self.declared_size

    def open(self, mode: str) -> BytesIO:
        assert mode == "rb"
        return BytesIO(self.body)


@dataclass
class _StorageBucket:
    blob: _StorageBlob | None
    object_names: list[str] = field(default_factory=list)

    def get_blob(self, object_name: str) -> _StorageBlob | None:
        self.object_names.append(object_name)
        return self.blob


@dataclass
class _StorageClient:
    fake_bucket: _StorageBucket
    bucket_names: list[str] = field(default_factory=list)

    def bucket(self, bucket_name: str) -> _StorageBucket:
        self.bucket_names.append(bucket_name)
        return self.fake_bucket


def test_gcs_adapter_hashes_and_bounds_the_exact_private_object_before_streaming() -> None:
    """Breaks if live GCS bytes are returned before exact key, size, and SHA verification."""
    bucket = _StorageBucket(_StorageBlob(_POSTER_BYTES))
    client = _StorageClient(bucket)
    adapter = GcsPosterStorage(client)  # type: ignore[arg-type]

    content = adapter.open_object(
        "private-demo-bucket",
        "posters/1978_ZQ_001.webp",
        expected_sha256=_POSTER_SHA256,
        expected_size=len(_POSTER_BYTES),
        expected_mime_type="image/webp",
        max_bytes=1024,
    )

    try:
        assert content.stream.read() == _POSTER_BYTES
        assert content.size == len(_POSTER_BYTES)
        assert content.content_type == "image/webp"
        assert content.etag == '"gcs-etag"'
        assert content.content_sha256 == _POSTER_SHA256
        assert client.bucket_names == ["private-demo-bucket"]
        assert bucket.object_names == ["posters/1978_ZQ_001.webp"]
    finally:
        content.stream.close()


@pytest.mark.parametrize(
    "blob, expected_sha256, expected_size, expected_mime_type, max_bytes",
    [
        (_StorageBlob(_POSTER_BYTES), "0" * 64, len(_POSTER_BYTES), "image/webp", 1024),
        (
            _StorageBlob(_POSTER_BYTES, declared_size=len(_POSTER_BYTES) - 1),
            _POSTER_SHA256,
            len(_POSTER_BYTES),
            "image/webp",
            1024,
        ),
        (
            _StorageBlob(_POSTER_BYTES),
            _POSTER_SHA256,
            len(_POSTER_BYTES) - 1,
            "image/webp",
            1024,
        ),
        (
            _StorageBlob(_POSTER_BYTES, content_type="image/jpeg"),
            _POSTER_SHA256,
            len(_POSTER_BYTES),
            "image/webp",
            1024,
        ),
        (
            _StorageBlob(_POSTER_BYTES),
            _POSTER_SHA256,
            len(_POSTER_BYTES),
            "image/webp",
            len(_POSTER_BYTES) - 1,
        ),
    ],
)
def test_gcs_adapter_fails_closed_on_hash_size_or_bound_mismatch(
    blob: _StorageBlob,
    expected_sha256: str,
    expected_size: int,
    expected_mime_type: str,
    max_bytes: int,
) -> None:
    """Breaks if truncated, replaced, or oversized GCS content can reach the proxy."""
    adapter = GcsPosterStorage(_StorageClient(_StorageBucket(blob)))  # type: ignore[arg-type]

    with pytest.raises(PosterNotFoundError, match="poster is unavailable"):
        adapter.open_object(
            "private-demo-bucket",
            "posters/1978_ZQ_001.webp",
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            expected_mime_type=expected_mime_type,
            max_bytes=max_bytes,
        )
