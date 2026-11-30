"""Loading rules for the memory index ``MEMORY.md``: single implementation of line count, byte count, over-limit check and truncation.

Both memory levels share these rules. Session assembly truncates by them when injecting the user memory index, and the
memory list endpoint reports ``line_count`` / ``byte_size`` / ``over_limit`` by them -- so the ``N/200`` shown for an
index in the file cabinet matches what the Agent actually reads, and ``over_limit`` being true is equivalent to
"will be truncated at assembly".

The rules come from native auto memory (CLI 2.1.259: ``MEMORY.md``, 200 lines, 25 000). Lines and bytes are both counted
on the body after ``strip()``: leading/trailing blank lines don't enter the context, so they shouldn't use quota. Bytes
are actual UTF-8 bytes, not the native JS string ``.length`` (UTF-16 code units, one Chinese character counts as 1) --
counting UTF-8 is more conservative for Chinese indexes and also matches the literal "25 000 bytes".
"""

from __future__ import annotations

from dataclasses import dataclass

INDEX_FILENAME = "MEMORY.md"

#: Loading limits of the index: assembly truncates by them, the list endpoint marks ``over_limit`` by them, writes are not blocked.
INDEX_MAX_LINES = 200
INDEX_MAX_BYTES = 25_000

#: Notice appended after truncation. The Agent can't see the dropped part; only the notice can make it tidy the index
#: instead of assuming the index is just that long.
_TRUNCATION_NOTICE = (
    "> 提示：`{filename}` 共 {line_count} 行 / {byte_size} 字节，"
    "超出 {max_lines} 行 / {max_bytes} 字节的加载上限，以上只是被加载的部分。"
    "每条索引保持一行、约 200 字符以内，细节写进记忆文件。"
)


@dataclass(frozen=True)
class MemoryIndexStats:
    """Size and over-limit check of one index body."""

    line_count: int
    byte_size: int

    @property
    def over_limit(self) -> bool:
        return self.line_count > INDEX_MAX_LINES or self.byte_size > INDEX_MAX_BYTES


def memory_index_stats(text: str) -> MemoryIndexStats:
    """Line count and UTF-8 byte count of the index body; blank content counts as zero."""
    trimmed = text.strip()
    if not trimmed:
        return MemoryIndexStats(line_count=0, byte_size=0)
    return MemoryIndexStats(line_count=trimmed.count("\n") + 1, byte_size=len(trimmed.encode("utf-8")))


def truncate_memory_index(text: str) -> str:
    """Truncate the index body to within the loading limits, appending a notice line when over the limit.

    First truncate to 200 lines, then by UTF-8 bytes to the last newline within 25 000 -- both are done because a single
    line can be very long, so truncating lines alone doesn't protect the context. When cutting by bytes,
    ``errors="ignore"`` only drops the code point that was split, never leaving half a character.
    """
    trimmed = text.strip()
    if not trimmed:
        return ""
    stats = memory_index_stats(trimmed)
    if not stats.over_limit:
        return trimmed

    kept = "\n".join(trimmed.split("\n")[:INDEX_MAX_LINES])
    encoded = kept.encode("utf-8")
    if len(encoded) > INDEX_MAX_BYTES:
        head = encoded[:INDEX_MAX_BYTES]
        newline_at = head.rfind(b"\n")
        head = head[:newline_at] if newline_at > 0 else head
        kept = head.decode("utf-8", errors="ignore")
    notice = _TRUNCATION_NOTICE.format(
        filename=INDEX_FILENAME,
        line_count=stats.line_count,
        byte_size=stats.byte_size,
        max_lines=INDEX_MAX_LINES,
        max_bytes=INDEX_MAX_BYTES,
    )
    return f"{kept}\n{notice}"
