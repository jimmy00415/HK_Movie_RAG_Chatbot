"""Behavior tests for the deterministic, parent-bound RAG release bundle."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from hk_movie_rag.rag_bundle import RagBundleError, build_rag_bundle, verify_rag_bundle


@dataclass(frozen=True)
class RagSource:
    root: Path
    config: Path
    pdf_paths: tuple[Path, Path]


@pytest.fixture
def rag_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RagSource:
    """A small manifest-shaped source; the real Release verifier is integration-tested separately."""
    root = tmp_path / "source"
    monkeypatch.setattr("hk_movie_rag.rag_bundle.verify_release_manifest", lambda _: None)
    release = root / "data" / "release" / "vtest"
    release.mkdir(parents=True)
    movies = [
        {
            "movie_id": "1978_ZQ_001",
            "chinese_title": "醉拳",
            "english_title": "Drunken Master",
            "release_date": "1978-10-05",
            "production_region": "Hong Kong",
            "director": "袁和平",
            "screenwriter": "吳思遠",
            "cast": "成龍",
            "genre": "動作",
            "runtime_minutes": "111",
            "production_company": "思遠影業",
            "data_source": "fixture",
        },
        {
            "movie_id": "1982_ZJPD_001",
            "chinese_title": "最佳拍檔",
            "english_title": "Aces Go Places",
            "release_date": "1982-01-16",
            "production_region": "Hong Kong",
            "director": "曾志偉",
            "screenwriter": "黃百鳴",
            "cast": "許冠傑",
            "genre": "喜劇",
            "runtime_minutes": "93",
            "production_company": "新藝城",
            "data_source": "fixture",
        },
        {
            "movie_id": "1983_TS_001",
            "chinese_title": "測試片",
            "english_title": "Test Film",
            "release_date": "1983-01-01",
            "production_region": "Hong Kong",
            "director": "測試導演",
            "screenwriter": "測試編劇",
            "cast": "測試主演",
            "genre": "劇情",
            "runtime_minutes": "90",
            "production_company": "測試公司",
            "data_source": "fixture",
        },
    ]
    _write_csv(release / "movies.csv", movies)
    pq.write_table(pa.Table.from_pylist(movies), release / "movies.parquet")
    pq.write_table(pa.Table.from_pylist([]), release / "enrichment_provenance.parquet")
    pq.write_table(pa.Table.from_pylist([]), release / "movie_tiers.parquet")
    pq.write_table(pa.Table.from_pylist([]), release / "pilot_movies.parquet")
    posters = [_poster(movie["movie_id"]) for movie in movies]
    pq.write_table(pa.Table.from_pylist(posters), release / "poster_manifest.parquet")
    manifest_path = release / "release_manifest.json"
    artifacts = sorted(path for path in release.glob("*") if path.name != manifest_path.name)
    manifest_path.write_text(
        json.dumps(
            {
                "release_version": "vtest",
                "artifacts": [
                    {
                        "relative_path": path.relative_to(root).as_posix(),
                        "row_count": 3
                        if path.name in {"movies.csv", "movies.parquet", "poster_manifest.parquet"}
                        else 0,
                        "schema_path": "schemas/movie.schema.json",
                        "size_bytes": path.stat().st_size,
                        "sha256": _sha256(path),
                    }
                    for path in artifacts
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    pdf_dir = root / "deep"
    pdf_dir.mkdir()
    pdf_paths = (pdf_dir / "drunken.pdf", pdf_dir / "aces.pdf")
    for path, text in zip(pdf_paths, ("醉拳 分析", "最佳拍檔 分析"), strict=True):
        _write_one_page_pdf(path, text)
    config = root / "rag_demo.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "rag_release_id": "vtest-demo",
                "parent_release_manifest_path": "data/release/vtest/release_manifest.json",
                "parent_release_manifest_sha256": _sha256(manifest_path),
                "expected_movies": 3,
                "expected_poster_rows": 3,
                "embedding_model": "gemini-embedding-2",
                "embedding_dimension": 768,
                "generation_model": "gemini-3.5-flash-lite",
                "access_mode": "restricted_demo",
                "deep_documents": [
                    _document("1978_ZQ_001", "drunken-master", pdf_paths[0]),
                    _document("1982_ZJPD_001", "aces-go-places", pdf_paths[1]),
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return RagSource(root=root, config=config, pdf_paths=pdf_paths)


def test_bundle_is_parent_bound_and_byte_deterministic(
    rag_source: RagSource, tmp_path: Path
) -> None:
    first = build_rag_bundle(rag_source.root, rag_source.config, tmp_path / "one")
    second = build_rag_bundle(rag_source.root, rag_source.config, tmp_path / "two")
    assert first.movie_count == 3
    assert first.metadata_passage_count == 3
    assert first.document_count == 2
    assert first.pdf_passage_count == 2
    assert first.bundle_sha256 == second.bundle_sha256
    assert first.manifest_bytes == second.manifest_bytes


def test_bundle_derives_one_primary_rag_poster_per_movie_and_preserves_source_state(
    rag_source: RagSource, tmp_path: Path
) -> None:
    """Breaks if Phase 1's non-primary state is copied into the one-row-per-movie RAG join."""
    result = build_rag_bundle(rag_source.root, rag_source.config, tmp_path / "out")
    records = [json.loads(line) for line in result.bundle_path.read_text(encoding="utf-8").splitlines()]
    posters = [record for record in records if record["record_kind"] == "poster"]
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))

    assert len(posters) == 3
    assert all(record["is_primary"] is True for record in posters)
    assert all(record["source_is_primary"] is False for record in posters)
    assert all(record["rag_primary_policy"] == "one_state_row_per_movie" for record in posters)
    assert manifest["counts"]["primary_poster_rows"] == 3
    assert manifest["poster_derivation"] == {
        "derived_is_primary": True,
        "mode": "one_state_row_per_movie",
        "source_is_primary_field": "source_is_primary",
    }

    verified = verify_rag_bundle(result.manifest_path)
    assert verified.poster_row_count == 3
    assert verified.primary_poster_row_count == 3


