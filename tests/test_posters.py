import os
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from hk_movie_rag.config import PosterRoot, Settings
from hk_movie_rag.hashing import sha256_file
from hk_movie_rag.posters import (
    PosterError,
    build_posters,
    classify_hash_groups,
    inspect_image,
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


def _generated_hashes(output_root: Path) -> dict[str, str]:
    return {
        path.relative_to(output_root).as_posix(): sha256_file(path)
        for path in sorted(output_root.rglob("*"))
        if path.is_file()
    }
