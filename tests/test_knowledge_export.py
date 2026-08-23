from __future__ import annotations

import json
from pathlib import Path

import pytest

from hk_movie_rag.knowledge_export import PublicationAuthorityError, load_publication_authority

_FILM_IDS = ("1970_S_000", "1971_A_001")
_POSTER_DIGESTS = {
    "1970_S_000": "a" * 64,
    "1971_A_001": "b" * 64,
}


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
        (["1970_S_000", "1970_S_000"], _FILM_IDS),
        (list(_FILM_IDS), ("1970_S_000", "1972_A_002")),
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
    authority["poster_sha256"]["1971_A_001"] = "c" * 64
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
