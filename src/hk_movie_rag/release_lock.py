"""Cross-process coordination for one canonical Release namespace."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO


class ReleaseLockError(OSError):
    """Raised when a Release namespace cannot be locked safely."""


@contextmanager
def release_guard(
    root: Path, release_version: str, *, exclusive: bool
) -> Iterator[None]:
    """Hold a real interprocess lock for a canonical Release version."""
    root = Path(os.path.abspath(root))
    if Path(release_version).name != release_version or release_version in {"", ".", ".."}:
        raise ReleaseLockError("release version is unsafe")
    lock_directory = root / "data" / "release" / ".locks"
    _require_or_create_directory(root, lock_directory)
    lock_path = lock_directory / f"{release_version}.lock"
    lock_file: BinaryIO | None = None
    locked = False
    try:
        lock_file = lock_path.open("a+b")
        opened = os.fstat(lock_file.fileno())
        named = lock_path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or _is_reparse(opened)
            or _is_reparse(named)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise ReleaseLockError("release lock file violates no-follow containment")
        if os.name == "nt":
            _lock_windows(lock_file, exclusive=exclusive)
        else:
            _lock_posix(lock_file, exclusive=exclusive)
        locked = True
    except ReleaseLockError:
        if lock_file is not None:
            lock_file.close()
        raise
    except OSError as exc:
        if lock_file is not None:
            lock_file.close()
        raise ReleaseLockError("cannot acquire Release publication lock") from exc
    try:
        yield
    finally:
        if lock_file is not None and locked:
            if os.name == "nt":
                _unlock_windows(lock_file)
            else:
                _unlock_posix(lock_file)
        if lock_file is not None:
            lock_file.close()


def _require_or_create_directory(root: Path, directory: Path) -> None:
    try:
        root_stat = root.lstat()
    except OSError as exc:
        raise ReleaseLockError("repository root is missing") from exc
    if not stat.S_ISDIR(root_stat.st_mode) or _is_reparse(root_stat):
        raise ReleaseLockError("repository root violates no-follow containment")
    current = root
    for part in directory.relative_to(root).parts:
        current = current / part
        try:
            current.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            raise ReleaseLockError("cannot create Release lock directory") from exc
        current_stat = current.lstat()
        if not stat.S_ISDIR(current_stat.st_mode) or _is_reparse(current_stat):
            raise ReleaseLockError("Release lock directory violates no-follow containment")


def _lock_posix(lock_file: BinaryIO, *, exclusive: bool) -> None:
    import fcntl

    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)


def _unlock_posix(lock_file: BinaryIO) -> None:
    import fcntl

    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _lock_windows(lock_file: BinaryIO, *, exclusive: bool) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    lock_file.seek(0)
    overlapped = Overlapped()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock_file_ex = kernel32.LockFileEx
    lock_file_ex.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(Overlapped),
    ]
    lock_file_ex.restype = wintypes.BOOL
    flags = 0x2 if exclusive else 0  # LOCKFILE_EXCLUSIVE_LOCK
    handle = msvcrt.get_osfhandle(lock_file.fileno())
    if not lock_file_ex(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        error = ctypes.get_last_error()
        raise ReleaseLockError("cannot acquire Release publication lock") from OSError(
            error, os.strerror(error)
        )


def _unlock_windows(lock_file: BinaryIO) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    overlapped = Overlapped()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    unlock_file_ex = kernel32.UnlockFileEx
    unlock_file_ex.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(Overlapped),
    ]
    unlock_file_ex.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(lock_file.fileno())
    if not unlock_file_ex(handle, 0, 1, 0, ctypes.byref(overlapped)):
        error = ctypes.get_last_error()
        raise ReleaseLockError("cannot release Release publication lock") from OSError(
            error, os.strerror(error)
        )


def _is_reparse(path_stat: os.stat_result) -> bool:
    attributes = getattr(path_stat, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag) or stat.S_ISLNK(path_stat.st_mode)
