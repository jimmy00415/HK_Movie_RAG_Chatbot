from __future__ import annotations

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from hk_movie_rag import knowledge_export
from hk_movie_rag.cli import main
from hk_movie_rag.knowledge_demo import create_knowledge_app
from hk_movie_rag.knowledge_export import PublicationAuthorityError, load_publication_authority


def export_knowledge_snapshot(**kwargs: object) -> dict[str, object]:
    return knowledge_export.export_knowledge_snapshot(**kwargs)


def validate_knowledge_snapshot(path: Path) -> dict[str, object]:
    return knowledge_export.validate_knowledge_snapshot(path)


_FILM_IDS = tuple(f"film-{index:03d}" for index in range(100))
_POSTER_DIGESTS = {film_id: f"{index:064x}" for index, film_id in enumerate(_FILM_IDS)}


@pytest.fixture()
def valid_authority() -> dict[str, object]:
    return {
        "approval_confirmed_on": "2026-08-23",
        "approval_scope": "selected_100_film_gallery_and_posters",
        "film_ids": list(_FILM_IDS),
        "poster_sha256": _POSTER_DIGESTS,
        "publication_mode": "public_anonymous",
        "publication_surface": "https://motionexpai.com/knowledge/",
        "release_version": "v1.2",
        "schema_version": "knowledge-gallery-publication-authority/v1",
        "status": "active",
    }


@pytest.fixture()
def authority_path(tmp_path: Path, valid_authority: dict[str, object]) -> Path:
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(valid_authority), encoding="utf-8")
    return path


def test_loads_the_active_public_authority_for_the_exact_selected_films_and_posters(
    authority_path: Path, valid_authority: dict[str, object]
) -> None:
    assert (
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )
        == valid_authority
    )


def test_rejects_missing_publication_authority(tmp_path: Path) -> None:
    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            tmp_path / "missing.json",
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("publication_mode", "restricted_demo"),
        ("publication_surface", "https://motionexpai.com/"),
    ),
    ids=("non-public-mode", "wrong-public-surface"),
)
def test_rejects_non_public_or_wrong_surface_authority(
    authority_path: Path, field: str, value: str
) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority[field] = value
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


@pytest.mark.parametrize(
    ("authority_ids", "requested_ids"),
    (
        ([_FILM_IDS[0], _FILM_IDS[0], *_FILM_IDS[2:]], _FILM_IDS),
        (list(_FILM_IDS), (*_FILM_IDS[:-1], "other-film")),
    ),
    ids=("duplicate-film-ids", "mismatched-film-ids"),
)
def test_rejects_duplicate_or_mismatched_film_ids(
    authority_path: Path, authority_ids: list[str], requested_ids: tuple[str, str]
) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["film_ids"] = authority_ids
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=requested_ids,
            poster_digests=_POSTER_DIGESTS,
        )


def test_rejects_mismatched_poster_digests(authority_path: Path) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["poster_sha256"][_FILM_IDS[1]] = "f" * 64
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


def test_rejects_expired_authority(authority_path: Path) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["expires_on"] = "2000-01-01"
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


@pytest.mark.parametrize("selection_size", (0, 2, 99, 101))
def test_rejects_empty_or_non_hundred_film_authority(
    authority_path: Path, selection_size: int
) -> None:
    film_ids = tuple(f"selection-{index:03d}" for index in range(selection_size))
    poster_digests = {film_id: f"{index:064x}" for index, film_id in enumerate(film_ids)}
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["film_ids"] = list(film_ids)
    authority["poster_sha256"] = poster_digests
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=film_ids,
            poster_digests=poster_digests,
        )


