"""Canonical, projection-bound signed cursors for graph query pagination."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from urllib.parse import unquote_to_bytes

from .kg_canonical import canonical_json_bytes, genre_entity_id

_CURSOR_KEY_DOMAIN = b"hk-movie-kg/cursor-key/v1"
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,1024}\Z")
_ENDPOINT_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_ENDPOINTS = {"search", "neighborhood"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_MOVIE_ID_RE = re.compile(r"movie:[A-Za-z0-9._~-]+\Z")
_PERSON_ID_RE = re.compile(r"person-name:[0-9a-f]{64}\Z")
_GENRE_ID_RE = re.compile(r"genre:(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+\Z")
_PAYLOAD_KEYS = {
    "version",
    "endpoint",
    "projection_digest",
    "query_fingerprint",
    "page_size",
    "last_sort_key",
    "issued_at",
    "expires_at",
}
_MAX_SAFE_INTEGER = (1 << 53) - 1


class GraphCursorError(ValueError):
    """Raised when a graph cursor cannot be safely accepted."""


def derive_graph_cursor_key(access_key: str) -> bytes:
    """Derive the fixed graph-cursor subkey without reusing the access key directly."""

    if not isinstance(access_key, str):
        raise TypeError("access key must be a string")
    if not access_key:
        raise ValueError("access key must not be empty")
    try:
        secret = access_key.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError("access key must be valid UTF-8") from None
    return hmac.new(secret, _CURSOR_KEY_DOMAIN, hashlib.sha256).digest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise GraphCursorError("cursor payload is invalid")
        result[key] = value
    return result


def _sha256(name: str, value: object) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise GraphCursorError(f"cursor {name} is invalid")
    return value


def _endpoint(value: object) -> str:
    if type(value) is not str or _ENDPOINT_RE.fullmatch(value) is None or value not in _ENDPOINTS:
        raise GraphCursorError("cursor endpoint is invalid")
    return value


def _page_size(value: object, endpoint: str) -> int:
    maximum = 20 if endpoint == "search" else 30
    if type(value) is not int or not 1 <= value <= maximum:
        raise GraphCursorError("cursor page size is invalid")
    return value


def _timestamp(name: str, value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_SAFE_INTEGER:
        raise GraphCursorError(f"cursor {name} is invalid")
    return value


_PATH_LIKE_GENRE_TOKENS = {"/", "\\", "\uff0f", "\uff3c", "\u2215", "\u2044", "\u29f5"}


def validate_graph_entity_id(value: object) -> tuple[str, str]:
    """Validate a graph entity ID with strict decoding and canonical round trips."""

    if type(value) is not str:
        raise GraphCursorError("graph entity ID is invalid")
    try:
        encoded = value.encode("ascii", errors="strict")
    except UnicodeEncodeError:
        raise GraphCursorError("graph entity ID is invalid") from None
    if len(encoded) > 256:
        raise GraphCursorError("graph entity ID is invalid")
    if _MOVIE_ID_RE.fullmatch(value):
        movie_id = value.removeprefix("movie:")
        if movie_id in {".", ".."}:
            raise GraphCursorError("graph entity ID is invalid")
        return value, "movie"
    if _PERSON_ID_RE.fullmatch(value):
        return value, "person"
    if _GENRE_ID_RE.fullmatch(value):
        encoded_token = value.removeprefix("genre:")
        try:
            token = unquote_to_bytes(encoded_token).decode("utf-8", errors="strict")
        except (UnicodeDecodeError, ValueError):
            raise GraphCursorError("graph entity ID is invalid") from None
        try:
            canonical_id = genre_entity_id(token)
        except (TypeError, ValueError):
            raise GraphCursorError("graph entity ID is invalid") from None
        if (
            token in {".", ".."}
            or any(separator in token for separator in _PATH_LIKE_GENRE_TOKENS)
            or canonical_id != value
        ):
            raise GraphCursorError("graph entity ID is invalid")
        return value, "genre"
    raise GraphCursorError("graph entity ID is invalid")


def _entity_kind(value: object) -> str | None:
    try:
        return validate_graph_entity_id(value)[1]
    except GraphCursorError:
        return None


def _canonical_label(value: object, *, allow_empty: bool) -> str:
    if type(value) is not str:
        raise GraphCursorError("cursor sort key is invalid")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise GraphCursorError("cursor sort key is invalid") from None
    if (
        (not value and not allow_empty)
        or len(value) > 256
        or len(encoded) > 1_024
        or value != unicodedata.normalize("NFC", value).strip()
    ):
        raise GraphCursorError("cursor sort key is invalid")
    return value


def validate_graph_cursor_sort_key(endpoint: str, value: object) -> tuple[object, ...]:
    """Validate and freeze the endpoint-specific server continuation key."""

    safe_endpoint = _endpoint(endpoint)
    if not isinstance(value, (tuple, list)):
        raise GraphCursorError("cursor sort key is invalid")
    items = tuple(value)
    if safe_endpoint == "search":
        if len(items) != 4:
            raise GraphCursorError("cursor sort key is invalid")
        rank, entity_type, label, entity_id = items
        kind = _entity_kind(entity_id)
        if (
            type(rank) is not int
            or rank not in range(4)
            or entity_type not in {"movie", "person", "genre"}
            or kind != entity_type
        ):
            raise GraphCursorError("cursor sort key is invalid")
        return rank, entity_type, _canonical_label(label, allow_empty=False), entity_id
    if len(items) != 5:
        raise GraphCursorError("cursor sort key is invalid")
    rank, null_rank, date_rank, label, entity_id = items
    kind = _entity_kind(entity_id)
    if (
        type(rank) is not int
        or rank not in {0, 1, 2}
        or type(null_rank) is not int
        or null_rank not in {0, 1}
        or type(date_rank) is not int
        or not -_MAX_SAFE_INTEGER <= date_rank <= _MAX_SAFE_INTEGER
    ):
        raise GraphCursorError("cursor sort key is invalid")
    safe_label = _canonical_label(label, allow_empty=rank == 0)
    if rank == 0:
        valid_date = null_rank == 1 and date_rank == 0
        if null_rank == 0 and date_rank < 0:
            digits = str(-date_rank)
            if len(digits) == 8:
                try:
                    date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
                except ValueError:
                    pass
                else:
                    valid_date = True
        if kind != "movie" or safe_label != "" or not valid_date:
            raise GraphCursorError("cursor sort key is invalid")
    elif (
        kind != ("person" if rank == 1 else "genre")
        or null_rank != 0
        or date_rank != 0
        or not safe_label
    ):
        raise GraphCursorError("cursor sort key is invalid")
    return rank, null_rank, date_rank, safe_label, entity_id


class GraphCursorCodec:
    """Encode and decode short-lived opaque graph cursors."""

    __slots__ = ("__key", "_clock", "_ttl_seconds")

    def __init__(
        self,
        key: bytes,
        ttl_seconds: int = 600,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(key, bytes) or len(key) != hashlib.sha256().digest_size:
            raise ValueError("cursor key must be exactly 32 bytes")
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 600:
            raise ValueError("cursor TTL must be an integer from 1 through 600")
        if not callable(clock):
            raise TypeError("cursor clock must be callable")
        self.__key = key
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    def __repr__(self) -> str:
        return f"GraphCursorCodec(ttl_seconds={self._ttl_seconds}, key=<redacted>)"

    def _now(self) -> int:
        try:
            value = self._clock()
        except Exception:  # noqa: BLE001 - injected clocks cross a redacted boundary
            raise GraphCursorError("cursor clock is unavailable") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise GraphCursorError("cursor clock is invalid")
        try:
            numeric = float(value)
        except Exception:  # noqa: BLE001 - injected numeric subclasses must stay redacted
            raise GraphCursorError("cursor clock is invalid") from None
        if not math.isfinite(numeric) or numeric < 0 or numeric > _MAX_SAFE_INTEGER:
            raise GraphCursorError("cursor clock is invalid")
        return math.floor(numeric)

    def encode(
        self,
        *,
        endpoint: str,
        projection_digest: str,
        query_fingerprint: str,
        page_size: int,
        last_sort_key: Sequence[object],
    ) -> str:
        safe_endpoint = _endpoint(endpoint)
        safe_projection = _sha256("projection digest", projection_digest)
        safe_fingerprint = _sha256("query fingerprint", query_fingerprint)
        safe_page_size = _page_size(page_size, safe_endpoint)
        safe_sort_key = validate_graph_cursor_sort_key(safe_endpoint, last_sort_key)
        issued_at = self._now()
        expires_at = issued_at + self._ttl_seconds
        if expires_at > _MAX_SAFE_INTEGER:
            raise GraphCursorError("cursor clock is invalid")
        payload = {
            "version": 1,
            "endpoint": safe_endpoint,
            "projection_digest": safe_projection,
            "query_fingerprint": safe_fingerprint,
            "page_size": safe_page_size,
            "last_sort_key": safe_sort_key,
            "issued_at": issued_at,
            "expires_at": expires_at,
        }
        payload_bytes = canonical_json_bytes(payload)
        tag = hmac.new(self.__key, payload_bytes, hashlib.sha256).digest()
        token = base64.urlsafe_b64encode(payload_bytes + tag).rstrip(b"=").decode("ascii")
        if len(token) > 1_024:
            raise GraphCursorError("cursor payload is too large")
        return token

    def decode(
        self,
        token: str,
        *,
        endpoint: str,
        projection_digest: str,
        query_fingerprint: str,
        page_size: int,
    ) -> tuple[object, ...]:
        expected_endpoint = _endpoint(endpoint)
        expected_projection = _sha256("projection digest", projection_digest)
        expected_fingerprint = _sha256("query fingerprint", query_fingerprint)
        expected_page_size = _page_size(page_size, expected_endpoint)
        if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
            raise GraphCursorError("cursor token is invalid")
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (ValueError, binascii.Error):
            raise GraphCursorError("cursor token is invalid") from None
        canonical_token = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        if canonical_token != token or len(raw) <= hashlib.sha256().digest_size:
            raise GraphCursorError("cursor token is invalid")
        payload_bytes = raw[: -hashlib.sha256().digest_size]
        supplied_tag = raw[-hashlib.sha256().digest_size :]
        expected_tag = hmac.new(self.__key, payload_bytes, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied_tag, expected_tag):
            raise GraphCursorError("cursor signature is invalid")
        try:
            payload = json.loads(payload_bytes, object_pairs_hook=_unique_object)
        except (GraphCursorError, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
            raise GraphCursorError("cursor payload is invalid") from None
        if not isinstance(payload, Mapping) or set(payload) != _PAYLOAD_KEYS:
            raise GraphCursorError("cursor payload is invalid")
        try:
            canonical_payload = canonical_json_bytes(payload)
        except (TypeError, ValueError, UnicodeEncodeError):
            raise GraphCursorError("cursor payload is invalid") from None
        if canonical_payload != payload_bytes:
            raise GraphCursorError("cursor payload is invalid")
        if type(payload["version"]) is not int or payload["version"] != 1:
            raise GraphCursorError("cursor version is invalid")
        actual_endpoint = _endpoint(payload["endpoint"])
        actual_projection = _sha256("projection digest", payload["projection_digest"])
        actual_fingerprint = _sha256("query fingerprint", payload["query_fingerprint"])
        actual_page_size = _page_size(payload["page_size"], actual_endpoint)
        issued_at = _timestamp("issued time", payload["issued_at"])
        expires_at = _timestamp("expiry time", payload["expires_at"])
        sort_key = validate_graph_cursor_sort_key(actual_endpoint, payload["last_sort_key"])
        if actual_endpoint != expected_endpoint:
            raise GraphCursorError("cursor endpoint does not match")
        if actual_projection != expected_projection:
            raise GraphCursorError("cursor projection does not match")
        if actual_fingerprint != expected_fingerprint:
            raise GraphCursorError("cursor query does not match")
        if actual_page_size != expected_page_size:
            raise GraphCursorError("cursor page size does not match")
        span = expires_at - issued_at
        if span <= 0 or span > min(600, self._ttl_seconds):
            raise GraphCursorError("cursor lifetime is invalid")
        now = self._now()
        if issued_at > now:
            raise GraphCursorError("cursor was issued in the future")
        if now > expires_at:
            raise GraphCursorError("cursor has expired")
        return sort_key
