"""Standalone local-only Knowledge Gallery for the governed v1.2 movie release."""

from __future__ import annotations

import mimetypes
import os
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib import resources
from ipaddress import ip_address
from pathlib import Path

import pyarrow.parquet as pq
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi import Path as ApiPath
from fastapi.responses import FileResponse, RedirectResponse

_MOVIE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_POSTER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_POSTER_SUBDIRECTORIES = (
    Path("."),
    Path("1-1500posters"),
    Path("posters1"),
    Path("posters") / "posters",
)
_TRADITIONAL_FIELDS = (
    "movie_id",
    "chinese_title",
    "english_title",
    "release_date",
    "production_region",
    "director",
    "screenwriter",
    "cast",
    "genre",
    "runtime_minutes",
    "production_company",
)


@dataclass(frozen=True)
class _Category:
    category_id: str
    title: str
    description: str
    keywords: tuple[str, ...]


_CATEGORIES = (
    _Category(
        "wuxia",
        "江湖有多遠？",
        "刀光、門派與漂泊，把俠義寫成香港電影最自由的想像。",
        ("武俠", "武侠", "古裝", "古装", "江湖"),
    ),
    _Category(
        "action",
        "身體如何說故事？",
        "從拳腳到街頭追逐，動作不是插曲，而是一套節奏與性格。",
        ("動作", "动作", "功夫", "武術", "武术"),
    ),
    _Category(
        "crime",
        "城市的暗面在哪裡？",
        "警察、臥底與幫派在霓虹之下互相凝視，也重新定義忠誠。",
        ("犯罪", "警匪", "黑幫", "黑帮", "懸疑", "悬疑"),
    ),
    _Category(
        "comedy",
        "香港怎樣笑？",
        "機鋒、錯位與市井生命力，把速度變成一種獨有的喜劇語言。",
        ("喜劇", "喜剧"),
    ),
    _Category(
        "romance",
        "相遇之後留下甚麼？",
        "愛情穿過階級、時間與離散，映出城市最私密的情感地圖。",
        ("愛情", "爱情"),
    ),
    _Category(
        "fantasy",
        "現實可以被推多遠？",
        "鬼魅、奇想與驚慄打開日常的裂縫，讓不可能成為城市寓言。",
        ("奇幻", "恐怖", "驚悚", "惊悚", "鬼", "科幻"),
    ),
    _Category(
        "new_century",
        "千禧之後，香港如何入鏡？",
        "新的節奏、身份與製作尺度，延續也改寫這座電影城市。",
        (),
    ),
    _Category(
        "city",
        "一座城市如何記住自己？",
        "家庭、街道與日常選擇，構成香港電影最細微也最長久的記憶。",
        ("劇情", "剧情", "文藝", "文艺", "家庭"),
    ),
)


@dataclass(frozen=True)
class _KnowledgeSettings:
    release_root: Path
    poster_root: Path

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> _KnowledgeSettings:
        if environ.get("HK_MOVIE_KNOWLEDGE_DEMO") != "1" or environ.get("K_SERVICE"):
            raise RuntimeError("Knowledge Gallery is local-only")
        release_value = environ.get("HK_MOVIE_RELEASE_ROOT")
        poster_value = environ.get("HK_MOVIE_POSTER_ROOT")
        if not release_value or not poster_value:
            raise RuntimeError("required Knowledge Gallery roots are missing")
        release_root = Path(release_value).expanduser().resolve()
        poster_root = Path(poster_value).expanduser().resolve()
        if not release_root.is_dir() or not poster_root.is_dir():
            raise RuntimeError("required Knowledge Gallery roots are unavailable")
        return cls(release_root=release_root, poster_root=poster_root)


@dataclass(frozen=True)
class _KnowledgeCatalog:
    payload: dict[str, object]
    poster_paths: dict[str, Path]


