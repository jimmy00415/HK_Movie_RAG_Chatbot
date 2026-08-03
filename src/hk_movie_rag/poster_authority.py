"""Strict loader for the restricted-demo poster-serving operator authority."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

POSTER_SERVING_AUTHORITY_SHA256 = (
    "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
)
_AUTHORITY_FILENAME = "poster_serving_authority_v1.json"
_INVALID_AUTHORITY = "poster serving authority is invalid"
_EXPECTED_PAYLOAD: dict[str, object] = {
    "access_mode": "restricted_demo",
    "approved_poster_objects": 4545,
    "decision": "authorized",
    "delivery_scope": "authenticated_same_origin_private_proxy",
    "derived_inventory_sha256": (
        "b754727129bc044b6c9da1e6db22067c8279c5e7f8dd41d0350e365376538154"
    ),
    "operator_permission_confirmed": True,
    "parent_release_manifest_sha256": (
        "cbd529e126e8b72dccac302d9746fcfa63318caecbcda24548c05e282e13f974"
    ),
    "primary_poster_rows": 4658,
    "rag_release_id": "v1.2-demo",
    "schema_version": "poster-serving-authority/v1",
    "source_rights_mutation": "forbidden",
    "source_rights_status": "unknown",
    "unavailable_poster_rows": 113,
}


class PosterAuthorityError(RuntimeError):
    """Raised when packaged serving authority is missing, malformed, or unapproved."""


@dataclass(frozen=True)
class PosterServingAuthority:
    """Exact non-secret operator decision for restricted poster delivery."""

    access_mode: str
    approved_poster_objects: int
    decision: str
    delivery_scope: str
    derived_inventory_sha256: str
    operator_permission_confirmed: bool
    parent_release_manifest_sha256: str
    primary_poster_rows: int
    rag_release_id: str
    schema_version: str
    source_rights_mutation: str
    source_rights_status: str
    unavailable_poster_rows: int
    artifact_sha256: str


def _read_authority_bytes() -> bytes:
    return files("hk_movie_rag.authorities").joinpath(_AUTHORITY_FILENAME).read_bytes()


def _reject_duplicate_keys(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        value[key] = item
    return value


def _reject_json_constant(_value: str) -> None:
    raise PosterAuthorityError(_INVALID_AUTHORITY)


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def load_poster_serving_authority() -> PosterServingAuthority:
    """Load only the exact reviewed v1 authority; coordinated drift still fails closed."""
    try:
        raw = _read_authority_bytes()
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(parsed, dict) or set(parsed) != set(_EXPECTED_PAYLOAD):
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        count_fields = (
            "approved_poster_objects",
            "primary_poster_rows",
            "unavailable_poster_rows",
        )
        if any(type(parsed[field_name]) is not int for field_name in count_fields):
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        if parsed["operator_permission_confirmed"] is not True:
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        if any(parsed[key] != expected for key, expected in _EXPECTED_PAYLOAD.items()):
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        canonical = _canonical_bytes(parsed)
        if raw != canonical + b"\n":
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        digest = hashlib.sha256(canonical).hexdigest()
        if digest != POSTER_SERVING_AUTHORITY_SHA256:
            raise PosterAuthorityError(_INVALID_AUTHORITY)
        return PosterServingAuthority(
            **parsed,
            artifact_sha256=digest,
        )
    except PosterAuthorityError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise PosterAuthorityError(_INVALID_AUTHORITY) from None
