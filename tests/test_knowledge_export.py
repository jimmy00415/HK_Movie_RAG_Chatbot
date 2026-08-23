from __future__ import annotations

import json
from pathlib import Path

import pytest

from hk_movie_rag.knowledge_export import PublicationAuthorityError, load_publication_authority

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
    assert load_publication_authority(
        authority_path,
        film_ids=_FILM_IDS,
        poster_digests=_POSTER_DIGESTS,
    ) == valid_authority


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
    poster_digests = {
        film_id: f"{index:064x}" for index, film_id in enumerate(film_ids)
    }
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
        (
            '{"approval_confirmed_on":"2026-08-23",'
            '"approval_confirmed_on":"2026-08-23"}'
        ),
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