def create_knowledge_app(environ: Mapping[str, str] | None = None) -> FastAPI:
    """Create the explicitly enabled loopback Knowledge Gallery application."""

    values = os.environ if environ is None else environ
    settings = _KnowledgeSettings.from_environ(values)
    catalog = _load_catalog(settings)
    application = FastAPI(
        title="HK Movie Knowledge Gallery",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @application.middleware("http")
    async def require_loopback(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        client_host = request.client.host if request.client is not None else ""
        if not _is_loopback_client(client_host):
            return Response(status_code=403, content="Knowledge Gallery is loopback-only")
        return await call_next(request)

    @application.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/knowledge", status_code=307)

    @application.get("/knowledge", include_in_schema=False)
    def knowledge_page() -> Response:
        return _static_response("knowledge.html", "text/html; charset=utf-8")

    @application.get("/static/knowledge.css", include_in_schema=False)
    def knowledge_styles() -> Response:
        return _static_response("knowledge.css", "text/css; charset=utf-8")

    @application.get("/static/knowledge.js", include_in_schema=False)
    def knowledge_script() -> Response:
        return _static_response("knowledge.js", "text/javascript; charset=utf-8")

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/knowledge/catalog")
    def knowledge_catalog() -> dict[str, object]:
        return catalog.payload

    movie_id_path = ApiPath(min_length=1, max_length=128, pattern=_MOVIE_ID.pattern)

    @application.get("/api/knowledge/posters/{movie_id}")
    def knowledge_poster(movie_id: str = movie_id_path) -> FileResponse:
        poster_path = catalog.poster_paths.get(movie_id)
        if poster_path is None or not poster_path.is_file():
            raise HTTPException(status_code=404, detail="poster not found")
        media_type = mimetypes.guess_type(poster_path.name)[0] or "application/octet-stream"
        return FileResponse(
            poster_path,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return application


def _load_catalog(settings: _KnowledgeSettings) -> _KnowledgeCatalog:
    movies_path = settings.release_root / "movies.parquet"
    tiers_path = settings.release_root / "movie_tiers.parquet"
    if not movies_path.is_file() or not tiers_path.is_file():
        raise RuntimeError("required Knowledge Gallery release tables are unavailable")

    movie_rows = pq.read_table(movies_path, columns=list(_TRADITIONAL_FIELDS)).to_pylist()
    tier_rows = pq.read_table(tiers_path, columns=["movie_id", "tier"]).to_pylist()
    _require_unique_movie_ids(movie_rows, "movies.parquet")
    _require_unique_movie_ids(tier_rows, "movie_tiers.parquet")
    tiers = {str(row["movie_id"]): str(row["tier"]).upper() for row in tier_rows}
    governed_s_ids = {movie_id for movie_id, tier in tiers.items() if tier == "S"}

    candidates: list[dict[str, object]] = []
    poster_paths: dict[str, Path] = {}
    for raw in movie_rows:
        movie_id = str(raw.get("movie_id") or "")
        tier = tiers.get(movie_id)
        if tier not in {"S", "A"} or _MOVIE_ID.fullmatch(movie_id) is None:
            continue
        poster_path = _resolve_poster(settings.poster_root, movie_id)
        if poster_path is None:
            continue
        row = {field: _clean_value(raw.get(field)) for field in _TRADITIONAL_FIELDS}
        row["tier"] = tier
        row["year"] = _release_year(str(row["release_date"]), movie_id)
        row["category_id"] = _category_for(row)
        row["poster_url"] = f"/api/knowledge/posters/{movie_id}"
        candidates.append(row)
        poster_paths[movie_id] = poster_path

    selected = _curate(candidates)
    selected_id_list = [str(film["movie_id"]) for film in selected]
    selected_ids = set(selected_id_list)
    selected_s_ids = {str(film["movie_id"]) for film in selected if film["tier"] == "S"}
    if len(selected) != 100 or len(selected_ids) != 100:
        raise RuntimeError("Knowledge Gallery requires exactly 100 unique selected movie IDs")
    if selected_s_ids != governed_s_ids:
        raise RuntimeError("Knowledge Gallery must include the exact governed S movie ID set")
    selected_posters = {
        movie_id: path for movie_id, path in poster_paths.items() if movie_id in selected_ids
    }
    counts = Counter(str(film["category_id"]) for film in selected)
    categories = [
        {
            "category_id": category.category_id,
            "title": category.title,
            "description": category.description,
            "film_count": counts[category.category_id],
        }
        for category in _CATEGORIES
    ]
    return _KnowledgeCatalog(
        payload={
            "title": "香港電影，如何被看見？",
            "subtitle": "100 部電影，八種觀看香港的方法",
            "total": len(selected),
            "categories": categories,
            "films": selected,
        },
        poster_paths=selected_posters,
    )


def _resolve_poster(poster_root: Path, movie_id: str) -> Path | None:
    for relative_directory in _POSTER_SUBDIRECTORIES:
        directory = (poster_root / relative_directory).resolve()
        if directory != poster_root and directory.parent != poster_root and directory.parent.parent != poster_root:
            continue
        for extension in _POSTER_EXTENSIONS:
            candidate = (directory / f"{movie_id}{extension}").resolve()
            if candidate.parent == directory and candidate.is_file():
                return candidate
    return None


def _clean_value(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _require_unique_movie_ids(rows: list[dict[str, object]], source: str) -> None:
    seen: set[str] = set()
    for row in rows:
        movie_id = str(row.get("movie_id") or "")
        if movie_id in seen:
            raise RuntimeError(f"{source} contains duplicate movie_id: {movie_id}")
        seen.add(movie_id)


def _is_loopback_client(host: str) -> bool:
    if host == "testclient":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped is not None and mapped.is_loopback


def _release_year(release_date: str, movie_id: str) -> str:
    match = re.search(r"(?:19|20)\d{2}", release_date)
    if match is None:
        match = re.match(r"(?:19|20)\d{2}", movie_id)
    return match.group(0) if match is not None else ""


def _category_for(movie: Mapping[str, object]) -> str:
    haystack = " ".join(
        str(movie.get(field) or "") for field in ("genre", "chinese_title", "english_title")
    ).casefold()
    for category in _CATEGORIES[:-2]:
        if any(keyword.casefold() in haystack for keyword in category.keywords):
            return category.category_id
    year = int(str(movie.get("year") or "0") or "0")
    if year >= 2000:
        return "new_century"
    return "city"


def _curate(candidates: list[dict[str, object]]) -> list[dict[str, object]]:
    s_films = [film for film in candidates if film["tier"] == "S"]
    a_films = [film for film in candidates if film["tier"] == "A"]
    if len(s_films) != 50:
        raise RuntimeError(f"Knowledge Gallery requires exactly 50 poster-ready S films; got {len(s_films)}")
    if len(a_films) < 50:
        raise RuntimeError(f"Knowledge Gallery requires 50 poster-ready A films; got {len(a_films)}")

    s_films.sort(key=_film_sort_key)
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for film in a_films:
        grouped[str(film["category_id"])].append(film)
    for films in grouped.values():
        films.sort(key=_film_sort_key)

    totals = Counter(str(film["category_id"]) for film in s_films)
    selected_a: list[dict[str, object]] = []
    while len(selected_a) < 50:
        available = [category for category in _CATEGORIES if grouped[category.category_id]]
        if not available:
            raise RuntimeError("Knowledge Gallery could not curate 50 A films")
        category = min(
            available,
            key=lambda item: (totals[item.category_id], _category_index(item.category_id)),
        )
        film = grouped[category.category_id].pop(0)
        selected_a.append(film)
        totals[category.category_id] += 1

    return sorted([*s_films, *selected_a], key=_film_sort_key)


def _film_sort_key(film: Mapping[str, object]) -> tuple[int, int, str]:
    completeness = sum(
        bool(str(film.get(field) or ""))
        for field in (
            "chinese_title",
            "english_title",
            "release_date",
            "director",
            "screenwriter",
            "cast",
            "genre",
            "runtime_minutes",
            "production_company",
        )
    )
    year = int(str(film.get("year") or "0") or "0")
    return (-completeness, -year, str(film["movie_id"]))


def _category_index(category_id: str) -> int:
    return next(
        index for index, category in enumerate(_CATEGORIES) if category.category_id == category_id
    )


def _static_response(resource_name: str, media_type: str) -> Response:
    try:
        body = resources.files("hk_movie_rag.static").joinpath(resource_name).read_bytes()
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        raise HTTPException(status_code=503, detail="Knowledge Gallery UI is unavailable") from None
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; img-src 'self'; script-src 'self'; style-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )
