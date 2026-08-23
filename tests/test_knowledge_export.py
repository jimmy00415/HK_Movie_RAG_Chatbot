from __future__ import annotations

import errno
import json
import os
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
    genres: tuple[str, ...] = ("動作", "喜劇", "愛情", "犯罪", "武俠", "劇情", "奇幻", "劇情"),
) -> tuple[Path, Path, Path, dict[str, object]]:
    release_root = root / "release"
    poster_root = root / "posters"
    authority_path = root / "authority.json"
    release_root.mkdir(parents=True)
    poster_root.mkdir(parents=True)
    movies: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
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


def _stable_test_json(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _refresh_manifest_entry(output_root: Path, relative_path: str) -> None:
    manifest_path = output_root / "snapshot-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    content = (output_root / relative_path).read_bytes()
    entry = next(item for item in manifest["files"] if item["path"] == relative_path)
    entry["bytes"] = len(content)
    entry["sha256"] = sha256(content).hexdigest()
    manifest_path.write_bytes(_stable_test_json(manifest))


def _rewrite_catalog(output_root: Path, mutate: Any) -> None:
    old_path = next(output_root.glob("catalog.*.json"))
    old_name = old_path.name
    catalog = json.loads(old_path.read_text(encoding="utf-8"))
    mutate(catalog)
    content = _stable_test_json(catalog)
    new_name = f"catalog.{sha256(content).hexdigest()[:12]}.json"
    new_path = output_root / new_name
    old_path.unlink()
    new_path.write_bytes(content)
    index_path = output_root / "index.html"
    index_path.write_text(
        index_path.read_text(encoding="utf-8").replace(old_name, new_name),
        encoding="utf-8",
        newline="\n",
    )
    manifest_path = output_root / "snapshot-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    catalog_entry = next(item for item in manifest["files"] if item["path"] == old_name)
    catalog_entry.update(
        path=new_name,
        bytes=len(content),
        sha256=sha256(content).hexdigest(),
    )
    index_content = index_path.read_bytes()
    index_entry = next(item for item in manifest["files"] if item["path"] == "index.html")
    index_entry.update(bytes=len(index_content), sha256=sha256(index_content).hexdigest())
    manifest["files"].sort(key=lambda item: item["path"])
    manifest_path.write_bytes(_stable_test_json(manifest))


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


def test_refuses_an_existing_output_before_staging_and_leaves_it_byte_identical(
    tmp_path: Path,
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    output_root.mkdir()
    (output_root / "existing.txt").write_bytes(b"do-not-replace")
    before = _tree_bytes(output_root)
    siblings_before = set(tmp_path.iterdir())

    with pytest.raises(RuntimeError, match="already exists"):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=output_root,
            source_commit="second",
        )

    assert _tree_bytes(output_root) == before
    assert set(tmp_path.iterdir()) == siblings_before


def test_refuses_a_broken_output_symlink_before_resolving_it(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    missing_target = tmp_path / "missing-target"
    try:
        output_root.symlink_to(missing_target, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        unavailable = isinstance(exc, NotImplementedError) or (
            isinstance(exc, OSError)
            and (
                exc.errno in {errno.EACCES, errno.EPERM, errno.ENOSYS}
                or (os.name == "nt" and exc.winerror in {5, 1314})
            )
        )
        if not unavailable:
            raise
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    assert output_root.is_symlink()
    with pytest.raises(RuntimeError, match="already exists"):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=output_root,
            source_commit="abc123",
        )

    assert output_root.is_symlink()
    assert not missing_target.exists()


def test_rejects_missing_approved_poster_without_publishing_output(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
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

    assert not output_root.exists()
    assert not tuple(tmp_path.glob(".knowledge.staging-*"))


def test_publishes_a_fresh_output_with_one_atomic_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    real_replace = os.replace
    replacements: list[tuple[Path, Path]] = []

    def recording_replace(source: str | Path, destination: str | Path) -> None:
        replacements.append((Path(source), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(knowledge_export.os, "replace", recording_replace)
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )

    assert len(replacements) == 1
    assert replacements[0][0].name.startswith(".knowledge.staging-")
    assert replacements[0][1] == output_root
    assert output_root.is_dir()


def test_rejects_a_gallery_with_empty_declared_categories_before_publish(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(
        tmp_path, genres=("動作",)
    )
    output_root = tmp_path / "knowledge"

    with pytest.raises(RuntimeError, match="manifest"):
        export_knowledge_snapshot(
            release_root=release_root,
            poster_root=poster_root,
            authority_path=authority_path,
            output_root=output_root,
            source_commit="abc123",
        )

    assert not output_root.exists()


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


def test_canonicalizes_public_jpeg_suffix_without_changing_approved_bytes(
    tmp_path: Path,
) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(
        tmp_path,
        poster_formats=((".jpeg", "JPEG"),),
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
        assert exported.suffix == ".jpg"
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


def test_snapshot_validation_rejects_wrong_fifty_fifty_tiers_and_duplicate_ids(
    tmp_path: Path,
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

    def drift_tiers(catalog: dict[str, Any]) -> None:
        next(film for film in catalog["films"] if film["tier"] == "S")["tier"] = "A"

    _rewrite_catalog(output_root, drift_tiers)
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)

    clean_root = tmp_path / "knowledge-clean"
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=clean_root,
        source_commit="abc123",
    )

    def duplicate_id(catalog: dict[str, Any]) -> None:
        catalog["films"][99]["movie_id"] = catalog["films"][0]["movie_id"]

    _rewrite_catalog(clean_root, duplicate_id)
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(clean_root)


@pytest.mark.parametrize("drift", ("unknown-id", "zero-count", "wrong-count"))
def test_snapshot_validation_rejects_category_contract_drift(tmp_path: Path, drift: str) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )

    def mutate(catalog: dict[str, Any]) -> None:
        if drift == "unknown-id":
            catalog["categories"][0]["category_id"] = "unreviewed"
        elif drift == "zero-count":
            catalog["categories"][0]["film_count"] = 0
        else:
            catalog["categories"][0]["film_count"] += 1

    _rewrite_catalog(output_root, mutate)
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


@pytest.mark.parametrize(
    "unsafe_url",
    (
        "/posters/absolute.jpg",
        "https://example.invalid/poster.jpg",
        "../posters/traversal.jpg",
        "posters/%2Fabsolute.jpg",
        "posters/%2F%2Fexample.invalid/poster.jpg",
        "posters/%2e%2e/traversal.jpg",
    ),
)
def test_snapshot_validation_rejects_absolute_external_or_traversing_poster_urls(
    tmp_path: Path, unsafe_url: str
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

    _rewrite_catalog(
        output_root,
        lambda catalog: catalog["films"][0].update(poster_url=unsafe_url),
    )
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


def test_snapshot_validation_rejects_combined_movie_id_and_poster_path_traversal(
    tmp_path: Path,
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

    def mutate(catalog: dict[str, Any]) -> None:
        catalog["films"][0].update(
            movie_id="../escape",
            poster_url="posters/../escape.000000000000.jpg",
        )

    _rewrite_catalog(output_root, mutate)
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


def test_snapshot_validation_rejects_manifest_unlisted_poster_url(tmp_path: Path) -> None:
    release_root, poster_root, authority_path, _catalog = _write_export_fixture(tmp_path)
    output_root = tmp_path / "knowledge"
    export_knowledge_snapshot(
        release_root=release_root,
        poster_root=poster_root,
        authority_path=authority_path,
        output_root=output_root,
        source_commit="abc123",
    )

    def mutate(catalog: dict[str, Any]) -> None:
        film = catalog["films"][0]
        film["poster_url"] = f"posters/{film['movie_id']}.000000000000.jpg"

    _rewrite_catalog(output_root, mutate)
    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


@pytest.mark.parametrize(
    "unsafe_markup",
    (
        '<script>alert("inline")</script>',
        "<style>body{display:none}</style>",
        '<div style="display:none"></div>',
        '<button onclick="alert(1)">unsafe</button>',
        '<script src="https://example.invalid/evil.js"></script>',
        '<script src="missing.js"></script>',
    ),
)
def test_snapshot_validation_rejects_inline_or_unbound_html_resources(
    tmp_path: Path, unsafe_markup: str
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
    index_path = output_root / "index.html"
    index_path.write_text(
        index_path.read_text(encoding="utf-8").replace("</body>", f"{unsafe_markup}</body>"),
        encoding="utf-8",
        newline="\n",
    )
    _refresh_manifest_entry(output_root, "index.html")

    with pytest.raises(RuntimeError, match="manifest"):
        validate_knowledge_snapshot(output_root)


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
