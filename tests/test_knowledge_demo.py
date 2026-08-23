from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from hk_movie_rag.knowledge_demo import create_knowledge_app

_GENRES = ("動作", "喜劇", "愛情", "犯罪", "武俠", "劇情", "恐怖", "奇幻")
_TRADITIONAL_FILM_FIELDS = {
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "year",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
    "tier",
    "category_id",
    "poster_url",
}


def _write_release(release_root: Path, poster_root: Path) -> None:
    release_root.mkdir(parents=True)
    poster_root.mkdir(parents=True)
    movies: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
    poster_bytes = b"\xff\xd8\xff\xe0knowledge-gallery-test\xff\xd9"

    for tier, count, offset in (("S", 50, 0), ("A", 60, 50)):
        for index in range(count):
            serial = index + offset
            movie_id = f"{1970 + serial % 50}_{tier}_{index:03d}"
            genre = _GENRES[serial % len(_GENRES)]
            movies.append(
                {
                    "movie_id": movie_id,
                    "chinese_title": f"測試電影{serial:03d}",
                    "english_title": f"Test Film {serial:03d}",
                    "release_date": f"{1970 + serial % 50}-01-01",
                    "production_region": "香港",
                    "director": f"導演{serial % 12}",
                    "screenwriter": f"編劇{serial % 15}",
                    "cast": f"演員{serial % 20} / 演員{(serial + 1) % 20}",
                    "genre": genre,
                    "runtime_minutes": str(88 + serial % 30),
                    "production_company": f"片廠{serial % 8}",
                    "data_source": "fixture",
                }
            )
            tiers.append(
                {
                    "movie_id": movie_id,
                    "tier": tier,
                    "tier_reason": "fixture authority",
                    "human_review": "approved",
                    "pilot_movie": tier == "S" and index < 10,
                }
            )
            (poster_root / f"{movie_id}.jpg").write_bytes(poster_bytes)

    pq.write_table(pa.Table.from_pylist(movies), release_root / "movies.parquet")
    pq.write_table(pa.Table.from_pylist(tiers), release_root / "movie_tiers.parquet")


@pytest.fixture()
def knowledge_client(tmp_path: Path) -> TestClient:
    release_root = tmp_path / "release"
    poster_root = tmp_path / "posters"
    _write_release(release_root, poster_root)
    app = create_knowledge_app(
        {
            "HK_MOVIE_KNOWLEDGE_DEMO": "1",
            "HK_MOVIE_RELEASE_ROOT": str(release_root),
            "HK_MOVIE_POSTER_ROOT": str(poster_root),
        }
    )
    return TestClient(app)


def test_catalog_is_exactly_fifty_s_and_fifty_a_with_traditional_metadata(
    knowledge_client: TestClient,
) -> None:
    response = knowledge_client.get("/api/knowledge/catalog")

    assert response.status_code == 200
    payload = response.json()
    films = payload["films"]
    ids = {film["movie_id"] for film in films}
    assert payload["total"] == 100
    assert len(films) == 100
    assert len(ids) == 100
    assert sum(film["tier"] == "S" for film in films) == 50
    assert sum(film["tier"] == "A" for film in films) == 50
    assert {f"{1970 + index % 50}_S_{index:03d}" for index in range(50)} <= ids
    assert all(set(film) == _TRADITIONAL_FILM_FIELDS for film in films)
    assert all(film["poster_url"] == f"/api/knowledge/posters/{film['movie_id']}" for film in films)
    assert all(film["category_id"] for film in films)
    assert len(payload["categories"]) == 8
    assert {category["category_id"] for category in payload["categories"]} == {
        "wuxia",
        "action",
        "crime",
        "comedy",
        "romance",
        "fantasy",
        "new_century",
        "city",
    }
    assert sum(category["film_count"] for category in payload["categories"]) == 100


def test_poster_route_serves_only_known_local_movie_assets(knowledge_client: TestClient) -> None:
    response = knowledge_client.get("/api/knowledge/posters/1970_S_000")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.content.startswith(b"\xff\xd8\xff")

    assert knowledge_client.get("/api/knowledge/posters/2099_UNKNOWN_001").status_code == 404
    assert knowledge_client.get("/api/knowledge/posters/bad.id").status_code == 422
    assert knowledge_client.get("/api/knowledge/posters/..%2Fsecret").status_code in {404, 422}