@pytest.mark.parametrize(
    "content",
    (
        "{",
        ('{"approval_confirmed_on":"2026-08-23","approval_confirmed_on":"2026-08-23"}'),
    ),
    ids=("malformed-json", "duplicate-json-key"),
)
def test_rejects_malformed_or_duplicate_key_authority_json(
    authority_path: Path, content: str
) -> None:
    authority_path.write_text(content, encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


def test_rejects_authority_with_unknown_fields(authority_path: Path) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["unapproved_extension"] = True
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


def test_rejects_invalid_poster_digest_format(authority_path: Path) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["poster_sha256"][_FILM_IDS[0]] = "not-a-sha256"
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


def test_rejects_malformed_authority_expiry(authority_path: Path) -> None:
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority["expires_on"] = "not-a-date"
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(PublicationAuthorityError, match="invalid"):
        load_publication_authority(
            authority_path,
            film_ids=_FILM_IDS,
            poster_digests=_POSTER_DIGESTS,
        )


def _image_bytes(image_format: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (2, 3), color=(16, 32, 48)).save(buffer, format=image_format)
    return buffer.getvalue()


def _write_export_fixture(
    root: Path,
    *,
    poster_formats: tuple[tuple[str, str], ...] = ((".png", "PNG"),),
) -> tuple[Path, Path, Path, dict[str, object]]:
    release_root = root / "release"
    poster_root = root / "posters"
    authority_path = root / "authority.json"
    release_root.mkdir(parents=True)
    poster_root.mkdir(parents=True)
    movies: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
    genres = ("動作", "喜劇", "愛情", "犯罪", "武俠", "劇情", "奇幻", "劇情")
    for tier, count, offset in (("S", 50, 0), ("A", 60, 50)):
        for index in range(count):
            serial = index + offset
            movie_id = f"{1970 + serial % 50}_{tier}_{index:03d}"
            movies.append(
                {
                    "movie_id": movie_id,
                    "chinese_title": f"測試電影{serial:03d}",
                    "english_title": f"Test Film {serial:03d}",
                    "release_date": f"{1970 + serial % 50}-01-01",
                    "production_region": "香港",
                    "director": f"導演{serial % 12}",
                    "screenwriter": f"編劇{serial % 15}",
                    "cast": f"演員{serial % 20}",
                    "genre": genres[serial % len(genres)],
                    "runtime_minutes": str(88 + serial % 30),
                    "production_company": f"片廠{serial % 8}",
                }
            )
            tiers.append({"movie_id": movie_id, "tier": tier})
            extension, image_format = poster_formats[serial % len(poster_formats)]
            (poster_root / f"{movie_id}{extension}").write_bytes(_image_bytes(image_format))
    pq.write_table(pa.Table.from_pylist(movies), release_root / "movies.parquet")
    pq.write_table(pa.Table.from_pylist(tiers), release_root / "movie_tiers.parquet")
    (release_root / "release_manifest.json").write_text(
        '{"release_version":"v1.2"}\n', encoding="utf-8"
    )

    app = create_knowledge_app(
        {
            "HK_MOVIE_KNOWLEDGE_DEMO": "1",
            "HK_MOVIE_RELEASE_ROOT": str(release_root),
            "HK_MOVIE_POSTER_ROOT": str(poster_root),
        }
    )
    catalog = TestClient(app).get("/api/knowledge/catalog").json()
    selected_ids = [film["movie_id"] for film in catalog["films"]]
    poster_digests: dict[str, str] = {}
    for movie_id in selected_ids:
        poster = next(poster_root.glob(f"{movie_id}.*"))
        poster_digests[movie_id] = sha256(poster.read_bytes()).hexdigest()
    authority = {
        "approval_confirmed_on": "2026-08-23",
        "approval_scope": "selected_100_film_gallery_and_posters",
        "film_ids": selected_ids,
        "poster_sha256": poster_digests,
        "publication_mode": "public_anonymous",
        "publication_surface": "https://motionexpai.com/knowledge/",
        "release_version": "v1.2",
        "schema_version": "knowledge-gallery-publication-authority/v1",
        "status": "active",
    }
    authority_path.write_text(json.dumps(authority), encoding="utf-8")
    return release_root, poster_root, authority_path, catalog


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_exports_exactly_fifty_s_and_fifty_a_with_safe_relative_hashed_assets(
    tmp_path: Path,
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "public" / "knowledge"

    manifest = export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )

    catalog_path = next(output_root.glob("catalog.*.json"))
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert len(catalog["films"]) == catalog["total"] == 100
    assert sum(film["tier"] == "S" for film in catalog["films"]) == 50
    assert sum(film["tier"] == "A" for film in catalog["films"]) == 50
    assert all(
        film["poster_url"].startswith(f"posters/{film['movie_id']}.")
        and ".." not in film["poster_url"]
        and "://" not in film["poster_url"]
        for film in catalog["films"]
    )
    index = (output_root / "index.html").read_text(encoding="utf-8")
    assert 'content="catalog.' in index
    assert 'href="knowledge.' in index
    assert 'src="knowledge.' in index
    assert 'href="/' not in index and 'src="/' not in index
    files = manifest["files"]
    assert "snapshot-manifest.json" not in {entry["path"] for entry in files}
    assert {entry["path"] for entry in files} == set(_tree_bytes(output_root)) - {
        "snapshot-manifest.json"
    }
    assert manifest["counts"] == {"films": 100, "posters": 100, "files": 104}
    assert "timestamp" not in json.dumps(manifest).lower()
    assert validate_knowledge_snapshot(output_root) == manifest


def test_rejects_missing_approved_poster_without_damaging_previous_output(
    tmp_path: Path,
) -> None:
    release_root, poster_root, authority_path, catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="first",
    )
    before = _tree_bytes(output_root)
    missing_id = catalog["films"][0]["movie_id"]
    next(poster_root.glob(f"{missing_id}.*")).unlink()

    with pytest.raises(RuntimeError):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=output_root,
            source_commit="second",
        )

    assert _tree_bytes(output_root) == before


