import os
import subprocess
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from hk_movie_rag import posters
from hk_movie_rag.config import PosterRoot, Settings
from hk_movie_rag.hashing import sha256_file
from hk_movie_rag.posters import (
    PosterError,
    PosterScanResult,
    build_posters,
    classify_hash_groups,
    inspect_image,
    materialize_posters,
    scan_candidate,
    scan_posters,
)

FIXTURES = Path(__file__).parent / "fixtures" / "images"


def test_unknown_filename_stem_is_rejected(release_ids: set[str], tmp_path: Path) -> None:
    """Breaks if poster candidates are joined fuzzily or unknown keys are ignored."""
    image = tmp_path / "unknown.jpg"
    image.write_bytes(valid_jpeg_bytes())

    with pytest.raises(PosterError, match="orphan poster key"):
        scan_candidate(image, release_ids)


def test_mime_comes_from_content_not_suffix(tmp_path: Path) -> None:
    """Breaks if a mislabeled PNG is recorded or copied as JPEG."""
    image = tmp_path / "1970_GSQ_001.jpg"
    image.write_bytes(valid_png_bytes())

    candidate = inspect_image(image, "1970_GSQ_001")

    assert candidate.detected_format == "PNG"
    assert candidate.detected_mime_type == "image/png"
    assert candidate.detected_extension == ".png"
    assert (candidate.width, candidate.height, candidate.mode) == (2, 3, "RGB")
    assert candidate.byte_length == len(valid_png_bytes())
    assert candidate.content_sha256 == sha256_file(image)


def test_cross_key_equal_hash_is_never_promoted(tmp_path: Path) -> None:
    """Breaks if a cross-key content collision leaves either candidate active."""
    candidates = []
    for movie_id in ("1970_GSQ_001", "1970_YCCS_001"):
        path = tmp_path / f"{movie_id}.jpg"
        path.write_bytes(valid_jpeg_bytes())
        candidates.append(inspect_image(path, movie_id))

    result = classify_hash_groups(candidates)

    assert {row.quality_status for row in result} == {"content_conflict"}
    assert not any(row.is_primary for row in result)
    assert not any(row.publishable for row in result)


def test_same_key_different_content_fails_closed(repo_root: Path, tmp_path: Path) -> None:
    """Breaks if ambiguous candidates for one Release key are silently selected."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    (first_root / "1970_GSQ_001.jpg").write_bytes(valid_jpeg_bytes())
    (second_root / "1970_GSQ_001.jpg").write_bytes(valid_png_bytes())
    settings = _poster_settings(repo_root, first_root, second_root)

    with pytest.raises(PosterError, match="same poster key has different content"):
        scan_posters(settings, {"1970_GSQ_001"})


def test_nested_files_and_metadata_are_not_candidates(repo_root: Path, tmp_path: Path) -> None:
    """Breaks if canonical scanning becomes recursive or treats sidecars as posters."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    nested = first_root / "nested"
    nested.mkdir(parents=True)
    second_root.mkdir()
    (nested / "unknown.jpg").write_bytes(valid_jpeg_bytes())
    (second_root / ".DS_Store").write_bytes(b"metadata")
    (first_root / "1970_GSQ_001.jpg").write_bytes(valid_jpeg_bytes())

    scan = scan_posters(
        _poster_settings(repo_root, first_root, second_root),
        {"1970_GSQ_001", "1970_YCCS_001"},
    )

    assert scan.present_keys == 1
    assert scan.orphan_keys == set()
    assert Counter(row.quality_status for row in scan.rows) == {
        "machine_passed": 1,
        "missing": 1,
    }


def test_placeholder_signature_requires_exact_nine_key_group(tmp_path: Path) -> None:
    """Breaks if any small image or arbitrary repeat count is called the placeholder."""
    candidates = []
    for index in range(2):
        movie_id = f"1970_TEST_{index:03d}"
        path = tmp_path / f"{movie_id}.jpg"
        path.write_bytes(valid_jpeg_bytes())
        candidate = inspect_image(path, movie_id)
        candidates.append(replace(candidate, width=65, height=91))

    with pytest.raises(PosterError, match="65x91 repeated hash group must contain exactly 9 keys"):
        classify_hash_groups(candidates)


