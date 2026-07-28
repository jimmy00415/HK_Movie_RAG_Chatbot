"""Immutable GCS archive upload and streamed verification for frozen source inventories."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tempfile
from collections.abc import Buffer, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol, cast

from .hashing import sha256_file
from .inventory import InventoryEntry
from .posters import (
    PosterError,
    _atomic_replace_bytes,
    _capture_ancestor_identities,
    _is_reparse,
    _require_ancestor_identities,
    _safe_directory,
    _safe_output_root,
)


class ArchiveError(ValueError):
    """Raised when immutable archive bytes cannot be proven correct."""


class Blob(Protocol):
    name: str
    size: int | None
    metadata: dict[str, str] | None
    generation: str | int | None

    def upload_from_file(self, stream: BinaryIO, *, if_generation_match: int) -> None: ...

    def download_to_file(self, stream: BinaryIO) -> None: ...


class Bucket(Protocol):
    name: str

    def blob(self, name: str) -> Blob: ...

    def get_blob(self, name: str) -> Blob | None: ...

    def list_blobs(self, *, prefix: str) -> Iterable[Blob]: ...


class _HashingSink(io.RawIOBase):
    """Write-only download target that computes a SHA-256 without retaining bytes."""

    def __init__(self) -> None:
        self.byte_count = 0
        self._digest = hashlib.sha256()

    def writable(self) -> bool:
        return True

    def write(self, content: Buffer) -> int:
        chunk = memoryview(content)
        self._digest.update(chunk)
        self.byte_count += len(chunk)
        return len(chunk)

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()


@dataclass(frozen=True)
class ArchiveObject:
    inventory: InventoryEntry
    local_path: Path
    object_name: str


@dataclass(frozen=True)
class ArchiveObjectResult:
    object_name: str
    generation: str | int | None
    sha256: str
    action: str
    hash_verified: bool


@dataclass(frozen=True)
class ArchiveUploadReport:
    bucket: str
    prefix: str
    object_count: int
    total_bytes: int
    inventory_digest: str
    objects: tuple[ArchiveObjectResult, ...]


@dataclass(frozen=True)
class ArchiveVerificationReport:
    bucket: str
    prefix: str
    object_count: int
    total_bytes: int
    inventory_digest: str
    objects: tuple[ArchiveObjectResult, ...]
    verification_timestamp: str
    verified: bool


def upload_archive(
    bucket: Bucket,
    *,
    repo_root: Path,
    inventory_path: Path,
    release_version: str,
    prefix: str,
    source_roots: Sequence[Path] | None = None,
) -> ArchiveUploadReport:
    """Create immutable source and inventory objects, rejecting every mismatch."""
    inventory_digest, objects = _load_archive_objects(
        repo_root, inventory_path, prefix, source_roots
    )
    results = tuple(
        upload_one(
            bucket,
            entry,
            release_version=release_version,
            inventory_digest=inventory_digest,
        )
        for entry in objects
    )
    inventory_object = _inventory_object(prefix)
    _upload_immutable_file(
        bucket,
        local_path=inventory_path,
        object_name=inventory_object,
        expected_size=inventory_path.stat().st_size,
        expected_sha256=inventory_digest,
        metadata=_metadata(inventory_digest, release_version, inventory_digest),
    )
    return ArchiveUploadReport(
        bucket=bucket.name,
        prefix=prefix,
        object_count=len(objects),
        total_bytes=sum(entry.inventory.size_bytes for entry in objects),
        inventory_digest=inventory_digest,
        objects=results,
    )


def verify_archive(
    bucket: Bucket,
    *,
    repo_root: Path,
    inventory_path: Path,
    release_version: str,
    prefix: str,
    source_roots: Sequence[Path] | None = None,
    now: datetime | None = None,
) -> ArchiveVerificationReport:
    """Stream-hash every archived source object and create an immutable report."""
    inventory_digest, objects = _load_archive_objects(
        repo_root, inventory_path, prefix, source_roots
    )
    _verify_exact_listing(bucket, objects, prefix)
    inventory_blob = _get_required_blob(bucket, _inventory_object(prefix))
    inventory_size, inventory_sha256 = _stream_blob(inventory_blob)
    if inventory_size != inventory_path.stat().st_size or inventory_sha256 != inventory_digest:
        raise ArchiveError("remote inventory mismatch")
    expected_inventory_metadata = _metadata(inventory_digest, release_version, inventory_digest)
    if not _metadata_matches(inventory_blob.metadata, expected_inventory_metadata):
        raise ArchiveError("remote inventory metadata mismatch")
    results = tuple(
        verify_one(
            bucket,
            entry,
            release_version=release_version,
            inventory_digest=inventory_digest,
        )
        for entry in objects
    )
    timestamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    report = ArchiveVerificationReport(
        bucket=bucket.name,
        prefix=prefix,
        object_count=len(objects),
        total_bytes=sum(entry.inventory.size_bytes for entry in objects),
        inventory_digest=inventory_digest,
        objects=results,
        verification_timestamp=timestamp,
        verified=True,
    )
    report_name = _verification_report_object(prefix, timestamp)
    payload = report_to_json(report).encode("utf-8")
    _upload_immutable_bytes(
        bucket,
        object_name=report_name,
        content=payload,
        metadata=_metadata(hashlib.sha256(payload).hexdigest(), release_version, inventory_digest),
    )
    return report


def upload_one(
    bucket: Bucket,
    entry: ArchiveObject,
    *,
    release_version: str,
    inventory_digest: str,
) -> ArchiveObjectResult:
    """Upload one local object once, or prove that its existing bytes are identical."""
    metadata = _metadata(entry.inventory.sha256, release_version, inventory_digest)
    existing = bucket.get_blob(entry.object_name)
    if existing is not None:
        _assert_existing_matches(
            existing, entry.inventory.size_bytes, entry.inventory.sha256, metadata
        )
        _assert_local_matches(
            entry.local_path,
            entry.object_name,
            entry.inventory.size_bytes,
            entry.inventory.sha256,
        )
        return ArchiveObjectResult(
            object_name=entry.object_name,
            generation=existing.generation,
            sha256=entry.inventory.sha256,
            action="skipped_existing",
            hash_verified=True,
        )
    return _upload_immutable_file(
        bucket,
        local_path=entry.local_path,
        object_name=entry.object_name,
        expected_size=entry.inventory.size_bytes,
        expected_sha256=entry.inventory.sha256,
        metadata=metadata,
    )


def verify_one(
    bucket: Bucket,
    entry: ArchiveObject,
    *,
    release_version: str | None = None,
    inventory_digest: str | None = None,
) -> ArchiveObjectResult:
    """Prove one remote source object with a streamed SHA-256 calculation."""
    blob = _get_required_blob(bucket, entry.object_name)
    actual_size, actual_sha256 = _stream_blob(blob)
    if actual_size != entry.inventory.size_bytes:
        raise ArchiveError(f"remote size mismatch: {entry.object_name}")
    if actual_sha256 != entry.inventory.sha256:
        raise ArchiveError(f"remote SHA-256 mismatch: {entry.object_name}")
    if release_version is not None and inventory_digest is not None:
        expected_metadata = _metadata(entry.inventory.sha256, release_version, inventory_digest)
        if not _metadata_matches(blob.metadata, expected_metadata):
            raise ArchiveError(f"remote metadata mismatch: {entry.object_name}")
    return ArchiveObjectResult(
        object_name=entry.object_name,
        generation=blob.generation,
        sha256=actual_sha256,
        action="verified",
        hash_verified=True,
    )


def report_to_json(report: ArchiveUploadReport | ArchiveVerificationReport) -> str:
    """Return a deterministic, newline-terminated archive report payload."""
    return json.dumps(asdict(report), sort_keys=True, separators=(",", ":")) + "\n"


def write_verification_report(
    report: ArchiveVerificationReport,
    output: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> None:
    """Atomically write a local verification copy outside protected source roots."""
    try:
        root = _safe_output_root(repo_root)
        candidate = output if output.is_absolute() else root / output
        lexical = Path(os.path.abspath(candidate))
        if lexical == root or not lexical.is_relative_to(root):
            raise ArchiveError("verification report is outside workspace")
        protected = tuple(_protected_output_root(root, path) for path in protected_roots)
        _validate_output_separation(lexical, protected)
        parent = _safe_directory(root, lexical.parent.relative_to(root))
        expected_ancestors = _capture_ancestor_identities(root, parent)
        destination = parent / lexical.name

        def validate_destination() -> None:
            _require_ancestor_identities(root, parent, expected_ancestors)
            _validate_output_separation(destination, protected)
            try:
                destination_stat = destination.lstat()
            except FileNotFoundError:
                return
            if (
                not destination.is_file()
                or _is_reparse(destination_stat)
                or destination_stat.st_nlink != 1
            ):
                raise ArchiveError("verification report destination is unsafe")

        _atomic_replace_bytes(
            root,
            destination,
            report_to_json(report).encode("utf-8"),
            pre_install=validate_destination,
        )
    except (ArchiveError, OSError, PosterError, ValueError) as exc:
        raise ArchiveError("verification report could not be published") from exc


def create_bucket(bucket_name: str) -> Bucket:
    """Build the live GCS bucket using an ephemeral OAuth token when supplied."""
    try:
        from google.cloud import storage  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - exercised in deployed CLI environments.
        raise ArchiveError(
            "google-cloud-storage dependency is required for archive commands"
        ) from exc
    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if token:
        from google.oauth2.credentials import Credentials

        client = storage.Client(credentials=Credentials(token=token))
    else:
        client = storage.Client()
    return client.bucket(bucket_name)


def _load_archive_objects(
    repo_root: Path,
    inventory_path: Path,
    prefix: str,
    source_roots: Sequence[Path] | None,
) -> tuple[str, tuple[ArchiveObject, ...]]:
    resolved_root = repo_root.resolve(strict=True)
    inventory = _contained_regular_file(resolved_root, inventory_path)
    entries = _read_inventory(inventory)
    roots = tuple(
        (root if root.is_absolute() else resolved_root / root) for root in (source_roots or ())
    )
    objects = tuple(
        ArchiveObject(
            inventory=entry,
            local_path=_inventory_source_path(resolved_root, entry.relative_path, roots),
            object_name=_source_object_name(prefix, entry.relative_path),
        )
        for entry in entries
    )
    return sha256_file(inventory), objects


def _read_inventory(path: Path) -> tuple[InventoryEntry, ...]:
    entries: list[InventoryEntry] = []
    seen: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ArchiveError(f"cannot read inventory: {path}") from exc
    for line_number, line in enumerate(lines, start=1):
        try:
            entry = InventoryEntry.model_validate_json(line)
        except ValueError as exc:
            raise ArchiveError(f"invalid inventory entry at line {line_number}") from exc
        _valid_relative_path(entry.relative_path)
        if entry.relative_path in seen:
            raise ArchiveError(f"duplicate inventory path: {entry.relative_path}")
        seen.add(entry.relative_path)
        entries.append(entry)
    if not entries:
        raise ArchiveError("inventory is empty")
    return tuple(entries)


def _inventory_source_path(repo_root: Path, relative_path: str, roots: Sequence[Path]) -> Path:
    source = _contained_regular_file(repo_root, Path(relative_path))
    if roots and not any(source.is_relative_to(root.resolve(strict=True)) for root in roots):
        raise ArchiveError(f"inventory path is outside configured source roots: {relative_path}")
    return source


def _contained_regular_file(repo_root: Path, path: Path) -> Path:
    candidate = path if path.is_absolute() else repo_root / path
    lexical = Path(os.path.abspath(candidate))
    if not lexical.is_relative_to(repo_root):
        raise ArchiveError(f"path is outside workspace: {path}")
    _assert_no_reparse_path(repo_root, lexical)
    try:
        path_stat = lexical.stat()
    except OSError as exc:
        raise ArchiveError(f"source path is missing: {path}") from exc
    if not stat.S_ISREG(path_stat.st_mode):
        raise ArchiveError(f"source path is not a regular file: {path}")
    return lexical


def _assert_no_reparse_path(repo_root: Path, target: Path) -> None:
    relative_parts = target.relative_to(repo_root).parts
    for index in range(1, len(relative_parts) + 1):
        current = repo_root / Path(*relative_parts[:index])
        try:
            current_stat = current.lstat()
        except OSError as exc:
            raise ArchiveError(f"path is missing: {target}") from exc
        attributes = getattr(current_stat, "st_file_attributes", 0)
        if stat.S_ISLNK(current_stat.st_mode) or attributes & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
        ):
            raise ArchiveError(f"path violates no-follow containment: {target}")


def _valid_relative_path(relative_path: str) -> None:
    path = PurePosixPath(relative_path)
    if (
        not relative_path
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != relative_path
    ):
        raise ArchiveError(f"invalid inventory relative path: {relative_path}")


def _source_object_name(prefix: str, relative_path: str) -> str:
    _valid_relative_path(relative_path)
    return f"{prefix}/files/{relative_path}"


def _inventory_object(prefix: str) -> str:
    return f"{prefix}/manifests/source_inventory.jsonl"


def _verification_report_object(prefix: str, timestamp: str) -> str:
    compact = datetime.fromisoformat(timestamp).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{prefix}/manifests/verification-{compact}.json"


def _metadata(source_sha256: str, release_version: str, inventory_digest: str) -> dict[str, str]:
    return {
        "source_sha256": source_sha256,
        "release_version": release_version,
        "inventory_digest": inventory_digest,
    }


def _metadata_matches(actual: dict[str, str] | None, expected: dict[str, str]) -> bool:
    return actual is not None and all(actual.get(key) == value for key, value in expected.items())


def _upload_immutable_file(
    bucket: Bucket,
    *,
    local_path: Path,
    object_name: str,
    expected_size: int,
    expected_sha256: str,
    metadata: dict[str, str],
) -> ArchiveObjectResult:
    existing = bucket.get_blob(object_name)
    if existing is not None:
        _assert_local_matches(local_path, object_name, expected_size, expected_sha256)
        _assert_existing_matches(existing, expected_size, expected_sha256, metadata)
        return ArchiveObjectResult(
            object_name=object_name,
            generation=existing.generation,
            sha256=expected_sha256,
            action="skipped_existing",
            hash_verified=True,
        )
    blob = bucket.blob(object_name)
    blob.metadata = metadata
    try:
        with tempfile.TemporaryFile(mode="w+b") as staged:
            _stage_verified_source(
                local_path,
                object_name,
                expected_size,
                expected_sha256,
                cast(BinaryIO, staged),
            )
            staged.seek(0)
            blob.upload_from_file(cast(BinaryIO, staged), if_generation_match=0)
    except Exception as exc:
        if isinstance(exc, ArchiveError):
            raise
        raise ArchiveError(f"create-only upload failed: {object_name}") from exc
    return ArchiveObjectResult(
        object_name=object_name,
        generation=blob.generation,
        sha256=expected_sha256,
        action="uploaded",
        hash_verified=True,
    )


def _assert_local_matches(
    local_path: Path, object_name: str, expected_size: int, expected_sha256: str
) -> None:
    try:
        actual_size = local_path.stat().st_size
        actual_sha256 = sha256_file(local_path)
    except OSError as exc:
        raise ArchiveError(f"local source mismatch: {object_name}") from exc
    if actual_size != expected_size or actual_sha256 != expected_sha256:
        raise ArchiveError(f"local source mismatch: {object_name}")


def _stage_verified_source(
    local_path: Path,
    object_name: str,
    expected_size: int,
    expected_sha256: str,
    staged: BinaryIO,
) -> None:
    digest = hashlib.sha256()
    byte_count = 0
    try:
        with local_path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                staged.write(chunk)
                digest.update(chunk)
                byte_count += len(chunk)
    except OSError as exc:
        raise ArchiveError(f"local source mismatch: {object_name}") from exc
    if byte_count != expected_size or digest.hexdigest() != expected_sha256:
        raise ArchiveError(f"local source mismatch: {object_name}")


def _upload_immutable_bytes(
    bucket: Bucket,
    *,
    object_name: str,
    content: bytes,
    metadata: dict[str, str],
) -> ArchiveObjectResult:
    blob = bucket.blob(object_name)
    blob.metadata = metadata
    try:
        blob.upload_from_file(io.BytesIO(content), if_generation_match=0)
    except Exception as exc:
        raise ArchiveError(f"create-only upload failed: {object_name}") from exc
    return ArchiveObjectResult(
        object_name=object_name,
        generation=blob.generation,
        sha256=hashlib.sha256(content).hexdigest(),
        action="uploaded",
        hash_verified=True,
    )


def _assert_existing_matches(
    blob: Blob, expected_size: int, expected_sha256: str, expected_metadata: dict[str, str]
) -> None:
    actual_size, actual_sha256 = _stream_blob(blob)
    if (
        blob.size != expected_size
        or actual_size != expected_size
        or actual_sha256 != expected_sha256
        or not _metadata_matches(blob.metadata, expected_metadata)
    ):
        raise ArchiveError(f"existing object mismatch: {blob.name}")


def _verify_exact_listing(bucket: Bucket, objects: Sequence[ArchiveObject], prefix: str) -> None:
    expected = {entry.object_name for entry in objects}
    actual = {blob.name for blob in bucket.list_blobs(prefix=f"{prefix}/files/")}
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        raise ArchiveError(f"missing remote objects: {', '.join(missing)}")
    if extra:
        raise ArchiveError(f"unexpected remote objects: {', '.join(extra)}")


def _get_required_blob(bucket: Bucket, object_name: str) -> Blob:
    blob = bucket.get_blob(object_name)
    if blob is None:
        raise ArchiveError(f"missing remote object: {object_name}")
    return blob


def _stream_blob(blob: Blob) -> tuple[int, str]:
    stream = _HashingSink()
    try:
        blob.download_to_file(cast(BinaryIO, stream))
    except Exception as exc:
        raise ArchiveError(f"cannot stream remote object: {blob.name}") from exc
    return stream.byte_count, stream.sha256


def _protected_output_root(root: Path, protected: Path) -> Path:
    lexical = Path(os.path.abspath(protected))
    if not lexical.is_relative_to(root):
        raise ArchiveError("protected source root is outside workspace")
    return lexical


def _validate_output_separation(path: Path, protected_roots: Sequence[Path]) -> None:
    if any(path.is_relative_to(protected) for protected in protected_roots):
        raise ArchiveError("verification report is under a protected source root")
