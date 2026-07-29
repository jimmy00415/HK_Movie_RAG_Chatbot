"""Archive-gated, exact-path cleanup planning and recoverable execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from .gcs_archive import (
    ArchiveError,
    _hold_archive_file,
    _open_protected_archive_descriptor,
    _read_descriptor,
    _require_windows_canonical_relative_path,
    _valid_relative_path,
    _verify_held_archive_file,
)
from .inventory import InventoryEntry
from .posters import (
    PosterError,
    _acquire_windows_directory_locks,
    _capture_ancestor_identities,
    _is_reparse,
    _locked_output_ancestors,
    _release_windows_directory_locks,
    _require_ancestor_identities,
    _safe_directory,
)
from .release_lock import ReleaseLockError, release_guard


class CleanupError(ValueError):
    """Raised before cleanup whenever immutable evidence or a target is unsafe."""


class _AcceptancePublishFailure(Exception):
    def __init__(self, error: CleanupError) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass(frozen=True)
class _CleanupAuthority:
    archive_report_sha256: str
    bucket: str
    inventory_digest: str
    object_count: int
    prefix: str
    total_bytes: int
    mirror_counts: tuple[int, int]


_V12_AUTHORITY = _CleanupAuthority(
    archive_report_sha256="289a889769e742345857278184e9387eebc2332c41008bd925cb7e36c0527bce",
    bucket="motionexpaiweb-880586285913-hk-movie-rag-source-archive",
    inventory_digest="f0f0ee1b7f791b7b5c20fca1cfb115c161150de1d37466095dda3e145215ca7c",
    object_count=9265,
    prefix="source/v1.2",
    total_bytes=251769627,
    mirror_counts=(1497, 1500),
)

_SOURCE_ROOTS = (
    "FinalDelivery_2026-07-16",
    "1-1500posters",
    "posters",
    "posters1",
)
_DIRECTORY_TARGETS = (
    "1-1500posters/1-1500posters",
    "posters/__MACOSX",
    "posters1",
)
_INVENTORY_FIELDS = {"classification", "relative_path", "sha256", "size_bytes"}
_ARCHIVE_REPORT_FIELDS = {
    "bucket",
    "inventory_digest",
    "object_count",
    "objects",
    "prefix",
    "total_bytes",
    "verification_timestamp",
    "verified",
}
_ARCHIVE_OBJECT_FIELDS = {
    "action",
    "generation",
    "hash_verified",
    "object_name",
    "sha256",
}
_REPORT_FIELDS = {
    "active_target",
    "archive_verification",
    "bucket",
    "duplicate_proof",
    "failed_target",
    "failure_reason",
    "inventory",
    "inventory_digest",
    "intent",
    "plan_sha256",
    "prefix",
    "quarantine_root",
    "quarantine_root_device",
    "quarantine_root_inode",
    "quarantined_targets",
    "release_version",
    "schema_version",
    "source_root_identities",
    "status",
    "targets",
    "total_targets",
}
_CLASSIFICATIONS = {
    "formal_release_source",
    "governance_evidence",
    "issue_ledger",
    "poster_candidate",
    "duplicate_candidate",
    "macos_metadata",
}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PLAN_OUTPUT = Path("artifacts/cleanup/v1.2/plan.json")
_REPORT_OUTPUT = Path("artifacts/cleanup/v1.2/report.json")


@dataclass(frozen=True)
class EvidenceBinding:
    relative_path: str
    sha256: str


@dataclass(frozen=True)
class DirectoryBinding:
    relative_path: str
    device: int
    inode: int
    modified_ns: int


@dataclass(frozen=True)
class ExternalDirectoryBinding:
    path: str
    device: int
    inode: int


@dataclass(frozen=True)
class SourceBinding:
    relative_path: str
    device: int
    inode: int
    size_bytes: int
    modified_ns: int
    link_count: int
    sha256: str


@dataclass(frozen=True)
class CleanupTarget:
    relative_path: str
    quarantine_slot: str
    kind: Literal["directory", "file"]
    device: int
    inode: int
    node_size_bytes: int
    modified_ns: int
    link_count: int
    file_count: int
    total_bytes: int
    content_digest: str
    directories: tuple[DirectoryBinding, ...]
    sources: tuple[SourceBinding, ...]


@dataclass(frozen=True)
class CleanupPlan:
    schema_version: str
    verified: bool
    release_version: str
    workspace_root: str
    workspace_device: int
    workspace_inode: int
    quarantine_root: str
    quarantine_ancestors: tuple[ExternalDirectoryBinding, ...]
    source_roots: tuple[str, ...]
    inventory: EvidenceBinding
    duplicate_proof: EvidenceBinding
    archive_verification: EvidenceBinding
    bucket: str
    prefix: str
    object_count: int
    total_bytes: int
    inventory_digest: str
    targets: tuple[CleanupTarget, ...]
    plan_sha256: str


@dataclass(frozen=True)
class CleanupReport:
    schema_version: str
    release_version: str
    plan_sha256: str
    inventory: EvidenceBinding
    duplicate_proof: EvidenceBinding
    archive_verification: EvidenceBinding
    inventory_digest: str
    bucket: str
    prefix: str
    quarantine_root: str
    quarantine_root_device: int | None
    quarantine_root_inode: int | None
    source_root_identities: tuple[ExternalDirectoryBinding, ...]
    targets: tuple[CleanupTarget, ...]
    status: Literal["prepared", "in_progress", "quarantined", "failed"]
    total_targets: int
    quarantined_targets: tuple[str, ...]
    intent: QuarantineIntent | None
    active_target: str | None
    failed_target: str | None
    failure_reason: str | None


@dataclass(frozen=True)
class QuarantineIntent:
    source_relative_path: str
    quarantine_slot: str
    quarantine_root_device: int
    quarantine_root_inode: int
    device: int
    inode: int
    content_digest: str


@dataclass(frozen=True)
class QuarantineRecovery:
    state: Literal["no_intent", "not_moved", "quarantined", "conflict"]
    target: str | None
    source_present: bool | None
    quarantine_present: bool | None


@dataclass(frozen=True)
class _CleanupEvidence:
    entries: tuple[InventoryEntry, ...]
    inventory_bytes: bytes
    inventory: EvidenceBinding
    duplicate_proof: EvidenceBinding
    archive_verification: EvidenceBinding


@dataclass
class _ReportReservation:
    root: Path
    path: Path
    descriptor: int
    binding: tuple[int, int]
    ancestors: tuple[Any, ...]
    committed_size: int

    def publish(self, report: CleanupReport) -> None:
        """Durably update only the create-new report file held by this reservation."""
        try:
            _require_ancestor_identities(self.root, self.path.parent, self.ancestors)
            opened = os.fstat(self.descriptor)
            named = self.path.lstat()
        except (OSError, PosterError) as exc:
            raise CleanupError("cleanup report destination identity changed") from exc
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or _is_reparse(opened)
            or _is_reparse(named)
            or opened.st_nlink != 1
            or named.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != self.binding
            or (named.st_dev, named.st_ino) != self.binding
        ):
            raise CleanupError("cleanup report destination identity changed")
        payload = report_to_json(report).encode()
        try:
            if opened.st_size != self.committed_size:
                raise CleanupError("cleanup report journal tail changed")
            start = os.lseek(self.descriptor, 0, os.SEEK_END)
            if start != self.committed_size:
                raise CleanupError("cleanup report journal tail changed")
            _write_all(self.descriptor, payload)
            os.fsync(self.descriptor)
            installed = _read_descriptor(self.descriptor)
            final = os.fstat(self.descriptor)
        except OSError as exc:
            raise CleanupError("cannot publish cleanup report") from exc
        expected_size = self.committed_size + len(payload)
        if (
            final.st_size != expected_size
            or len(installed) != expected_size
            or installed[self.committed_size :] != payload
        ):
            raise CleanupError("cannot publish cleanup report")
        try:
            _require_ancestor_identities(self.root, self.path.parent, self.ancestors)
            named = self.path.lstat()
        except (OSError, PosterError) as exc:
            raise CleanupError("cleanup report destination identity changed") from exc
        if (named.st_dev, named.st_ino) != self.binding or named.st_nlink != 1:
            raise CleanupError("cleanup report destination identity changed")
        self.committed_size = expected_size


def build_cleanup_plan(
    *,
    workspace_root: Path,
    quarantine_root: Path,
    release_version: str,
    source_roots: Sequence[Path],
    inventory_path: Path,
    duplicate_proof_path: Path,
    archive_verification_path: Path,
) -> CleanupPlan:
    """Build an immutable plan from the exact v1.2 archive evidence."""
    root = _workspace_root(workspace_root)
    external_root, quarantine_ancestors = _validate_external_quarantine_root(
        root, quarantine_root, require_absent=True
    )
    roots = _validate_source_roots(root, source_roots)
    if release_version != "v1.2":
        raise CleanupError("cleanup release version must be v1.2")
    evidence = _load_cleanup_evidence(
        root,
        roots,
        inventory_path,
        duplicate_proof_path,
        archive_verification_path,
    )
    targets = tuple(
        replace(
            _capture_target(root, relative_path, evidence.entries),
            quarantine_slot=f"{index:04d}/{relative_path}",
        )
        for index, relative_path in enumerate(_expected_target_paths(evidence.entries))
    )
    plan = CleanupPlan(
        schema_version="cleanup-plan/v2",
        verified=True,
        release_version=release_version,
        workspace_root=str(root),
        workspace_device=root.lstat().st_dev,
        workspace_inode=root.lstat().st_ino,
        quarantine_root=str(external_root),
        quarantine_ancestors=quarantine_ancestors,
        source_roots=_SOURCE_ROOTS,
        inventory=evidence.inventory,
        duplicate_proof=evidence.duplicate_proof,
        archive_verification=evidence.archive_verification,
        bucket=_V12_AUTHORITY.bucket,
        prefix=_V12_AUTHORITY.prefix,
        object_count=_V12_AUTHORITY.object_count,
        total_bytes=_V12_AUTHORITY.total_bytes,
        inventory_digest=_V12_AUTHORITY.inventory_digest,
        targets=targets,
        plan_sha256="",
    )
    return replace(plan, plan_sha256=_plan_digest(plan))


def validate_cleanup_plan(
    plan: CleanupPlan,
    *,
    repo_root: Path,
    quarantine_must_be_absent: bool | None = True,
) -> None:
    """Rebind every immutable artifact and local target before any action."""
    _validate_target_allowlist(plan)
    if plan.plan_sha256 != _plan_digest(plan):
        raise CleanupError("cleanup plan digest mismatch")
    _validate_static_plan(plan)
    root = _workspace_root(repo_root)
    _validate_plan_workspace(plan, root)
    external_root, quarantine_ancestors = _validate_external_quarantine_root(
        root,
        Path(plan.quarantine_root),
        require_absent=quarantine_must_be_absent,
    )
    if str(external_root) != plan.quarantine_root or quarantine_ancestors != plan.quarantine_ancestors:
        raise CleanupError("cleanup quarantine root binding mismatch")
    roots = tuple(root / relative for relative in plan.source_roots)
    evidence = _load_cleanup_evidence(
        root,
        roots,
        root / plan.inventory.relative_path,
        root / plan.duplicate_proof.relative_path,
        root / plan.archive_verification.relative_path,
    )
    if (
        plan.inventory != evidence.inventory
        or plan.duplicate_proof != evidence.duplicate_proof
        or plan.archive_verification != evidence.archive_verification
    ):
        raise CleanupError("cleanup plan evidence digest mismatch")
    expected_paths = _expected_target_paths(evidence.entries)
    if tuple(target.relative_path for target in plan.targets) != expected_paths:
        raise CleanupError("cleanup target is not allowlisted")
    for index, target in enumerate(plan.targets):
        if target.quarantine_slot != f"{index:04d}/{target.relative_path}":
            raise CleanupError("cleanup quarantine slot binding mismatch")
        _revalidate_target(root, target, evidence.entries)


def execute_cleanup(
    plan: CleanupPlan,
    confirmation: str,
    *,
    repo_root: Path,
    report_output: Path,
    protected_roots: Sequence[Path],
) -> CleanupReport:
    """Atomically move validated targets into the caller-approved quarantine."""
    validate_cleanup_plan(
        plan, repo_root=repo_root, quarantine_must_be_absent=None
    )
    if confirmation != "v1.2" or confirmation != plan.release_version:
        raise CleanupError("confirmation mismatch")
    root = _workspace_root(repo_root)
    _require_exact_output(report_output, _REPORT_OUTPUT, "report")
    evidence = _load_cleanup_evidence(
        root,
        tuple(root / relative for relative in plan.source_roots),
        root / plan.inventory.relative_path,
        root / plan.duplicate_proof.relative_path,
        root / plan.archive_verification.relative_path,
    )
    source_root_identities = _capture_source_root_identities(root, protected_roots)
    quarantined_targets: list[str] = []
    prepared = _report_for(
        plan,
        "prepared",
        quarantined_targets,
        source_root_identities=source_root_identities,
    )
    with _reserve_cleanup_report(  # noqa: SIM117 - report must reserve first
        root,
        report_output,
        protected_roots=protected_roots,
        initial=prepared,
    ) as reservation:
        with _reserve_external_quarantine(root, plan) as reserved_quarantine:
            quarantine, quarantine_identity = reserved_quarantine
            try:
                with release_guard(root, plan.release_version, exclusive=True):
                    for target in plan.targets:
                        absolute = root / PurePosixPath(target.relative_path)
                        slot_root, quarantined = _prepare_quarantine_slot(
                            quarantine, target
                        )
                        intent = QuarantineIntent(
                            source_relative_path=target.relative_path,
                            quarantine_slot=target.quarantine_slot,
                            quarantine_root_device=quarantine_identity[0],
                            quarantine_root_inode=quarantine_identity[1],
                            device=target.device,
                            inode=target.inode,
                            content_digest=target.content_digest,
                        )
                        _revalidate_target(root, target, evidence.entries)
                        _verify_target_bindings(root, target, evidence.entries)
                        reservation.publish(
                            _report_for(
                                plan,
                                "in_progress",
                                quarantined_targets,
                                quarantine_root_identity=quarantine_identity,
                                source_root_identities=source_root_identities,
                                intent=intent,
                                active_target=target.relative_path,
                            )
                        )
                        try:
                            with (
                                _locked_output_ancestors(
                                    root, absolute.parent
                                ) as source_guard,
                                _locked_output_ancestors(
                                    quarantine, quarantined.parent
                                ) as quarantine_guard,
                            ):
                                _revalidate_target(root, target, evidence.entries)
                                _verify_target_bindings(root, target, evidence.entries)
                                _require_external_quarantine_binding(
                                    plan,
                                    root_created=True,
                                    expected_root_identity=quarantine_identity,
                                )
                                if os.name == "nt":
                                    _release_windows_directory_locks(source_guard)
                                    _release_windows_directory_locks(quarantine_guard)
                                try:
                                    _detach_target_to_quarantine(
                                        absolute, quarantined, target
                                    )
                                finally:
                                    if os.name == "nt":
                                        _acquire_windows_directory_locks(source_guard)
                                        _acquire_windows_directory_locks(
                                            quarantine_guard
                                        )
                                _revalidate_target(slot_root, target, evidence.entries)
                                _verify_target_bindings(slot_root, target, evidence.entries)
                        except (CleanupError, OSError, PosterError):
                            failed = _failed_report(
                                plan,
                                quarantined_targets,
                                target.relative_path,
                                "quarantine transaction failed",
                                quarantine_root_identity=quarantine_identity,
                                source_root_identities=source_root_identities,
                                intent=intent,
                            )
                            reservation.publish(failed)
                            return failed
                        try:
                            _require_source_namespace_absent(absolute)
                        except CleanupError:
                            failed = _failed_report(
                                plan,
                                quarantined_targets,
                                target.relative_path,
                                "original target recreated before quarantine acceptance",
                                quarantine_root_identity=quarantine_identity,
                                source_root_identities=source_root_identities,
                                intent=intent,
                            )
                            reservation.publish(failed)
                            return failed
                        provisionally_accepted = [
                            *quarantined_targets,
                            target.relative_path,
                        ]
                        try:
                            with _hold_quarantine_acceptance_tree(
                                slot_root,
                                target,
                                evidence.entries,
                            ):
                                _require_external_quarantine_binding(
                                    plan,
                                    root_created=True,
                                    expected_root_identity=quarantine_identity,
                                )
                                _verify_target_bindings(
                                    slot_root, target, evidence.entries
                                )
                                try:
                                    reservation.publish(
                                        _report_for(
                                            plan,
                                            "in_progress",
                                            provisionally_accepted,
                                            quarantine_root_identity=quarantine_identity,
                                            source_root_identities=source_root_identities,
                                            intent=intent,
                                            active_target=target.relative_path,
                                        )
                                    )
                                except CleanupError as exc:
                                    raise _AcceptancePublishFailure(exc) from exc
                                _require_source_namespace_absent(absolute)
                                _verify_target_bindings(
                                    slot_root, target, evidence.entries
                                )
                                _require_external_quarantine_binding(
                                    plan,
                                    root_created=True,
                                    expected_root_identity=quarantine_identity,
                                )
                        except _AcceptancePublishFailure as exc:
                            raise exc.error
                        except (CleanupError, OSError, PosterError):
                            failed = _failed_report(
                                plan,
                                quarantined_targets,
                                target.relative_path,
                                "quarantine acceptance proof failed",
                                quarantine_root_identity=quarantine_identity,
                                source_root_identities=source_root_identities,
                                intent=intent,
                            )
                            reservation.publish(failed)
                            return failed
                        try:
                            try:
                                reservation.publish(
                                    _report_for(
                                        plan,
                                        "in_progress",
                                        provisionally_accepted,
                                        quarantine_root_identity=quarantine_identity,
                                        source_root_identities=source_root_identities,
                                    )
                                )
                            except CleanupError as exc:
                                raise _AcceptancePublishFailure(exc) from exc
                            _verify_quarantine_acceptance_state(
                                plan,
                                slot_root,
                                absolute,
                                target,
                                evidence.entries,
                                quarantine_identity,
                            )
                        except _AcceptancePublishFailure as exc:
                            raise exc.error
                        except (CleanupError, OSError, PosterError):
                            failed = _failed_report(
                                plan,
                                quarantined_targets,
                                target.relative_path,
                                "post-stable quarantine acceptance proof failed",
                                quarantine_root_identity=quarantine_identity,
                                source_root_identities=source_root_identities,
                                intent=intent,
                            )
                            reservation.publish(failed)
                            return failed
                        quarantined_targets.append(target.relative_path)
            except ReleaseLockError:
                failed = _failed_report(
                    plan,
                    quarantined_targets,
                    None,
                    "release guard failed",
                    quarantine_root_identity=quarantine_identity,
                    source_root_identities=source_root_identities,
                )
                reservation.publish(failed)
                return failed
            final = _quarantined_report(
                plan,
                tuple(quarantined_targets),
                quarantine_root_identity=quarantine_identity,
                source_root_identities=source_root_identities,
            )
            reservation.publish(final)
            return final


def write_cleanup_plan(
    plan: CleanupPlan,
    output: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> None:
    """Atomically write a plan outside all raw/generated protected roots."""
    _require_exact_output(output, _PLAN_OUTPUT, "plan")
    validate_cleanup_plan(plan, repo_root=repo_root)
    _write_create_only_json_artifact(
        asdict(plan), output, repo_root=repo_root, protected_roots=protected_roots
    )


def load_cleanup_plan(
    path: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> CleanupPlan:
    """Load one no-follow, single-link cleanup plan with an exact schema."""
    root = _workspace_root(repo_root)
    protected = _validate_source_roots(root, protected_roots)
    artifact = _exact_artifact_input(root, path, _PLAN_OUTPUT, protected, "cleanup plan")
    content = _read_bound_artifact(root, artifact, "cleanup plan")
    payload = _json_object(content, "cleanup plan")
    plan = _parse_cleanup_plan(payload)
    validate_cleanup_plan(plan, repo_root=root)
    return plan


def recover_cleanup_report_checkpoint(
    path: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> dict[str, Any]:
    """Return the last complete, schema-valid record from the append-only report."""
    root = _workspace_root(repo_root)
    protected = _configured_source_root_paths(root, protected_roots)
    artifact = _exact_artifact_input(
        root, path, _REPORT_OUTPUT, protected, "cleanup report"
    )
    content = _read_bound_artifact(root, artifact, "cleanup report")
    recovered: dict[str, Any] | None = None
    for line in content.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            break
        try:
            value = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            break
        if not isinstance(value, dict) or not _valid_report_checkpoint(value):
            break
        recovered = cast(dict[str, Any], value)
    if recovered is None:
        raise CleanupError("cleanup report has no recoverable checkpoint")
    return recovered


def assess_cleanup_recovery(
    path: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> QuarantineRecovery:
    """Classify the last durable intent without changing either namespace."""
    checkpoint = recover_cleanup_report_checkpoint(
        path,
        repo_root=repo_root,
        protected_roots=protected_roots,
    )
    root = _workspace_root(repo_root)
    reported_quarantine_root = Path(
        cast(str, checkpoint.get("quarantine_root"))
    )
    source_identity_payload = checkpoint.get("source_root_identities")
    if not isinstance(source_identity_payload, list):
        raise CleanupError("cleanup recovery source root evidence is invalid")
    source_root_identities = tuple(
        _parse_external_directory(item) for item in source_identity_payload
    )
    payload = checkpoint.get("intent")
    if payload is None:
        return _assess_accepted_quarantines(
            root,
            protected_roots,
            reported_quarantine_root,
            checkpoint,
            source_root_identities,
        )
    intent = _parse_quarantine_intent(payload)
    if (
        checkpoint.get("quarantine_root_device")
        != intent.quarantine_root_device
        or checkpoint.get("quarantine_root_inode")
        != intent.quarantine_root_inode
    ):
        raise CleanupError("cleanup recovery quarantine root evidence is invalid")
    targets = checkpoint.get("targets")
    if not isinstance(targets, list):
        raise CleanupError("cleanup recovery target schema is invalid")
    matches = [
        _parse_target(item)
        for item in targets
        if isinstance(item, dict)
        and item.get("relative_path") == intent.source_relative_path
    ]
    if len(matches) != 1:
        raise CleanupError("cleanup recovery target binding is invalid")
    target = matches[0]
    if (
        target.quarantine_slot != intent.quarantine_slot
        or target.device != intent.device
        or target.inode != intent.inode
        or target.content_digest != intent.content_digest
    ):
        raise CleanupError("cleanup recovery intent proof is invalid")
    try:
        _valid_relative_path(intent.source_relative_path)
    except ArchiveError as exc:
        raise CleanupError("cleanup recovery source path is invalid") from exc
    if not _is_below_source_root(intent.source_relative_path):
        raise CleanupError("cleanup recovery source path is invalid")
    _validate_recovery_source_roots(
        root,
        protected_roots,
        active_target=intent.source_relative_path,
        expected_identities=source_root_identities,
    )
    source = root / PurePosixPath(intent.source_relative_path)
    slot = PurePosixPath(intent.quarantine_slot)
    if (
        not reported_quarantine_root.is_absolute()
        or reported_quarantine_root == root
        or reported_quarantine_root.is_relative_to(root)
        or slot.is_absolute()
        or ".." in slot.parts
        or len(slot.parts) < 2
        or PurePosixPath(*slot.parts[1:]) != PurePosixPath(target.relative_path)
    ):
        raise CleanupError("cleanup recovery path binding is invalid")
    quarantine_root = _validate_recovery_quarantine_root(
        root,
        reported_quarantine_root,
        require_present=True,
    )
    if os.path.normcase(str(quarantine_root)) != os.path.normcase(
        str(reported_quarantine_root)
    ):
        raise CleanupError("cleanup recovery quarantine root binding is invalid")
    quarantine_stat = quarantine_root.lstat()
    if (quarantine_stat.st_dev, quarantine_stat.st_ino) != (
        intent.quarantine_root_device,
        intent.quarantine_root_inode,
    ):
        return QuarantineRecovery(
            "conflict",
            target.relative_path,
            not _path_is_missing(source),
            not _path_is_missing(quarantine_root / slot),
        )
    slot_root = quarantine_root / slot.parts[0]
    try:
        _assert_no_reparse_path(quarantine_root, slot_root)
        slot_root_stat = slot_root.lstat()
    except (CleanupError, OSError) as exc:
        raise CleanupError("cleanup recovery quarantine slot is unsafe") from exc
    if (
        not stat.S_ISDIR(slot_root_stat.st_mode)
        or _is_reparse(slot_root_stat)
        or slot_root_stat.st_dev != root.lstat().st_dev
    ):
        raise CleanupError("cleanup recovery quarantine slot is unsafe")
    quarantined = quarantine_root / slot
    source_present = not _path_is_missing(source)
    quarantine_present = not _path_is_missing(quarantined)
    state: Literal["not_moved", "quarantined", "conflict"] = "conflict"
    entries = _recovery_inventory_entries(root, checkpoint)
    if target.relative_path not in _expected_target_paths(entries):
        raise CleanupError("cleanup recovery target is not allowlisted")
    try:
        if source_present and not quarantine_present:
            _revalidate_target(root, target, entries)
            _verify_target_bindings(root, target, entries)
            state = "not_moved"
        elif quarantine_present and not source_present:
            _revalidate_target(slot_root, target, entries)
            _verify_target_bindings(slot_root, target, entries)
            state = "quarantined"
    except CleanupError:
        state = "conflict"
    return QuarantineRecovery(
        state,
        target.relative_path,
        source_present,
        quarantine_present,
    )


def _assess_accepted_quarantines(
    root: Path,
    protected_roots: Sequence[Path],
    reported_quarantine_root: Path,
    checkpoint: Mapping[str, Any],
    source_root_identities: Sequence[ExternalDirectoryBinding],
) -> QuarantineRecovery:
    accepted_payload = checkpoint.get("quarantined_targets")
    targets_payload = checkpoint.get("targets")
    if not isinstance(accepted_payload, list) or not isinstance(targets_payload, list):
        raise CleanupError("cleanup recovery target schema is invalid")
    accepted = tuple(cast(str, item) for item in accepted_payload)
    if len(set(accepted)) != len(accepted):
        raise CleanupError("cleanup recovery accepted targets are invalid")
    targets = tuple(_parse_target(item) for item in targets_payload)
    target_names = tuple(target.relative_path for target in targets)
    if accepted != target_names[: len(accepted)]:
        raise CleanupError("cleanup recovery accepted targets are invalid")
    if checkpoint.get("status") == "quarantined" and accepted != target_names:
        raise CleanupError("cleanup recovery accepted targets are incomplete")
    if not accepted:
        _validate_terminal_recovery_source_roots(
            root,
            protected_roots,
            accepted_targets=(),
            expected_identities=source_root_identities,
        )
        _validate_recovery_quarantine_root(
            root,
            reported_quarantine_root,
            require_present=checkpoint.get("status") != "prepared",
        )
        return QuarantineRecovery("no_intent", None, None, None)
    root_device = checkpoint.get("quarantine_root_device")
    root_inode = checkpoint.get("quarantine_root_inode")
    if type(root_device) is not int or type(root_inode) is not int:
        raise CleanupError("cleanup recovery quarantine root evidence is invalid")
    quarantine_root = _validate_recovery_quarantine_root(
        root,
        reported_quarantine_root,
        require_present=True,
    )
    if os.path.normcase(str(quarantine_root)) != os.path.normcase(
        str(reported_quarantine_root)
    ):
        raise CleanupError("cleanup recovery quarantine root binding is invalid")
    quarantine_stat = quarantine_root.lstat()
    first = targets[0]
    if (quarantine_stat.st_dev, quarantine_stat.st_ino) != (
        root_device,
        root_inode,
    ):
        return QuarantineRecovery(
            "conflict",
            first.relative_path,
            not _path_is_missing(root / PurePosixPath(first.relative_path)),
            not _path_is_missing(
                quarantine_root / PurePosixPath(first.quarantine_slot)
            ),
        )
    _validate_terminal_recovery_source_roots(
        root,
        protected_roots,
        accepted_targets=accepted,
        expected_identities=source_root_identities,
    )
    entries = _recovery_inventory_entries(root, checkpoint)
    expected_targets = _expected_target_paths(entries)
    if target_names != expected_targets:
        raise CleanupError("cleanup recovery target table is invalid")
    target_map = {target.relative_path: target for target in targets}
    for relative_path in accepted:
        target = target_map[relative_path]
        source = root / PurePosixPath(relative_path)
        slot = PurePosixPath(target.quarantine_slot)
        if (
            slot.is_absolute()
            or ".." in slot.parts
            or len(slot.parts) < 2
            or PurePosixPath(*slot.parts[1:]) != PurePosixPath(relative_path)
        ):
            raise CleanupError("cleanup recovery path binding is invalid")
        quarantined = quarantine_root / slot
        source_present = not _path_is_missing(source)
        quarantine_present = not _path_is_missing(quarantined)
        if source_present or not quarantine_present:
            return QuarantineRecovery(
                "conflict",
                relative_path,
                source_present,
                quarantine_present,
            )
        slot_root = quarantine_root / slot.parts[0]
        try:
            _assert_no_reparse_path(quarantine_root, slot_root)
            slot_root_stat = slot_root.lstat()
            if (
                not stat.S_ISDIR(slot_root_stat.st_mode)
                or _is_reparse(slot_root_stat)
                or slot_root_stat.st_dev != root.lstat().st_dev
            ):
                raise CleanupError("cleanup recovery quarantine slot is unsafe")
            _revalidate_target(slot_root, target, entries)
            _verify_target_bindings(slot_root, target, entries)
        except (CleanupError, OSError):
            return QuarantineRecovery(
                "conflict",
                relative_path,
                source_present,
                quarantine_present,
            )
    return QuarantineRecovery("no_intent", None, None, None)


def _recovery_inventory_entries(
    root: Path, checkpoint: Mapping[str, Any]
) -> tuple[InventoryEntry, ...]:
    inventory = _parse_evidence(checkpoint.get("inventory"))
    try:
        _valid_relative_path(inventory.relative_path)
    except ArchiveError as exc:
        raise CleanupError("cleanup recovery inventory path is invalid") from exc
    content = _read_bound_artifact(
        root,
        root / PurePosixPath(inventory.relative_path),
        "cleanup recovery inventory",
    )
    if hashlib.sha256(content).hexdigest() != inventory.sha256:
        raise CleanupError("cleanup recovery inventory digest changed")
    return _parse_inventory(content)


def _parse_quarantine_intent(value: object) -> QuarantineIntent:
    if not isinstance(value, dict) or not _valid_intent_payload(value):
        raise CleanupError("cleanup quarantine intent schema is invalid")
    return QuarantineIntent(
        source_relative_path=_strict_string(
            value, "source_relative_path", "cleanup quarantine intent schema"
        ),
        quarantine_slot=_strict_string(
            value, "quarantine_slot", "cleanup quarantine intent schema"
        ),
        quarantine_root_device=_strict_int(
            value,
            "quarantine_root_device",
            "cleanup quarantine intent schema",
        ),
        quarantine_root_inode=_strict_int(
            value,
            "quarantine_root_inode",
            "cleanup quarantine intent schema",
        ),
        device=_strict_int(value, "device", "cleanup quarantine intent schema"),
        inode=_strict_int(value, "inode", "cleanup quarantine intent schema"),
        content_digest=_strict_sha(
            value, "content_digest", "cleanup quarantine intent schema"
        ),
    )


def plan_to_json(plan: CleanupPlan) -> str:
    return _compact_json(asdict(plan)) + "\n"


def report_to_json(report: CleanupReport) -> str:
    return _compact_json(asdict(report)) + "\n"


def _quarantined_report(
    plan: CleanupPlan,
    quarantined_targets: tuple[str, ...] | None = None,
    *,
    quarantine_root_identity: tuple[int, int],
    source_root_identities: Sequence[ExternalDirectoryBinding],
) -> CleanupReport:
    accepted = quarantined_targets if quarantined_targets is not None else tuple(
        target.relative_path for target in plan.targets
    )
    return _report_for(
        plan,
        "quarantined",
        accepted,
        quarantine_root_identity=quarantine_root_identity,
        source_root_identities=source_root_identities,
    )


def _failed_report(
    plan: CleanupPlan,
    quarantined: Sequence[str],
    failed_target: str | None,
    reason: str,
    *,
    quarantine_root_identity: tuple[int, int],
    source_root_identities: Sequence[ExternalDirectoryBinding],
    intent: QuarantineIntent | None = None,
) -> CleanupReport:
    return _report_for(
        plan,
        "failed",
        quarantined,
        quarantine_root_identity=quarantine_root_identity,
        source_root_identities=source_root_identities,
        intent=intent,
        failed_target=failed_target,
        failure_reason=reason,
    )


def _report_for(
    plan: CleanupPlan,
    status: Literal["prepared", "in_progress", "quarantined", "failed"],
    quarantined: Sequence[str],
    *,
    source_root_identities: Sequence[ExternalDirectoryBinding],
    quarantine_root_identity: tuple[int, int] | None = None,
    intent: QuarantineIntent | None = None,
    active_target: str | None = None,
    failed_target: str | None = None,
    failure_reason: str | None = None,
) -> CleanupReport:
    if quarantine_root_identity is None and intent is not None:
        quarantine_root_identity = (
            intent.quarantine_root_device,
            intent.quarantine_root_inode,
        )
    return CleanupReport(
        schema_version="cleanup-report/v3",
        release_version=plan.release_version,
        plan_sha256=plan.plan_sha256,
        inventory=plan.inventory,
        duplicate_proof=plan.duplicate_proof,
        archive_verification=plan.archive_verification,
        inventory_digest=plan.inventory_digest,
        bucket=plan.bucket,
        prefix=plan.prefix,
        quarantine_root=plan.quarantine_root,
        quarantine_root_device=(
            None
            if quarantine_root_identity is None
            else quarantine_root_identity[0]
        ),
        quarantine_root_inode=(
            None
            if quarantine_root_identity is None
            else quarantine_root_identity[1]
        ),
        source_root_identities=tuple(source_root_identities),
        targets=plan.targets,
        status=status,
        total_targets=len(plan.targets),
        quarantined_targets=tuple(quarantined),
        intent=intent,
        active_target=active_target,
        failed_target=failed_target,
        failure_reason=failure_reason,
    )


def _valid_report_checkpoint(value: Mapping[str, Any]) -> bool:
    root_device = value.get("quarantine_root_device")
    root_inode = value.get("quarantine_root_inode")
    root_identity_is_absent = root_device is None and root_inode is None
    root_identity_is_bound = type(root_device) is int and type(root_inode) is int
    source_root_identities = value.get("source_root_identities")
    intent = value.get("intent")
    return (
        set(value) == _REPORT_FIELDS
        and value.get("schema_version") == "cleanup-report/v3"
        and value.get("release_version") == "v1.2"
        and isinstance(value.get("plan_sha256"), str)
        and _SHA256.fullmatch(cast(str, value["plan_sha256"])) is not None
        and isinstance(value.get("targets"), list)
        and isinstance(value.get("total_targets"), int)
        and not isinstance(value.get("total_targets"), bool)
        and cast(int, value["total_targets"]) == len(cast(list[Any], value["targets"]))
        and isinstance(value.get("quarantined_targets"), list)
        and all(
            isinstance(item, str)
            for item in cast(list[Any], value["quarantined_targets"])
        )
        and isinstance(value.get("quarantine_root"), str)
        and isinstance(source_root_identities, list)
        and len(source_root_identities) == len(_SOURCE_ROOTS)
        and all(
            _valid_external_directory_payload(item)
            for item in source_root_identities
        )
        and (root_identity_is_absent or root_identity_is_bound)
        and value.get("status") in {"prepared", "in_progress", "quarantined", "failed"}
        and _valid_intent_payload(intent)
        and (
            not isinstance(intent, dict)
            or (
                intent.get("quarantine_root_device") == root_device
                and intent.get("quarantine_root_inode") == root_inode
            )
        )
        and (
            value.get("status") == "prepared"
            and root_identity_is_absent
            or value.get("status") != "prepared"
            and root_identity_is_bound
        )
        and (
            value.get("active_target") is None
            or isinstance(value.get("active_target"), str)
        )
        and (
            value.get("failed_target") is None
            or isinstance(value.get("failed_target"), str)
        )
        and (
            value.get("failure_reason") is None
            or isinstance(value.get("failure_reason"), str)
        )
    )


def _valid_intent_payload(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    return (
        set(value)
        == {
            "source_relative_path",
            "quarantine_slot",
            "quarantine_root_device",
            "quarantine_root_inode",
            "device",
            "inode",
            "content_digest",
        }
        and isinstance(value.get("source_relative_path"), str)
        and isinstance(value.get("quarantine_slot"), str)
        and type(value.get("quarantine_root_device")) is int
        and type(value.get("quarantine_root_inode")) is int
        and type(value.get("device")) is int
        and type(value.get("inode")) is int
        and isinstance(value.get("content_digest"), str)
        and _SHA256.fullmatch(cast(str, value["content_digest"])) is not None
    )


def _valid_external_directory_payload(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"path", "device", "inode"}
        and isinstance(value.get("path"), str)
        and type(value.get("device")) is int
        and type(value.get("inode")) is int
    )


def _validate_static_plan(plan: CleanupPlan) -> None:
    if (
        plan.schema_version != "cleanup-plan/v2"
        or plan.verified is not True
        or plan.release_version != "v1.2"
        or plan.source_roots != _SOURCE_ROOTS
        or plan.bucket != _V12_AUTHORITY.bucket
        or plan.prefix != _V12_AUTHORITY.prefix
        or plan.object_count != _V12_AUTHORITY.object_count
        or plan.total_bytes != _V12_AUTHORITY.total_bytes
        or plan.inventory_digest != _V12_AUTHORITY.inventory_digest
    ):
        raise CleanupError("cleanup plan authority mismatch")
    for evidence in (plan.inventory, plan.duplicate_proof, plan.archive_verification):
        try:
            _valid_relative_path(evidence.relative_path)
        except ArchiveError as exc:
            raise CleanupError("cleanup plan evidence path is invalid") from exc
        if _is_below_source_root(evidence.relative_path):
            raise CleanupError("cleanup plan evidence path is under a protected source root")


def _validate_plan_workspace(plan: CleanupPlan, root: Path) -> None:
    supplied = Path(plan.workspace_root)
    if not supplied.is_absolute():
        raise CleanupError("cleanup plan workspace root mismatch")
    lexical = Path(os.path.abspath(supplied))
    if os.path.normcase(str(lexical)) != os.path.normcase(str(root)):
        raise CleanupError("cleanup plan workspace root mismatch")
    try:
        root_stat = root.lstat()
    except OSError as exc:
        raise CleanupError("cleanup workspace root is unreadable") from exc
    if (root_stat.st_dev, root_stat.st_ino) != (
        plan.workspace_device,
        plan.workspace_inode,
    ):
        raise CleanupError("cleanup plan workspace physical identity mismatch")


def _validate_target_allowlist(plan: CleanupPlan) -> None:
    allowed = set(_DIRECTORY_TARGETS)
    allowed.update(
        target.relative_path
        for target in plan.targets
        if PurePosixPath(target.relative_path).name == ".DS_Store"
        and _is_below_source_root(target.relative_path)
    )
    for target in plan.targets:
        if target.relative_path not in allowed or target.relative_path in {"", "."}:
            raise CleanupError("cleanup target is not allowlisted")


def _load_cleanup_evidence(
    root: Path,
    source_roots: Sequence[Path],
    inventory_path: Path,
    duplicate_proof_path: Path,
    archive_verification_path: Path,
) -> _CleanupEvidence:
    roots = _validate_source_roots(root, source_roots)
    inventory = _artifact_input(root, inventory_path, roots, "inventory")
    duplicate = _artifact_input(root, duplicate_proof_path, roots, "duplicate proof")
    archive = _artifact_input(
        root, archive_verification_path, roots, "archive verification"
    )
    inventory_bytes = _read_bound_artifact(root, inventory, "inventory")
    inventory_digest = hashlib.sha256(inventory_bytes).hexdigest()
    if inventory_digest != _V12_AUTHORITY.inventory_digest:
        raise CleanupError("inventory digest mismatch")
    entries = _parse_inventory(inventory_bytes)
    if len(entries) != _V12_AUTHORITY.object_count:
        raise CleanupError("inventory object count mismatch")
    if sum(entry.size_bytes for entry in entries) != _V12_AUTHORITY.total_bytes:
        raise CleanupError("inventory byte total mismatch")
    duplicate_bytes = _read_bound_artifact(root, duplicate, "duplicate proof")
    _verify_duplicate_proof(entries, duplicate_bytes)
    archive_bytes = _read_bound_artifact(root, archive, "archive verification")
    archive_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    if archive_sha256 != _V12_AUTHORITY.archive_report_sha256:
        raise CleanupError("archive verification artifact SHA-256 mismatch")
    _verify_archive_report(entries, archive_bytes)
    return _CleanupEvidence(
        entries=entries,
        inventory_bytes=inventory_bytes,
        inventory=_evidence_binding(root, inventory, inventory_digest),
        duplicate_proof=_evidence_binding(
            root, duplicate, hashlib.sha256(duplicate_bytes).hexdigest()
        ),
        archive_verification=_evidence_binding(root, archive, archive_sha256),
    )


def _parse_inventory(content: bytes) -> tuple[InventoryEntry, ...]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CleanupError("inventory is not UTF-8") from exc
    lines = text.splitlines()
    if not lines or any(not line for line in lines):
        raise CleanupError("inventory schema is invalid")
    entries: list[InventoryEntry] = []
    seen: set[str] = set()
    for line in lines:
        payload = _json_object(line.encode(), "inventory entry")
        _require_keys(payload, _INVENTORY_FIELDS, "inventory schema")
        relative_path = _strict_string(payload, "relative_path", "inventory schema")
        try:
            _valid_relative_path(relative_path)
        except ArchiveError as exc:
            raise CleanupError("inventory path is invalid") from exc
        if not _is_below_source_root(relative_path):
            raise CleanupError("inventory path is outside configured source roots")
        canonical = relative_path.casefold()
        if canonical in seen:
            raise CleanupError("inventory contains duplicate paths")
        seen.add(canonical)
        size = _strict_int(payload, "size_bytes", "inventory schema")
        sha256 = _strict_sha(payload, "sha256", "inventory schema")
        classification = _strict_string(payload, "classification", "inventory schema")
        if classification not in _CLASSIFICATIONS or size < 0:
            raise CleanupError("inventory schema is invalid")
        entries.append(
            InventoryEntry(
                relative_path=relative_path,
                size_bytes=size,
                sha256=sha256,
                classification=cast(Any, classification),
            )
        )
    if [entry.relative_path for entry in entries] != sorted(
        entry.relative_path for entry in entries
    ):
        raise CleanupError("inventory is not sorted")
    return tuple(entries)


def _verify_duplicate_proof(entries: Sequence[InventoryEntry], content: bytes) -> None:
    nested = _entry_map(entries, "1-1500posters/1-1500posters/", direct=False)
    outer = _entry_map(entries, "1-1500posters/", direct=True)
    posters1 = _entry_map(entries, "posters1/", direct=False)
    canonical = _entry_map(entries, "posters/posters/", direct=False)
    if nested != outer or any(canonical.get(name) != value for name, value in posters1.items()):
        raise CleanupError("duplicate proof recomputation failed")
    if (len(nested), len(posters1)) != _V12_AUTHORITY.mirror_counts:
        raise CleanupError("duplicate proof recomputation failed")
    payload = _json_object(content, "duplicate proof")
    _require_keys(payload, {"pairs"}, "duplicate proof")
    expected = {
        "pairs": [
            {
                "canonical_root": "1-1500posters",
                "duplicate_root": "nested_1-1500posters",
                "file_count": _V12_AUTHORITY.mirror_counts[0],
            },
            {
                "canonical_root": "posters/posters",
                "duplicate_root": "posters1",
                "file_count": _V12_AUTHORITY.mirror_counts[1],
            },
        ]
    }
    if payload != expected:
        raise CleanupError("duplicate proof artifact mismatch")


def _entry_map(
    entries: Sequence[InventoryEntry], prefix: str, *, direct: bool
) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for entry in entries:
        if not entry.relative_path.startswith(prefix):
            continue
        relative = entry.relative_path.removeprefix(prefix)
        if direct and "/" in relative:
            continue
        result[relative] = (entry.size_bytes, entry.sha256)
    return result


def _verify_archive_report(entries: Sequence[InventoryEntry], content: bytes) -> None:
    report = _json_object(content, "archive verification report")
    _require_keys(report, _ARCHIVE_REPORT_FIELDS, "archive verification report schema")
    if report.get("verified") is not True:
        raise CleanupError("archive is not verified")
    if report.get("bucket") != _V12_AUTHORITY.bucket or report.get("prefix") != _V12_AUTHORITY.prefix:
        raise CleanupError("archive verification authority mismatch")
    if report.get("inventory_digest") != _V12_AUTHORITY.inventory_digest:
        raise CleanupError("archive verification inventory digest mismatch")
    if (
        type(report.get("object_count")) is not int
        or report["object_count"] != _V12_AUTHORITY.object_count
        or type(report.get("total_bytes")) is not int
        or report["total_bytes"] != _V12_AUTHORITY.total_bytes
    ):
        raise CleanupError("archive verification counts mismatch")
    timestamp = report.get("verification_timestamp")
    if not isinstance(timestamp, str):
        raise CleanupError("archive verification report schema is invalid")
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp)
    except ValueError as exc:
        raise CleanupError("archive verification report schema is invalid") from exc
    if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() is None:
        raise CleanupError("archive verification report schema is invalid")
    objects = report.get("objects")
    if not isinstance(objects, list):
        raise CleanupError("archive verification report schema is invalid")
    expected = {
        f"{_V12_AUTHORITY.prefix}/files/{entry.relative_path}": entry
        for entry in entries
    }
    observed: set[str] = set()
    for item in objects:
        if not isinstance(item, dict):
            raise CleanupError("archive verification object schema is invalid")
        _require_keys(item, _ARCHIVE_OBJECT_FIELDS, "archive verification object schema")
        object_name = item.get("object_name")
        if not isinstance(object_name, str) or object_name in observed:
            raise CleanupError("archive verification object set mismatch")
        observed.add(object_name)
        entry = expected.get(object_name)
        if entry is None:
            raise CleanupError("archive verification object set mismatch")
        if item.get("action") != "verified" or item.get("hash_verified") is not True:
            raise CleanupError("archive verification object schema is invalid")
        generation = item.get("generation")
        if type(generation) is not int or generation <= 0:
            raise CleanupError("archive verification generation is invalid")
        if item.get("sha256") != entry.sha256:
            raise CleanupError("archive verification inventory SHA mismatch")
    if observed != set(expected) or len(objects) != len(expected):
        raise CleanupError("archive verification object set mismatch")


def _expected_target_paths(entries: Sequence[InventoryEntry]) -> tuple[str, ...]:
    targets = set(_DIRECTORY_TARGETS)
    for entry in entries:
        if (
            PurePosixPath(entry.relative_path).name == ".DS_Store"
            and entry.classification == "macos_metadata"
            and _is_below_source_root(entry.relative_path)
        ):
            targets.add(entry.relative_path)
    return tuple(sorted(targets))


def _capture_target(
    root: Path, relative_path: str, entries: Sequence[InventoryEntry]
) -> CleanupTarget:
    if relative_path not in set(_expected_target_paths(entries)):
        raise CleanupError("cleanup target is not allowlisted")
    path = root / PurePosixPath(relative_path)
    _assert_no_reparse_path(root, path)
    try:
        target_stat = path.lstat()
    except OSError as exc:
        raise CleanupError("cleanup target is missing") from exc
    expected_kind = "directory" if relative_path in _DIRECTORY_TARGETS else "file"
    if _is_reparse(target_stat):
        raise CleanupError("cleanup target violates no-follow containment")
    if expected_kind == "directory" and not stat.S_ISDIR(target_stat.st_mode):
        raise CleanupError("cleanup target type changed")
    if expected_kind == "file" and not stat.S_ISREG(target_stat.st_mode):
        raise CleanupError("cleanup target type changed")
    try:
        ancestors = _capture_ancestor_identities(root, path.parent)
    except PosterError as exc:
        raise CleanupError("cleanup target ancestor is unsafe") from exc
    expected_entries = {
        entry.relative_path: entry
        for entry in entries
        if entry.relative_path == relative_path
        or entry.relative_path.startswith(relative_path.rstrip("/") + "/")
    }
    if not expected_entries:
        raise CleanupError("cleanup target has no inventory evidence")
    directories: list[DirectoryBinding] = []
    sources: list[SourceBinding] = []
    if expected_kind == "directory":
        pending = [path]
        while pending:
            directory = pending.pop()
            try:
                directory_stat = directory.lstat()
            except OSError as exc:
                raise CleanupError("cleanup target is unreadable") from exc
            if not stat.S_ISDIR(directory_stat.st_mode) or _is_reparse(directory_stat):
                raise CleanupError("cleanup target violates no-follow containment")
            directories.append(_directory_binding(root, directory, directory_stat))
            try:
                with os.scandir(directory) as iterator:
                    children = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise CleanupError("cleanup target is unreadable") from exc
            for child in children:
                child_path = Path(child.path)
                try:
                    child_stat = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise CleanupError("cleanup target is unreadable") from exc
                if _is_reparse(child_stat):
                    raise CleanupError("cleanup target violates no-follow containment")
                if stat.S_ISDIR(child_stat.st_mode):
                    pending.append(child_path)
                elif stat.S_ISREG(child_stat.st_mode):
                    sources.append(_source_binding(root, child_path, expected_entries))
                else:
                    raise CleanupError("cleanup target contains a special file")
    else:
        sources.append(_source_binding(root, path, expected_entries))
    sources.sort(key=lambda item: item.relative_path)
    directories.sort(key=lambda item: item.relative_path)
    if {source.relative_path for source in sources} != set(expected_entries):
        raise CleanupError("cleanup target differs from inventory")
    try:
        _require_ancestor_identities(root, path.parent, ancestors)
    except PosterError as exc:
        raise CleanupError("cleanup target ancestor identity changed") from exc
    try:
        final = path.lstat()
    except OSError as exc:
        raise CleanupError("cleanup target changed during binding") from exc
    if _node_identity(final) != _node_identity(target_stat):
        raise CleanupError("cleanup target changed during binding")
    content_digest = hashlib.sha256(
        _compact_json([asdict(source) for source in sources]).encode()
    ).hexdigest()
    target = CleanupTarget(
        relative_path=relative_path,
        quarantine_slot="",
        kind=cast(Literal["directory", "file"], expected_kind),
        device=target_stat.st_dev,
        inode=target_stat.st_ino,
        node_size_bytes=target_stat.st_size,
        modified_ns=target_stat.st_mtime_ns,
        link_count=target_stat.st_nlink,
        file_count=len(sources),
        total_bytes=sum(source.size_bytes for source in sources),
        content_digest=content_digest,
        directories=tuple(directories),
        sources=tuple(sources),
    )
    _verify_target_bindings(root, target, entries)
    return target


def _source_binding(
    root: Path,
    path: Path,
    expected_entries: Mapping[str, InventoryEntry],
) -> SourceBinding:
    relative = path.relative_to(root).as_posix()
    expected = expected_entries.get(relative)
    if expected is None:
        raise CleanupError("cleanup target contains an uninventoried source")
    _assert_no_reparse_path(root, path)
    try:
        before = path.lstat()
        descriptor = _open_protected_archive_descriptor(path)
    except (ArchiveError, OSError) as exc:
        raise CleanupError("cleanup target source is unreadable") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or not stat.S_ISREG(opened.st_mode)
            or _is_reparse(before)
            or _is_reparse(opened)
            or before.st_nlink != 1
            or opened.st_nlink != 1
            or _node_identity(before) != _node_identity(opened)
        ):
            raise CleanupError("cleanup target source is unsafe or has a hard link")
        try:
            _require_windows_canonical_relative_path(root, path, descriptor, "cleanup target")
        except ArchiveError as exc:
            raise CleanupError("cleanup target source uses an unsafe alias") from exc
        content = _read_descriptor(descriptor)
        final_handle = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    try:
        named = path.lstat()
    except OSError as exc:
        raise CleanupError("cleanup target source changed during binding") from exc
    if (
        final_handle.st_nlink != 1
        or named.st_nlink != 1
        or _node_identity(before) != _node_identity(final_handle)
        or _node_identity(before) != _node_identity(named)
    ):
        raise CleanupError("cleanup target source changed during binding")
    digest = hashlib.sha256(content).hexdigest()
    if len(content) != expected.size_bytes or digest != expected.sha256:
        raise CleanupError("cleanup target source changed from inventory")
    return SourceBinding(
        relative_path=relative,
        device=before.st_dev,
        inode=before.st_ino,
        size_bytes=before.st_size,
        modified_ns=before.st_mtime_ns,
        link_count=before.st_nlink,
        sha256=digest,
    )


def _revalidate_target(
    root: Path, target: CleanupTarget, entries: Sequence[InventoryEntry]
) -> None:
    try:
        current = _capture_target(root, target.relative_path, entries)
    except CleanupError:
        raise
    except OSError as exc:
        raise CleanupError("cleanup target is unreadable during reacquisition") from exc
    if replace(current, quarantine_slot=target.quarantine_slot) != target:
        raise CleanupError("cleanup target source changed after plan binding")


def _verify_target_bindings(
    root: Path, target: CleanupTarget, entries: Sequence[InventoryEntry]
) -> None:
    """Recheck the complete bound tree immediately before a quarantine move."""
    path = root / PurePosixPath(target.relative_path)
    _assert_no_reparse_path(root, path)
    try:
        target_stat = path.lstat()
    except OSError as exc:
        raise CleanupError("cleanup target changed after binding") from exc
    if _node_identity(target_stat) != (
        target.device,
        target.inode,
        target.node_size_bytes,
        target.modified_ns,
        target.link_count,
    ):
        raise CleanupError("cleanup target changed after binding")
    expected_entries = {
        entry.relative_path: entry
        for entry in entries
        if entry.relative_path == target.relative_path
        or entry.relative_path.startswith(target.relative_path.rstrip("/") + "/")
    }
    observed_directories: dict[str, DirectoryBinding] = {}
    observed_sources: list[SourceBinding] = []
    if target.kind == "directory":
        pending = [path]
        while pending:
            directory = pending.pop()
            try:
                directory_stat = directory.lstat()
            except OSError as exc:
                raise CleanupError("cleanup target directory changed after binding") from exc
            if not stat.S_ISDIR(directory_stat.st_mode) or _is_reparse(directory_stat):
                raise CleanupError("cleanup target directory changed after binding")
            binding = _directory_binding(root, directory, directory_stat)
            observed_directories[binding.relative_path] = binding
            try:
                with os.scandir(directory) as iterator:
                    children = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise CleanupError("cleanup target directory is unreadable") from exc
            for child in children:
                child_path = Path(child.path)
                try:
                    child_stat = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise CleanupError("cleanup target entry is unreadable") from exc
                if _is_reparse(child_stat):
                    raise CleanupError("cleanup target violates no-follow containment")
                if stat.S_ISDIR(child_stat.st_mode):
                    pending.append(child_path)
                elif stat.S_ISREG(child_stat.st_mode):
                    observed_sources.append(
                        _source_binding(root, child_path, expected_entries)
                    )
                else:
                    raise CleanupError("cleanup target contains a special file")
    else:
        observed_sources.append(_source_binding(root, path, expected_entries))
    observed_sources.sort(key=lambda item: item.relative_path)
    expected_directories = {item.relative_path: item for item in target.directories}
    if observed_directories != expected_directories:
        raise CleanupError("cleanup target directory bindings changed")
    if tuple(observed_sources) != target.sources:
        raise CleanupError("cleanup target source bindings changed")
    if {item.relative_path for item in observed_sources} != set(expected_entries):
        raise CleanupError("cleanup target differs from inventory")
    content_digest = hashlib.sha256(
        _compact_json([asdict(source) for source in observed_sources]).encode()
    ).hexdigest()
    if (
        len(observed_sources) != target.file_count
        or sum(source.size_bytes for source in observed_sources) != target.total_bytes
        or content_digest != target.content_digest
    ):
        raise CleanupError("cleanup target content proof changed")
    _recheck_all_target_bindings(
        root,
        target,
        expected_entries,
        expected_directories=set(expected_directories),
        expected_sources={source.relative_path for source in target.sources},
    )


@contextmanager
def _hold_quarantine_acceptance_tree(
    slot_root: Path,
    target: CleanupTarget,
    entries: Sequence[InventoryEntry],
) -> Iterator[None]:
    """Hold identity-bound slot descriptors through provisional acceptance."""
    descriptors: list[
        tuple[Path, int, DirectoryBinding | SourceBinding]
    ] = []
    try:
        for directory_binding in target.directories:
            path = slot_root / PurePosixPath(directory_binding.relative_path)
            descriptor = _open_quarantine_acceptance_descriptor(
                path, directory=True
            )
            descriptors.append((path, descriptor, directory_binding))
        for source_binding in target.sources:
            path = slot_root / PurePosixPath(source_binding.relative_path)
            descriptor = _open_quarantine_acceptance_descriptor(
                path, directory=False
            )
            descriptors.append((path, descriptor, source_binding))
        for path, descriptor, entry_binding in descriptors:
            _verify_quarantine_acceptance_descriptor(
                slot_root,
                path,
                descriptor,
                entry_binding,
            )
        _verify_target_bindings(slot_root, target, entries)
        yield
        for path, descriptor, entry_binding in descriptors:
            _verify_quarantine_acceptance_descriptor(
                slot_root,
                path,
                descriptor,
                entry_binding,
            )
        _verify_target_bindings(slot_root, target, entries)
    except CleanupError:
        raise
    except OSError as exc:
        raise CleanupError("cannot hold quarantine acceptance proof") from exc
    finally:
        for _, descriptor, _ in reversed(descriptors):
            os.close(descriptor)


def _verify_quarantine_acceptance_descriptor(
    slot_root: Path,
    path: Path,
    descriptor: int,
    binding: DirectoryBinding | SourceBinding,
) -> None:
    opened = os.fstat(descriptor)
    try:
        _require_windows_canonical_relative_path(
            slot_root,
            path,
            descriptor,
            "cleanup quarantine acceptance",
        )
    except ArchiveError as exc:
        raise CleanupError("quarantine acceptance path changed") from exc
    if isinstance(binding, DirectoryBinding):
        if (
            not stat.S_ISDIR(opened.st_mode)
            or _is_reparse(opened)
            or _directory_binding(slot_root, path, opened) != binding
        ):
            raise CleanupError("quarantine acceptance directory changed")
        return
    if (
        not stat.S_ISREG(opened.st_mode)
        or _is_reparse(opened)
        or _node_identity(opened)
        != (
            binding.device,
            binding.inode,
            binding.size_bytes,
            binding.modified_ns,
            binding.link_count,
        )
    ):
        raise CleanupError("quarantine acceptance source changed")
    content = _read_descriptor(descriptor)
    final = os.fstat(descriptor)
    if (
        _node_identity(final) != _node_identity(opened)
        or len(content) != binding.size_bytes
        or hashlib.sha256(content).hexdigest() != binding.sha256
    ):
        raise CleanupError("quarantine acceptance source changed")


def _require_source_namespace_absent(source: Path) -> None:
    try:
        source.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise CleanupError("cannot inspect source namespace") from exc
    raise CleanupError("source namespace exists")


def _verify_quarantine_acceptance_state(
    plan: CleanupPlan,
    slot_root: Path,
    source: Path,
    target: CleanupTarget,
    entries: Sequence[InventoryEntry],
    quarantine_root_identity: tuple[int, int],
) -> None:
    """Re-prove one stable record; directory descriptors never block child adds."""
    _require_external_quarantine_binding(
        plan,
        root_created=True,
        expected_root_identity=quarantine_root_identity,
    )
    _require_source_namespace_absent(source)
    _revalidate_target(slot_root, target, entries)
    _verify_target_bindings(slot_root, target, entries)
    _require_source_namespace_absent(source)
    _require_external_quarantine_binding(
        plan,
        root_created=True,
        expected_root_identity=quarantine_root_identity,
    )


def _recheck_all_target_bindings(
    root: Path,
    target: CleanupTarget,
    expected_entries: Mapping[str, InventoryEntry],
    *,
    expected_directories: set[str],
    expected_sources: set[str],
) -> None:
    """Second full pass catches changes made while the first verification was running."""
    path = root / PurePosixPath(target.relative_path)
    observed_directories: set[str] = set()
    observed_sources: set[str] = set()
    directory_bindings = {item.relative_path: item for item in target.directories}
    source_bindings = {item.relative_path: item for item in target.sources}
    if target.kind == "directory":
        pending = [path]
        while pending:
            directory = pending.pop()
            try:
                directory_stat = directory.lstat()
            except OSError as exc:
                raise CleanupError("cleanup target directory changed after verification") from exc
            binding = _directory_binding(root, directory, directory_stat)
            expected_binding = directory_bindings.get(binding.relative_path)
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or _is_reparse(directory_stat)
                or binding != expected_binding
            ):
                raise CleanupError("cleanup target directory bindings changed")
            observed_directories.add(binding.relative_path)
            try:
                with os.scandir(directory) as iterator:
                    children = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise CleanupError("cleanup target directory is unreadable") from exc
            for child in children:
                child_path = Path(child.path)
                try:
                    child_stat = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise CleanupError("cleanup target entry is unreadable") from exc
                if _is_reparse(child_stat):
                    raise CleanupError("cleanup target violates no-follow containment")
                if stat.S_ISDIR(child_stat.st_mode):
                    pending.append(child_path)
                elif stat.S_ISREG(child_stat.st_mode):
                    relative = child_path.relative_to(root).as_posix()
                    expected_source = source_bindings.get(relative)
                    if expected_source is None or _source_binding(
                        root, child_path, expected_entries
                    ) != expected_source:
                        raise CleanupError("cleanup target source bindings changed")
                    observed_sources.add(relative)
                else:
                    raise CleanupError("cleanup target contains a special file")
    else:
        expected_source = target.sources[0] if len(target.sources) == 1 else None
        if expected_source is None or _source_binding(
            root, path, expected_entries
        ) != expected_source:
            raise CleanupError("cleanup target source bindings changed")
        observed_sources.add(target.relative_path)
    if observed_directories != expected_directories or observed_sources != expected_sources:
        raise CleanupError("cleanup target differs from inventory")
    try:
        final = path.lstat()
    except OSError as exc:
        raise CleanupError("cleanup target changed after verification") from exc
    if _node_identity(final) != (
        target.device,
        target.inode,
        target.node_size_bytes,
        target.modified_ns,
        target.link_count,
    ):
        raise CleanupError("cleanup target changed after verification")


def _directory_binding(root: Path, path: Path, value: os.stat_result) -> DirectoryBinding:
    return DirectoryBinding(
        relative_path=path.relative_to(root).as_posix(),
        device=value.st_dev,
        inode=value.st_ino,
        modified_ns=value.st_mtime_ns,
    )


def _node_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_nlink,
    )


def _plan_digest(plan: CleanupPlan) -> str:
    payload = asdict(plan)
    payload.pop("plan_sha256", None)
    return hashlib.sha256(_compact_json(payload).encode()).hexdigest()


def _evidence_binding(root: Path, path: Path, digest: str) -> EvidenceBinding:
    return EvidenceBinding(relative_path=path.relative_to(root).as_posix(), sha256=digest)


def _workspace_root(path: Path) -> Path:
    try:
        root_stat = path.lstat()
        root = path.resolve(strict=True)
    except OSError as exc:
        raise CleanupError("workspace root is missing") from exc
    if not stat.S_ISDIR(root_stat.st_mode) or _is_reparse(root_stat):
        raise CleanupError("workspace root must be a no-follow directory")
    return root


def _validate_external_quarantine_root(
    workspace_root: Path,
    supplied: Path,
    *,
    require_absent: bool | None,
) -> tuple[Path, tuple[ExternalDirectoryBinding, ...]]:
    if (
        not supplied.is_absolute()
        or supplied.name in {"", ".", ".."}
        or ".." in supplied.parts
    ):
        raise CleanupError("cleanup quarantine root must be an exact absolute path")
    lexical = Path(os.path.abspath(supplied))
    try:
        parent = lexical.parent.resolve(strict=True)
        parent_stat = parent.lstat()
    except OSError as exc:
        raise CleanupError("cleanup quarantine parent must be an existing directory") from exc
    if os.path.normcase(str(parent)) != os.path.normcase(str(lexical.parent)):
        raise CleanupError("cleanup quarantine root uses an unsafe alias")
    if not stat.S_ISDIR(parent_stat.st_mode) or _is_reparse(parent_stat):
        raise CleanupError("cleanup quarantine parent is unsafe")
    candidate = parent / lexical.name
    if candidate == workspace_root or candidate.is_relative_to(workspace_root):
        raise CleanupError("cleanup quarantine root must be outside workspace")
    if not _same_volume(workspace_root, parent):
        raise CleanupError("cleanup quarantine root must be on the workspace volume")
    bindings = _capture_external_directory_bindings(parent)
    try:
        leaf = candidate.lstat()
    except FileNotFoundError:
        if require_absent is False:
            raise CleanupError("cleanup quarantine root is missing") from None
    except OSError as exc:
        raise CleanupError("cleanup quarantine root cannot be inspected") from exc
    else:
        if require_absent is True:
            raise CleanupError("cleanup quarantine root already exists")
        if require_absent is None:
            return candidate, bindings
        if not stat.S_ISDIR(leaf.st_mode) or _is_reparse(leaf):
            raise CleanupError("cleanup quarantine root is unsafe")
        if leaf.st_dev != workspace_root.lstat().st_dev:
            raise CleanupError("cleanup quarantine root must be on the workspace volume")
    return candidate, bindings


def _same_volume(left: Path, right: Path) -> bool:
    return left.lstat().st_dev == right.lstat().st_dev


def _capture_external_directory_bindings(
    parent: Path,
) -> tuple[ExternalDirectoryBinding, ...]:
    anchor = Path(parent.anchor)
    try:
        relative = parent.relative_to(anchor)
    except ValueError as exc:
        raise CleanupError("cleanup quarantine parent is unsafe") from exc
    paths = [anchor]
    current = anchor
    for part in relative.parts:
        current = current / part
        paths.append(current)
    bindings: list[ExternalDirectoryBinding] = []
    for path in paths:
        try:
            value = path.lstat()
        except OSError as exc:
            raise CleanupError("cleanup quarantine ancestor is unreadable") from exc
        if not stat.S_ISDIR(value.st_mode) or _is_reparse(value):
            raise CleanupError("cleanup quarantine ancestor is unsafe")
        bindings.append(
            ExternalDirectoryBinding(
                path=str(path.resolve(strict=True)),
                device=value.st_dev,
                inode=value.st_ino,
            )
        )
    return tuple(bindings)


def _validate_source_roots(root: Path, source_roots: Sequence[Path]) -> tuple[Path, ...]:
    result = _configured_source_root_paths(root, source_roots)
    for lexical in result:
        _assert_no_reparse_path(root, lexical)
        try:
            value = lexical.lstat()
        except OSError as exc:
            raise CleanupError("configured cleanup source root is missing") from exc
        if not stat.S_ISDIR(value.st_mode) or _is_reparse(value):
            raise CleanupError("configured cleanup source root is unsafe")
    return result


def _capture_source_root_identities(
    root: Path,
    source_roots: Sequence[Path],
) -> tuple[ExternalDirectoryBinding, ...]:
    configured = _validate_source_roots(root, source_roots)
    identities: list[ExternalDirectoryBinding] = []
    for path in configured:
        value = path.lstat()
        identities.append(
            ExternalDirectoryBinding(
                path=str(path),
                device=value.st_dev,
                inode=value.st_ino,
            )
        )
    return tuple(identities)


def _configured_source_root_paths(
    root: Path,
    source_roots: Sequence[Path],
) -> tuple[Path, ...]:
    if len(source_roots) != len(_SOURCE_ROOTS):
        raise CleanupError("configured cleanup source roots are invalid")
    result: list[Path] = []
    for expected, supplied in zip(_SOURCE_ROOTS, source_roots, strict=True):
        lexical = Path(os.path.abspath(supplied if supplied.is_absolute() else root / supplied))
        if lexical != root / expected:
            raise CleanupError("configured cleanup source roots are invalid")
        result.append(lexical)
    return tuple(result)


def _validate_recovery_source_roots(
    root: Path,
    source_roots: Sequence[Path],
    *,
    active_target: str,
    expected_identities: Sequence[ExternalDirectoryBinding],
) -> tuple[Path, ...]:
    configured = _configured_source_root_paths(root, source_roots)
    _require_recovery_source_root_identity_paths(
        configured,
        expected_identities,
    )
    active = PurePosixPath(active_target)
    active_root = active.parts[0] if active.parts else ""
    missing_active_root_is_valid = active.as_posix() == active_root
    for expected, path, identity in zip(
        _SOURCE_ROOTS,
        configured,
        expected_identities,
        strict=True,
    ):
        try:
            value = path.lstat()
        except FileNotFoundError:
            if missing_active_root_is_valid and expected == active_root:
                continue
            raise CleanupError(
                "cleanup recovery non-target source root is missing"
            ) from None
        except OSError as exc:
            raise CleanupError(
                "cleanup recovery source root is unreadable"
            ) from exc
        _assert_no_reparse_path(root, path)
        if not stat.S_ISDIR(value.st_mode) or _is_reparse(value):
            raise CleanupError("cleanup recovery source root is unsafe")
        if (value.st_dev, value.st_ino) != (identity.device, identity.inode):
            raise CleanupError("cleanup recovery source root identity changed")
    return configured


def _validate_terminal_recovery_source_roots(
    root: Path,
    source_roots: Sequence[Path],
    *,
    accepted_targets: Sequence[str],
    expected_identities: Sequence[ExternalDirectoryBinding],
) -> tuple[Path, ...]:
    configured = _configured_source_root_paths(root, source_roots)
    _require_recovery_source_root_identity_paths(
        configured,
        expected_identities,
    )
    accepted_root_targets = {
        accepted_path.parts[0]
        for value in accepted_targets
        if (accepted_path := PurePosixPath(value)).parts
        and len(accepted_path.parts) == 1
        and accepted_path.parts[0] in _SOURCE_ROOTS
    }
    for expected, path, identity in zip(
        _SOURCE_ROOTS,
        configured,
        expected_identities,
        strict=True,
    ):
        try:
            value = path.lstat()
        except FileNotFoundError:
            if expected in accepted_root_targets:
                continue
            raise CleanupError(
                "cleanup recovery non-target source root is missing"
            ) from None
        except OSError as exc:
            raise CleanupError(
                "cleanup recovery source root is unreadable"
            ) from exc
        _assert_no_reparse_path(root, path)
        if not stat.S_ISDIR(value.st_mode) or _is_reparse(value):
            raise CleanupError("cleanup recovery source root is unsafe")
        if (value.st_dev, value.st_ino) != (identity.device, identity.inode):
            raise CleanupError("cleanup recovery source root identity changed")
    return configured


def _require_recovery_source_root_identity_paths(
    configured: Sequence[Path],
    expected_identities: Sequence[ExternalDirectoryBinding],
) -> None:
    if len(configured) != len(expected_identities) or any(
        os.path.normcase(str(path)) != os.path.normcase(identity.path)
        for path, identity in zip(configured, expected_identities, strict=True)
    ):
        raise CleanupError("cleanup recovery source root evidence is invalid")


def _validate_recovery_quarantine_root(
    workspace_root: Path,
    quarantine_root: Path,
    *,
    require_present: bool,
) -> Path:
    if require_present:
        validated, _ = _validate_external_quarantine_root(
            workspace_root,
            quarantine_root,
            require_absent=False,
        )
        return validated
    try:
        quarantine_root.lstat()
    except FileNotFoundError:
        validated, _ = _validate_external_quarantine_root(
            workspace_root,
            quarantine_root,
            require_absent=True,
        )
    except OSError as exc:
        raise CleanupError(
            "cleanup recovery quarantine root cannot be inspected"
        ) from exc
    else:
        validated, _ = _validate_external_quarantine_root(
            workspace_root,
            quarantine_root,
            require_absent=False,
        )
    return validated


def _artifact_input(
    root: Path,
    path: Path,
    protected_roots: Sequence[Path],
    label: str,
) -> Path:
    candidate = path if path.is_absolute() else root / path
    lexical = Path(os.path.abspath(candidate))
    if lexical == root or not lexical.is_relative_to(root):
        raise CleanupError(f"{label} is outside workspace")
    protected = tuple(Path(os.path.abspath(item)) for item in protected_roots)
    if any(lexical.is_relative_to(item) for item in protected):
        raise CleanupError(f"{label} is under a protected source root")
    return lexical


def _exact_artifact_input(
    root: Path,
    path: Path,
    expected: Path,
    protected_roots: Sequence[Path],
    label: str,
) -> Path:
    candidate = path if path.is_absolute() else root / path
    lexical = Path(os.path.abspath(candidate))
    if os.path.normcase(str(lexical)) != os.path.normcase(str(root / expected)):
        kind = "plan" if expected == _PLAN_OUTPUT else "report"
        raise CleanupError(f"{label} must use the exact v1.2 {kind} path")
    return _artifact_input(root, lexical, protected_roots, label)


def _read_bound_artifact(root: Path, path: Path, label: str) -> bytes:
    try:
        with _hold_archive_file(root, path, label) as held:
            content = _read_descriptor(held.descriptor)
            _verify_held_archive_file(held)
        return content
    except ArchiveError as exc:
        raise CleanupError(f"{label} is unsafe or unreadable") from exc


def _write_create_only_json_artifact(
    value: object,
    output: Path,
    *,
    repo_root: Path,
    protected_roots: Sequence[Path],
) -> None:
    root = _workspace_root(repo_root)
    protected = _validate_source_roots(root, protected_roots)
    destination = _artifact_input(root, output, protected, "cleanup artifact output")
    try:
        parent = _safe_directory(root, destination.parent.relative_to(root))
    except PosterError as exc:
        raise CleanupError("cleanup artifact output parent is unsafe") from exc
    destination = parent / destination.name
    payload = (_compact_json(value) + "\n").encode()
    with _locked_output_ancestors(root, parent) as guard:
        try:
            _require_ancestor_identities(root, parent, guard.identities)
            descriptor = _open_create_only_descriptor(destination)
        except FileExistsError as exc:
            raise CleanupError("cleanup artifact already exists") from exc
        except (OSError, PosterError) as exc:
            raise CleanupError("cannot create cleanup artifact") from exc
        try:
            _verify_created_descriptor(root, destination, descriptor)
            _write_all(descriptor, payload)
            os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            if _read_descriptor(descriptor) != payload:
                raise CleanupError("cannot publish cleanup artifact")
            _require_ancestor_identities(root, parent, guard.identities)
            _verify_created_descriptor(root, destination, descriptor)
        except (OSError, PosterError) as exc:
            raise CleanupError("cannot publish cleanup artifact") from exc
        finally:
            os.close(descriptor)


def _require_exact_output(output: Path, expected: Path, kind: str) -> None:
    if output.is_absolute() or output.as_posix() != expected.as_posix():
        raise CleanupError(f"cleanup output must use the exact v1.2 {kind} path")


@contextmanager
def _reserve_cleanup_report(
    root: Path,
    output: Path,
    *,
    protected_roots: Sequence[Path],
    initial: CleanupReport,
) -> Iterator[_ReportReservation]:
    _require_exact_output(output, _REPORT_OUTPUT, "report")
    protected = _validate_source_roots(root, protected_roots)
    destination = _artifact_input(root, output, protected, "cleanup report")
    try:
        parent = _safe_directory(root, destination.parent.relative_to(root))
    except PosterError as exc:
        raise CleanupError("cleanup report destination is unsafe") from exc
    destination = parent / destination.name
    descriptor: int | None = None
    with _locked_output_ancestors(root, parent) as guard:
        try:
            _require_ancestor_identities(root, parent, guard.identities)
            descriptor = _open_create_only_descriptor(destination)
        except FileExistsError as exc:
            raise CleanupError("cleanup report already exists") from exc
        except (OSError, PosterError) as exc:
            raise CleanupError("cannot reserve cleanup report") from exc
        try:
            _verify_created_descriptor(root, destination, descriptor)
            opened = os.fstat(descriptor)
            reservation = _ReportReservation(
                root=root,
                path=destination,
                descriptor=descriptor,
                binding=(opened.st_dev, opened.st_ino),
                ancestors=guard.identities,
                committed_size=0,
            )
            reservation.publish(initial)
            yield reservation
        finally:
            if descriptor is not None:
                os.close(descriptor)


@contextmanager
def _reserve_external_quarantine(
    workspace_root: Path, plan: CleanupPlan
) -> Iterator[tuple[Path, tuple[int, int]]]:
    """Create the caller-bound external quarantine root exactly once."""
    destination, bindings = _validate_external_quarantine_root(
        workspace_root, Path(plan.quarantine_root), require_absent=True
    )
    if bindings != plan.quarantine_ancestors:
        raise CleanupError("cleanup quarantine ancestor identity changed")
    parent = destination.parent
    with _locked_output_ancestors(parent, parent) as guard:
        try:
            _require_external_quarantine_binding(plan)
            destination.mkdir()
            value = destination.lstat()
            if (
                not stat.S_ISDIR(value.st_mode)
                or _is_reparse(value)
                or value.st_dev != workspace_root.lstat().st_dev
            ):
                raise CleanupError("cleanup quarantine root is unsafe")
            root_identity = (value.st_dev, value.st_ino)
            _require_external_quarantine_binding(
                plan,
                root_created=True,
                expected_root_identity=root_identity,
            )
            yield destination, root_identity
            _require_ancestor_identities(parent, parent, guard.identities)
            _require_external_quarantine_binding(
                plan,
                root_created=True,
                expected_root_identity=root_identity,
            )
        except FileExistsError as exc:
            raise CleanupError("cleanup quarantine root already exists") from exc
        except PosterError as exc:
            raise CleanupError("cleanup quarantine parent identity changed") from exc
        except OSError as exc:
            raise CleanupError("cannot reserve cleanup quarantine root") from exc


def _require_external_quarantine_binding(
    plan: CleanupPlan,
    *,
    root_created: bool = False,
    expected_root_identity: tuple[int, int] | None = None,
) -> Path:
    root = Path(plan.workspace_root)
    destination, bindings = _validate_external_quarantine_root(
        root,
        Path(plan.quarantine_root),
        require_absent=not root_created,
    )
    if bindings != plan.quarantine_ancestors:
        raise CleanupError("cleanup quarantine ancestor identity changed")
    if root_created:
        if expected_root_identity is None:
            raise CleanupError("cleanup quarantine root identity is missing")
        try:
            value = destination.lstat()
        except OSError as exc:
            raise CleanupError("cleanup quarantine root identity changed") from exc
        if (value.st_dev, value.st_ino) != expected_root_identity:
            raise CleanupError("cleanup quarantine root identity changed")
    return destination


def _prepare_quarantine_slot(
    quarantine: Path,
    target: CleanupTarget,
) -> tuple[Path, Path]:
    slot = PurePosixPath(target.quarantine_slot)
    logical = PurePosixPath(target.relative_path)
    if (
        slot.is_absolute()
        or ".." in slot.parts
        or len(slot.parts) < 2
        or PurePosixPath(*slot.parts[1:]) != logical
    ):
        raise CleanupError("cleanup quarantine slot binding is unsafe")
    slot_root = quarantine / slot.parts[0]
    current = slot_root
    try:
        current.mkdir()
        for part in logical.parent.parts:
            current = current / part
            current.mkdir()
        _assert_no_reparse_path(quarantine, current)
        destination = current / logical.name
        try:
            destination.lstat()
        except FileNotFoundError:
            return slot_root, destination
        raise CleanupError("cleanup quarantine target already exists")
    except CleanupError:
        _remove_empty_quarantine_slot(quarantine, current / logical.name)
        raise
    except OSError as exc:
        _remove_empty_quarantine_slot(quarantine, current / logical.name)
        raise CleanupError("cannot prepare cleanup quarantine slot") from exc


def _detach_target_to_quarantine(
    source: Path, destination: Path, target: CleanupTarget
) -> None:
    try:
        _atomic_rename_no_replace(source, destination)
        moved = destination.lstat()
    except OSError as exc:
        raise CleanupError("cannot detach cleanup target into quarantine") from exc
    if _node_identity(moved) != (
        target.device,
        target.inode,
        target.node_size_bytes,
        target.modified_ns,
        target.link_count,
    ):
        raise CleanupError("quarantined cleanup target identity changed")
    if not _path_is_missing(source):
        raise CleanupError("cleanup target was not atomically detached")


def _atomic_rename_no_replace(source: Path, destination: Path) -> None:
    """Rename atomically while failing if the exact destination is occupied."""
    if os.name == "nt":
        os.rename(source, destination)
        return

    import ctypes
    import errno
    import sys

    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function_name = "renameatx_np"
        no_replace_flag = 0x00000004
        at_cwd = -2
    else:
        function_name = "renameat2"
        no_replace_flag = 1
        at_cwd = -100
    try:
        rename_no_replace = getattr(library, function_name)
    except AttributeError as exc:
        raise OSError(
            errno.ENOTSUP,
            "atomic no-replace rename is unavailable",
            str(source),
            str(destination),
        ) from exc
    rename_no_replace.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename_no_replace.restype = ctypes.c_int
    result = rename_no_replace(
        at_cwd,
        os.fsencode(source),
        at_cwd,
        os.fsencode(destination),
        no_replace_flag,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(source), str(destination))


def _open_quarantine_acceptance_descriptor(
    path: Path,
    *,
    directory: bool,
) -> int:
    if os.name != "nt":
        return os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    import ctypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    desired_access = (0x1 if directory else 0x80000000) | 0x80
    flags = 0x00200000 | (0x02000000 if directory else 0)
    handle = create_file(
        str(path),
        desired_access,
        0x1,
        None,
        3,
        flags,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid:
        raise OSError(
            ctypes.get_last_error(),
            "cannot open quarantine acceptance handle",
            str(path),
        )
    try:
        return msvcrt.open_osfhandle(int(handle), os.O_BINARY | os.O_RDONLY)
    except OSError:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise


def _path_is_missing(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise CleanupError("cleanup path cannot be inspected") from exc
    return False


def _remove_empty_quarantine_slot(quarantine: Path, target_path: Path) -> None:
    current = target_path.parent
    while current != quarantine and current.is_relative_to(quarantine):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent






def _open_create_only_descriptor(path: Path) -> int:
    if os.name != "nt":
        return os.open(
            path,
            os.O_CREAT
            | os.O_EXCL
            | os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    import ctypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        str(path),
        0x80000000 | 0x40000000 | 0x80,
        0x1,
        None,
        1,
        0x00200000,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid:
        error = ctypes.get_last_error()
        if error in {80, 183}:
            raise FileExistsError(error, "cleanup artifact already exists", str(path))
        raise OSError(error, "cannot create cleanup artifact", str(path))
    try:
        return msvcrt.open_osfhandle(int(handle), os.O_BINARY | os.O_RDWR)
    except OSError:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise


def _verify_created_descriptor(root: Path, path: Path, descriptor: int) -> None:
    opened = os.fstat(descriptor)
    named = path.lstat()
    if (
        not stat.S_ISREG(opened.st_mode)
        or not stat.S_ISREG(named.st_mode)
        or _is_reparse(opened)
        or _is_reparse(named)
        or opened.st_nlink != 1
        or named.st_nlink != 1
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise CleanupError("cleanup artifact destination is unsafe")
    try:
        _require_windows_canonical_relative_path(root, path, descriptor, "cleanup artifact")
    except ArchiveError as exc:
        raise CleanupError("cleanup artifact output uses an unsafe alias") from exc


def _write_all(descriptor: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short cleanup artifact write")
        view = view[written:]


def _assert_no_reparse_path(root: Path, target: Path) -> None:
    lexical = Path(os.path.abspath(target))
    if lexical == root or not lexical.is_relative_to(root):
        raise CleanupError("cleanup path is outside workspace")
    current = root
    for part in lexical.relative_to(root).parts:
        current = current / part
        try:
            value = current.lstat()
        except OSError as exc:
            raise CleanupError("cleanup path is missing") from exc
        if _is_reparse(value):
            raise CleanupError("cleanup path violates no-follow containment")


def _is_below_source_root(relative_path: str) -> bool:
    path = PurePosixPath(relative_path)
    return bool(path.parts) and path.parts[0] in _SOURCE_ROOTS and path.as_posix() == relative_path


def _json_object(content: bytes, label: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise CleanupError(f"{label} contains duplicate JSON keys")
            result[key] = value
        return result

    try:
        value = json.loads(content.decode("utf-8"), object_pairs_hook=reject_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CleanupError(f"{label} is invalid JSON") from exc
    if not isinstance(value, dict):
        raise CleanupError(f"{label} must be a JSON object")
    return value


def _require_keys(value: Mapping[str, Any], expected: set[str], label: str) -> None:
    if set(value) != expected:
        raise CleanupError(f"{label} is invalid")


def _strict_string(value: Mapping[str, Any], key: str, label: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item:
        raise CleanupError(f"{label} is invalid")
    return item


def _strict_int(value: Mapping[str, Any], key: str, label: str) -> int:
    item = value.get(key)
    if type(item) is not int:
        raise CleanupError(f"{label} is invalid")
    return item


def _strict_sha(value: Mapping[str, Any], key: str, label: str) -> str:
    item = _strict_string(value, key, label)
    if _SHA256.fullmatch(item) is None:
        raise CleanupError(f"{label} is invalid")
    return item


def _parse_cleanup_plan(payload: Mapping[str, Any]) -> CleanupPlan:
    expected = {
        "schema_version",
        "verified",
        "release_version",
        "workspace_root",
        "workspace_device",
        "workspace_inode",
        "quarantine_root",
        "quarantine_ancestors",
        "source_roots",
        "inventory",
        "duplicate_proof",
        "archive_verification",
        "bucket",
        "prefix",
        "object_count",
        "total_bytes",
        "inventory_digest",
        "targets",
        "plan_sha256",
    }
    _require_keys(payload, expected, "cleanup plan schema")
    source_roots = payload.get("source_roots")
    quarantine_ancestors = payload.get("quarantine_ancestors")
    targets = payload.get("targets")
    if not isinstance(source_roots, list) or not all(isinstance(item, str) for item in source_roots):
        raise CleanupError("cleanup plan schema is invalid")
    if not isinstance(targets, list):
        raise CleanupError("cleanup plan schema is invalid")
    if not isinstance(quarantine_ancestors, list):
        raise CleanupError("cleanup plan schema is invalid")
    return CleanupPlan(
        schema_version=_strict_string(payload, "schema_version", "cleanup plan schema"),
        verified=payload.get("verified") is True,
        release_version=_strict_string(payload, "release_version", "cleanup plan schema"),
        workspace_root=_strict_string(payload, "workspace_root", "cleanup plan schema"),
        workspace_device=_strict_int(payload, "workspace_device", "cleanup plan schema"),
        workspace_inode=_strict_int(payload, "workspace_inode", "cleanup plan schema"),
        quarantine_root=_strict_string(
            payload, "quarantine_root", "cleanup plan schema"
        ),
        quarantine_ancestors=tuple(
            _parse_external_directory(item) for item in quarantine_ancestors
        ),
        source_roots=tuple(cast(list[str], source_roots)),
        inventory=_parse_evidence(payload.get("inventory")),
        duplicate_proof=_parse_evidence(payload.get("duplicate_proof")),
        archive_verification=_parse_evidence(payload.get("archive_verification")),
        bucket=_strict_string(payload, "bucket", "cleanup plan schema"),
        prefix=_strict_string(payload, "prefix", "cleanup plan schema"),
        object_count=_strict_int(payload, "object_count", "cleanup plan schema"),
        total_bytes=_strict_int(payload, "total_bytes", "cleanup plan schema"),
        inventory_digest=_strict_sha(payload, "inventory_digest", "cleanup plan schema"),
        targets=tuple(_parse_target(item) for item in targets),
        plan_sha256=_strict_sha(payload, "plan_sha256", "cleanup plan schema"),
    )


def _parse_evidence(value: object) -> EvidenceBinding:
    if not isinstance(value, dict):
        raise CleanupError("cleanup plan evidence schema is invalid")
    _require_keys(value, {"relative_path", "sha256"}, "cleanup plan evidence schema")
    return EvidenceBinding(
        relative_path=_strict_string(value, "relative_path", "cleanup plan evidence schema"),
        sha256=_strict_sha(value, "sha256", "cleanup plan evidence schema"),
    )


def _parse_external_directory(value: object) -> ExternalDirectoryBinding:
    if not isinstance(value, dict):
        raise CleanupError("cleanup quarantine ancestor schema is invalid")
    _require_keys(
        value,
        {"path", "device", "inode"},
        "cleanup quarantine ancestor schema",
    )
    return ExternalDirectoryBinding(
        path=_strict_string(value, "path", "cleanup quarantine ancestor schema"),
        device=_strict_int(value, "device", "cleanup quarantine ancestor schema"),
        inode=_strict_int(value, "inode", "cleanup quarantine ancestor schema"),
    )


def _parse_target(value: object) -> CleanupTarget:
    if not isinstance(value, dict):
        raise CleanupError("cleanup target schema is invalid")
    expected = {
        "relative_path",
        "quarantine_slot",
        "kind",
        "device",
        "inode",
        "node_size_bytes",
        "modified_ns",
        "link_count",
        "file_count",
        "total_bytes",
        "content_digest",
        "directories",
        "sources",
    }
    _require_keys(value, expected, "cleanup target schema")
    kind = value.get("kind")
    directories = value.get("directories")
    sources = value.get("sources")
    if kind not in {"directory", "file"} or not isinstance(directories, list) or not isinstance(sources, list):
        raise CleanupError("cleanup target schema is invalid")
    return CleanupTarget(
        relative_path=_strict_string(value, "relative_path", "cleanup target schema"),
        quarantine_slot=_strict_string(
            value, "quarantine_slot", "cleanup target schema"
        ),
        kind=cast(Literal["directory", "file"], kind),
        device=_strict_int(value, "device", "cleanup target schema"),
        inode=_strict_int(value, "inode", "cleanup target schema"),
        node_size_bytes=_strict_int(value, "node_size_bytes", "cleanup target schema"),
        modified_ns=_strict_int(value, "modified_ns", "cleanup target schema"),
        link_count=_strict_int(value, "link_count", "cleanup target schema"),
        file_count=_strict_int(value, "file_count", "cleanup target schema"),
        total_bytes=_strict_int(value, "total_bytes", "cleanup target schema"),
        content_digest=_strict_sha(value, "content_digest", "cleanup target schema"),
        directories=tuple(_parse_directory(item) for item in directories),
        sources=tuple(_parse_source(item) for item in sources),
    )


def _parse_directory(value: object) -> DirectoryBinding:
    if not isinstance(value, dict):
        raise CleanupError("cleanup directory binding schema is invalid")
    _require_keys(
        value,
        {"relative_path", "device", "inode", "modified_ns"},
        "cleanup directory binding schema",
    )
    return DirectoryBinding(
        relative_path=_strict_string(value, "relative_path", "cleanup directory binding schema"),
        device=_strict_int(value, "device", "cleanup directory binding schema"),
        inode=_strict_int(value, "inode", "cleanup directory binding schema"),
        modified_ns=_strict_int(value, "modified_ns", "cleanup directory binding schema"),
    )


def _parse_source(value: object) -> SourceBinding:
    if not isinstance(value, dict):
        raise CleanupError("cleanup source binding schema is invalid")
    expected = {
        "relative_path",
        "device",
        "inode",
        "size_bytes",
        "modified_ns",
        "link_count",
        "sha256",
    }
    _require_keys(value, expected, "cleanup source binding schema")
    return SourceBinding(
        relative_path=_strict_string(value, "relative_path", "cleanup source binding schema"),
        device=_strict_int(value, "device", "cleanup source binding schema"),
        inode=_strict_int(value, "inode", "cleanup source binding schema"),
        size_bytes=_strict_int(value, "size_bytes", "cleanup source binding schema"),
        modified_ns=_strict_int(value, "modified_ns", "cleanup source binding schema"),
        link_count=_strict_int(value, "link_count", "cleanup source binding schema"),
        sha256=_strict_sha(value, "sha256", "cleanup source binding schema"),
    )


def _compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
