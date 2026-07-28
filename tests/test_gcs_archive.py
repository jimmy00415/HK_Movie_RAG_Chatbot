from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from hk_movie_rag import cli, gcs_archive
from hk_movie_rag.gcs_archive import (
    ArchiveError,
    ArchiveObject,
    ArchiveVerificationReport,
    upload_archive,
    upload_one,
    validate_archive_gate,
    verify_archive,
    verify_one,
    write_verification_report,
)
from hk_movie_rag.inventory import InventoryEntry


@dataclass
class FakeBlob:
    name: str
    content: bytes | None = None
    metadata: dict[str, str] | None = None
    generation: int | None = None
    upload_preconditions: list[int] = field(default_factory=list)
    before_upload_read: Callable[[], None] | None = None
    reject_buffered_download: bool = False
    raise_precondition_once: bool = False
    before_precondition_failure: Callable[[], None] | None = None

    @property
    def size(self) -> int | None:
        return None if self.content is None else len(self.content)

    def upload_from_file(self, stream: io.BufferedReader, *, if_generation_match: int) -> None:
        self.upload_preconditions.append(if_generation_match)
        if self.raise_precondition_once:
            self.raise_precondition_once = False
            if self.before_precondition_failure is not None:
                self.before_precondition_failure()
            from google.api_core.exceptions import PreconditionFailed

            raise PreconditionFailed("racing creator")
        if self.content is not None and if_generation_match == 0:
            raise RuntimeError("precondition failed")
        if self.before_upload_read is not None:
            self.before_upload_read()
        self.content = stream.read()
        self.generation = 1 if self.generation is None else self.generation + 1

    def download_to_file(self, stream: io.BufferedWriter, *, if_generation_match: int) -> None:
        if self.content is None:
            raise RuntimeError("missing object")
        if if_generation_match != self.generation:
            raise RuntimeError("generation changed")
        if self.reject_buffered_download and hasattr(stream, "getvalue"):
            raise RuntimeError("download destination must not buffer full object bytes")
        stream.write(self.content)


class FakeBucket:
    def __init__(self, name: str = "archive-bucket") -> None:
        self.name = name
        self._blobs: dict[str, FakeBlob] = {}
        self.list_call_count = 0
        self.before_second_list: Callable[[], None] | None = None

    def blob(self, name: str) -> FakeBlob:
        return self._blobs.setdefault(name, FakeBlob(name=name))

    def get_blob(
        self, name: str, *, generation: int | None = None
    ) -> FakeBlob | None:
        blob = self._blobs.get(name)
        if blob is None or blob.content is None:
            return None
        if generation is not None and generation != blob.generation:
            return None
        return blob

    def list_blobs(self, *, prefix: str, versions: bool = False) -> list[FakeBlob]:
        assert versions is False
        self.list_call_count += 1
        if self.list_call_count == 2 and self.before_second_list is not None:
            self.before_second_list()
        return [
            blob
            for name, blob in sorted(self._blobs.items())
            if name.startswith(prefix) and blob.content is not None
        ]

    def add(self, name: str, content: bytes, *, metadata: dict[str, str]) -> FakeBlob:
        blob = self.blob(name)
        blob.content = content
        blob.metadata = metadata
        blob.generation = 7
        return blob


@pytest.fixture
def fake_bucket() -> FakeBucket:
    return FakeBucket()


def inventory_entry(relative_path: str, content: bytes) -> ArchiveObject:
    return ArchiveObject(
        inventory=InventoryEntry(
            relative_path=relative_path,
            size_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            classification="formal_release_source",
        ),
        local_path=Path("unused"),
        object_name=f"source/v1.2/files/{relative_path}",
    )


def test_existing_object_with_different_hash_aborts(fake_bucket: FakeBucket) -> None:
    entry = inventory_entry("a", b"expected")
    fake_bucket.add(entry.object_name, b"different", metadata={"source_sha256": "bad"})

    with pytest.raises(ArchiveError, match="existing object mismatch"):
        upload_one(fake_bucket, entry, release_version="v1.2", inventory_digest="digest")


