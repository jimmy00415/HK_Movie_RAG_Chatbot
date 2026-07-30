"""HTTP and browser-facing contracts for the restricted RAG demo."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

import pytest
from fastapi.testclient import TestClient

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
from hk_movie_rag.rag_db import ReleaseState, ReleaseStats
from hk_movie_rag.rag_query import ChatAnswer, Citation, GroundingError, MovieCard

_ACCESS_CODE = "correct-demo-code"
_POSTER_BYTES = b"RIFF\x0c\x00\x00\x00WEBPVP8 "
_POSTER_SHA256 = hashlib.sha256(_POSTER_BYTES).hexdigest()


@dataclass
class FakeQueryService:
    """External query work is replaced; route validation and serialization stay real."""

    failure: Exception | None = None
    questions: list[str] = field(default_factory=list)

    def answer(self, question: str) -> ChatAnswer:
        if self.failure is not None:
            raise self.failure
        self.questions.append(question)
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
                    poster_url="/api/posters/1978_ZQ_001",
                ),
            ),
        )


@dataclass
class FakeRepository:
    assets: dict[str, dict[str, object] | None] = field(default_factory=dict)

    def release_state(self, release_id: str) -> ReleaseState:
        assert release_id == "v1.2-demo"
        return ReleaseState("active", "gemini-embedding-2", 768, 4664)

    def release_stats(self, release_id: str) -> ReleaseStats:
        assert release_id == "v1.2-demo"
        return ReleaseStats(4658, 4658, 4658, 2, 6, 4664)

    def get_poster_asset(self, release_id: str, movie_id: str) -> dict[str, object] | None:
        assert release_id == "v1.2-demo"
        return self.assets.get(movie_id)


@dataclass
class FakePosterStorage:
    calls: list[tuple[str, str, str, int]] = field(default_factory=list)

    def open_object(
        self,
        bucket_name: str,
        object_name: str,
        *,
        expected_sha256: str,
        max_bytes: int,
    ) -> PosterContent:
        self.calls.append((bucket_name, object_name, expected_sha256, max_bytes))
        return PosterContent(
            stream=BytesIO(_POSTER_BYTES),
            size=len(_POSTER_BYTES),
            content_type="image/webp",
            etag='"poster-etag"',
            content_sha256=_POSTER_SHA256,
        )


@pytest.fixture
def settings() -> DemoSettings:
    return DemoSettings(
        project_id="motionexpaiweb",
        vertex_location="global",
        release_id="v1.2-demo",
        embedding_model="gemini-embedding-2",
        embedding_dimension=768,
        generation_model="gemini-3.5-flash-lite",
        poster_bucket="private-demo-bucket",
        access_key=_ACCESS_CODE,
        session_ttl_seconds=3600,
    )


@pytest.fixture
def repository() -> FakeRepository:
    return FakeRepository(
        assets={
            "1978_ZQ_001": {
                "asset_id": "poster:1978_ZQ_001:v1",
                "derived_object_uri": "gs://private-demo-bucket/posters/1978_ZQ_001.webp",
                "content_sha256": _POSTER_SHA256,
                "quality_status": "machine_passed",
                "rights_status": "unknown",
            },
            "manual_movie": {
                "asset_id": "poster:manual_movie:v1",
                "derived_object_uri": "gs://private-demo-bucket/posters/manual_movie.webp",
                "content_sha256": _POSTER_SHA256,
                "quality_status": "manual_approved",
                "rights_status": "restricted",
            },
            "conflicted_movie": {
                "asset_id": "poster:conflicted_movie:v1",
                "derived_object_uri": "gs://private-demo-bucket/posters/conflicted.webp",
                "content_sha256": _POSTER_SHA256,
                "quality_status": "conflicted",
                "rights_status": "unknown",
            },
            "wrong_bucket": {
                "asset_id": "poster:wrong_bucket:v1",
                "derived_object_uri": "gs://attacker-controlled/poster.webp",
                "content_sha256": _POSTER_SHA256,
                "quality_status": "machine_passed",
                "rights_status": "unknown",
            },
            "wrong_hash": {
                "asset_id": "poster:wrong_hash:v1",
                "derived_object_uri": "gs://private-demo-bucket/posters/wrong.webp",
                "content_sha256": "0" * 64,
                "quality_status": "machine_passed",
                "rights_status": "unknown",
            },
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
    health = client.get("/healthz")
    page = client.get("/")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert page.status_code == 200
    assert "restricted technical demo" in page.text
    assert "poster rights not cleared for public publication" in page.text
    assert 'for="access-code"' in page.text
    combined = health.text + page.text
    assert _ACCESS_CODE not in combined
    assert "private-demo-bucket" not in combined
    assert "motionexpaiweb" not in combined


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


def test_chat_config_and_poster_require_demo_session(client: TestClient) -> None:
    """Breaks if any data-bearing route becomes reachable without the access gate."""
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/chat", json={"question": "醉拳導演是誰？"}).status_code == 401
    assert client.get("/api/posters/1978_ZQ_001").status_code == 401


def test_authenticated_config_returns_active_counts_without_infrastructure_or_secrets(
    client: TestClient, login: Any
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
        def answer(self, question: str) -> ChatAnswer:
            del question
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


@pytest.mark.parametrize("movie_id", ["1978_ZQ_001", "manual_movie"])
def test_poster_proxy_streams_only_approved_exact_db_object_with_private_headers(
    client: TestClient,
    login: Any,
    storage: FakePosterStorage,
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
    assert response.headers["x-rag-rights-status"] in {"unknown", "restricted"}
    expected_name = f"posters/{movie_id}.webp"
    assert storage.calls[-1][:3] == ("private-demo-bucket", expected_name, _POSTER_SHA256)
    assert "gs://" not in str(response.headers)


@pytest.mark.parametrize(
    "path",
    [
        "/api/posters/conflicted_movie",
        "/api/posters/missing_movie",
        "/api/posters/wrong_bucket",
        "/api/posters/wrong_hash",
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
        poster = test_client.get("/api/posters/1978_ZQ_001")

    assert answer.status_code == 200
    assert answer.json()["citations"][0]["page_number"] == 2
    assert poster.status_code == 200
    assert poster.headers["content-type"].startswith("image/")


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
    "blob, expected_sha256, max_bytes",
    [
        (_StorageBlob(_POSTER_BYTES), "0" * 64, 1024),
        (_StorageBlob(_POSTER_BYTES, declared_size=len(_POSTER_BYTES) - 1), _POSTER_SHA256, 1024),
        (_StorageBlob(_POSTER_BYTES), _POSTER_SHA256, len(_POSTER_BYTES) - 1),
    ],
)
def test_gcs_adapter_fails_closed_on_hash_size_or_bound_mismatch(
    blob: _StorageBlob, expected_sha256: str, max_bytes: int
) -> None:
    """Breaks if truncated, replaced, or oversized GCS content can reach the proxy."""
    adapter = GcsPosterStorage(_StorageClient(_StorageBucket(blob)))  # type: ignore[arg-type]

    with pytest.raises(PosterNotFoundError, match="poster is unavailable"):
        adapter.open_object(
            "private-demo-bucket",
            "posters/1978_ZQ_001.webp",
            expected_sha256=expected_sha256,
            max_bytes=max_bytes,
        )
