import hashlib
from pathlib import Path

import pytest

from hk_movie_rag.inventory import InventoryError, inventory_paths, prove_mirrors


def test_inventory_is_sorted_and_hashes_bytes(tmp_path: Path) -> None:
    """Breaks if inventory order or digest is derived from names rather than file bytes."""
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "b.bin").write_bytes(b"b")
    (tmp_path / "root" / "a.bin").write_bytes(b"a")

    entries = inventory_paths(tmp_path, [Path("root")])

    assert [entry.relative_path for entry in entries] == ["root/a.bin", "root/b.bin"]
    assert entries[0].sha256 == hashlib.sha256(b"a").hexdigest()
    assert entries[0].size_bytes == 1


def test_mirror_proof_fails_on_one_changed_byte(tmp_path: Path) -> None:
    """Breaks if mirror validation compares names or sizes without checking bytes."""
    _write_mirror_fixture(tmp_path, changed=True)
    entries = inventory_paths(
        tmp_path,
        [
            Path("1-1500posters"),
            Path("posters"),
            Path("posters1"),
        ],
    )

    with pytest.raises(InventoryError, match="mirror mismatch"):
        prove_mirrors(entries)


def test_mirror_proof_rejects_extra_or_missing_relative_paths(tmp_path: Path) -> None:
    """Breaks if a mirror pair can pass when either side has a different file set."""
    _write_mirror_fixture(tmp_path)
    (tmp_path / "posters1" / "extra.jpg").write_bytes(b"extra")
    entries = inventory_paths(
        tmp_path,
        [
            Path("1-1500posters"),
            Path("posters"),
            Path("posters1"),
        ],
    )

    with pytest.raises(InventoryError, match="mirror mismatch"):
        prove_mirrors(entries)


def _write_mirror_fixture(tmp_path: Path, *, changed: bool = False) -> None:
    outer = tmp_path / "1-1500posters"
    nested = outer / "1-1500posters"
    canonical = tmp_path / "posters" / "posters"
    duplicate = tmp_path / "posters1"
    for directory in (outer, nested, canonical, duplicate):
        directory.mkdir(parents=True, exist_ok=True)
    (outer / "outer.jpg").write_bytes(b"outer")
    (nested / "outer.jpg").write_bytes(b"outer" if not changed else b"outer!")
    (canonical / "canonical.jpg").write_bytes(b"canonical")
    (duplicate / "canonical.jpg").write_bytes(b"canonical")