def test_build_writes_one_row_per_movie_and_only_promotes_machine_passed(
    repo_root: Path, tmp_path: Path
) -> None:
    """Breaks if missing rows vanish or unresolved poster bytes enter active assets."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    output_root = tmp_path / "output"
    first_root.mkdir()
    second_root.mkdir()
    output_root.mkdir()
    source = first_root / "1970_GSQ_001.jpg"
    source.write_bytes(valid_png_bytes())
    source_hash = sha256_file(source)

    result = build_posters(
        _poster_settings(repo_root, first_root, second_root),
        {"1970_GSQ_001", "1970_YCCS_001"},
        output_root,
    )
    rows = pq.read_table(result.manifest_path).to_pylist()

    assert [row["movie_id"] for row in rows] == ["1970_GSQ_001", "1970_YCCS_001"]
    assert result.state_counts == {"machine_passed": 1, "missing": 1}
    assert all(row["rights_status"] == "unknown" for row in rows)
    assert not any(row["is_primary"] or row["publishable"] for row in rows)
    assert (output_root / "assets/posters/originals/1970_GSQ_001.png").read_bytes() == (
        source.read_bytes()
    )
    assert (output_root / "assets/posters/derived/1970_GSQ_001.webp").is_file()
    assert not (output_root / "assets/posters/originals/1970_YCCS_001.jpg").exists()
    assert sha256_file(source) == source_hash


def test_build_replaces_existing_hardlink_without_mutating_target(
    repo_root: Path, tmp_path: Path
) -> None:
    """Breaks if a generated original follows an existing hard link into protected data."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    output_root = tmp_path / "output"
    first_root.mkdir()
    second_root.mkdir()
    output_root.mkdir()
    source = first_root / "1970_GSQ_001.jpg"
    source.write_bytes(valid_png_bytes())
    protected = tmp_path / "protected.png"
    protected.write_bytes(b"protected")
    destination = output_root / "assets/posters/originals/1970_GSQ_001.png"
    destination.parent.mkdir(parents=True)
    os.link(protected, destination)

    build_posters(
        _poster_settings(repo_root, first_root, second_root),
        {"1970_GSQ_001"},
        output_root,
    )

    assert protected.read_bytes() == b"protected"
    assert not os.path.samefile(protected, destination)
    assert destination.read_bytes() == valid_png_bytes()


def test_consecutive_builds_are_byte_deterministic(repo_root: Path, tmp_path: Path) -> None:
    """Breaks if manifests or image encoders incorporate run-specific state."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    output_root = tmp_path / "output"
    first_root.mkdir()
    second_root.mkdir()
    output_root.mkdir()
    (first_root / "1970_GSQ_001.jpg").write_bytes(valid_jpeg_bytes())
    settings = _poster_settings(repo_root, first_root, second_root)

    first = build_posters(settings, {"1970_GSQ_001"}, output_root)
    first_hashes = _generated_hashes(output_root)
    second = build_posters(settings, {"1970_GSQ_001"}, output_root)

    assert second == first
    assert _generated_hashes(output_root) == first_hashes


@pytest.mark.parametrize("next_state", ["missing", "placeholder", "content_conflict"])
def test_state_transition_rejects_stale_active_paths_before_any_mutation(
    tmp_path: Path, next_state: str
) -> None:
    """Breaks if a non-active rebuild leaves prior active bytes beside its new manifest."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    source = tmp_path / "1970_GSQ_001.jpg"
    source.write_bytes(valid_jpeg_bytes())
    active = inspect_image(source, "1970_GSQ_001")
    materialize_posters(_scan(active), output_root)
    before = _generated_tree_state(output_root)

    if next_state == "missing":
        transitioned = replace(
            active,
            source_path=None,
            detected_format="",
            detected_mime_type="",
            detected_extension="",
            width=None,
            height=None,
            mode="",
            byte_length=None,
            content_sha256="",
            quality_status="missing",
        )
    else:
        transitioned = replace(active, quality_status=next_state)

    with pytest.raises(PosterError, match="stale generated poster path"):
        materialize_posters(_scan(transitioned), output_root)

    assert _generated_tree_state(output_root) == before


