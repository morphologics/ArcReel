"""First and last sentence of an episode's source, for the creator to check where the episode starts and ends (shared by the episode planning summary and the "Episodes" view)."""

from __future__ import annotations

import re

#: Maximum characters of the first / last sentence (including the ellipsis): when too long, the first sentence keeps its start and the last its end.
EDGE_SENTENCE_MAX_CHARS = 60

# One sentence = up to sentence-ending punctuation within a line (together with trailing closing quotes / brackets); an English
# period counts as sentence end when followed by whitespace or end of line after the closing marks,
# but not a period after an all-caps abbreviation (INT. / EXT. in scene headings); a scene heading line is one sentence
_SENTENCE_RE = re.compile(
    r"[^\n]+?(?:[。！？!?…]+[」』”’\"'）)]*|(?<![A-Z]{2})\.[」』”’\"'）)]*(?=\s|$)|$)", re.MULTILINE
)


def edge_sentences(segment: str) -> tuple[str, str]:
    """First and last sentence of the source; when too long, the first keeps its start and the last its end, with an ellipsis marking the cut; both are empty strings when there is no sentence."""
    sentences = [m.group().strip() for m in _SENTENCE_RE.finditer(segment)]
    sentences = [sentence for sentence in sentences if sentence]
    if not sentences:
        return "", ""
    first, last = sentences[0], sentences[-1]
    limit = EDGE_SENTENCE_MAX_CHARS
    if len(first) > limit:
        first = first[: limit - 1] + "…"
    if len(last) > limit:
        last = "…" + last[-(limit - 1) :]
    return first, last


__all__ = ["EDGE_SENTENCE_MAX_CHARS", "edge_sentences"]