def test_app_fails_closed_without_explicit_local_demo_settings(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="local-only"):
        create_knowledge_app({})

    with pytest.raises(RuntimeError, match="required"):
        create_knowledge_app({"HK_MOVIE_KNOWLEDGE_DEMO": "1"})


def test_app_rejects_non_loopback_clients(knowledge_client: TestClient) -> None:
    remote_client = TestClient(knowledge_client.app, client=("192.0.2.10", 50000))
    loopback_client = TestClient(knowledge_client.app, client=("127.0.0.1", 50000))

    assert remote_client.get("/api/knowledge/catalog").status_code == 403
    assert loopback_client.get("/api/knowledge/catalog").status_code == 200


@pytest.mark.parametrize("table_name", ["movies.parquet", "movie_tiers.parquet"])
def test_catalog_rejects_duplicate_governed_movie_ids(tmp_path: Path, table_name: str) -> None:
    release_root = tmp_path / "release"
    poster_root = tmp_path / "posters"
    _write_release(release_root, poster_root)
    table_path = release_root / table_name
    rows = pq.read_table(table_path).to_pylist()
    rows.append(dict(rows[0]))
    pq.write_table(pa.Table.from_pylist(rows), table_path)

    with pytest.raises(RuntimeError, match="duplicate movie_id"):
        create_knowledge_app(
            {
                "HK_MOVIE_KNOWLEDGE_DEMO": "1",
                "HK_MOVIE_RELEASE_ROOT": str(release_root),
                "HK_MOVIE_POSTER_ROOT": str(poster_root),
            }
        )


def test_catalog_resolves_the_reviewed_archive_subdirectories_without_recursive_search(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "release"
    poster_root = tmp_path / "archive"
    _write_release(release_root, poster_root)
    early_root = poster_root / "1-1500posters"
    later_root = poster_root / "posters" / "posters"
    early_root.mkdir(parents=True)
    later_root.mkdir(parents=True)
    for poster in list(poster_root.glob("*.jpg")):
        destination = early_root if "_S_" in poster.stem else later_root
        poster.replace(destination / poster.name)

    app = create_knowledge_app(
        {
            "HK_MOVIE_KNOWLEDGE_DEMO": "1",
            "HK_MOVIE_RELEASE_ROOT": str(release_root),
            "HK_MOVIE_POSTER_ROOT": str(poster_root),
        }
    )
    response = TestClient(app).get("/api/knowledge/catalog")

    assert response.status_code == 200
    assert response.json()["total"] == 100


@pytest.mark.skipif(
    not os.environ.get("HK_MOVIE_REAL_POSTER_ROOT"),
    reason="real poster archive is an explicit local-only validation input",
)
def test_real_release_contains_every_s_film_fifty_a_films_and_one_hundred_posters() -> None:
    release_root = Path(
        os.environ.get("HK_MOVIE_REAL_RELEASE_ROOT", "data/release/v1.2")
    ).resolve()
    poster_root = Path(os.environ["HK_MOVIE_REAL_POSTER_ROOT"]).resolve()
    app = create_knowledge_app(
        {
            "HK_MOVIE_KNOWLEDGE_DEMO": "1",
            "HK_MOVIE_RELEASE_ROOT": str(release_root),
            "HK_MOVIE_POSTER_ROOT": str(poster_root),
        }
    )
    client = TestClient(app)
    payload = client.get("/api/knowledge/catalog").json()
    films = payload["films"]
    expected_s_ids = {
        str(row["movie_id"])
        for row in pq.read_table(release_root / "movie_tiers.parquet").to_pylist()
        if row["tier"] == "S"
    }

    assert {film["movie_id"] for film in films if film["tier"] == "S"} == expected_s_ids
    assert Counter(film["tier"] for film in films) == {"S": 50, "A": 50}
    assert all(client.get(film["poster_url"]).status_code == 200 for film in films)


def test_governed_release_has_exactly_fifty_unique_s_ids() -> None:
    release_root = Path(
        os.environ.get("HK_MOVIE_REAL_RELEASE_ROOT", "data/release/v1.2")
    ).resolve()
    tier_rows = pq.read_table(release_root / "movie_tiers.parquet", columns=["movie_id", "tier"]).to_pylist()
    tier_ids = [str(row["movie_id"]) for row in tier_rows]
    s_ids = [str(row["movie_id"]) for row in tier_rows if str(row["tier"]).upper() == "S"]

    assert len(tier_ids) == len(set(tier_ids))
    assert len(s_ids) == len(set(s_ids)) == 50
