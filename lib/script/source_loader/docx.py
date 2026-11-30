"""DOCX extraction: docx2txt main path + mammoth fallback."""

import logging
import re
from pathlib import Path

import docx2txt
import mammoth

from .base import ExtractedText
from .errors import CorruptFileError

logger = logging.getLogger(__name__)

# Markdown syntax markers in mammoth output: only strip markers that pollute character counts, keep paragraph structure
_MD_MARK_PATTERN = re.compile(r"(\*\*|__|\#{1,6}\s+|`+)")


def _strip_markdown_marks(text: str) -> str:
    return _MD_MARK_PATTERN.sub("", text)


class DocxExtractor:
    def extract(self, path: Path) -> ExtractedText:
        try:
            text = docx2txt.process(str(path)) or ""
            if text.strip():
                return ExtractedText(text=text, used_encoding=None, chapter_count=0)
            logger.warning("docx2txt returned empty text, falling back to mammoth: %s", path.name)
        except Exception as exc:
            logger.warning("docx2txt extraction failed (%s), falling back to mammoth: %s", exc, path.name)

        try:
            with path.open("rb") as fh:
                result = mammoth.convert_to_markdown(fh)
            md_text = _strip_markdown_marks(result.value or "")
            if not md_text.strip():
                raise CorruptFileError(filename=path.name, reason="DOCX extraction produced no text")
            return ExtractedText(text=md_text, used_encoding=None, chapter_count=0)
        except CorruptFileError:
            raise
        except Exception as exc:
            raise CorruptFileError(filename=path.name, reason=f"DOCX parsing failed: {exc}") from exc
