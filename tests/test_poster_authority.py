"""Immutable restricted-demo poster-serving authority tests."""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

import pytest

from hk_movie_rag import poster_authority
from hk_movie_rag.poster_authority import (
    POSTER_SERVING_AUTHORITY_SHA256,
    PosterAuthorityError,
    load_poster_serving_authority,
)

EXPECTED_AUTHORITY = {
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
EXPECTED_CANONICAL = (
    b'{"access_mode":"restricted_demo","approved_poster_objects":4545,'
    b'"decision":"authorized","delivery_scope":"authenticated_same_origin_private_proxy",'
    b'"derived_inventory_sha256":"b754727129bc044b6c9da1e6db22067c8279c5e7f8dd41d0350e365376538154",'
    b'"operator_permission_confirmed":true,'
    b'"parent_release_manifest_sha256":"cbd529e126e8b72dccac302d9746fcfa63318caecbcda24548c05e282e13f974",'
    b'"primary_poster_rows":4658,"rag_release_id":"v1.2-demo",'
    b'"schema_version":"poster-serving-authority/v1",'
    b'"source_rights_mutation":"forbidden","source_rights_status":"unknown",'
    b'"unavailable_poster_rows":113}'
)


def _canonical_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _install_bytes(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> None:
    monkeypatch.setattr(poster_authority, "_read_authority_bytes", lambda: raw)


def test_packaged_authority_has_exact_payload_canonical_bytes_and_fixed_digest() -> None:
    """Breaks if the wheel authority drifts from the approved operator decision."""
    resource = files("hk_movie_rag.authorities").joinpath("poster_serving_authority_v1.json")
    raw = resource.read_bytes()

    assert raw == EXPECTED_CANONICAL + b"\n"
    assert POSTER_SERVING_AUTHORITY_SHA256 == (
        "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
    )
    authority = load_poster_serving_authority()
    assert asdict(authority) == {
        **EXPECTED_AUTHORITY,
        "artifact_sha256": POSTER_SERVING_AUTHORITY_SHA256,
    }


@pytest.mark.parametrize(
    ("field_name", "tampered"),
    [
        ("access_mode", "public"),
        ("approved_poster_objects", 4544),
        ("decision", "pending"),
        ("delivery_scope", "public_gcs"),
        ("derived_inventory_sha256", "0" * 64),
        ("operator_permission_confirmed", False),
        (
            "parent_release_manifest_sha256",
            "e9842db33208e7146d78d86689b13f81fffcf41288d79d84e599b93050445e2c",
        ),
        ("primary_poster_rows", 4657),
        ("rag_release_id", "v1.3-demo"),
        ("schema_version", "poster-serving-authority/v2"),
        ("source_rights_mutation", "allowed"),
        ("source_rights_status", "cleared"),
        ("unavailable_poster_rows", 114),
    ],
)
def test_loader_rejects_every_single_field_tamper_without_echoing_value(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    tampered: object,
) -> None:
    """Breaks if artifact and runtime scope can drift together and self-approve."""
    payload = {**EXPECTED_AUTHORITY, field_name: tampered}
    _install_bytes(monkeypatch, _canonical_bytes(payload) + b"\n")

    with pytest.raises(PosterAuthorityError) as raised:
        load_poster_serving_authority()

    assert str(raised.value) == "poster serving authority is invalid"
    assert str(tampered) not in str(raised.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json\n",
        b'{"access_mode":"restricted_demo","access_mode":"public"}\n',
        _canonical_bytes({**EXPECTED_AUTHORITY, "extra": "forbidden"}) + b"\n",
        _canonical_bytes({**EXPECTED_AUTHORITY, "primary_poster_rows": True}) + b"\n",
        EXPECTED_CANONICAL,
        EXPECTED_CANONICAL + b"\r\n",
        b" " + EXPECTED_CANONICAL + b"\n",
    ],
)
def test_loader_rejects_malformed_duplicate_unknown_boolean_and_noncanonical_bytes(
    monkeypatch: pytest.MonkeyPatch,
    raw: bytes,
) -> None:
    """Breaks if alternate JSON encodings can impersonate the reviewed artifact."""
    _install_bytes(monkeypatch, raw)

    with pytest.raises(PosterAuthorityError, match="^poster serving authority is invalid$"):
        load_poster_serving_authority()


def test_fresh_wheel_contains_the_exact_authority_resource(tmp_path: Path) -> None:
    """Breaks if source checkout passes while the installed wheel omits or changes authority."""
    root = Path(__file__).resolve().parents[1]
    repository_resource = (
        root
        / "src"
        / "hk_movie_rag"
        / "authorities"
        / "poster_serving_authority_v1.json"
    ).read_bytes()
    result = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1
    install_root = tmp_path / "installed"
    with zipfile.ZipFile(wheels[0]) as archive:
        archive.extractall(install_root)
    probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import hashlib,sys;"
                "sys.path.insert(0,sys.argv[1]);"
                "from importlib.resources import files;"
                "raw=files('hk_movie_rag.authorities').joinpath("
                "'poster_serving_authority_v1.json').read_bytes();"
                "print(raw.hex());"
                "print(hashlib.sha256(raw[:-1]).hexdigest())"
            ),
            str(install_root),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    installed_hex, installed_digest = probe.stdout.splitlines()
    assert bytes.fromhex(installed_hex) == repository_resource == EXPECTED_CANONICAL + b"\n"
    assert installed_digest == POSTER_SERVING_AUTHORITY_SHA256
