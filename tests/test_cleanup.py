from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hk_movie_rag import cleanup, cli
from hk_movie_rag.cleanup import (
    CleanupError,
    build_cleanup_plan,
    execute_cleanup,
    load_cleanup_plan,
    validate_cleanup_plan,
    write_cleanup_plan,
)
from hk_movie_rag.release_lock import ReleaseLockError


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode()


def _inventory_line(relative_path: str, content: bytes, classification: str) -> dict[str, object]:
    return {
        "classification": classification,
        "relative_path": relative_path,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
    }


@pytest.fixture
def cleanup_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "repo"
    roots = tuple(
        root / name
        for name in (
            "FinalDelivery_2026-07-16",
            "1-1500posters",
            "posters",
            "posters1",
        )
    )
    for path in roots:
        path.mkdir(parents=True)
    files = {
        "FinalDelivery_2026-07-16/formal.csv": (b"formal", "formal_release_source"),
        "1-1500posters/a.jpg": (b"outer", "poster_candidate"),
        "1-1500posters/1-1500posters/a.jpg": (b"outer", "duplicate_candidate"),
        "posters/posters/b.jpg": (b"canonical", "poster_candidate"),
        "posters1/b.jpg": (b"canonical", "duplicate_candidate"),
        "posters/__MACOSX/._b.jpg": (b"metadata", "macos_metadata"),
        "posters/__MACOSX/deep/leaf/._x.jpg": (b"deep-metadata", "macos_metadata"),
        "posters/posters/.DS_Store": (b"finder", "macos_metadata"),
    }
    entries: list[dict[str, object]] = []
    for relative_path, (content, classification) in files.items():
        path = root / Path(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        entries.append(_inventory_line(relative_path, content, classification))
    entries.sort(key=lambda item: str(item["relative_path"]))
    evidence = root / "artifacts" / "inventory" / "v1.2"
    evidence.mkdir(parents=True)
    inventory = evidence / "source_inventory.jsonl"
    inventory.write_bytes(b"".join(_json_bytes(entry) for entry in entries))
    inventory_digest = hashlib.sha256(inventory.read_bytes()).hexdigest()
    duplicate_proof = evidence / "duplicate_proof.json"
    duplicate_proof.write_bytes(
        _json_bytes(
            {
                "pairs": [
                    {
                        "canonical_root": "1-1500posters",
                        "duplicate_root": "nested_1-1500posters",
                        "file_count": 1,
                    },
                    {
                        "canonical_root": "posters/posters",
                        "duplicate_root": "posters1",
                        "file_count": 1,
                    },
                ]
            }
        )
    )
    archive = root / "artifacts" / "archive" / "v1.2" / "verification.json"
    archive.parent.mkdir(parents=True)
    total_bytes = sum(int(entry["size_bytes"]) for entry in entries)
    bucket = "test-project-123-hk-movie-rag-source-archive"
    prefix = "source/v1.2"
    report = {
        "bucket": bucket,
        "inventory_digest": inventory_digest,
        "object_count": len(entries),
        "objects": [
            {
                "action": "verified",
                "generation": index + 1,
                "hash_verified": True,
                "object_name": f"{prefix}/files/{entry['relative_path']}",
                "sha256": entry["sha256"],
            }
            for index, entry in enumerate(entries)
        ],
        "prefix": prefix,
        "total_bytes": total_bytes,
        "verification_timestamp": "2026-07-29T07:27:16.597310+00:00",
        "verified": True,
    }
    archive.write_bytes(_json_bytes(report))
    authority = cleanup._CleanupAuthority(
        archive_report_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        bucket=bucket,
        inventory_digest=inventory_digest,
        object_count=len(entries),
        prefix=prefix,
        total_bytes=total_bytes,
        mirror_counts=(1, 1),
    )
    monkeypatch.setattr(cleanup, "_V12_AUTHORITY", authority)
    kwargs = {
        "workspace_root": root,
        "release_version": "v1.2",
        "source_roots": roots,
        "inventory_path": inventory,
        "duplicate_proof_path": duplicate_proof,
        "archive_verification_path": archive,
    }
    return SimpleNamespace(
        root=root,
        roots=roots,
        entries=entries,
        inventory=inventory,
        duplicate_proof=duplicate_proof,
        archive=archive,
        report=report,
        kwargs=kwargs,
    )


def _execute(
    plan: cleanup.CleanupPlan,
    cleanup_inputs: SimpleNamespace,
    *,
    confirmation: str = "v1.2",
) -> cleanup.CleanupReport:
    return execute_cleanup(
        plan,
        confirmation,
        repo_root=cleanup_inputs.root,
        report_output=Path("artifacts/cleanup/v1.2/report.json"),
        protected_roots=cleanup_inputs.roots,
    )


def _checkpoint_records(path: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line in path.read_bytes().splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            break
        assert isinstance(value, dict)
        records.append(value)
    return records


def _windows_dacl(path: Path, *, directory: bool) -> bytes:
    handle = cleanup._open_windows_security_handle(path, directory=directory)
    try:
        return cleanup._read_windows_dacl(handle)
    finally:
        cleanup._close_windows_raw_handle(handle)


def test_cleanup_plan_contains_only_exact_generated_allowlist(cleanup_inputs: SimpleNamespace) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)

    assert [target.relative_path for target in plan.targets] == [
        "1-1500posters/1-1500posters",
        "posters/__MACOSX",
        "posters/posters/.DS_Store",
        "posters1",
    ]
    assert all(not target.relative_path.startswith("FinalDelivery_2026-07-16") for target in plan.targets)
    assert "1-1500posters" not in {target.relative_path for target in plan.targets}
    assert "posters/posters" not in {target.relative_path for target in plan.targets}


def test_cleanup_plan_is_deterministic_while_sources_are_unchanged(
    cleanup_inputs: SimpleNamespace,
) -> None:
    first = build_cleanup_plan(**cleanup_inputs.kwargs)
    second = build_cleanup_plan(**cleanup_inputs.kwargs)

    assert first == second
    assert first.plan_sha256 == second.plan_sha256


def test_cleanup_revalidates_realistic_1631_file_nested_target(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = list(cleanup_inputs.entries)
    existing = sum(
        1
        for entry in entries
        if str(entry["relative_path"]).startswith("posters/__MACOSX/")
    )
    for index in range(1631 - existing):
        relative = f"posters/__MACOSX/scale/{index // 100:02d}/._{index:04d}.jpg"
        content = f"m{index}".encode()
        path = cleanup_inputs.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        entries.append(_inventory_line(relative, content, "macos_metadata"))
    entries.sort(key=lambda item: str(item["relative_path"]))
    cleanup_inputs.inventory.write_bytes(b"".join(_json_bytes(entry) for entry in entries))
    inventory_digest = hashlib.sha256(cleanup_inputs.inventory.read_bytes()).hexdigest()
    total_bytes = sum(int(entry["size_bytes"]) for entry in entries)
    report = dict(cleanup_inputs.report)
    report.update(
        {
            "inventory_digest": inventory_digest,
            "object_count": len(entries),
            "objects": [
                {
                    "action": "verified",
                    "generation": index + 1,
                    "hash_verified": True,
                    "object_name": f"{cleanup._V12_AUTHORITY.prefix}/files/{entry['relative_path']}",
                    "sha256": entry["sha256"],
                }
                for index, entry in enumerate(entries)
            ],
            "total_bytes": total_bytes,
        }
    )
    cleanup_inputs.archive.write_bytes(_json_bytes(report))
    monkeypatch.setattr(
        cleanup,
        "_V12_AUTHORITY",
        replace(
            cleanup._V12_AUTHORITY,
            archive_report_sha256=hashlib.sha256(cleanup_inputs.archive.read_bytes()).hexdigest(),
            inventory_digest=inventory_digest,
            object_count=len(entries),
            total_bytes=total_bytes,
        ),
    )

    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    target = next(item for item in plan.targets if item.relative_path == "posters/__MACOSX")

    assert target.file_count == 1631
    validate_cleanup_plan(plan, repo_root=cleanup_inputs.root)


def test_cleanup_refuses_unverified_archive(cleanup_inputs: SimpleNamespace) -> None:
    payload = dict(cleanup_inputs.report)
    payload["verified"] = False
    cleanup_inputs.archive.write_bytes(_json_bytes(payload))
    cleanup._V12_AUTHORITY = replace(
        cleanup._V12_AUTHORITY,
        archive_report_sha256=hashlib.sha256(cleanup_inputs.archive.read_bytes()).hexdigest(),
    )

    with pytest.raises(CleanupError, match="archive is not verified"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda report: report.update({"inventory_digest": "0" * 64}), "inventory digest"),
        (lambda report: report["objects"].pop(), "object set"),
        (lambda report: report["objects"][0].update({"generation": "1"}), "generation"),
        (lambda report: report["objects"][0].update({"action": "uploaded"}), "object schema"),
        (lambda report: report["objects"][0].update({"hash_verified": False}), "object schema"),
        (lambda report: report["objects"][0].update({"sha256": "0" * 64}), "inventory SHA"),
        (lambda report: report.update({"bucket": "wrong"}), "authority"),
        (lambda report: report.update({"prefix": "source/v1.1"}), "authority"),
        (lambda report: report.update({"object_count": 1}), "counts"),
        (lambda report: report.update({"total_bytes": 1}), "counts"),
        (lambda report: report.update({"extra": True}), "report schema"),
    ],
)
def test_cleanup_rejects_wrong_archive_report_contract(
    cleanup_inputs: SimpleNamespace,
    mutator: object,
    message: str,
) -> None:
    payload = json.loads(json.dumps(cleanup_inputs.report))
    mutator(payload)  # type: ignore[operator]
    cleanup_inputs.archive.write_bytes(_json_bytes(payload))
    cleanup._V12_AUTHORITY = replace(
        cleanup._V12_AUTHORITY,
        archive_report_sha256=hashlib.sha256(cleanup_inputs.archive.read_bytes()).hexdigest(),
    )

    with pytest.raises(CleanupError, match=message):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_rejects_archive_report_with_wrong_artifact_sha256(
    cleanup_inputs: SimpleNamespace,
) -> None:
    cleanup_inputs.archive.write_bytes(cleanup_inputs.archive.read_bytes() + b" ")

    with pytest.raises(CleanupError, match="archive verification artifact SHA-256"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_rejects_tampered_inventory(cleanup_inputs: SimpleNamespace) -> None:
    cleanup_inputs.inventory.write_bytes(cleanup_inputs.inventory.read_bytes() + b"\n")

    with pytest.raises(CleanupError, match="inventory digest"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_recomputes_duplicate_proof(cleanup_inputs: SimpleNamespace) -> None:
    cleanup_inputs.duplicate_proof.write_bytes(
        _json_bytes(
            {
                "pairs": [
                    {
                        "canonical_root": "1-1500posters",
                        "duplicate_root": "nested_1-1500posters",
                        "file_count": 1,
                    }
                ]
            }
        )
    )

    with pytest.raises(CleanupError, match="duplicate proof"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_rejects_workspace_root_or_unlisted_path(cleanup_inputs: SimpleNamespace) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    root_target = replace(plan.targets[0], relative_path=".")
    unlisted_target = replace(plan.targets[0], relative_path="FinalDelivery_2026-07-16")

    with pytest.raises(CleanupError, match="target is not allowlisted"):
        validate_cleanup_plan(
            replace(plan, targets=(root_target,), plan_sha256="ignored"),
            repo_root=cleanup_inputs.root,
        )
    with pytest.raises(CleanupError, match="target is not allowlisted"):
        validate_cleanup_plan(
            replace(plan, targets=(unlisted_target,), plan_sha256="ignored"),
            repo_root=cleanup_inputs.root,
        )


def test_cleanup_rejects_reparse_target(cleanup_inputs: SimpleNamespace) -> None:
    target = cleanup_inputs.root / "posters" / "__MACOSX"
    real = cleanup_inputs.root / "metadata-real"
    target.rename(real)
    try:
        target.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink creation is unavailable")

    with pytest.raises(CleanupError, match="no-follow"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_rejects_target_marked_as_reparse_without_platform_symlink_privilege(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = cleanup_inputs.root / "posters" / "__MACOSX"
    target_identity = (target.lstat().st_dev, target.lstat().st_ino)
    real_is_reparse = cleanup._is_reparse

    def mark_target_reparse(value: os.stat_result) -> bool:
        return (value.st_dev, value.st_ino) == target_identity or real_is_reparse(value)

    monkeypatch.setattr(cleanup, "_is_reparse", mark_target_reparse)

    with pytest.raises(CleanupError, match="no-follow"):
        build_cleanup_plan(**cleanup_inputs.kwargs)


def test_cleanup_plan_writer_rejects_protected_alias_reparse_and_hardlink_outputs(
    cleanup_inputs: SimpleNamespace,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    with pytest.raises(CleanupError, match="exact v1.2 plan path"):
        write_cleanup_plan(
            plan,
            Path("posters/plan.json"),
            repo_root=cleanup_inputs.root,
            protected_roots=cleanup_inputs.roots,
        )
    with pytest.raises(CleanupError, match="exact v1.2 plan path"):
        write_cleanup_plan(
            plan,
            Path("artifacts/../posters/plan.json"),
            repo_root=cleanup_inputs.root,
            protected_roots=cleanup_inputs.roots,
        )
    for unsafe_alias in (
        Path("artifacts/plan.json:alternate"),
        Path("ARTIFA~1/plan.json"),
        Path("CON/plan.json"),
    ):
        with pytest.raises(CleanupError, match="exact v1.2 plan path"):
            write_cleanup_plan(
                plan,
                unsafe_alias,
                repo_root=cleanup_inputs.root,
                protected_roots=cleanup_inputs.roots,
            )

    hardlink = cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "plan.json"
    hardlink.parent.mkdir(parents=True)
    original = hardlink.with_name("other.json")
    original.write_text("{}", encoding="utf-8")
    os.link(original, hardlink)
    with pytest.raises(CleanupError, match="already exists"):
        write_cleanup_plan(
            plan,
            hardlink.relative_to(cleanup_inputs.root),
            repo_root=cleanup_inputs.root,
            protected_roots=cleanup_inputs.roots,
        )

    linked_parent = cleanup_inputs.root / "linked-output"
    real_parent = cleanup_inputs.root / "real-output"
    real_parent.mkdir()
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except OSError:
        return
    with pytest.raises(CleanupError, match="exact v1.2 plan path"):
        write_cleanup_plan(
            plan,
            Path("linked-output/plan.json"),
            repo_root=cleanup_inputs.root,
            protected_roots=cleanup_inputs.roots,
        )


def test_cleanup_plan_output_is_exact_and_create_only(cleanup_inputs: SimpleNamespace) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    for output in (
        Path("README.md"),
        Path(".git/config"),
        Path("data/release/v1.2/release_manifest.json"),
        Path("artifacts/inventory/v1.2/source_inventory.jsonl"),
        Path("artifacts/archive/v1.2/verification.json"),
        Path("artifacts/cleanup/v1.2/report.json"),
    ):
        with pytest.raises(CleanupError, match="exact v1.2 plan path"):
            write_cleanup_plan(
                plan,
                output,
                repo_root=cleanup_inputs.root,
                protected_roots=cleanup_inputs.roots,
            )

    output = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        output,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    original = (cleanup_inputs.root / output).read_bytes()
    with pytest.raises(CleanupError, match="already exists"):
        write_cleanup_plan(
            plan,
            output,
            repo_root=cleanup_inputs.root,
            protected_roots=cleanup_inputs.roots,
        )
    assert (cleanup_inputs.root / output).read_bytes() == original


@pytest.mark.parametrize(
    "unsafe_output",
    [
        Path("README.md"),
        Path(".git/config"),
        Path("artifacts/cleanup/v1.2/plan.json"),
        Path("artifacts/archive/v1.2/verification.json"),
    ],
)
def test_cleanup_unsafe_report_output_causes_zero_actions(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    unsafe_output: Path,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="exact v1.2 report path"):
        execute_cleanup(
            plan,
            "v1.2",
            repo_root=cleanup_inputs.root,
            report_output=unsafe_output,
            protected_roots=cleanup_inputs.roots,
        )

    assert calls == []


def test_cleanup_existing_or_unwritable_report_causes_zero_actions(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    report = cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    report.parent.mkdir(parents=True)
    report.write_text("reviewed", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="already exists"):
        _execute(plan, cleanup_inputs)
    assert report.read_text(encoding="utf-8") == "reviewed"
    assert calls == []

    report.unlink()
    monkeypatch.setattr(
        cleanup,
        "_open_create_only_descriptor",
        lambda path: (_ for _ in ()).throw(PermissionError("unwritable")),
    )
    with pytest.raises(CleanupError, match="cannot reserve cleanup report"):
        _execute(plan, cleanup_inputs)
    assert calls == []


def test_cleanup_report_parent_guard_failure_causes_zero_actions(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    calls: list[str] = []
    original = cleanup._require_ancestor_identities

    def reject_report_parent(root: Path, parent: Path, expected: object) -> None:
        if parent == root / "artifacts" / "cleanup" / "v1.2":
            raise cleanup.PosterError("output ancestor identity changed")
        original(root, parent, expected)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_require_ancestor_identities", reject_report_parent)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="cannot reserve cleanup report"):
        _execute(plan, cleanup_inputs)

    assert calls == []


def test_cleanup_quarantine_collision_causes_zero_actions_after_prepared_checkpoint(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    quarantine = (
        cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "quarantine"
    )
    quarantine.mkdir(parents=True)
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(path))

    with pytest.raises(CleanupError, match="quarantine already exists"):
        _execute(plan, cleanup_inputs)

    assert calls == []
    report = quarantine.parent / "report.json"
    records = _checkpoint_records(report)
    assert len(records) == 1
    assert records[0]["status"] == "prepared"


def test_cleanup_requires_exact_release_confirmation(cleanup_inputs: SimpleNamespace) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)

    with pytest.raises(CleanupError, match="confirmation mismatch"):
        _execute(plan, cleanup_inputs, confirmation="v1.1")


def test_cleanup_tampered_plan_causes_no_action(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    tampered = replace(plan, release_version="v1.3")
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="plan digest"):
        _execute(tampered, cleanup_inputs, confirmation="v1.3")

    assert calls == []


def test_cleanup_plan_rejects_absolute_evidence_alias_even_with_recomputed_digest(
    cleanup_inputs: SimpleNamespace,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    aliased = replace(
        plan,
        inventory=replace(plan.inventory, relative_path=str(cleanup_inputs.inventory)),
        plan_sha256="",
    )
    aliased = replace(aliased, plan_sha256=cleanup._plan_digest(aliased))

    with pytest.raises(CleanupError, match="evidence path"):
        validate_cleanup_plan(aliased, repo_root=cleanup_inputs.root)


def test_cleanup_plan_cannot_cross_workspace_roots(
    cleanup_inputs: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    write_cleanup_plan(
        plan,
        Path("artifacts/cleanup/v1.2/plan.json"),
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    other = tmp_path / "other-worktree"
    other_roots = tuple(other / name for name in cleanup._SOURCE_ROOTS)
    for root in other_roots:
        root.mkdir(parents=True)
    copied = other / "artifacts" / "cleanup" / "v1.2" / "plan.json"
    copied.parent.mkdir(parents=True)
    copied.write_bytes(
        (cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "plan.json").read_bytes()
    )
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="workspace root mismatch"):
        load_cleanup_plan(copied, repo_root=other, protected_roots=other_roots)
    with pytest.raises(CleanupError, match="workspace root mismatch"):
        execute_cleanup(
            plan,
            "v1.2",
            repo_root=other,
            report_output=Path("artifacts/cleanup/v1.2/report.json"),
            protected_roots=other_roots,
        )

    assert calls == []


def test_cleanup_plan_binds_workspace_physical_identity(cleanup_inputs: SimpleNamespace) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    tampered = replace(plan, workspace_inode=plan.workspace_inode + 1, plan_sha256="")
    tampered = replace(tampered, plan_sha256=cleanup._plan_digest(tampered))

    with pytest.raises(CleanupError, match="workspace physical identity mismatch"):
        validate_cleanup_plan(tampered, repo_root=cleanup_inputs.root)


def test_cleanup_reacquisition_failure_causes_no_action(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    calls: list[str] = []
    original = cleanup._revalidate_target

    def fail_first(*args: object, **kwargs: object) -> None:
        raise CleanupError("target ancestor identity changed")

    monkeypatch.setattr(cleanup, "_revalidate_target", fail_first)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="ancestor identity changed"):
        _execute(plan, cleanup_inputs)

    assert calls == []
    monkeypatch.setattr(cleanup, "_revalidate_target", original)


def test_cleanup_parent_swap_is_detected_before_first_recycle_action(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original = cleanup._revalidate_target
    validation_calls = 0
    trash_calls: list[str] = []

    def swap_before_first_action(
        root: Path,
        target: cleanup.CleanupTarget,
        entries: object,
    ) -> None:
        nonlocal validation_calls
        validation_calls += 1
        if validation_calls == len(plan.targets) + 1:
            parent = root / "1-1500posters"
            parent.rename(root / "swapped-parent")
            (parent / "1-1500posters").mkdir(parents=True)
            (parent / "1-1500posters" / "a.jpg").write_bytes(b"outer")
        original(root, target, entries)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_revalidate_target", swap_before_first_action)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: trash_calls.append(str(path)))

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.failure_reason == "target validation failed"
    assert trash_calls == []


@pytest.mark.parametrize("mutation", ["add", "replace", "directory-swap"])
def test_cleanup_deep_mutation_after_scan_causes_zero_actions(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original = cleanup._verify_target_bindings
    mutated = False
    calls: list[str] = []

    def mutate_then_verify(
        root: Path,
        target: cleanup.CleanupTarget,
        entries: object,
    ) -> None:
        nonlocal mutated
        if not mutated and target.relative_path == "posters/__MACOSX":
            mutated = True
            deep = root / "posters" / "__MACOSX" / "deep"
            if mutation == "add":
                (deep / "uninventoried.txt").write_text("new", encoding="utf-8")
            elif mutation == "replace":
                source = deep / "leaf" / "._x.jpg"
                source.unlink()
                source.write_bytes(b"deep-metadata")
            else:
                leaf = deep / "leaf"
                leaf.rename(deep / "old-leaf")
                leaf.mkdir()
                (leaf / "._x.jpg").write_bytes(b"deep-metadata")
        original(root, target, entries)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_verify_target_bindings", mutate_then_verify)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(
        CleanupError,
        match="target .*changed|differs from inventory|uninventoried source",
    ):
        _execute(plan, cleanup_inputs)

    assert calls == []


def test_cleanup_deep_add_just_before_send_causes_zero_actions(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original = cleanup._verify_target_bindings
    calls_for_first_target = 0
    trash_calls: list[str] = []

    def add_before_final_verify(
        root: Path,
        target: cleanup.CleanupTarget,
        entries: object,
    ) -> None:
        nonlocal calls_for_first_target
        if target.relative_path == plan.targets[0].relative_path:
            calls_for_first_target += 1
            if calls_for_first_target == 3:
                (root / target.relative_path / "late.txt").write_text("late", encoding="utf-8")
        original(root, target, entries)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_verify_target_bindings", add_before_final_verify)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: trash_calls.append(str(path)))

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.failure_reason == "target validation failed"
    assert trash_calls == []


@pytest.mark.parametrize(
    "mutation", ["deep-add", "deep-rewrite", "deep-remove", "deep-rename"]
)
def test_cleanup_quarantines_before_recycle_when_deep_mutation_occurs_after_verifier_returns(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original = cleanup._verify_target_bindings
    calls_for_target = 0
    trash_calls: list[Path] = []
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()

    def mutate_strictly_after_verify(
        root: Path,
        target: cleanup.CleanupTarget,
        entries: object,
    ) -> None:
        nonlocal calls_for_target
        original(root, target, entries)  # type: ignore[arg-type]
        if target.relative_path != "posters/__MACOSX":
            return
        calls_for_target += 1
        if calls_for_target != 3:
            return
        deep = cleanup_inputs.root / "posters" / "__MACOSX" / "deep" / "leaf"
        if mutation == "deep-add":
            (deep / "late.txt").write_text("late", encoding="utf-8")
        elif mutation == "deep-rewrite":
            (deep / "._x.jpg").write_bytes(b"rewritten-after-final-verify")
        elif mutation == "deep-remove":
            (deep / "._x.jpg").unlink()
        else:
            (deep / "._x.jpg").rename(deep / "renamed-after-final-verify.jpg")

    def sender(path: str) -> None:
        candidate = Path(path)
        trash_calls.append(candidate)
        candidate.rename(trash / f"moved-{len(trash_calls)}")

    monkeypatch.setattr(cleanup, "_verify_target_bindings", mutate_strictly_after_verify)
    monkeypatch.setattr(cleanup, "_send_to_trash", sender)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.failed_target == "posters/__MACOSX"
    assert report.moved_targets == (plan.targets[0].relative_path,)
    assert len(trash_calls) == 1
    assert (cleanup_inputs.root / "posters" / "__MACOSX").exists()


@pytest.mark.parametrize(
    "mutation", ["deep-add", "deep-rewrite", "deep-remove", "deep-rename"]
)
def test_cleanup_original_namespace_cannot_inject_descendants_during_recycle(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    attempts: list[OSError] = []
    sends = 0

    def sender(path: str) -> None:
        nonlocal sends
        sends += 1
        candidate = Path(path)
        if sends == 2:
            deep = cleanup_inputs.root / "posters" / "__MACOSX" / "deep" / "leaf"
            try:
                if mutation == "deep-add":
                    (deep / "late-during-send.txt").write_text("late", encoding="utf-8")
                elif mutation == "deep-rewrite":
                    (deep / "._x.jpg").write_bytes(b"rewrite-during-send")
                elif mutation == "deep-remove":
                    (deep / "._x.jpg").unlink()
                else:
                    (deep / "._x.jpg").rename(deep / "renamed-during-send.jpg")
            except OSError as exc:
                attempts.append(exc)
        candidate.rename(trash / f"moved-{sends}")

    monkeypatch.setattr(cleanup, "_send_to_trash", sender)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "completed"
    assert sends == len(plan.targets)
    assert len(attempts) == 1
    recycled = trash / "moved-2"
    assert not (recycled / "deep" / "leaf" / "late-during-send.txt").exists()
    assert (recycled / "deep" / "leaf" / "._x.jpg").read_bytes() == b"deep-metadata"


@pytest.mark.skipif(os.name != "nt", reason="Windows seal/share semantics")
@pytest.mark.parametrize(
    "mutation", ["deep-add", "deep-rewrite", "deep-remove", "deep-rename"]
)
def test_cleanup_provider_cannot_mutate_quarantine_tree_during_recycle(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    target_root = cleanup_inputs.root / "posters" / "__MACOSX"
    acl_paths = {
        Path("."): True,
        Path("deep"): True,
        Path("deep/leaf"): True,
        Path("deep/leaf/._x.jpg"): False,
    }
    original_dacls = {
        relative: _windows_dacl(target_root / relative, directory=directory)
        for relative, directory in acl_paths.items()
    }
    attempts: list[OSError] = []
    sends = 0

    def sender(path: str) -> None:
        nonlocal sends
        sends += 1
        candidate = Path(path)
        if sends == 2:
            deep = candidate / "deep" / "leaf"
            try:
                if mutation == "deep-add":
                    (deep / "late-in-quarantine.txt").write_text("late", encoding="utf-8")
                elif mutation == "deep-rewrite":
                    (deep / "._x.jpg").write_bytes(b"rewrite-in-quarantine")
                elif mutation == "deep-remove":
                    (deep / "._x.jpg").unlink()
                else:
                    (deep / "._x.jpg").rename(deep / "renamed-in-quarantine.jpg")
            except OSError as exc:
                attempts.append(exc)
        candidate.rename(trash / f"moved-{sends}")

    monkeypatch.setattr(cleanup, "_send_to_trash", sender)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "completed", (report, sends, attempts)
    assert sends == len(plan.targets)
    assert len(attempts) == 1
    recycled = trash / "moved-2"
    assert not (recycled / "deep" / "leaf" / "late-in-quarantine.txt").exists()
    assert not (recycled / "deep" / "leaf" / "renamed-in-quarantine.jpg").exists()
    assert (recycled / "deep" / "leaf" / "._x.jpg").read_bytes() == b"deep-metadata"
    assert {
        relative: _windows_dacl(recycled / relative, directory=directory)
        for relative, directory in acl_paths.items()
    } == original_dacls


def test_cleanup_recreated_original_namespace_is_not_recycled_and_is_reported(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    sends = 0

    def sender(path: str) -> None:
        nonlocal sends
        sends += 1
        candidate = Path(path)
        if sends == 2:
            recreated = cleanup_inputs.root / "posters" / "__MACOSX"
            recreated.mkdir()
            (recreated / "unauthorized.txt").write_text("outside quarantine", encoding="utf-8")
        candidate.rename(trash / f"moved-{sends}")

    monkeypatch.setattr(cleanup, "_send_to_trash", sender)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.failure_reason == "original target recreated during recycle operation"
    assert report.failed_target == plan.targets[1].relative_path
    assert report.moved_targets == tuple(
        target.relative_path for target in plan.targets[:2]
    )
    assert (
        cleanup_inputs.root / "posters" / "__MACOSX" / "unauthorized.txt"
    ).read_text(encoding="utf-8") == "outside quarantine"
    assert not (trash / "moved-2" / "unauthorized.txt").exists()


def test_cleanup_rechecks_early_source_after_later_deep_source_is_scanned(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original = cleanup._source_binding
    mutated = False
    calls: list[str] = []

    def replace_early_source(
        root: Path,
        path: Path,
        expected_entries: object,
    ) -> cleanup.SourceBinding:
        nonlocal mutated
        if not mutated and path.name == "._x.jpg":
            mutated = True
            early = root / "posters" / "__MACOSX" / "._b.jpg"
            early.unlink()
            early.write_bytes(b"metadata")
        return original(root, path, expected_entries)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_source_binding", replace_early_source)
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="source bindings changed|target changed"):
        _execute(plan, cleanup_inputs)

    assert calls == []


def test_cleanup_partial_send2trash_failure_reports_only_prior_moved_targets(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    calls: list[Path] = []
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    restored_file = (
        cleanup_inputs.root / "posters" / "__MACOSX" / "deep" / "leaf" / "._x.jpg"
    )
    original_dacl = (
        _windows_dacl(restored_file, directory=False) if os.name == "nt" else None
    )

    def sender(path: str) -> None:
        candidate = Path(path)
        calls.append(candidate)
        if len(calls) == 2:
            raise OSError("simulated recycle failure")
        candidate.rename(trash / "first")

    monkeypatch.setattr(cleanup, "_send_to_trash", sender)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.moved_targets == (plan.targets[0].relative_path,)
    assert report.failed_target == plan.targets[1].relative_path
    assert report.failure_reason == "recycle operation failed"
    assert len(calls) == 2
    if original_dacl is not None:
        assert _windows_dacl(restored_file, directory=False) == original_dacl
    durable = _checkpoint_records(
        cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    )[-1]
    assert durable["status"] == "failed"
    assert durable["moved_targets"] == [plan.targets[0].relative_path]
    assert durable["targets"][0]["total_bytes"] == plan.targets[0].total_bytes
    assert durable["targets"][0]["sources"][0]["sha256"] == plan.targets[0].sources[0].sha256
    assert durable["inventory"]["sha256"] == plan.inventory.sha256
    assert durable["duplicate_proof"]["sha256"] == plan.duplicate_proof.sha256
    assert durable["archive_verification"]["sha256"] == plan.archive_verification.sha256


@pytest.mark.parametrize(
    "fault",
    ["short-write", "write-error", "fsync-error", "interruption-before-fsync"],
)
def test_cleanup_checkpoint_fault_preserves_prior_parseable_record(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    root = cleanup_inputs.root
    report_path = root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    prepared = cleanup._report_for(plan, "prepared", ())
    original_write_all = cleanup._write_all
    original_fsync = cleanup.os.fsync

    with cleanup._reserve_cleanup_report(
        root,
        Path("artifacts/cleanup/v1.2/report.json"),
        protected_roots=cleanup_inputs.roots,
        initial=prepared,
    ) as reservation:
        prior = report_path.read_bytes()

        if fault == "short-write":
            def fail_write(descriptor: int, content: bytes) -> None:
                cleanup.os.write(descriptor, content[: max(1, len(content) // 2)])
                raise OSError("simulated short write")

            monkeypatch.setattr(cleanup, "_write_all", fail_write)
        elif fault == "write-error":
            monkeypatch.setattr(
                cleanup,
                "_write_all",
                lambda descriptor, content: (_ for _ in ()).throw(OSError("disk full")),
            )
        elif fault == "fsync-error":
            monkeypatch.setattr(
                cleanup.os,
                "fsync",
                lambda descriptor: (_ for _ in ()).throw(OSError("flush failed")),
            )
        else:
            def interrupt_after_write(descriptor: int, content: bytes) -> None:
                original_write_all(descriptor, content)
                raise KeyboardInterrupt("simulated process interruption")

            monkeypatch.setattr(cleanup, "_write_all", interrupt_after_write)

        raised = KeyboardInterrupt if fault == "interruption-before-fsync" else CleanupError
        with pytest.raises(raised):
            reservation.publish(cleanup._report_for(plan, "in_progress", ()))

        current = report_path.read_bytes()
        assert current.startswith(prior)
        records = _checkpoint_records(report_path)
        assert records
        assert records[0]["status"] == "prepared"
        monkeypatch.setattr(cleanup, "_write_all", original_write_all)
        monkeypatch.setattr(cleanup.os, "fsync", original_fsync)

    recovered = cleanup.recover_cleanup_report_checkpoint(
        Path("artifacts/cleanup/v1.2/report.json"),
        repo_root=root,
        protected_roots=cleanup_inputs.roots,
    )
    assert recovered["status"] == records[-1]["status"]


def test_cleanup_release_guard_exit_failure_preserves_all_moved_targets(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    moved_count = 0

    def sender(path: str) -> None:
        nonlocal moved_count
        moved_count += 1
        Path(path).rename(trash / f"moved-{moved_count}")

    @contextmanager
    def failing_guard(*args: object, **kwargs: object) -> object:
        yield
        raise ReleaseLockError("simulated guard release failure")

    monkeypatch.setattr(cleanup, "_send_to_trash", sender)
    monkeypatch.setattr(cleanup, "release_guard", failing_guard)

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.moved_targets == tuple(target.relative_path for target in plan.targets)
    assert report.failed_target is None
    assert report.failure_reason == "release guard failed"


def test_cleanup_revalidates_all_targets_before_first_action(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    last_source = cleanup_inputs.root / plan.targets[-1].sources[0].relative_path
    last_source.write_bytes(b"changed")
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))

    with pytest.raises(CleanupError, match="target source changed"):
        _execute(plan, cleanup_inputs)

    assert calls == []


def test_cleanup_later_lstat_error_writes_durable_partial_report(
    cleanup_inputs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    original_capture = cleanup._capture_target
    capture_calls = 0
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()

    def fail_later(*args: object, **kwargs: object) -> cleanup.CleanupTarget:
        nonlocal capture_calls
        capture_calls += 1
        if capture_calls == len(plan.targets) + 3:
            raise OSError("simulated lstat failure")
        return original_capture(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cleanup, "_capture_target", fail_later)
    monkeypatch.setattr(
        cleanup,
        "_send_to_trash",
        lambda path: Path(path).rename(trash / "first"),
    )

    report = _execute(plan, cleanup_inputs)

    assert report.status == "failed"
    assert report.moved_targets == (plan.targets[0].relative_path,)
    assert report.failed_target == plan.targets[1].relative_path
    assert report.failure_reason == "target validation failed"
    durable = _checkpoint_records(
        cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    )[-1]
    assert durable["status"] == "failed"
    assert durable["moved_targets"] == [plan.targets[0].relative_path]


def test_cleanup_plan_load_accepts_the_bound_create_only_artifact(
    cleanup_inputs: SimpleNamespace,
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    path = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    loaded = load_cleanup_plan(
        cleanup_inputs.root / path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    assert loaded == plan


def test_cleanup_cli_emits_json_without_traceback_on_confirmation_failure(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    plan_path = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        plan_path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    monkeypatch.setattr(
        cli.Settings,
        "load",
        lambda _: SimpleNamespace(
            repo_root=cleanup_inputs.root,
            release_version="v1.2",
            inventory_roots=cleanup_inputs.roots,
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "cleanup-execute",
            "--plan",
            str(plan_path),
            "--confirm-release",
            "v1.1",
            "--output",
            "artifacts/cleanup/v1.2/report.json",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "error": "cleanup_operation_failed",
        "ok": False,
        "reason": "confirmation mismatch",
    }
    assert "Traceback" not in captured.out


def test_cleanup_cli_persists_partial_failure_before_nonzero_exit(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    plan_path = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        plan_path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    monkeypatch.setattr(
        cli.Settings,
        "load",
        lambda _: SimpleNamespace(
            repo_root=cleanup_inputs.root,
            release_version="v1.2",
            inventory_roots=cleanup_inputs.roots,
        ),
    )
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    calls = 0

    def fail_second(path: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated recycle failure")
        Path(path).rename(trash / "first")

    monkeypatch.setattr(cleanup, "_send_to_trash", fail_second)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "cleanup-execute",
            "--plan",
            str(plan_path),
            "--confirm-release",
            "v1.2",
            "--output",
            "artifacts/cleanup/v1.2/report.json",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    emitted = json.loads(captured.out)
    durable = _checkpoint_records(
        cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    )[-1]
    assert emitted == durable
    assert durable["status"] == "failed"
    assert durable["moved_targets"] == [plan.targets[0].relative_path]
    assert durable["failed_target"] == plan.targets[1].relative_path
    assert "Traceback" not in captured.out


def test_cleanup_cli_checkpoint_failure_after_move_is_nonzero_and_prior_record_recovers(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    plan_path = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        plan_path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    monkeypatch.setattr(
        cli.Settings,
        "load",
        lambda _: SimpleNamespace(
            repo_root=cleanup_inputs.root,
            release_version="v1.2",
            inventory_roots=cleanup_inputs.roots,
        ),
    )
    trash = cleanup_inputs.root / "trash"
    trash.mkdir()
    monkeypatch.setattr(
        cleanup,
        "_send_to_trash",
        lambda path: Path(path).rename(trash / "moved-first"),
    )
    original_write_all = cleanup._write_all
    writes = 0

    def fail_first_post_move_checkpoint(descriptor: int, content: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 3:
            cleanup.os.write(descriptor, content[: max(1, len(content) // 3)])
            raise OSError("simulated disk full after recycle")
        original_write_all(descriptor, content)

    monkeypatch.setattr(cleanup, "_write_all", fail_first_post_move_checkpoint)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "cleanup-execute",
            "--plan",
            str(plan_path),
            "--confirm-release",
            "v1.2",
            "--output",
            "artifacts/cleanup/v1.2/report.json",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code != 0
    captured = capsys.readouterr()
    assert captured.err == ""
    error = json.loads(captured.out)
    assert error["ok"] is False
    assert error["reason"] == "cannot publish cleanup report"
    assert (trash / "moved-first").exists()
    report_path = cleanup_inputs.root / "artifacts" / "cleanup" / "v1.2" / "report.json"
    records = _checkpoint_records(report_path)
    assert [record["status"] for record in records] == ["prepared", "in_progress"]
    assert records[-1]["active_target"] == plan.targets[0].relative_path
    assert records[-1]["moved_targets"] == []
    recovered = cleanup.recover_cleanup_report_checkpoint(
        Path("artifacts/cleanup/v1.2/report.json"),
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    assert recovered == records[-1]


def test_cleanup_cli_unsafe_report_output_exits_before_any_action(
    cleanup_inputs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = build_cleanup_plan(**cleanup_inputs.kwargs)
    plan_path = Path("artifacts/cleanup/v1.2/plan.json")
    write_cleanup_plan(
        plan,
        plan_path,
        repo_root=cleanup_inputs.root,
        protected_roots=cleanup_inputs.roots,
    )
    monkeypatch.setattr(
        cli.Settings,
        "load",
        lambda _: SimpleNamespace(
            repo_root=cleanup_inputs.root,
            release_version="v1.2",
            inventory_roots=cleanup_inputs.roots,
        ),
    )
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "_send_to_trash", lambda path: calls.append(str(path)))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "cleanup-execute",
            "--plan",
            str(plan_path),
            "--confirm-release",
            "v1.2",
            "--output",
            "README.md",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 1
    assert calls == []
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["reason"] == (
        "cleanup output must use the exact v1.2 report path"
    )
