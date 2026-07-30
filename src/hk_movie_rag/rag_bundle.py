"""Parent-bound deterministic JSONL bundle for the minimum RAG demo."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pyarrow.parquet as pq
import yaml
from jsonschema import Draft202012Validator

from .hashing import sha256_file
from .pdf_extract import PdfExtractError, PdfPage, extract_pdf_pages
from .release_manifest import ManifestError, verify_release_manifest

_MOVIE_FIELDS = (
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
    "data_source",
)
_KIND_ORDER = {"movie": 0, "poster": 1, "document": 2, "passage": 3}
_RAG_PRIMARY_POLICY = "one_state_row_per_movie"
_POSTER_DERIVATION = {
    "derived_is_primary": True,
    "mode": _RAG_PRIMARY_POLICY,
    "source_is_primary_field": "source_is_primary",
}


class RagBundleError(ValueError):
    """Raised when the RAG input or published bundle is not authoritative."""


@dataclass(frozen=True)
class RagBundleResult:
    manifest_path: Path
    bundle_path: Path
    movie_count: int
    poster_row_count: int
    primary_poster_row_count: int
    metadata_passage_count: int
    document_count: int
    pdf_passage_count: int
    bundle_sha256: str
    manifest_bytes: bytes


@dataclass(frozen=True)
class VerifiedRagBundle:
    manifest_path: Path
    bundle_path: Path
    rag_release_id: str
    movie_count: int
    poster_row_count: int
    primary_poster_row_count: int
    metadata_passage_count: int
    document_count: int
    pdf_passage_count: int
    embedding_model: str
    embedding_dimension: int
    generation_model: str
    access_mode: str

    def iter_records(self) -> Iterator[dict[str, object]]:
        with self.bundle_path.open("r", encoding="utf-8", newline="") as stream:
            for line in stream:
                yield _load_json(line, "bundle record")


@dataclass(frozen=True)
class _Document:
    binding: dict[str, str]
    pages: tuple[PdfPage, ...]


def build_rag_bundle(source_root: Path, config_path: Path, output_dir: Path) -> RagBundleResult:
    """Build a byte-deterministic JSONL bundle from the declared Release and PDFs only."""
    root = source_root.resolve()
    config = _load_config(config_path)
    manifest_path = root / str(
        config.get("parent_release_manifest_path", "data/release/v1.2/release_manifest.json")
    )
    _require_under(root, manifest_path, "parent release manifest")
    if not manifest_path.is_file():
        raise RagBundleError("parent release manifest is missing")
    if sha256_file(manifest_path) != _required_text(config, "parent_release_manifest_sha256"):
        raise RagBundleError("parent release manifest SHA-256 mismatch")
    try:
        verify_release_manifest(manifest_path)
    except ManifestError as exc:
        raise RagBundleError(f"parent release manifest is invalid: {exc}") from exc
    parent = _load_json(manifest_path.read_text(encoding="utf-8"), "parent release manifest")
    release_dir = manifest_path.parent
    movies = _read_movies(root, release_dir, parent)
    posters = _read_posters(root, release_dir, parent)
    expected_movies = _required_int(config, "expected_movies")
    expected_posters = _required_int(config, "expected_poster_rows")
    if len(movies) != expected_movies:
        raise RagBundleError(f"movie count mismatch: expected {expected_movies}, got {len(movies)}")
    if len(posters) != expected_posters:
        raise RagBundleError(
            f"poster row count mismatch: expected {expected_posters}, got {len(posters)}"
        )
    if set(movies) != set(posters):
        raise RagBundleError("poster movie membership does not match movies")
    documents = _declared_documents(root, config, movies)
    records = _records(movies, posters, documents)
    output_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = output_dir / "rag_bundle.jsonl"
    bundle_bytes = b"".join(_canonical_json(record) + b"\n" for record in records)
    bundle_path.write_bytes(bundle_bytes)
    counts = _record_counts(records)
    bundle_sha256 = hashlib.sha256(bundle_bytes).hexdigest()
    manifest: dict[str, object] = {
        "schema_version": _required_text(config, "schema_version"),
        "rag_release_id": _required_text(config, "rag_release_id"),
        "parent_release_manifest_sha256": _required_text(config, "parent_release_manifest_sha256"),
        "bundle": {
            "filename": bundle_path.name,
            "sha256": bundle_sha256,
            "size_bytes": len(bundle_bytes),
        },
        "counts": counts,
        "poster_derivation": _POSTER_DERIVATION,
        "models": {
            "embedding_model": _required_text(config, "embedding_model"),
            "embedding_dimension": _required_int(config, "embedding_dimension"),
            "generation_model": _required_text(config, "generation_model"),
        },
        "access_mode": _required_text(config, "access_mode"),
        "documents": [document.binding for document in documents],
    }
    _validate_manifest(manifest)
    manifest_bytes = _canonical_json(manifest) + b"\n"
    result_path = output_dir / "rag_release_manifest.json"
    result_path.write_bytes(manifest_bytes)
    return RagBundleResult(
        manifest_path=result_path,
        bundle_path=bundle_path,
        movie_count=counts["movies"],
        poster_row_count=counts["poster_rows"],
        primary_poster_row_count=counts["primary_poster_rows"],
        metadata_passage_count=counts["metadata_passages"],
        document_count=counts["documents"],
        pdf_passage_count=counts["pdf_passages"],
        bundle_sha256=bundle_sha256,
        manifest_bytes=manifest_bytes,
    )


def verify_rag_bundle(manifest_path: Path) -> VerifiedRagBundle:
    """Verify a standalone RAG manifest and return its ordered JSONL record stream."""
    manifest_path = manifest_path.resolve()
    manifest = _load_json(manifest_path.read_text(encoding="utf-8"), "RAG release manifest")
    _validate_manifest(manifest)
    bundle = _mapping(manifest, "bundle")
    bundle_path = manifest_path.parent / _required_text(bundle, "filename")
    if not bundle_path.is_file() or bundle_path.stat().st_size != _required_int(
        bundle, "size_bytes"
    ):
        raise RagBundleError("bundle size mismatch")
    if sha256_file(bundle_path) != _required_text(bundle, "sha256"):
        raise RagBundleError("bundle SHA-256 mismatch")
    records = list(_iter_records(bundle_path))
    _require_order(records)
    _require_poster_derivation(records)
    observed = _record_counts(records)
    counts = _mapping(manifest, "counts")
    if observed != {key: _required_int(counts, key) for key in observed}:
        raise RagBundleError("bundle record counts mismatch")
    models = _mapping(manifest, "models")
    return VerifiedRagBundle(
        manifest_path=manifest_path,
        bundle_path=bundle_path,
        rag_release_id=_required_text(manifest, "rag_release_id"),
        movie_count=observed["movies"],
        poster_row_count=observed["poster_rows"],
        primary_poster_row_count=observed["primary_poster_rows"],
        metadata_passage_count=observed["metadata_passages"],
        document_count=observed["documents"],
        pdf_passage_count=observed["pdf_passages"],
        embedding_model=_required_text(models, "embedding_model"),
        embedding_dimension=_required_int(models, "embedding_dimension"),
        generation_model=_required_text(models, "generation_model"),
        access_mode=_required_text(manifest, "access_mode"),
    )


def _read_movies(
    root: Path, release_dir: Path, parent: Mapping[str, object]
) -> dict[str, dict[str, str]]:
    path = _declared_path(root, release_dir, parent, "movies.csv")
    with path.open("r", encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    movies = {
        str(row.get("movie_id", "")): {field: str(row.get(field, "")) for field in _MOVIE_FIELDS}
        for row in rows
    }
    if len(movies) != len(rows) or not movies or any(not movie_id for movie_id in movies):
        raise RagBundleError("movies artifact has invalid movie IDs")
    return dict(sorted(movies.items()))


def _read_posters(
    root: Path, release_dir: Path, parent: Mapping[str, object]
) -> dict[str, dict[str, object]]:
    path = _declared_path(root, release_dir, parent, "poster_manifest.parquet")
    rows = pq.read_table(path).to_pylist()
    posters = {str(row.get("movie_id", "")): dict(row) for row in rows}
    if len(posters) != len(rows) or any(not movie_id for movie_id in posters):
        raise RagBundleError("poster artifact has invalid movie IDs")
    return dict(sorted(posters.items()))


def _declared_documents(
    root: Path, config: Mapping[str, object], movies: Mapping[str, object]
) -> list[_Document]:
    raw_documents = config.get("deep_documents")
    if not isinstance(raw_documents, list) or len(raw_documents) != 2:
        raise RagBundleError("exactly two deep documents are required")
    documents: list[_Document] = []
    for raw in raw_documents:
        if not isinstance(raw, dict):
            raise RagBundleError("deep document must be an object")
        binding = {
            key: _required_text(raw, key)
            for key in (
                "movie_id",
                "document_id",
                "source_filename",
                "source_sha256",
                "rights_status",
                "quality_status",
            )
        }
        if binding["movie_id"] not in movies:
            raise RagBundleError("deep document movie is not in the Release")
        path = root / binding["source_filename"]
        _require_under(root, path, "PDF source")
        if sha256_file(path) != binding["source_sha256"]:
            raise RagBundleError(f"PDF SHA-256 mismatch: {binding['source_filename']}")
        try:
            pages = extract_pdf_pages(path)
        except PdfExtractError as exc:
            raise RagBundleError(str(exc)) from exc
        documents.append(_Document(binding=binding, pages=pages))
    return sorted(
        documents,
        key=lambda item: (item.binding["movie_id"], item.binding["document_id"]),
    )


def _records(
    movies: Mapping[str, Mapping[str, str]],
    posters: Mapping[str, Mapping[str, object]],
    documents: Sequence[_Document],
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for movie_id, movie in movies.items():
        records.append({"record_kind": "movie", **movie})
        source_poster = dict(posters[movie_id])
        source_is_primary = source_poster.get("is_primary")
        if not isinstance(source_is_primary, bool):
            raise RagBundleError("parent poster is_primary must be boolean")
        records.append(
            {
                "record_kind": "poster",
                **source_poster,
                "source_is_primary": source_is_primary,
                "is_primary": True,
                "rag_primary_policy": _RAG_PRIMARY_POLICY,
            }
        )
        body = "\n".join(f"{field}: {movie[field]}" for field in _MOVIE_FIELDS)
        records.append(
            {
                "record_kind": "passage",
                "passage_kind": "metadata",
                "passage_id": f"metadata:{movie_id}",
                "movie_id": movie_id,
                "document_id": "",
                "page_number": 0,
                "body": body,
                "content_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            }
        )
    for document in documents:
        binding = document.binding
        records.append({"record_kind": "document", **binding})
        for page in document.pages:
            records.append(
                {
                    "record_kind": "passage",
                    "passage_kind": "pdf",
                    "passage_id": f"pdf:{binding['document_id']}:p{page.page_number}",
                    "movie_id": binding["movie_id"],
                    "document_id": binding["document_id"],
                    "page_number": page.page_number,
                    "body": page.body,
                    "content_sha256": page.body_sha256,
                }
            )
    return sorted(records, key=_record_key)


def _record_key(record: Mapping[str, object]) -> tuple[object, ...]:
    page_number = record.get("page_number", 0)
    if not isinstance(page_number, int) or isinstance(page_number, bool):
        raise RagBundleError("bundle record has invalid page number")
    return (
        _KIND_ORDER[str(record["record_kind"])],
        str(record.get("movie_id", "")),
        str(record.get("document_id", "")),
        page_number,
    )


def _record_counts(records: Sequence[Mapping[str, object]]) -> dict[str, int]:
    return {
        "movies": sum(record["record_kind"] == "movie" for record in records),
        "poster_rows": sum(record["record_kind"] == "poster" for record in records),
        "primary_poster_rows": sum(
            record["record_kind"] == "poster" and record.get("is_primary") is True
            for record in records
        ),
        "metadata_passages": sum(record.get("passage_kind") == "metadata" for record in records),
        "documents": sum(record["record_kind"] == "document" for record in records),
        "pdf_passages": sum(record.get("passage_kind") == "pdf" for record in records),
    }


def _require_poster_derivation(records: Sequence[Mapping[str, object]]) -> None:
    posters = [record for record in records if record.get("record_kind") == "poster"]
    if not posters or any(
        record.get("is_primary") is not True
        or not isinstance(record.get("source_is_primary"), bool)
        or record.get("rag_primary_policy") != _RAG_PRIMARY_POLICY
        for record in posters
    ):
        raise RagBundleError("bundle poster primary derivation is invalid")


def _declared_path(
    root: Path, release_dir: Path, parent: Mapping[str, object], filename: str
) -> Path:
    artifacts = parent.get("artifacts")
    if not isinstance(artifacts, list):
        raise RagBundleError("parent release manifest has no artifacts")
    entry = next(
        (
            item
            for item in artifacts
            if isinstance(item, dict) and Path(str(item.get("relative_path", ""))).name == filename
        ),
        None,
    )
    if entry is None:
        raise RagBundleError(f"parent release manifest does not declare {filename}")
    path = root / str(entry["relative_path"])
    _require_under(root, path, filename)
    if path.parent != release_dir or sha256_file(path) != str(entry.get("sha256", "")):
        raise RagBundleError(f"parent artifact mismatch: {filename}")
    return path


def _load_config(path: Path) -> Mapping[str, object]:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RagBundleError("RAG config is unreadable") from exc
    if not isinstance(value, dict):
        raise RagBundleError("RAG config must be an object")
    return value


def _validate_manifest(manifest: Mapping[str, object]) -> None:
    schema_path = (
        Path(__file__).resolve().parents[2] / "schemas" / "rag_release_manifest.schema.json"
    )
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator(schema).validate(manifest)
    except Exception as exc:
        raise RagBundleError(f"RAG release manifest is invalid: {exc}") from exc


def _iter_records(path: Path) -> Iterator[dict[str, object]]:
    with path.open("r", encoding="utf-8", newline="") as stream:
        for line in stream:
            yield _load_json(line, "bundle record")


def _require_order(records: Sequence[Mapping[str, object]]) -> None:
    if records != sorted(records, key=_record_key):
        raise RagBundleError("bundle records are not ordered")


def _canonical_json(value: Mapping[str, object]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _load_json(text: str, label: str) -> dict[str, object]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RagBundleError(f"{label} is invalid JSON") from exc
    if not isinstance(value, dict):
        raise RagBundleError(f"{label} must be an object")
    return value


def _mapping(value: Mapping[str, object], key: str) -> Mapping[str, object]:
    item = value.get(key)
    if not isinstance(item, dict):
        raise RagBundleError(f"field must be an object: {key}")
    return item


def _required_text(value: Mapping[str, object], key: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item:
        raise RagBundleError(f"field must be non-empty text: {key}")
    return item


def _required_int(value: Mapping[str, object], key: str) -> int:
    item = value.get(key)
    if not isinstance(item, int) or isinstance(item, bool) or item < 0:
        raise RagBundleError(f"field must be a non-negative integer: {key}")
    return item


def _require_under(root: Path, path: Path, label: str) -> None:
    if not path.resolve().is_relative_to(root):
        raise RagBundleError(f"{label} is outside source workspace")
