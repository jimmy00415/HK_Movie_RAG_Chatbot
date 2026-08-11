from __future__ import annotations

import base64
import hashlib
import hmac
import json
import traceback
from collections.abc import Callable

import pytest

from hk_movie_rag.kg_cursor import (
    GraphCursorCodec,
    GraphCursorError,
    derive_graph_cursor_key,
)

KEY = bytes.fromhex("11" * 32)
PROJECTION_DIGEST = "a" * 64
QUERY_FINGERPRINT = "b" * 64


def _codec(now: float = 1_000.0, *, ttl: int = 600) -> GraphCursorCodec:
    return GraphCursorCodec(KEY, ttl_seconds=ttl, clock=lambda: now)


def _encode(codec: GraphCursorCodec | None = None) -> str:
    return (codec or _codec()).encode(
        endpoint="search",
        projection_digest=PROJECTION_DIGEST,
        query_fingerprint=QUERY_FINGERPRINT,
        page_size=20,
        last_sort_key=(1, "movie", "醉拳", "movie:1978_ZQ_001"),
    )


def _decode(codec: GraphCursorCodec, token: str) -> tuple[object, ...]:
    return codec.decode(
        token,
        endpoint="search",
        projection_digest=PROJECTION_DIGEST,
        query_fingerprint=QUERY_FINGERPRINT,
        page_size=20,
    )


def _token(payload_bytes: bytes, *, key: bytes = KEY) -> str:
    tag = hmac.new(key, payload_bytes, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload_bytes + tag).rstrip(b"=").decode("ascii")


def _payload(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "endpoint": "search",
        "expires_at": 1_600,
        "issued_at": 1_000,
        "last_sort_key": [1, "movie", "醉拳", "movie:1978_ZQ_001"],
        "page_size": 20,
        "projection_digest": PROJECTION_DIGEST,
        "query_fingerprint": QUERY_FINGERPRINT,
        "version": 1,
    }
    value.update(changes)
    return value


def _canonical_token(**changes: object) -> str:
    raw = json.dumps(
        _payload(**changes),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _token(raw)


def test_cursor_key_derivation_is_exact_domain_separated_hmac() -> None:
    access_key = "local-only-code-密鑰"
    expected = hmac.new(
        access_key.encode("utf-8"),
        b"hk-movie-kg/cursor-key/v1",
        hashlib.sha256,
    ).digest()

    assert derive_graph_cursor_key(access_key) == expected
    assert len(expected) == 32


@pytest.mark.parametrize("access_key", [None, b"secret", "", "\ud800"])
def test_cursor_key_derivation_rejects_invalid_secrets(access_key: object) -> None:
    with pytest.raises((TypeError, ValueError), match="access key"):
        derive_graph_cursor_key(access_key)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("key", "ttl"),
    [
        (b"short", 600),
        ("x" * 32, 600),
        (KEY, True),
        (KEY, 0),
        (KEY, 601),
        (KEY, 1.5),
    ],
)
def test_codec_rejects_invalid_key_and_ttl(key: object, ttl: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        GraphCursorCodec(key, ttl_seconds=ttl)  # type: ignore[arg-type]


def test_codec_repr_never_contains_secret_key() -> None:
    rendered = repr(_codec())

    assert KEY.hex() not in rendered
    assert repr(KEY) not in rendered
    assert "GraphCursorCodec" in rendered


def test_cursor_round_trip_is_canonical_immutable_and_boundary_inclusive() -> None:
    token = _encode()

    assert "=" not in token
    assert token.isascii()
    assert _decode(_codec(1_600.0), token) == (
        1,
        "movie",
        "醉拳",
        "movie:1978_ZQ_001",
    )
    with pytest.raises(GraphCursorError, match="expired"):
        _decode(_codec(1_601.0), token)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "=",
        "abc=",
        "+/",
        "é",
        "a" * 1_025,
        "A",
        "AA",
        "AAA",
        "AAAA",
    ],
)
def test_cursor_rejects_malformed_token_envelope(token: str) -> None:
    with pytest.raises(GraphCursorError, match="cursor"):
        _decode(_codec(), token)


def test_cursor_rejects_non_string_token() -> None:
    with pytest.raises(GraphCursorError, match="cursor"):
        _decode(_codec(), b"abc")  # type: ignore[arg-type]