def test_rejects_image_magic_and_extension_mismatch(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, catalog = _write_export_fixture(tmp_path)
    selected_id = catalog["films"][0]["movie_id"]
    poster = next(poster_root.glob(f"{selected_id}.*"))
    poster.rename(poster.with_suffix(".jpg"))
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    authority_path.write_text(json.dumps(authority), encoding="utf-8")

    with pytest.raises(RuntimeError, match="image"):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=tmp_path / "knowledge",
            source_commit="abc123",
        )


def test_preserves_approved_jpeg_png_and_webp_bytes_and_extensions(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(
        tmp_path,
        poster_formats=((".jpg", "JPEG"), (".png", "PNG"), (".webp", "WEBP")),
    )
    output_root = tmp_path / "knowledge"

    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )

    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    for movie_id, expected_digest in authority["poster_sha256"].items():
        exported = next((output_root / "posters").glob(f"{movie_id}.*"))
        source = next(poster_root.glob(f"{movie_id}.*"))
        assert exported.suffix == source.suffix
        assert exported.read_bytes() == source.read_bytes()
        assert sha256(exported.read_bytes()).hexdigest() == expected_digest


def test_repeated_clean_exports_are_byte_identical(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"

    for output_root in (first, second):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=output_root,
            source_commit="abc123",
        )

    assert _tree_bytes(first) == _tree_bytes(second)


@pytest.mark.parametrize("drift", ("digest", "length"))
def test_snapshot_validation_detects_manifest_digest_or_length_drift(
    tmp_path: Path, drift: str
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )
    manifest_path = output_root / "snapshot-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if drift == "digest":
        manifest["files"][0]["sha256"] = "0" * 64
    else:
        manifest["files"][0]["bytes"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


def test_cli_exports_the_gallery_through_the_existing_console_entrypoint(
    tmp_path: Path,
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"

    result = main(
        [
            "export-knowledge-gallery",
            "--release-root",
            str(release_root),
            "--poster-root",
            str(poster_root),
            "--authority",
            str(authority_path),
            "--output",
            str(output_root),
            "--source-commit",
            "abc123",
        ]
    )

    assert result == 0
    assert (output_root / "snapshot-manifest.json").is_file()
