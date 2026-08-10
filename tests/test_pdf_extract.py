"""Behavior tests for deterministic PDF text normalization."""

from __future__ import annotations

import pytest

from hk_movie_rag.pdf_extract import PdfExtractError, normalize_pdf_text


def test_cjk_layout_profile_collapses_only_cjk_layout_spacing() -> None:
    """Breaks if CJK layout spaces remain or meaningful ASCII spacing is erased."""
    source = (
        "富 貴 ， 逼 人 。\n"
        "It's a mad, mad, mad world\n"
        "https://example.test/a b\n"
        "\n"
        "Scene 01 00:01:23 - 00:02:34"
    )

    assert normalize_pdf_text(source, profile="cjk-layout-v1") == (
        "富貴，逼人。\n"
        "It's a mad, mad, mad world\n"
        "https://example.test/a b\n"
        "\n"
        "Scene 01 00:01:23 - 00:02:34"
    )


def test_historical_profile_preserves_legacy_spacing() -> None:
    """Breaks if schema-1.1 reproduction silently changes its page hashes."""
    assert normalize_pdf_text("富 貴 逼 人", profile="historical-v1") == "富 貴 逼 人"


def test_pdf_normalization_rejects_unknown_profile() -> None:
    """Breaks if an undeclared extraction algorithm can enter release identity."""
    with pytest.raises(PdfExtractError, match="unknown PDF text extraction profile"):
        normalize_pdf_text("text", profile="future-profile")