def test_cursor_rejects_tag_and_payload_tampering() -> None:
    token = _encode()
    raw = bytearray(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    tampered_payload = bytearray(raw)
    tampered_payload[0] ^= 1
    tampered_tag = bytearray(raw)
    tampered_tag[-1] ^= 1

    for value in (tampered_payload, tampered_tag):
        candidate = base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")
        with pytest.raises(GraphCursorError, match="cursor"):
            _decode(_codec(), candidate)


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"\xff",
        b'{"endpoint":"search"} trailing',
        b'\xef\xbb\xbf{"endpoint":"search"}',
    ],
)
def test_signed_invalid_utf8_or_json_is_rejected(raw: bytes) -> None:
    with pytest.raises(GraphCursorError, match="cursor"):
        _decode(_codec(), _token(raw))


def test_signed_duplicate_unknown_and_noncanonical_json_are_rejected() -> None:
    canonical = json.dumps(_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    duplicate = canonical.replace('"version":1', '"version":1,"version":1')
    unknown = json.dumps(
        {**_payload(), "raw_sql": "SELECT secret"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    noncanonical = json.dumps(_payload(), ensure_ascii=False, indent=2)

    for raw in (duplicate, unknown, noncanonical):
        with pytest.raises(GraphCursorError, match="cursor"):
            _decode(_codec(), _token(raw.encode("utf-8")))


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"endpoint": 1},
        {"projection_digest": "A" * 64},
        {"query_fingerprint": "b" * 63},
        {"page_size": True},
        {"page_size": 0},
        {"issued_at": True},
        {"expires_at": 1_000},
        {"expires_at": 1_601},
        {"last_sort_key": "movie"},
        {"last_sort_key": []},
        {"last_sort_key": [True]},
        {"last_sort_key": [["nested"]]},
        {"last_sort_key": ["x" * 257]},
        {"last_sort_key": list(range(9))},
    ],
)
def test_signed_payload_claims_are_strictly_validated(changes: dict[str, object]) -> None:
    with pytest.raises(GraphCursorError, match="cursor"):
        _decode(_codec(), _canonical_token(**changes))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"endpoint": "neighborhood"}, "endpoint"),
        ({"projection_digest": "c" * 64}, "projection"),
        ({"query_fingerprint": "d" * 64}, "query"),
        ({"page_size": 19}, "page size"),
    ],
)
def test_cursor_is_bound_to_endpoint_projection_query_and_page_size(
    kwargs: dict[str, object], message: str
) -> None:
    token = _encode()
    expected: dict[str, object] = {
        "endpoint": "search",
        "projection_digest": PROJECTION_DIGEST,
        "query_fingerprint": QUERY_FINGERPRINT,
        "page_size": 20,
    }
    expected.update(kwargs)

    with pytest.raises(GraphCursorError, match=message):
        _codec().decode(token, **expected)  # type: ignore[arg-type]


def test_cursor_rejects_future_issue_even_with_a_valid_signature() -> None:
    with pytest.raises(GraphCursorError, match="future"):
        _decode(_codec(999.0), _canonical_token())


@pytest.mark.parametrize(
    "now", [10**10_000, (1 << 53) - 1], ids=("float-overflow", "expiry-overflow")
)
def test_clock_overflow_and_unencodable_expiry_are_fixed_errors(now: int) -> None:
    codec = GraphCursorCodec(KEY, clock=lambda: now)

    with pytest.raises(GraphCursorError, match="clock") as captured:
        _encode(codec)
    assert captured.value.__cause__ is None


def test_codec_rejects_unsupported_endpoint_even_when_self_consistent() -> None:
    with pytest.raises(GraphCursorError, match="endpoint"):
        _codec().encode(
            endpoint="admin",
            projection_digest=PROJECTION_DIGEST,
            query_fingerprint=QUERY_FINGERPRINT,
            page_size=20,
            last_sort_key=(1, "movie", "醉拳", "movie:1978_ZQ_001"),
        )


