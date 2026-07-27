from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

from hk_movie_rag import release_lock
from hk_movie_rag.release_lock import ReleaseLockError, release_guard


def test_lock_final_leaf_symlink_never_creates_outside_target(tmp_path: Path) -> None:
    lock_directory = tmp_path / "data" / "release" / ".locks"
    lock_directory.mkdir(parents=True)
    outside = tmp_path / "outside.lock"
    lock_path = lock_directory / "v0.1.lock"
    try:
        lock_path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"cannot create lock symlink fixture: {exc}")

    with (
        pytest.raises(ReleaseLockError, match="no-follow|lock"),
        release_guard(tmp_path, "v0.1", exclusive=True),
    ):
        pytest.fail("a final-leaf link must never become the authority lock")

    assert not outside.exists()
    assert lock_path.is_symlink()


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_lock_final_leaf_junction_never_touches_outside_tree(tmp_path: Path) -> None:
    lock_directory = tmp_path / "data" / "release" / ".locks"
    lock_directory.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    lock_path = lock_directory / "v0.1.lock"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(lock_path), str(outside)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"cannot create lock junction fixture: {result.stderr}")
    try:
        with (
            pytest.raises(ReleaseLockError),
            release_guard(tmp_path, "v0.1", exclusive=True),
        ):
            pytest.fail("a final-leaf junction must never be opened")
        assert list(outside.iterdir()) == []
    finally:
        os.rmdir(lock_path)


def test_lock_name_replacement_cannot_create_split_brain(tmp_path: Path) -> None:
    entered_second = threading.Event()
    second_finished = threading.Event()
    second_errors: list[BaseException] = []
    replacement_succeeded = False
    first_exit_error: ReleaseLockError | None = None

    def second_publisher() -> None:
        try:
            with release_guard(tmp_path, "v0.1", exclusive=True):
                entered_second.set()
        except OSError as exc:  # pragma: no cover - asserted below
            second_errors.append(exc)
        finally:
            second_finished.set()

    contender = threading.Thread(target=second_publisher, daemon=True)
    try:
        with release_guard(tmp_path, "v0.1", exclusive=True):
            lock_path = tmp_path / "data" / "release" / ".locks" / "v0.1.lock"
            replacement = lock_path.with_name("replacement.lock")
            replacement.write_bytes(b"replacement")
            try:
                os.replace(replacement, lock_path)
            except PermissionError:
                replacement.unlink()
            else:
                replacement_succeeded = True
            contender.start()
            assert not entered_second.wait(timeout=0.25)
    except ReleaseLockError as exc:
        first_exit_error = exc

    assert contender.is_alive() or second_finished.is_set()
    assert second_finished.wait(timeout=5)
    contender.join(timeout=1)
    assert second_errors == []
    assert entered_second.is_set()
    if replacement_succeeded:
        assert first_exit_error is not None
        assert "identity" in str(first_exit_error) or "name" in str(first_exit_error)
    else:
        assert first_exit_error is None
    assert (tmp_path / "data" / "release" / ".locks" / "v0.1.lock").exists()


@pytest.mark.parametrize("drift_call,body_enters", [(2, False), (3, True)])
def test_lock_name_is_rebound_after_acquire_and_at_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift_call: int,
    body_enters: bool,
) -> None:
    lock_directory = tmp_path / "data" / "release" / ".locks"
    lock_directory.mkdir(parents=True)
    lock_path = lock_directory / "v0.1.lock"
    lock_path.write_bytes(b"")
    different = lock_directory / "different.lock"
    different.write_bytes(b"")
    different_stat = different.lstat()
    original_lstat = Path.lstat
    lock_name_stats = 0
    entered = False

    def drifting_lstat(path: Path) -> os.stat_result:
        nonlocal lock_name_stats
        if Path(os.path.abspath(path)) == lock_path:
            lock_name_stats += 1
            if lock_name_stats >= drift_call:
                return different_stat
        return original_lstat(path)

    monkeypatch.setattr(release_lock.Path, "lstat", drifting_lstat)

    with (
        pytest.raises(ReleaseLockError, match="identity|name"),
        release_guard(tmp_path, "v0.1", exclusive=True),
    ):
        entered = True

    assert entered is body_enters
    assert lock_name_stats >= drift_call


def test_unlock_failure_closes_handle_without_deleting_lock_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_unlock = release_lock._unlock_file

    def unlock_then_fail(lock_file: object) -> None:
        original_unlock(lock_file)  # type: ignore[arg-type]
        raise ReleaseLockError("synthetic unlock failure")

    monkeypatch.setattr(release_lock, "_unlock_file", unlock_then_fail)
    with (
        pytest.raises(
            ReleaseLockError, match="release Release publication lock"
        ),
        release_guard(tmp_path, "v0.1", exclusive=True),
    ):
        pass

    lock_path = tmp_path / "data" / "release" / ".locks" / "v0.1.lock"
    identity = (lock_path.stat().st_dev, lock_path.stat().st_ino)
    monkeypatch.setattr(release_lock, "_unlock_file", original_unlock)
    with release_guard(tmp_path, "v0.1", exclusive=True):
        assert (lock_path.stat().st_dev, lock_path.stat().st_ino) == identity
