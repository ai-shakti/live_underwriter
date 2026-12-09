"""PDF text extraction for document review.

Uses pypdf to extract text from real PDF documents (tax returns, bank
statements, W-2s, etc.) so the document review agent can analyze them.
"""

from __future__ import annotations

from pathlib import Path

from live_underwriter.logging_conf import get_logger

logger = get_logger(__name__)

MAX_PDF_PAGES = 50
MAX_PDF_CHARS = 100_000


class PDFTooLargeError(ValueError):
    """Raised when a PDF exceeds the page limit (decompression-bomb guard)."""


def extract_pdf_text(pdf_path: str | Path) -> str:
    """Extract all text from a PDF file."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - depends on optional dep
        raise RuntimeError("pypdf is not installed. Install with: uv add pypdf") from exc

    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are not supported")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise PDFTooLargeError(f"PDF has more than {MAX_PDF_PAGES} pages")
    pages = []
    for page in reader.pages:
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # noqa: BLE001 - some pages may be scanned images
            logger.warning("pdf: could not extract text from a page: %s", exc)
            text = ""
        pages.append(text)
    full = "\n".join(pages).strip()[:MAX_PDF_CHARS]
    logger.info("pdf: extracted %d chars", len(full))
    return full
