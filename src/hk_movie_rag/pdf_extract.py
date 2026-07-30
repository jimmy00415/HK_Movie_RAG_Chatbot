"""Deterministic page-by-page PDF text extraction for the RAG bundle."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader


class PdfExtractError(ValueError):
    """Raised when a declared PDF cannot be read deterministically."""


@dataclass(frozen=True)
class PdfPage:
    page_number: int
    body: str
    body_sha256: str


def normalize_pdf_text(text: str) -> str:
    """Normalize line endings and horizontal whitespace without erasing paragraphs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[\t\f\v ]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def extract_pdf_pages(path: Path) -> tuple[PdfPage, ...]:
    """Return only non-empty, page-addressable normalized text from *path*."""
    try:
        reader = PdfReader(path)
        pages = []
        for page_number, page in enumerate(reader.pages, start=1):
            body = normalize_pdf_text(page.extract_text() or "")
            if body:
                pages.append(
                    PdfPage(
                        page_number=page_number,
                        body=body,
                        body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    )
                )
        return tuple(pages)
    except Exception as exc:
        raise PdfExtractError(f"PDF extraction failed: {path.name}") from exc
