"""Fail-closed authority and deterministic public Knowledge Gallery exporter."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from .knowledge_demo import _MOVIE_ID, _KnowledgeSettings, _load_catalog

_INVALID_AUTHORITY = "knowledge gallery publication authority is invalid"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_FIELDS = {
    "approval_confirmed_on",
    "approval_scope",
    "film_ids",
    "poster_sha256",
    "publication_mode",
    "publication_surface",
    "release_version",
    "schema_version",
    "status",
}
_OPTIONAL_FIELDS = {"expires_on"}
_EXPECTED_VALUES = {
    "approval_confirmed_on": "2026-08-23",
    "approval_scope": "selected_100_film_gallery_and_posters",
    "publication_mode": "public_anonymous",
    "publication_surface": "https://motionexpai.com/knowledge/",
    "release_version": "v1.2",
    "schema_version": "knowledge-gallery-publication-authority/v1",
    "status": "active",
}
_SNAPSHOT_SCHEMA = "knowledge-gallery-snapshot/v1"
_EXPECTED_CATEGORY_IDS = (
    "wuxia",
    "action",
    "crime",
    "comedy",
    "romance",
    "fantasy",
    "new_century",
    "city",
)
_IMAGE_TYPES = {
    "jpeg": ({".jpg", ".jpeg"}, "image/jpeg"),
    "png": ({".png"}, "image/png"),
    "webp": ({".webp"}, "image/webp"),
}
_STATIC_ROOT = Path(__file__).parent / "static"


class PublicationAuthorityError(RuntimeError):
    """Raised when public Gallery publication has no valid authority."""


def _reject_duplicate_keys(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        value[key] = item
    return value


def _reject_json_constant(_value: str) -> None:
    raise PublicationAuthorityError(_INVALID_AUTHORITY)


def _valid_film_ids(film_ids: object) -> bool:
    return (
        isinstance(film_ids, list)
        and len(film_ids) == 100
        and all(isinstance(film_id, str) and film_id for film_id in film_ids)
        and len(film_ids) == len(set(film_ids))
    )


def _valid_poster_digests(value: object, film_ids: Sequence[str]) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == set(film_ids)
        and all(isinstance(key, str) for key in value)
        and all(isinstance(digest, str) and _SHA256.fullmatch(digest) for digest in value.values())
    )


def load_publication_authority(
    path: Path,
    *,
    film_ids: Sequence[str],
    poster_digests: Mapping[str, str],
) -> dict[str, object]:
    """Load an active public authority only for the exact Gallery selection."""

    try:
        requested_film_ids = list(film_ids)
        requested_poster_digests = dict(poster_digests)
        if not _valid_film_ids(requested_film_ids) or not _valid_poster_digests(
            requested_poster_digests, requested_film_ids
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        parsed = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(parsed, dict) or (
            set(parsed) != _REQUIRED_FIELDS and set(parsed) != _REQUIRED_FIELDS | _OPTIONAL_FIELDS
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        if any(parsed[field] != expected for field, expected in _EXPECTED_VALUES.items()):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        authority_film_ids = parsed["film_ids"]
        authority_poster_digests = parsed["poster_sha256"]
        if not _valid_film_ids(authority_film_ids) or not _valid_poster_digests(
            authority_poster_digests, authority_film_ids
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        if (
            authority_film_ids != requested_film_ids
            or authority_poster_digests != requested_poster_digests
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        expiry = parsed.get("expires_on")
        if expiry is not None and (
            not isinstance(expiry, str)
            or datetime.fromisoformat(expiry).date() < datetime.now(UTC).date()
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        return parsed
    except PublicationAuthorityError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise PublicationAuthorityError(_INVALID_AUTHORITY) from None


def export_knowledge_snapshot(
    *,
    release_root: Path,
    poster_root: Path,
    authority_path: Path,
    output_root: Path,
    source_commit: str,
) -> dict[str, object]:
    """Build, validate, and atomically publish a fresh deterministic public snapshot."""

    if not source_commit or not source_commit.strip():
        raise RuntimeError("knowledge gallery source commit is required")
    if output_root.is_symlink() or output_root.exists():
        raise RuntimeError("knowledge gallery snapshot output already exists")
    output_root = output_root.resolve()
    if output_root.exists() or output_root.is_symlink():
        raise RuntimeError("knowledge gallery snapshot output already exists")
    release_manifest_path = release_root / "release_manifest.json"
    if not release_manifest_path.is_file():
        raise RuntimeError("knowledge gallery release manifest is unavailable")
    catalog = _load_catalog(
        _KnowledgeSettings(
            release_root=release_root.resolve(strict=True),
            poster_root=poster_root.resolve(strict=True),
        )
    )
    catalog_films = catalog.payload["films"]
    if not isinstance(catalog_films, list) or not all(
        isinstance(film, dict) for film in catalog_films
    ):
        raise TypeError("knowledge gallery catalog is invalid")
    film_ids = [str(film["movie_id"]) for film in catalog_films]
    poster_assets: dict[str, tuple[Path, bytes, str, str]] = {}
    poster_digests: dict[str, str] = {}
    for movie_id in film_ids:
        poster_path = catalog.poster_paths[movie_id]
        poster_bytes = poster_path.read_bytes()
        extension, mime = _validated_image_type(poster_path, poster_bytes)
        digest = _sha256(poster_bytes)
        poster_assets[movie_id] = (poster_path, poster_bytes, extension, mime)
        poster_digests[movie_id] = digest
    load_publication_authority(
        authority_path,
        film_ids=film_ids,
        poster_digests=poster_digests,
    )

    output_root.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{output_root.name}.staging-", dir=output_root.parent)
    )
    try:
        manifest = _write_snapshot(
            staging_root=staging_root,
            catalog_payload=catalog.payload,
            poster_assets=poster_assets,
            poster_digests=poster_digests,
            authority_path=authority_path,
            release_manifest_path=release_manifest_path,
            source_commit=source_commit.strip(),
        )
        validated = validate_knowledge_snapshot(staging_root)
        if validated != manifest:
            raise RuntimeError("knowledge gallery snapshot manifest validation failed")
        if output_root.exists() or output_root.is_symlink():
            raise RuntimeError("knowledge gallery snapshot output already exists")
        os.replace(staging_root, output_root)
        return manifest
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root)


def validate_knowledge_snapshot(snapshot_root: Path) -> dict[str, object]:
    """Verify every manifest-bound file and the public relative-URL contract."""

    failure = RuntimeError("knowledge gallery snapshot manifest validation failed")
    try:
        root = snapshot_root.resolve(strict=True)
        manifest = json.loads(
            (root / "snapshot-manifest.json").read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(manifest, dict) or set(manifest) != {
            "authority_sha256",
            "counts",
            "files",
            "release_manifest_sha256",
            "schema_version",
            "source_commit",
        }:
            raise failure
        if manifest["schema_version"] != _SNAPSHOT_SCHEMA:
            raise failure
        entries = manifest["files"]
        if not isinstance(entries, list) or len(entries) != 104:
            raise failure
        listed_paths: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"bytes", "mime", "path", "sha256"}:
                raise failure
            relative = entry["path"]
            if not isinstance(relative, str) or not _is_safe_relative_url(relative):
                raise failure
            if relative == "snapshot-manifest.json" or relative in listed_paths:
                raise failure
            listed_paths.add(relative)
            path = (root / Path(relative)).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                raise failure
            content = path.read_bytes()
            if entry["bytes"] != len(content) or entry["sha256"] != _sha256(content):
                raise failure
            if entry["mime"] != _mime_for(relative, content):
                raise failure
        actual_paths = {
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and path.name != "snapshot-manifest.json"
        }
        if listed_paths != actual_paths:
            raise failure
        counts = manifest["counts"]
        if counts != {"films": 100, "posters": 100, "files": 104}:
            raise failure
        catalog_entry = next(
            entry
            for entry in entries
            if re.fullmatch(r"catalog\.[0-9a-f]{12}\.json", entry["path"])
        )
        catalog = json.loads((root / catalog_entry["path"]).read_text(encoding="utf-8"))
        _validate_catalog_contract(catalog, listed_paths=listed_paths, root=root)
        html_references = _validate_html_urls(
            (root / "index.html").read_text(encoding="utf-8"),
            allowed_paths=listed_paths,
        )
        expected_html_references = {
            catalog_entry["path"],
            next(entry["path"] for entry in entries if entry["path"].endswith(".css")),
            next(entry["path"] for entry in entries if entry["path"].endswith(".js")),
        }
        if html_references != expected_html_references:
            raise failure
        return manifest
    except RuntimeError:
        raise
    except (KeyError, OSError, StopIteration, TypeError, ValueError, json.JSONDecodeError):
        raise failure from None


def _write_snapshot(
    *,
    staging_root: Path,
    catalog_payload: Mapping[str, object],
    poster_assets: Mapping[str, tuple[Path, bytes, str, str]],
    poster_digests: Mapping[str, str],
    authority_path: Path,
    release_manifest_path: Path,
    source_commit: str,
) -> dict[str, object]:
    posters_root = staging_root / "posters"
    posters_root.mkdir()
    public_catalog = copy.deepcopy(dict(catalog_payload))
    films = public_catalog["films"]
    if not isinstance(films, list):
        raise TypeError("knowledge gallery catalog is invalid")
    for film in films:
        if not isinstance(film, dict):
            raise TypeError("knowledge gallery catalog is invalid")
        movie_id = str(film["movie_id"])
        _source, content, extension, _mime = poster_assets[movie_id]
        public_extension = ".jpg" if extension == ".jpeg" else extension
        poster_name = f"{movie_id}.{poster_digests[movie_id][:12]}{public_extension}"
        (posters_root / poster_name).write_bytes(content)
        film["poster_url"] = f"posters/{poster_name}"

    catalog_bytes = _stable_json(public_catalog)
    catalog_name = f"catalog.{_sha256(catalog_bytes)[:12]}.json"
    (staging_root / catalog_name).write_bytes(catalog_bytes)
    javascript = (_STATIC_ROOT / "knowledge.js").read_bytes()
    stylesheet = (_STATIC_ROOT / "knowledge.css").read_bytes()
    javascript_name = f"knowledge.{_sha256(javascript)[:12]}.js"
    stylesheet_name = f"knowledge.{_sha256(stylesheet)[:12]}.css"
    (staging_root / javascript_name).write_bytes(javascript)
    (staging_root / stylesheet_name).write_bytes(stylesheet)
    html = (_STATIC_ROOT / "knowledge.html").read_text(encoding="utf-8")
    html = html.replace(
        '<meta name="knowledge-catalog" content="/api/knowledge/catalog">',
        f'<meta name="knowledge-catalog" content="{catalog_name}">',
    )
    html = html.replace('href="/static/knowledge.css"', f'href="{stylesheet_name}"')
    html = html.replace('src="/static/knowledge.js"', f'src="{javascript_name}"')
    _validate_html_urls(html)
    (staging_root / "index.html").write_text(html, encoding="utf-8", newline="\n")

    entries = [
        _manifest_entry(path, staging_root)
        for path in sorted(staging_root.rglob("*"))
        if path.is_file()
    ]
    manifest: dict[str, object] = {
        "authority_sha256": _sha256(authority_path.read_bytes()),
        "counts": {"films": 100, "posters": 100, "files": len(entries)},
        "files": entries,
        "release_manifest_sha256": _sha256(release_manifest_path.read_bytes()),
        "schema_version": _SNAPSHOT_SCHEMA,
        "source_commit": source_commit,
    }
    (staging_root / "snapshot-manifest.json").write_bytes(_stable_json(manifest))
    return manifest


def _manifest_entry(path: Path, root: Path) -> dict[str, object]:
    content = path.read_bytes()
    relative = path.relative_to(root).as_posix()
    return {
        "bytes": len(content),
        "mime": _mime_for(relative, content),
        "path": relative,
        "sha256": _sha256(content),
    }


def _validate_catalog_contract(catalog: object, *, listed_paths: set[str], root: Path) -> None:
    failure = RuntimeError("knowledge gallery snapshot manifest validation failed")
    if not isinstance(catalog, dict) or catalog.get("total") != 100:
        raise failure
    films = catalog.get("films")
    categories = catalog.get("categories")
    if not isinstance(films, list) or len(films) != 100:
        raise failure
    if not isinstance(categories, list) or len(categories) != len(_EXPECTED_CATEGORY_IDS):
        raise failure
    if not all(isinstance(film, dict) for film in films) or not all(
        isinstance(category, dict) for category in categories
    ):
        raise failure

    movie_ids = [film.get("movie_id") for film in films]
    if any(
        not isinstance(movie_id, str) or _MOVIE_ID.fullmatch(movie_id) is None
        for movie_id in movie_ids
    ):
        raise failure
    if len(set(movie_ids)) != 100:
        raise failure
    if Counter(film.get("tier") for film in films) != Counter({"S": 50, "A": 50}):
        raise failure

    category_ids = [category.get("category_id") for category in categories]
    if len(set(category_ids)) != len(_EXPECTED_CATEGORY_IDS) or set(category_ids) != set(
        _EXPECTED_CATEGORY_IDS
    ):
        raise failure
    actual_counts = Counter(film.get("category_id") for film in films)
    if set(actual_counts) != set(_EXPECTED_CATEGORY_IDS):
        raise failure
    for category in categories:
        category_id = category["category_id"]
        declared_count = category.get("film_count")
        if (
            not isinstance(declared_count, int)
            or isinstance(declared_count, bool)
            or declared_count <= 0
            or declared_count != actual_counts[category_id]
        ):
            raise failure
    manifest_poster_paths = {
        relative for relative in listed_paths if relative.startswith("posters/")
    }
    catalog_poster_paths: set[str] = set()
    for film, movie_id in zip(films, movie_ids, strict=True):
        poster_url = film.get("poster_url")
        if (
            not isinstance(poster_url, str)
            or not _is_safe_relative_url(poster_url)
            or poster_url not in manifest_poster_paths
            or re.fullmatch(
                rf"posters/{re.escape(movie_id)}\.[0-9a-f]{{12}}\.(?:jpg|png|webp)",
                poster_url,
            )
            is None
        ):
            raise failure
        poster_path = (root / Path(poster_url)).resolve(strict=True)
        if not poster_path.is_relative_to(root) or not poster_path.is_file():
            raise failure
        catalog_poster_paths.add(poster_url)
    if catalog_poster_paths != manifest_poster_paths:
        raise failure


def _mime_for(relative: str, content: bytes) -> str:
    suffix = Path(relative).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
        _extension, mime = _validated_image_type(Path(relative), content)
        return mime
    return {
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
    }[suffix]


def _validated_image_type(path: Path, content: bytes) -> tuple[str, str]:
    if content.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        kind = "webp"
    else:
        raise RuntimeError("knowledge gallery poster image type is unsupported")
    extensions, mime = _IMAGE_TYPES[kind]
    extension = path.suffix.lower()
    if extension not in extensions:
        raise RuntimeError("knowledge gallery poster image extension does not match content")
    try:
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            image.verify()
        if width <= 0 or height <= 0:
            raise RuntimeError("knowledge gallery poster image dimensions are invalid")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("knowledge gallery poster image is invalid") from exc
    return extension, mime


class _UrlContractParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.references: set[str] = set()
        self._script_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attribute_names = [name.casefold() for name, _value in attrs]
        if len(attribute_names) != len(set(attribute_names)):
            raise RuntimeError("knowledge gallery snapshot manifest validation failed")
        values = dict(attrs)
        if tag.casefold() == "style" or any(
            name == "style" or name.startswith("on") for name in attribute_names
        ):
            raise RuntimeError("knowledge gallery snapshot manifest validation failed")
        if tag.casefold() == "script":
            self._script_depth += 1
            if not values.get("src"):
                raise RuntimeError("knowledge gallery snapshot manifest validation failed")
        for attribute in ("href", "src"):
            value = values.get(attribute)
            if value is not None and not _is_safe_relative_url(value):
                raise RuntimeError("knowledge gallery snapshot manifest validation failed")
            if value is not None:
                self.references.add(value)
        if tag == "meta" and values.get("name") == "knowledge-catalog":
            value = values.get("content")
            if value is None or not _is_safe_relative_url(value):
                raise RuntimeError("knowledge gallery snapshot manifest validation failed")
            self.references.add(value)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "script" and self._script_depth:
            self._script_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._script_depth and data.strip():
            raise RuntimeError("knowledge gallery snapshot manifest validation failed")


def _validate_html_urls(html: str, *, allowed_paths: set[str] | None = None) -> set[str]:
    parser = _UrlContractParser()
    parser.feed(html)
    parser.close()
    if allowed_paths is not None and not parser.references <= allowed_paths:
        raise RuntimeError("knowledge gallery snapshot manifest validation failed")
    return parser.references


def _is_safe_relative_url(value: str) -> bool:
    normalized = value.replace("\\", "/")
    return bool(
        normalized
        and not normalized.startswith(("/", "//", "#"))
        and ":" not in normalized
        and all(part not in {"", ".", ".."} for part in normalized.split("/"))
    )


def _stable_json(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