def test_format_transition_rejects_obsolete_original_before_any_mutation(
    tmp_path: Path,
) -> None:
    """Breaks if a detected-extension change leaves the obsolete original in place."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    jpeg_source = tmp_path / "first.jpg"
    jpeg_source.write_bytes(valid_jpeg_bytes())
    materialize_posters(
        _scan(inspect_image(jpeg_source, "1970_GSQ_001")), output_root
    )
    before = _generated_tree_state(output_root)
    png_source = tmp_path / "second.jpg"
    png_source.write_bytes(valid_png_bytes())

    with pytest.raises(PosterError, match="stale generated poster path"):
        materialize_posters(
            _scan(inspect_image(png_source, "1970_GSQ_001")), output_root
        )

    assert _generated_tree_state(output_root) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows junction race regression")
def test_ancestor_swap_during_install_cannot_redirect_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if an output ancestor can be replaced while an atomic write is installing."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "1970_GSQ_001.jpg"
    protected.write_bytes(b"protected-outside-bytes")
    source = tmp_path / "source.jpg"
    source.write_bytes(valid_jpeg_bytes())
    scan = _scan(inspect_image(source, "1970_GSQ_001"))
    real_fsync = os.fsync
    attack = {"attempted": False, "blocked": False}
    original_parent = output_root / "assets/posters/originals"
    displaced_parent = original_parent.with_name("originals-displaced")

    def fsync_with_ancestor_swap(file_descriptor: int) -> None:
        real_fsync(file_descriptor)
        if attack["attempted"]:
            return
        attack["attempted"] = True
        try:
            os.rename(original_parent, displaced_parent)
        except OSError:
            attack["blocked"] = True
            return
        junction = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(original_parent), str(outside)],
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            text=True,
        )
        assert junction.returncode == 0, junction.stderr

    monkeypatch.setattr(posters.os, "fsync", fsync_with_ancestor_swap)

    materialize_posters(scan, output_root)

    assert attack == {"attempted": True, "blocked": True}
    assert protected.read_bytes() == b"protected-outside-bytes"
    assert sorted(path.name for path in outside.iterdir()) == ["1970_GSQ_001.jpg"]
    assert (output_root / "assets/posters/originals/1970_GSQ_001.jpg").read_bytes() == (
        valid_jpeg_bytes()
    )
    assert not list(output_root.rglob(".*.tmp"))


@pytest.fixture
def release_ids() -> set[str]:
    return {"1970_GSQ_001"}


def valid_jpeg_bytes() -> bytes:
    return (FIXTURES / "valid.jpg").read_bytes()


def valid_png_bytes() -> bytes:
    return (FIXTURES / "mislabeled.jpg").read_bytes()


def _poster_settings(repo_root: Path, *roots: Path) -> Settings:
    return replace(
        Settings.load(repo_root),
        canonical_poster_roots=tuple(PosterRoot(path=root, recursive=False) for root in roots),
    )


def _scan(row: posters.PosterRow) -> PosterScanResult:
    detected_formats = {row.detected_format: 1} if row.detected_format else {}
    return PosterScanResult(
        release_version="v1.2",
        rows=(row,),
        present_keys=int(row.source_path is not None),
        orphan_keys=frozenset(),
        detected_formats=detected_formats,
    )


def _generated_hashes(output_root: Path) -> dict[str, str]:
    return {
        path.relative_to(output_root).as_posix(): sha256_file(path)
        for path in sorted(output_root.rglob("*"))
        if path.is_file()
    }


def _generated_tree_state(output_root: Path) -> dict[str, str | None]:
    return {
        path.relative_to(output_root).as_posix(): sha256_file(path) if path.is_file() else None
        for path in sorted(output_root.rglob("*"))
    }