def test_verify_streams_remote_bytes_not_only_metadata(fake_bucket: FakeBucket) -> None:
    entry = inventory_entry("a", b"expected")
    fake_bucket.add(
        entry.object_name, b"tampered", metadata={"source_sha256": entry.inventory.sha256}
    )

    with pytest.raises(ArchiveError, match="remote SHA-256 mismatch"):
        verify_one(fake_bucket, entry)


def test_upload_recomputes_local_bytes_and_uses_create_only_precondition(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    local_path = tmp_path / "source.txt"
    local_path.write_bytes(b"expected")
    entry = ArchiveObject(
        inventory=InventoryEntry(
            relative_path="source.txt",
            size_bytes=len(b"expected"),
            sha256=hashlib.sha256(b"expected").hexdigest(),
            classification="formal_release_source",
        ),
        local_path=local_path,
        object_name="source/v1.2/files/source.txt",
    )

    result = upload_one(fake_bucket, entry, release_version="v1.2", inventory_digest="digest")

    blob = fake_bucket.get_blob(entry.object_name)
    assert result.action == "uploaded"
    assert blob is not None
    assert blob.upload_preconditions == [0]
    assert blob.metadata == {
        "source_sha256": entry.inventory.sha256,
        "release_version": "v1.2",
        "inventory_digest": "digest",
    }


def test_upload_rejects_local_bytes_that_drifted_from_inventory(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    local_path = tmp_path / "source.txt"
    local_path.write_bytes(b"changed")
    entry = ArchiveObject(
        inventory=InventoryEntry(
            relative_path="source.txt",
            size_bytes=len(b"expected"),
            sha256=hashlib.sha256(b"expected").hexdigest(),
            classification="formal_release_source",
        ),
        local_path=local_path,
        object_name="source/v1.2/files/source.txt",
    )

    with pytest.raises(ArchiveError, match="local source mismatch"):
        upload_one(fake_bucket, entry, release_version="v1.2", inventory_digest="digest")


def test_upload_sends_the_verified_staged_bytes_when_source_changes_during_upload(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    content = b"expected"
    local_path = tmp_path / "source.txt"
    local_path.write_bytes(content)
    entry = ArchiveObject(
        inventory=InventoryEntry(
            relative_path="source.txt",
            size_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            classification="formal_release_source",
        ),
        local_path=local_path,
        object_name="source/v1.2/files/source.txt",
    )
    fake_bucket.blob(entry.object_name).before_upload_read = lambda: local_path.write_bytes(
        b"changed!"
    )

    upload_one(fake_bucket, entry, release_version="v1.2", inventory_digest="digest")

    remote = fake_bucket.get_blob(entry.object_name)
    assert remote is not None
    assert remote.content == content


def test_create_race_reconciles_only_an_identical_winning_source(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    content = b"expected"
    local_path = tmp_path / "source.txt"
    local_path.write_bytes(content)
    entry = ArchiveObject(
        inventory=InventoryEntry(
            relative_path="source.txt",
            size_bytes=8,
            sha256=hashlib.sha256(content).hexdigest(),
            classification="formal_release_source",
        ),
        local_path=local_path,
        object_name="source/v1.2/files/source.txt",
    )
    winner = fake_bucket.blob(entry.object_name)
    winner.raise_precondition_once = True
    winner.before_precondition_failure = lambda: _set_winner(
        winner,
        content,
        {
            "source_sha256": entry.inventory.sha256,
            "release_version": "v1.2",
            "inventory_digest": "digest",
        },
        9,
    )

    result = upload_one(fake_bucket, entry, release_version="v1.2", inventory_digest="digest")

    assert result.action == "skipped_existing"
    assert result.generation == 9


def _set_winner(
    blob: FakeBlob, content: bytes, metadata: dict[str, str], generation: int
) -> None:
    blob.content = content
    blob.metadata = metadata
    blob.generation = generation


def test_upload_and_verify_reject_extra_objects_and_create_immutable_reports(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    content = b"expected"
    (source_root / "a").write_bytes(content)
    inventory_path = tmp_path / "source_inventory.jsonl"
    inventory_path.write_text(
        json.dumps(
            {
                "classification": "formal_release_source",
                "relative_path": "sources/a",
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )

    upload_report = upload_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )
    verification_report = verify_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )

    assert upload_report.object_count == 1
    assert verification_report.verified is True
    assert verification_report.object_count == 1
    assert fake_bucket.get_blob("source/v1.2/manifests/source_inventory.jsonl") is not None
    report_blobs = [
        blob
        for blob in fake_bucket.list_blobs(prefix="source/v1.2/manifests/")
        if blob.name.startswith("source/v1.2/manifests/verification-")
    ]
    assert len(report_blobs) == 1
    assert report_blobs[0].upload_preconditions == [0]
    assert report_blobs[0].name.endswith("Z.json")

    fake_bucket.add("source/v1.2/files/unexpected", b"extra", metadata={})
    with pytest.raises(ArchiveError, match="unexpected remote objects"):
        verify_archive(
            fake_bucket,
            repo_root=tmp_path,
            inventory_path=inventory_path,
            release_version="v1.2",
            prefix="source/v1.2",
        )


def test_verify_rejects_an_archive_generation_change_before_report(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    content = b"expected"
    (source_root / "a").write_bytes(content)
    inventory_path = tmp_path / "source_inventory.jsonl"
    inventory_path.write_text(
        json.dumps(
            {
                "classification": "formal_release_source",
                "relative_path": "sources/a",
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    upload_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )
    source_blob = fake_bucket.get_blob("source/v1.2/files/sources/a")
    assert source_blob is not None
    fake_bucket.before_second_list = lambda: setattr(source_blob, "generation", 8)

    with pytest.raises(ArchiveError, match="remote archive changed"):
        verify_archive(
            fake_bucket,
            repo_root=tmp_path,
            inventory_path=inventory_path,
            release_version="v1.2",
            prefix="source/v1.2",
        )


def test_verify_rejects_a_remote_object_without_a_generation(fake_bucket: FakeBucket) -> None:
    entry = inventory_entry("a", b"expected")
    blob = fake_bucket.add(
        entry.object_name, b"expected", metadata={"source_sha256": entry.inventory.sha256}
    )
    blob.generation = None

    with pytest.raises(ArchiveError, match="no generation"):
        verify_one(fake_bucket, entry)


def test_repeated_upload_skips_an_identical_immutable_inventory(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    content = b"expected"
    (source_root / "a").write_bytes(content)
    inventory_path = tmp_path / "source_inventory.jsonl"
    inventory_path.write_text(
        json.dumps(
            {
                "classification": "formal_release_source",
                "relative_path": "sources/a",
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )

    first = upload_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )
    second = upload_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )

    assert first.objects[0].action == "uploaded"
    assert second.objects[0].action == "skipped_existing"


def test_existing_remote_object_does_not_hide_local_inventory_drift(
    tmp_path: Path, fake_bucket: FakeBucket
) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    content = b"expected"
    source = source_root / "a"
    source.write_bytes(content)
    inventory_path = tmp_path / "source_inventory.jsonl"
    inventory_path.write_text(
        json.dumps(
            {
                "classification": "formal_release_source",
                "relative_path": "sources/a",
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    upload_archive(
        fake_bucket,
        repo_root=tmp_path,
        inventory_path=inventory_path,
        release_version="v1.2",
        prefix="source/v1.2",
    )
    source.write_bytes(b"changed")

    with pytest.raises(ArchiveError, match="local source mismatch"):
        upload_archive(
            fake_bucket,
            repo_root=tmp_path,
            inventory_path=inventory_path,
            release_version="v1.2",
            prefix="source/v1.2",
        )


def test_create_bucket_uses_ephemeral_access_token_without_persisting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.cloud import storage
    from google.oauth2 import credentials

    captured: dict[str, object] = {}

    class FakeCredentials:
        def __init__(self, *, token: str) -> None:
            captured["token"] = token

    class FakeClient:
        def __init__(self, *, credentials: object) -> None:
            captured["credentials"] = credentials

        def bucket(self, name: str) -> FakeBucket:
            return FakeBucket(name)

    monkeypatch.setenv("GOOGLE_OAUTH_ACCESS_TOKEN", "ephemeral-test-token")
    monkeypatch.setattr(credentials, "Credentials", FakeCredentials)
    monkeypatch.setattr(storage, "Client", FakeClient)

    bucket = gcs_archive.create_bucket("archive-bucket")

    assert bucket.name == "archive-bucket"
    assert captured["token"] == "ephemeral-test-token"


def test_verify_uses_a_non_buffering_hash_sink(fake_bucket: FakeBucket) -> None:
    entry = inventory_entry("a", b"expected")
    fake_bucket.add(
        entry.object_name, b"expected", metadata={"source_sha256": entry.inventory.sha256}
    )
    fake_bucket.get_blob(entry.object_name).reject_buffered_download = True  # type: ignore[union-attr]

    result = verify_one(fake_bucket, entry)

    assert result.hash_verified is True


def test_local_verification_report_rejects_hard_link_destination(tmp_path: Path) -> None:
    original = tmp_path / "original.json"
    original.write_text("do not replace", encoding="utf-8")
    output = tmp_path / "verification.json"
    os.link(original, output)
    report = ArchiveVerificationReport(
        bucket="archive-bucket",
        prefix="source/v1.2",
        object_count=1,
        total_bytes=8,
        inventory_digest="digest",
        objects=(),
        verification_timestamp="2026-07-28T00:00:00+00:00",
        verified=True,
    )

    with pytest.raises(ArchiveError, match="verification report"):
        write_verification_report(
            report,
            Path("verification.json"),
            repo_root=tmp_path,
            protected_roots=(),
        )

    assert original.read_text(encoding="utf-8") == "do not replace"


def test_archive_gate_requires_ready_preflight_and_matching_terraform_bucket(
    tmp_path: Path,
) -> None:
    preflight = tmp_path / "preflight.json"
    plan = tmp_path / "plan.json"
    preflight.write_text(
        json.dumps(
            {
                "active_project": "project-a",
                "billing_enabled": True,
                "blockers": [],
                "caller_iam_visible": True,
                "project_lifecycle": "ACTIVE",
                "project_number": "123",
                "ready_for_archive": True,
                "required_services": {"storage.googleapis.com": "ENABLED"},
            }
        ),
        encoding="utf-8",
    )
    plan.write_text(
        json.dumps(
            {
                "planned_values": {
                    "outputs": {"archive_bucket_name": {"value": "project-a-123-archive"}}
                },
                "variables": {
                    "project_id": {"value": "project-a"},
                    "project_number": {"value": "123"},
                },
            }
        ),
        encoding="utf-8",
    )

    validate_archive_gate(
        preflight,
        plan,
        expected_project_id="project-a",
        expected_bucket="project-a-123-archive",
    )

    with pytest.raises(ArchiveError, match="archive bucket"):
        validate_archive_gate(
            preflight,
            plan,
            expected_project_id="project-a",
            expected_bucket="other-bucket",
        )


@pytest.mark.parametrize("relative_path", ["a\\b", "C:/a", "a/CON", "a/file. ", "a/../b"])
def test_inventory_rejects_windows_alias_paths(
    tmp_path: Path, fake_bucket: FakeBucket, relative_path: str
) -> None:
    inventory = tmp_path / "inventory.jsonl"
    inventory.write_text(
        json.dumps(
            {
                "relative_path": relative_path,
                "size_bytes": 1,
                "sha256": "0" * 64,
                "classification": "formal_release_source",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ArchiveError, match="invalid inventory relative path"):
        upload_archive(
            fake_bucket,
            repo_root=tmp_path,
            inventory_path=inventory,
            release_version="v1.2",
            prefix="source/v1.2",
        )


def test_archive_cli_outputs_machine_readable_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = SimpleNamespace(
        repo_root=tmp_path,
        inventory_roots=(),
        gcp=SimpleNamespace(project_id="project-a", archive_prefix="source/v1.2"),
        release_version="v1.2",
    )
    (tmp_path / "inventory.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "missing-preflight.json").write_text("", encoding="utf-8")
    (tmp_path / "missing-plan.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(cli.Settings, "load", lambda _: settings)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "archive-upload",
            "--inventory",
            "inventory.jsonl",
            "--bucket",
            "archive-bucket",
            "--preflight",
            "missing-preflight.json",
            "--terraform-plan",
            "missing-plan.json",
        ],
    )
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": "archive_operation_failed",
        "ok": False,
        "reason": "archive gate evidence is unreadable",
    }
