"""SourceLoader: orchestrates the extractors, handles conflicts, raw backups and atomic writes."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Literal

from lib.infra.path_safety import safe_join

from .base import ExtractedText, NormalizeResult
from .docx import DocxExtractor
from .epub import EpubExtractor
from .errors import (
    ConflictError,
    FileSizeExceededError,
    UnsupportedFormatError,
)
from .pdf import PdfOxideExtractor
from .txt import TxtExtractor

OnConflict = Literal["fail", "replace", "rename"]

_MAX_CONFLICT_ITER = 10000

_EXTRACTORS = {
    ".txt": TxtExtractor,
    ".md": TxtExtractor,
    ".docx": DocxExtractor,
    ".epub": EpubExtractor,
    ".pdf": PdfOxideExtractor,
}


class SourceLoader:
    SUPPORTED_EXTS = frozenset(_EXTRACTORS.keys())
    DEFAULT_MAX_BYTES = 50 * 1024 * 1024

    @classmethod
    def detect_conflict(cls, original_filename: str, dst_dir: Path) -> tuple[bool, str]:
        """Return (has_conflict, suggested_stem).

        Conflict conditions:
        - dst_dir/<stem>.txt exists
        - dst_dir/raw/<original_filename> exists
        suggested_stem increments through stem_1, stem_2, ... until there is no conflict.
        """
        stem = Path(original_filename).stem
        normalized = safe_join(dst_dir, f"{stem}.txt")
        raw = safe_join(dst_dir, "raw", original_filename)

        if not normalized.exists() and not raw.exists():
            return False, stem

        idx = 1
        while idx < _MAX_CONFLICT_ITER:
            candidate_stem = f"{stem}_{idx}"
            candidate_norm = safe_join(dst_dir, f"{candidate_stem}.txt")
            candidate_raw = safe_join(dst_dir, "raw", f"{candidate_stem}{Path(original_filename).suffix}")
            if not candidate_norm.exists() and not candidate_raw.exists():
                return True, candidate_stem
            idx += 1
        # Unreachable in theory (the user would need 10k files with the same stem in dst). Raise explicitly rather than loop forever silently.
        raise ConflictError(
            existing=f"{stem}.txt",
            suggested_name=f"{stem}_{_MAX_CONFLICT_ITER}",
        )

    @classmethod
    def extract(
        cls,
        src: Path,
        *,
        original_filename: str | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> ExtractedText:
        """Only normalize the uploaded file to UTF-8 text without writing to disk; format and size validation are the same as :meth:`load`.

        Used for per-episode source registration: the text is written to the episode file, not to ``source/`` under the
        original file name, and no backup of the original format is kept.
        """
        original_filename = original_filename or src.name
        ext = Path(original_filename).suffix.lower()
        if ext not in cls.SUPPORTED_EXTS:
            raise UnsupportedFormatError(ext=ext)
        size = src.stat().st_size
        if size > max_bytes:
            raise FileSizeExceededError(filename=original_filename, size_bytes=size, limit_bytes=max_bytes)
        return _EXTRACTORS[ext]().extract(src)

    @classmethod
    def load(
        cls,
        src: Path,
        dst_dir: Path,
        *,
        original_filename: str | None = None,
        on_conflict: OnConflict = "fail",
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> NormalizeResult:
        """Normalize an uploaded file to UTF-8 .txt, backing up the original content when the conversion is not byte-equivalent.

        Args:
            src: Temp file path (already written to disk by the upload layer).
            dst_dir: The target project's source/ directory.
            original_filename: The original file name at upload (with extension). Defaults to src.name.
            on_conflict: Conflict strategy — "fail"/"replace"/"rename".
            max_bytes: Byte limit of the original file (default 50 MB).

        Returns:
            NormalizeResult: normalized_path always exists; raw_path is non-None only when bytes are not equivalent.

        Raises:
            UnsupportedFormatError: Extension not in SUPPORTED_EXTS (routing layer maps to HTTP 400).
            FileSizeExceededError: Original file exceeds max_bytes (HTTP 413).
            ConflictError: on_conflict="fail" and the same name already exists in dst_dir (HTTP 409).
            SourceDecodeError: Text decoding failed (HTTP 422).
            CorruptFileError: DOCX/EPUB/PDF is corrupt or a scan (HTTP 422).

        Atomicity: after the normalized .txt is written, if the raw backup fails (disk full / IO error) this function
        rolls back normalized_path internally and lets the original exception propagate; callers need no extra cleanup.

        Concurrency: not thread/process safe. With multi-process uvicorn workers, callers must ensure mutual exclusion on dst_dir.


        Args:

        Returns:

        Raises:
        """
        original_filename = original_filename or src.name
        ext = Path(original_filename).suffix.lower()

        if ext not in cls.SUPPORTED_EXTS:
            raise UnsupportedFormatError(ext=ext)

        size = src.stat().st_size
        if size > max_bytes:
            raise FileSizeExceededError(filename=original_filename, size_bytes=size, limit_bytes=max_bytes)

        has_conflict, suggested_stem = cls.detect_conflict(original_filename, dst_dir)
        target_stem = Path(original_filename).stem
        effective_filename = original_filename
        if has_conflict:
            if on_conflict == "fail":
                raise ConflictError(existing=f"{target_stem}.txt", suggested_name=suggested_stem)
            if on_conflict == "rename":
                target_stem = suggested_stem
                effective_filename = f"{suggested_stem}{ext}"

        extracted = _EXTRACTORS[ext]().extract(src)
        normalized_path = safe_join(dst_dir, f"{target_stem}.txt")
        normalized_path.parent.mkdir(parents=True, exist_ok=True)

        normalized_path.write_text(extracted.text, encoding="utf-8")

        try:
            raw_path = cls._maybe_backup_raw(
                src=src,
                ext=ext,
                extracted=extracted,
                dst_dir=dst_dir,
                effective_filename=effective_filename,
            )
        except Exception:
            # raw backup failed: roll back the normalized file already written, so an orphan file doesn't mislead later detect_conflict
            # (hard-delete reason) when the original upload backup fails, remove the normalized text at the target path; old content overwritten by replace is not restored
            normalized_path.unlink(missing_ok=True)
            raise

        return NormalizeResult(
            normalized_path=normalized_path,
            raw_path=raw_path,
            used_encoding=extracted.used_encoding,
            chapter_count=extracted.chapter_count,
            original_filename=effective_filename,
        )

    @staticmethod
    def _maybe_backup_raw(
        *,
        src: Path,
        ext: str,
        extracted: ExtractedText,
        dst_dir: Path,
        effective_filename: str,
    ) -> Path | None:
        # Skip the backup only when the normalized .txt is byte-equivalent to the original (plain UTF-8 without BOM).
        # Any encoding conversion (BOM stripping, GBK→UTF-8, docx/epub/pdf parsing) is considered lossy,
        # and raw must be kept to support the frontend "download original format" button and QA replay.
        if ext in {".txt", ".md"} and extracted.used_encoding == "utf-8":
            return None
        raw_dir = safe_join(dst_dir, "raw")
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = safe_join(raw_dir, effective_filename)
        shutil.copyfile(src, raw_path)
        return raw_path
