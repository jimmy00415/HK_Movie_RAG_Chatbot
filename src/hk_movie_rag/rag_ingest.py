"""Resumable, release-bound ingestion of a verified RAG bundle."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Protocol
from urllib.parse import urlparse

from google.cloud import storage

from .rag_bundle import VerifiedRagBundle, verify_rag_bundle
from .rag_db import RagDatabaseError, RagReleaseBundle, ReleaseState, ReleaseStats
from .vertex_clients import EmbeddingClient, VertexEmbeddingError


class IngestionError(RuntimeError):
    """Raised when a release cannot be safely completed or resumed."""


class IngestionBundle(RagReleaseBundle, Protocol):
    def iter_records(self) -> Iterable[dict[str, object]]: ...


class IngestionRepository(Protocol):
    def begin_release(self, bundle: IngestionBundle) -> str: ...

    def release_state(self, release_id: str) -> ReleaseState: ...

    def assert_active_bundle_matches(
        self, release_id: str, records: Iterable[Mapping[str, object]]
    ) -> None: ...

    def upsert_bundle_records(
        self, release_id: str, records: Iterable[Mapping[str, object]]
    ) -> None: ...

    def reconcile_facets(
        self, release_id: str, records: Iterable[Mapping[str, object]]
    ) -> None: ...

    def start_ingestion_run(self, release_id: str, run_id: str) -> None: ...

    def pending_passages(self, release_id: str, limit: int = 100) -> list[dict[str, object]]: ...

    def store_embedding(
        self,
        release_id: str,
        passage_id: str,
        content_sha256: str,
        embedding: Sequence[float],
        *,
        embedding_model: str,
        embedding_dimension: int,
    ) -> None: ...

    def activate_release(
        self,
        release_id: str,
        *,
        embedding_model: str,
        embedding_dimension: int,
    ) -> None: ...

    def finish_ingestion_run(
        self,
        release_id: str,
        run_id: str,
        *,
        status: str,
        embedded_count: int,
        skipped_count: int,
        error_summary: str | None,
    ) -> None: ...

    def release_stats(self, release_id: str) -> ReleaseStats: ...


@dataclass(frozen=True)
class IngestionSummary:
    release_id: str
    run_id: str
    embedded: int
    skipped: int
    active: bool
    error_summary: str | None = None


@contextmanager
def verified_bundle_source(
    source: str | Path, *, project_id: str
) -> Iterator[VerifiedRagBundle]:
    """Materialize only a declared local/GCS manifest and bundle, then verify both."""
    source_text = str(source)
    if not source_text.startswith("gs://"):
        yield verify_rag_bundle(Path(source_text))
        return
    parsed = urlparse(source_text)
    object_name = parsed.path.lstrip("/")
    if (
        parsed.scheme != "gs"
        or not parsed.netloc
        or not object_name
        or parsed.query
        or parsed.fragment
    ):
        raise IngestionError("invalid GCS RAG manifest URI")
    with TemporaryDirectory(prefix="hk-movie-rag-bundle-") as temporary:
        root = Path(temporary)
        manifest_path = root / "rag_release_manifest.json"
        bucket = storage.Client(project=project_id).bucket(parsed.netloc)
        try:
            bucket.blob(object_name).download_to_filename(str(manifest_path))
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                raise TypeError("manifest must be an object")
            bundle = manifest.get("bundle")
            if not isinstance(bundle, dict):
                raise TypeError("manifest bundle is missing")
            filename = bundle.get("filename")
            if (
                not isinstance(filename, str)
                or not filename
                or PurePosixPath(filename).name != filename
            ):
                raise ValueError("manifest bundle filename is unsafe")
            bundle_object = (PurePosixPath(object_name).parent / filename).as_posix()
            bucket.blob(bundle_object).download_to_filename(str(root / filename))
        except IngestionError:
            raise
        except Exception as exc:
            raise IngestionError("RAG bundle download failed") from exc
        yield verify_rag_bundle(manifest_path)


def ingest_bundle(
    bundle: IngestionBundle,
    repository: IngestionRepository,
    embedding_client: EmbeddingClient,
    *,
    require_existing_active: bool = False,
) -> IngestionSummary:
    """Load bundle records and immediately persist only missing passage embeddings."""
    _assert_client_matches_bundle(bundle, embedding_client)
    expected_passages = bundle.metadata_passage_count + bundle.pdf_passage_count
    if require_existing_active:
        try:
            existing_state = repository.release_state(bundle.rag_release_id)
            _assert_release_matches_bundle(bundle, existing_state)
            if (
                existing_state.status != "active"
                or existing_state.embeddings != expected_passages
            ):
                raise ValueError("active release state does not match bundle")
            repository.assert_active_bundle_matches(
                bundle.rag_release_id,
                bundle.iter_records(),
            )
        except (RagDatabaseError, ValueError) as exc:
            raise IngestionError("existing active release precondition failed") from exc
    try:
        release_id = repository.begin_release(bundle)
        state = repository.release_state(release_id)
        _assert_release_matches_bundle(bundle, state)
    except (RagDatabaseError, ValueError) as exc:
        raise IngestionError(str(exc)) from exc
    if state.embeddings > expected_passages:
        raise IngestionError("release contains more embeddings than declared passages")

    run_id = uuid.uuid4().hex
    try:
        repository.start_ingestion_run(release_id, run_id)
    except RagDatabaseError as exc:
        raise IngestionError(str(exc)) from exc

    embedded = 0
    skipped = state.embeddings
    try:
        if state.status == "loading":
            repository.upsert_bundle_records(
                release_id,
                (record for record in bundle.iter_records() if record.get("record_kind") != "facet"),
            )
        repository.reconcile_facets(
            release_id,
            (record for record in bundle.iter_records() if record.get("record_kind") == "facet"),
        )
        if state.status == "active":
            _assert_active_stats(bundle, repository.release_stats(release_id))
        elif state.status == "loading":
            seen_pending: set[str] = set()
            while pending := repository.pending_passages(release_id, limit=100):
                for passage in pending:
                    passage_id = _required_text(passage, "passage_id")
                    if passage_id in seen_pending:
                        raise IngestionError("pending passage did not persist")
                    seen_pending.add(passage_id)
                    vector = embedding_client.embed_document(
                        _required_text(passage, "body"),
                        title=_required_text(passage, "title"),
                    )
                    repository.store_embedding(
                        release_id,
                        passage_id,
                        _required_text(passage, "content_sha256"),
                        _validated_embedding(vector, bundle.embedding_dimension),
                        embedding_model=bundle.embedding_model,
                        embedding_dimension=bundle.embedding_dimension,
                    )
                    embedded += 1
            if skipped + embedded != expected_passages:
                raise IngestionError(
                    "embedded passage count does not match the verified bundle"
                )
            repository.activate_release(
                release_id,
                embedding_model=bundle.embedding_model,
                embedding_dimension=bundle.embedding_dimension,
            )
        else:
            raise IngestionError("failed release cannot be ingested")
        repository.finish_ingestion_run(
            release_id,
            run_id,
            status="complete",
            embedded_count=embedded,
            skipped_count=skipped,
            error_summary=None,
        )
    except Exception as exc:
        summary = _safe_error_summary(exc)
        try:
            repository.finish_ingestion_run(
                release_id,
                run_id,
                status="failed",
                embedded_count=embedded,
                skipped_count=skipped,
                error_summary=summary,
            )
        except RagDatabaseError as recording_error:
            exc.add_note(
                "ingestion run failure could not be recorded: "
                f"{type(recording_error).__name__}"
            )
        raise IngestionError(summary) from exc
    return IngestionSummary(release_id, run_id, embedded, skipped, True)


def _assert_client_matches_bundle(
    bundle: IngestionBundle, embedding_client: EmbeddingClient
) -> None:
    if embedding_client.model != bundle.embedding_model:
        raise IngestionError("embedding client model does not match bundle")
    if embedding_client.dimension != bundle.embedding_dimension:
        raise IngestionError("embedding client dimension does not match bundle")
    if bundle.embedding_dimension != 768:
        raise IngestionError("bundle embedding dimension must be 768")


def _assert_release_matches_bundle(bundle: IngestionBundle, state: ReleaseState) -> None:
    if state.embedding_model != bundle.embedding_model:
        if state.embeddings:
            raise IngestionError("embedding model is immutable after first stored embedding")
        raise IngestionError("release embedding model does not match bundle")
    if state.embedding_dimension != bundle.embedding_dimension:
        raise IngestionError("release embedding dimension does not match bundle")


def _assert_active_stats(bundle: IngestionBundle, stats: ReleaseStats) -> None:
    observed = (
        stats.movies,
        stats.assets,
        stats.metadata_passages,
        stats.documents,
        stats.pdf_passages,
        stats.embeddings,
    )
    expected = (
        bundle.movie_count,
        bundle.poster_row_count,
        bundle.metadata_passage_count,
        bundle.document_count,
        bundle.pdf_passage_count,
        bundle.metadata_passage_count + bundle.pdf_passage_count,
    )
    if observed != expected:
        raise IngestionError("active release statistics do not match the verified bundle")


def _required_text(value: Mapping[str, object], key: str) -> str:
    observed = value.get(key)
    if not isinstance(observed, str) or not observed:
        raise IngestionError(f"pending passage field must be non-empty text: {key}")
    return observed


def _validated_embedding(values: Sequence[float], dimension: int) -> list[float]:
    try:
        vector = [float(value) for value in values if not isinstance(value, bool)]
    except (TypeError, ValueError, OverflowError) as exc:
        raise IngestionError("embedding must contain exactly 768 finite floats") from exc
    if len(values) != dimension or len(vector) != dimension or not all(
        math.isfinite(value) for value in vector
    ):
        raise IngestionError("embedding must contain exactly 768 finite floats")
    return vector


def _safe_error_summary(exc: Exception) -> str:
    if isinstance(exc, (IngestionError, RagDatabaseError, VertexEmbeddingError)):
        summary = str(exc)
    else:
        summary = f"ingestion failed ({type(exc).__name__})"
    return summary[:512] or "ingestion failed"
