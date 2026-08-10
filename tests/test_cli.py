"""CLI boundary tests for reusable RAG bundle document roots."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hk_movie_rag import cli


def _bundle_result(output: Path) -> SimpleNamespace:
    return SimpleNamespace(
        bundle_sha256="a" * 64,
        document_count=1,
        facet_count=1,
        manifest_path=output / "rag_release_manifest.json",
        movie_count=1,
        pilot_count=0,
        pdf_passage_count=1,
        poster_row_count=1,
        tier_a_count=0,
        tier_b_count=1,
        tier_s_count=0,
        primary_poster_row_count=1,
        approved_poster_object_count=0,
        unavailable_poster_row_count=1,
        derived_poster_bytes=0,
        derived_inventory_sha256="b" * 64,
    )


@pytest.mark.parametrize("explicit_document_root", [False, True])
def test_build_rag_bundle_cli_resolves_optional_document_source_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_document_root: bool,
) -> None:
    """Breaks if the CLI omits, mis-defaults, or passes an unresolved document root."""
    source_root = tmp_path / "source"
    document_root = tmp_path / "documents"
    source_root.mkdir()
    document_root.mkdir()
    captured: list[Path] = []

    def fake_build(
        source: Path,
        config: Path,
        output: Path,
        *,
        document_source_root: Path,
    ) -> SimpleNamespace:
        assert source == source_root
        captured.append(document_source_root)
        return _bundle_result(output)

    monkeypatch.setattr(cli, "build_rag_bundle", fake_build)
    arguments = [
        "hk-movie-rag",
        "build-rag-bundle",
        "--source-root",
        str(source_root),
        "--config",
        str(tmp_path / "config.yaml"),
        "--output",
        str(tmp_path / "out"),
    ]
    if explicit_document_root:
        arguments.extend(["--document-source-root", str(document_root / ".." / "documents")])
    monkeypatch.setattr(sys, "argv", arguments)

    cli.main()

    assert captured == [(document_root if explicit_document_root else source_root).resolve()]


def test_build_rag_bundle_cli_rejects_non_directory_document_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if raw-document input can be bound to a missing or non-directory path."""
    source_root = tmp_path / "source"
    source_root.mkdir()
    not_a_directory = tmp_path / "document.pdf"
    not_a_directory.write_bytes(b"pdf")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "build-rag-bundle",
            "--source-root",
            str(source_root),
            "--document-source-root",
            str(not_a_directory),
            "--config",
            str(tmp_path / "config.yaml"),
            "--output",
            str(tmp_path / "out"),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2


def test_ingest_cli_requires_final_state_acceptance_with_reuse_before_bundle_access(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if reuse can begin without explicit final-state gates or touch Vertex first."""
    source_called = False

    def forbidden_source(*_args: object, **_kwargs: object) -> object:
        nonlocal source_called
        source_called = True
        raise AssertionError("bundle source must not be opened")

    monkeypatch.setattr(cli, "verified_bundle_source", forbidden_source)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-rag-bundle",
            "unused-manifest.json",
            "--reuse-from-release-id",
            "v1.2-demo",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "reuse acceptance counts must be provided together" in capsys.readouterr().err
    assert source_called is False


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--require-embedded", "1"], "ingestion acceptance counts must be provided together"),
        (["--require-skipped", "1"], "ingestion acceptance counts must be provided together"),
        (
            ["--require-embedded", "-1", "--require-skipped", "0"],
            "ingestion acceptance counts must be non-negative",
        ),
        (
            ["--require-source-eligible-total", "1", "--require-non-reusable-embedded-total", "0"],
            "reuse acceptance counts require a source release",
        ),
        (
            [
                "--reuse-from-release-id",
                "v1.2-demo",
                "--require-source-eligible-total",
                "-1",
                "--require-non-reusable-embedded-total",
                "0",
            ],
            "reuse acceptance counts must be non-negative",
        ),
        (
            [
                "--reuse-from-release-id",
                "   ",
                "--require-source-eligible-total",
                "0",
                "--require-non-reusable-embedded-total",
                "0",
            ],
            "reuse source release ID must be non-empty",
        ),
    ],
)
def test_ingest_cli_rejects_every_invalid_gate_shape_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    """Breaks if malformed old/new acceptance gates open bundle, DB, or Vertex first."""
    source_called = False

    def forbidden_source(*_args: object, **_kwargs: object) -> object:
        nonlocal source_called
        source_called = True
        raise AssertionError("bundle source must not be opened")

    monkeypatch.setattr(cli, "verified_bundle_source", forbidden_source)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hk-movie-rag",
            "ingest-rag-bundle",
            "unused-manifest.json",
            *arguments,
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err
    assert source_called is False
