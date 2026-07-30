"""Opt-in full-population proof for the locally governed Release v1.2 source."""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from pathlib import Path

import pytest

from hk_movie_rag.rag_bundle import build_rag_bundle, verify_rag_bundle

_PARENT_MANIFEST_SHA256 = "e9842db33208e7146d78d86689b13f81fffcf41288d79d84e599b93050445e2c"
_PARENT_POSTERS_SHA256 = "db08e8cf15ab97f7ac33134cb6b34af50dc0ff371d001ad5a3edc63bce1d5c78"


def test_real_release_build_has_4658_primary_rag_rows_and_keeps_parent_immutable(
    tmp_path: Path,
) -> None:
    """Breaks if the full RAG derivation changes parent bytes or loses its poster policy."""
    source_value = os.environ.get("HK_MOVIE_RAG_SOURCE_ROOT")
    if not source_value:
        pytest.skip("set HK_MOVIE_RAG_SOURCE_ROOT for the local full-population proof")
    source_root = Path(source_value).resolve()
    config_path = Path(__file__).resolve().parents[2] / "config" / "rag_demo.yaml"
    parent_manifest = source_root / "data" / "release" / "v1.2" / "release_manifest.json"
    parent_posters = source_root / "data" / "release" / "v1.2" / "poster_manifest.parquet"
    before = (_sha256(parent_manifest), _sha256(parent_posters))
    assert before == (_PARENT_MANIFEST_SHA256, _PARENT_POSTERS_SHA256)

    first = build_rag_bundle(source_root, config_path, tmp_path / "one")
    second = build_rag_bundle(source_root, config_path, tmp_path / "two")
    verified = verify_rag_bundle(first.manifest_path)
    records = list(verified.iter_records())
    posters = [record for record in records if record.get("record_kind") == "poster"]
    quality = Counter(str(record.get("quality_status")) for record in posters)
    approved = [
        record
        for record in posters
        if record.get("quality_status") in {"machine_passed", "manual_approved"}
        and record.get("derived_object_uri")
    ]

    assert first.bundle_sha256 == second.bundle_sha256
    assert first.manifest_bytes == second.manifest_bytes
    assert verified.movie_count == 4658
    assert verified.poster_row_count == 4658
    assert verified.primary_poster_row_count == 4658
    assert len(posters) == 4658
    assert all(record.get("is_primary") is True for record in posters)
    assert all(record.get("source_is_primary") is False for record in posters)
    assert all(
        record.get("rag_primary_policy") == "one_state_row_per_movie" for record in posters
    )
    assert quality == Counter(
        {"machine_passed": 4545, "content_conflict": 73, "missing": 31, "placeholder": 9}
    )
    assert len(approved) == 4545
    assert len(posters) - len(approved) == 113
    assert all(
        record["derived_object_uri"]
        == f"assets/posters/derived/{record['movie_id']}.webp"
        for record in approved
    )
    by_id = {str(record["movie_id"]): record for record in posters}
    assert by_id["1978_ZQ_001"]["derived_object_uri"] == (
        "assets/posters/derived/1978_ZQ_001.webp"
    )
    assert by_id["1982_ZJPD_001"]["derived_object_uri"] == (
        "assets/posters/derived/1982_ZJPD_001.webp"
    )
    assert (_sha256(parent_manifest), _sha256(parent_posters)) == before


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
