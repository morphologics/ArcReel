"""PDF extraction: pdf_oxide main path, explicit error after scan detection."""

from pathlib import Path

from pdf_oxide import PdfDocument

from .base import ExtractedText
from .errors import CorruptFileError

_SCANNED_CHARS_PER_PAGE = 50


class PdfOxideExtractor:
    def extract(self, path: Path) -> ExtractedText:
        try:
            doc_ctx = PdfDocument(str(path))
        except Exception as exc:
            raise CorruptFileError(filename=path.name, reason=f"PDF could not be opened: {exc}") from exc

        pages_text: list[str] = []
        total_chars_via_chars_api = 0
        chars_api_ok_pages = 0
        page_count = 0
        with doc_ctx as doc:
            try:
                page_count = doc.page_count()
            except Exception as exc:
                raise CorruptFileError(filename=path.name, reason=f"PDF parsing failed: {exc}") from exc

            for idx in range(page_count):
                try:
                    page_text = doc.extract_text(idx) or ""
                except Exception as exc:
                    raise CorruptFileError(filename=path.name, reason=f"PDF parsing failed: {exc}") from exc
                pages_text.append(page_text)
                try:
                    chars = doc.extract_chars(idx) or []
                    total_chars_via_chars_api += len(chars)
                    chars_api_ok_pages += 1
                except Exception:
                    pass

        full = "\n\n".join(pages_text).strip()
        page_count = max(page_count, 1)

        # Only when the chars API succeeded on at least one page and the total char count is 0 is it a strong "no text layer"
        # signal; otherwise fall back to the character density threshold. Avoids misjudging an all-page chars API failure as a scan.
        chars_indicates_scanned = chars_api_ok_pages > 0 and total_chars_via_chars_api == 0
        if chars_indicates_scanned or len(full) / page_count < _SCANNED_CHARS_PER_PAGE:
            raise CorruptFileError(
                filename=path.name,
                reason="PDF appears to be scanned and needs OCR, which is not supported",
            )

        return ExtractedText(text=full, used_encoding=None, chapter_count=0)