def test_bundle_rejects_changed_pdf_before_extraction(
    rag_source: RagSource, tmp_path: Path
) -> None:
    rag_source.pdf_paths[0].write_bytes(b"changed")
    with pytest.raises(RagBundleError, match="PDF SHA-256 mismatch"):
        build_rag_bundle(rag_source.root, rag_source.config, tmp_path / "out")


def test_bundle_never_discovers_a_third_pdf(rag_source: RagSource, tmp_path: Path) -> None:
    (rag_source.root / "undeclared.pdf").write_bytes(rag_source.pdf_paths[0].read_bytes())
    result = build_rag_bundle(rag_source.root, rag_source.config, tmp_path / "out")
    assert result.document_count == 2


def _document(movie_id: str, document_id: str, path: Path) -> dict[str, str]:
    return {
        "movie_id": movie_id,
        "document_id": document_id,
        "source_filename": path.relative_to(path.parents[1]).as_posix(),
        "source_sha256": _sha256(path),
        "rights_status": "restricted",
        "quality_status": "manual_approved",
    }


def _poster(movie_id: str) -> dict[str, object]:
    return {
        "asset_id": f"poster:{movie_id}:v1",
        "movie_id": movie_id,
        "asset_type": "poster",
        "source_object_uri": "",
        "original_object_uri": "",
        "derived_object_uri": "",
        "quarantine_object_uri": "",
        "content_sha256": "",
        "detected_format": "",
        "detected_mime_type": "",
        "detected_extension": "",
        "width": None,
        "height": None,
        "color_mode": "",
        "byte_length": None,
        "quality_status": "missing",
        "identity_confidence": None,
        "source_url": None,
        "rights_status": "unknown",
        "version": 1,
        "is_primary": False,
        "publishable": False,
        "created_at": None,
        "reviewed_at": None,
    }


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    import csv

    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _write_one_page_pdf(path: Path, text: str) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    contents = DecodedStreamObject()
    contents.set_data(f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(contents)
    with path.open("wb") as stream:
        writer.write(stream)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