@pytest.mark.parametrize(
    ("endpoint", "sort_key"),
    [
        ("search", (None,)),
        ("search", (4, "movie", "醉拳", "movie:1978_ZQ_001")),
        ("search", (0, "person", "醉拳", "movie:1978_ZQ_001")),
        ("search", (0, "movie", " 醉拳 ", "movie:1978_ZQ_001")),
        ("neighborhood", (0, "movie", "醉拳", "movie:1978_ZQ_001")),
        ("neighborhood", (2, 1, -999, "", "movie:1978_ZQ_001")),
        ("neighborhood", (1, 0, 0, "袁和平", "genre:Action")),
        ("neighborhood", (0, 0, 0, "", "movie:1978_ZQ_001")),
    ],
)
def test_codec_rejects_endpoint_specific_sort_key_misuse_on_encode_and_decode(
    endpoint: str, sort_key: tuple[object, ...]
) -> None:
    codec = _codec()
    with pytest.raises(GraphCursorError, match="sort key"):
        codec.encode(
            endpoint=endpoint,
            projection_digest=PROJECTION_DIGEST,
            query_fingerprint=QUERY_FINGERPRINT,
            page_size=20,
            last_sort_key=sort_key,
        )

    token = _canonical_token(endpoint=endpoint, last_sort_key=list(sort_key))
    with pytest.raises(GraphCursorError, match="sort key"):
        codec.decode(
            token,
            endpoint=endpoint,
            projection_digest=PROJECTION_DIGEST,
            query_fingerprint=QUERY_FINGERPRINT,
            page_size=20,
        )


@pytest.mark.parametrize(
    ("entity_type", "entity_id"),
    [
        ("movie", "movie:.."),
        ("movie", "movie:."),
        ("movie", "movie:../private"),
        ("genre", "genre:%41ction"),
        ("genre", "genre:%2F"),
        ("genre", "genre:%5C"),
        ("genre", "genre:%FF"),
        ("genre", "genre:%EF%BC%8F"),
    ],
)
def test_codec_rejects_noncanonical_or_path_like_entity_ids_before_signing(
    entity_type: str, entity_id: str
) -> None:
    sort_key = (1, entity_type, "candidate", entity_id)
    codec = _codec()

    with pytest.raises(GraphCursorError, match="sort key"):
        codec.encode(
            endpoint="search",
            projection_digest=PROJECTION_DIGEST,
            query_fingerprint=QUERY_FINGERPRINT,
            page_size=20,
            last_sort_key=sort_key,
        )

    token = _canonical_token(last_sort_key=list(sort_key))
    with pytest.raises(GraphCursorError, match="sort key"):
        _decode(codec, token)


def test_clock_conversion_runtime_error_is_redacted_from_rendered_traceback() -> None:
    class ExplodingInt(int):
        def __float__(self) -> float:
            raise RuntimeError("LEAK_SENTINEL postgresql://user:secret@host/db")

    codec = GraphCursorCodec(KEY, clock=lambda: ExplodingInt(1_000))
    with pytest.raises(GraphCursorError, match="clock") as captured:
        _encode(codec)

    rendered = "".join(
        traceback.format_exception(
            type(captured.value), captured.value, captured.value.__traceback__
        )
    )
    assert "LEAK_SENTINEL" not in rendered
    assert "postgresql" not in rendered
    assert captured.value.__cause__ is None
    assert getattr(captured.value, "__notes__", None) is None


@pytest.mark.parametrize(
    "factory",
    [
        lambda: GraphCursorCodec(KEY, clock=None),  # type: ignore[arg-type]
        lambda: GraphCursorCodec(KEY, clock=42),  # type: ignore[arg-type]
    ],
)
def test_codec_requires_a_callable_clock(factory: Callable[[], object]) -> None:
    with pytest.raises(TypeError, match="clock"):
        factory()


def test_encode_validates_every_binding_and_sort_key_before_signing() -> None:
    codec = _codec()
    valid: dict[str, object] = {
        "endpoint": "search",
        "projection_digest": PROJECTION_DIGEST,
        "query_fingerprint": QUERY_FINGERPRINT,
        "page_size": 20,
        "last_sort_key": (1, "movie", "醉拳", "movie:1978_ZQ_001"),
    }
    invalid: list[dict[str, object]] = [
        {"endpoint": ""},
        {"projection_digest": "g" * 64},
        {"query_fingerprint": "b" * 63},
        {"page_size": True},
        {"page_size": 0},
        {"last_sort_key": ()},
        {"last_sort_key": (object(),)},
    ]

    for change in invalid:
        with pytest.raises((GraphCursorError, TypeError, ValueError)):
            codec.encode(**(valid | change))  # type: ignore[arg-type]
