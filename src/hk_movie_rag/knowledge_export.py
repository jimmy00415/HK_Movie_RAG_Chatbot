"""Fail-closed authority loader for public Knowledge Gallery publication."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
        if (
            not _valid_film_ids(requested_film_ids)
            or not _valid_poster_digests(requested_poster_digests, requested_film_ids)
        ):
            raise PublicationAuthorityError(_INVALID_AUTHORITY)
        parsed = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(parsed, dict) or (
            set(parsed) != _REQUIRED_FIELDS
            and set(parsed) != _REQUIRED_FIELDS | _OPTIONAL_FIELDS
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
        if authority_film_ids != requested_film_ids or authority_poster_digests != requested_poster_digests:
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
