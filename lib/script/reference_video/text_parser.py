"""参考生视频正文解析器：引用语法记号（``@[名称]`` 引用、台词与画外音）的识别原语。

视频单元只持久化正文，参考图与发声归属都由本模块从正文读时派生（见 ADR 0064）：解析结果
不落盘，改正文即改一切派生物。"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass

from lib.project.asset_types import asset_name_comparison_key
from lib.references.reference_catalog import (
    ReferenceCatalog,
    build_reference_catalog,
    renamed_reference,
    split_derivative_reference,
)
from lib.script.script_models import ReferenceResource

#: BOM / ZWNBSP. The frontend checks leading whitespace with JS ``\s``, which includes U+FEFF; Python's
#: ``str.strip()`` does not (``"\ufeff".isspace()`` is False). Without normalization a marker with a BOM is recognized on
#: the frontend but not on the backend -- the same text derives different reference images in the editor and at
#: execution. A BOM has no meaning in the text, so it is removed once at the parser entry, bringing both derivation
#: paths back to the same convention.
_BOM = "﻿"

#: Separator colons allowed between the speaker mention and ``{`` (one Chinese, one English). Only one is allowed: a
#: silently degrade into voiceover.
_SPEAKER_SEPARATORS = "：:"


def _normalize_source(text: str) -> str:
    """Entry normalization of writing-syntax text: remove all U+FEFF and converge the encoding form to Unicode NFC.

    Both are the same kind of thing -- byte differences invisible on screen that make byte-wise checks diverge -- so they
    are handled at one entry. A BOM doesn't only appear at document start: pasting and concatenating can bring it to
    any line start, and the divergence happens per line. NFC is the coordinate system of asset-name comparison (see
    compare equal to asset table keys, and when the text is stored as NFD and the asset table registered as NFC, they
    look identical but compare unequal.

    Normalization sits in three line-level primitives (``split_speech_line`` / ``leading_mention_before_colon`` /
    ``find_malformed_mention``) -- each mirrors the frontend function of the same name and must judge the same when
    called alone. Name extraction outputs additionally go through the comparison helper to strip surrounding
    whitespace; so speaker names and mention names are always strip + NFC, and dialogue text is already NFC.
    """
    stripped = text.replace(_BOM, "") if _BOM in text else text
    return unicodedata.normalize("NFC", stripped)


def _is_ascii_word_char(ch: str) -> bool:
    return ch == "_" or (ch.isascii() and ch.isalnum())


def _is_legacy_mention_char(ch: str) -> bool:
    return ch == "_" or (ch.isascii() and ch.isalnum()) or ("\u4e00" <= ch <= "\u9fff")


def _next_positions(text: str, targets: set[str]) -> list[int]:
    next_pos = [len(text)] * (len(text) + 1)
    for i in range(len(text) - 1, -1, -1):
        next_pos[i] = i if text[i] in targets else next_pos[i + 1]
    return next_pos


def _iter_mentions(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield (start, end, name) for @名称 / @[名称] mentions.

    The left side of `@` must not be an ASCII word character, otherwise the text
    is treated as an email/id fragment. Wrapped mentions may contain punctuation
    but cannot cross line breaks. Curly-brace wrapping is intentionally excluded
    because the editor only writes `@[名称]` and the runtime contract stays on a
    single wrapped form.
    """
    next_square = _next_positions(text, {"]"})
    next_line_break = _next_positions(text, {"\r", "\n"})
    i = 0
    while i < len(text):
        if text[i] != "@":
            i += 1
            continue

        if i > 0 and _is_ascii_word_char(text[i - 1]):
            i += 1
            continue

        if i + 1 >= len(text):
            i += 1
            continue

        opener = text[i + 1]
        if opener == "[":
            start = i + 2
            close = next_square[start]
            if start < close < next_line_break[start]:
                yield i, close + 1, text[start:close]
                i = close + 1
                continue
            i += 1
            continue

        j = i + 1
        while j < len(text) and _is_legacy_mention_char(text[j]):
            j += 1
        if j > i + 1:
            yield i, j, text[i + 1 : j]
            i = j
            continue
        i += 1


@dataclass(frozen=True)
class SpeechMark:
    """Parse result of one inline utterance marker.

    the verbatim dialogue inside the braces.

    ``raw`` is the whole original span the marker occupies in the normalized line (including the speaker mention and
    the whitespace / colon after it): the "never delete characters" rendering path (unregistered speakers) fills it back
    as-is from this, without going back to the original line by offset.

    records that derivative name (see ``docs/adr/0072``): the voice belongs to the identity, and a derivative shares the
    base look's reference audio and voice; the written appearance is carried by :attr:`speaker_reference`, used for
    registration checks and cascading renames.
    """

    speaker: str
    text: str
    raw: str
    derivative: str = ""

    @property
    def speaker_reference(self) -> str:
        """说话人位写下的引用名：裸本体名，或 ``本体名/衍生名``；画外音为空串。"""
        return f"{self.speaker}/{self.derivative}" if self.derivative else self.speaker


def split_speech_line(line: str) -> list[str | SpeechMark]:
    """Split a line into an ordered sequence of "visual description pieces" and "utterance markers" (markers may appear
    anywhere in the line).


    The speaker is only "the mention right before the brace", with no "guess the speaker from the nearest mention in
    the line" heuristic -- a wrong guess would silently bind the line to the wrong character's reference audio. The
    following three never form markers; the braces stay in the description piece, and callers emit a warning or flag a
    violation according to their own strictness:

    - Empty dialogue (``{}`` / ``{   }``): ``Utterance`` requires non-empty text, and letting it through would derive
      an utterance with no content.
      non-empty speaker, and the voice binds to the base look, so without a base look name there is no identity to bind.
      or another separator colon but there is no usable mention, it does not degrade into voiceover -- the author wrote
      "someone says", and silently turning it into voiceover is harder to notice than not recognizing it.

    The concatenation (description pieces + each marker's ``raw``) equals the normalized line verbatim, so
    ``strip_speech_marks`` is the other half of a lossless split and never swallows characters.
    """
    text = _normalize_source(line)
    mentions = list(_iter_mentions(text))
    parts: list[str | SpeechMark] = []
    cursor = 0
    scan = 0
    while True:
        open_index = text.find("{", scan)
        if open_index < 0:
            break
        close_index = text.find("}", open_index + 1)
        if close_index < 0:
            break
        inner = text[open_index + 1 : close_index]
        if "{" in inner:
            scan = open_index + 1
            continue
        if not inner.strip():
            scan = close_index + 1
            continue

        head = open_index
        while head > cursor and text[head - 1].isspace():
            head -= 1
        separator_colon = False
        if head > cursor and text[head - 1] in _SPEAKER_SEPARATORS:
            head -= 1
            separator_colon = True
            while head > cursor and text[head - 1].isspace():
                head -= 1

        speaker = ""
        derivative = ""
        start = open_index
        mention = next((m for m in mentions if m[1] == head and m[0] >= cursor), None)
        if mention is not None:
            speaker, derivative = split_derivative_reference(asset_name_comparison_key(mention[2]))
            if not speaker:
                scan = close_index + 1
                continue
            start = mention[0]
        elif head > cursor and (text[head - 1] == "]" or (separator_colon and text[head - 1] in _SPEAKER_SEPARATORS)):
            scan = close_index + 1
            continue

        if start > cursor:
            parts.append(text[cursor:start])
        parts.append(SpeechMark(speaker=speaker, text=inner, raw=text[start : close_index + 1], derivative=derivative))
        cursor = close_index + 1
        scan = cursor

    if cursor < len(text):
        parts.append(text[cursor:])
    return parts


def line_speech_marks(line: str) -> list[SpeechMark]:
    """Utterance markers in a line, in order of appearance."""
    return [part for part in split_speech_line(line) if isinstance(part, SpeechMark)]


def speech_line_description(parts: Iterable[str | SpeechMark]) -> str:
    """Residual text outside the markers in the ``split_speech_line`` result, i.e. this line's visual description.

    Kept here rather than joined in place at each call site: callers that need both markers and residue (preview
    derivation, utterance admission, draft validation) can only split once and take each half, otherwise "what counts as
    description" would be written three times and drift later along with the marker syntax.
    """
    return "".join(part for part in parts if isinstance(part, str))


def strip_speech_marks(line: str) -> str:
    """The visual description text left after removing all utterance markers (normalized form).

    Reference image derivation and artifact basis both decide on this text: a character that appears only before a brace
    line enters reference images as usual.
    """
    return speech_line_description(split_speech_line(line))


def leading_mention_before_colon(line: str) -> str | None:
    """行首为 ``@[名称]：`` 形态时返回该名称，否则返回 ``None``（只看名称与冒号，不判花括号）。

    与「这行首是不是一个发声记号」的严判之差即「本想写台词但写坏了」：漏花括号、花括号不
    成对、说话人位空白。机器产物校验据此把这类行判违约，而不是让它以画面描述的身份放行
    （说话人会被派生成参考图、台词则整句消失）。返回名称而不是布尔，是因为这一形态还要看
    名称是不是角色——场景 / 道具做小标题（``@[酒馆]：木门被风吹开``）是合法的画面描述写法，
    不能与漏花括号的台词混为一谈。
    """
    stripped = _normalize_source(line).strip()
    if not stripped.startswith("@"):
        return None
    first = next(_iter_mentions(stripped), None)
    if first is None or first[0] != 0:
        return None
    rest = stripped[first[1] :].lstrip()
    if not rest or rest[0] not in "：:":
        return None
    return asset_name_comparison_key(first[2])


def find_malformed_mention(line: str) -> str | None:
    """返回行内首个写坏的 ``@[`` 引用片段（如 ``@[李明`` / ``@[]``）；没有则返回 ``None``。

    ``_iter_mentions`` 对这类 token 静默不产出 mention，正文里的坏 token 因此既不进
    references，又会被 ``render_mentions_as_subjects`` 原样带进供应商请求（它只替换认得的
    mention、从不删字）。左侧是 ASCII 词字符时按邮箱 / id 片段跳过，与 ``_iter_mentions`` 同口径。

    全角形（``＠[李明]`` / ``@［李明］``）一并算坏 token：中文输入法下模型很容易写出，而语法只认
    半角，静默放行的后果同样是那张参考图从视频请求里消失。
    """
    text = _normalize_source(line)
    for index, char in enumerate(text):
        if char == "＠" or (char == "@" and text[index + 1 : index + 2] == "［"):
            return text[index : index + 20]
    starts = {start for start, _end, _name in _iter_mentions(text)}
    for index in range(len(text) - 1):
        if text[index] != "@" or text[index + 1] != "[" or index in starts:
            continue
        if index > 0 and _is_ascii_word_char(text[index - 1]):
            continue
        return text[index : index + 20]
    return None


def extract_mentions(text: str) -> list[str]:
    """Extract ``@`` reference names from the text (first-appearance order, deduplicated).

    The order is the execution-time reference image numbering order: the text is the single source of truth, with no
    other reference list that could diverge from it.

    **Speaker slots inside utterance markers are not counted**: attaching a reference image to an off-screen speaker
    declaration and utterance derivation, not reference images. A character that only appears before markers therefore
    markers on the same line enters reference images as usual.
    """
    seen: set[str] = set()
    result: list[str] = []
    for raw_line in text.splitlines():
        line = strip_speech_marks(raw_line)
        for _start, _end, raw_name in _iter_mentions(line):
            name = asset_name_comparison_key(raw_name)
            if name not in seen:
                seen.add(name)
                result.append(name)
    return result


def mention_names(text: str) -> list[str]:
    """All ``@`` reference names in the text (first-appearance order, deduplicated), **including speaker slots of utterance
    markers**.

    It answers a different question than :func:`extract_mentions`: that function asks "which names go into reference
    images", so it excludes speaker slots; this function asks "which reference names are written in this text", which
    is what cascading renames (:func:`rewrite_mentions` rewrites exactly this set) and the check "is this
    asset/derivative referenced by a script" rely on.
    """
    seen: set[str] = set()
    result: list[str] = []
    for line in text.splitlines():
        for _start, _end, raw_name in _iter_mentions(_normalize_source(line)):
            name = asset_name_comparison_key(raw_name)
            if name and name not in seen:
                seen.add(name)
                result.append(name)
    return result


def speech_speaker_references(text: str) -> list[str]:
    """Reference names written in the speaker slots of dialogue markers (first-appearance order, deduplicated); may be

    Complements the base look name list of ``dialogue_speakers``: that one answers "whose voice does this line bind
    to", this function answers "which look the author wrote in the speaker slot", from which derivative registration is
    checked.
    """
    seen: set[str] = set()
    result: list[str] = []
    for line in text.splitlines():
        for mark in line_speech_marks(line):
            reference = mark.speaker_reference
            if reference and reference not in seen:
                seen.add(reference)
                result.append(reference)
    return result


def rewrite_mentions(text: str, old_name: str, new_name: str) -> tuple[str, int]:
    """Rewrite @ references in the text pointing to *old_name* as ``@[new_name]``, returning ``(new text, rewrite count)``.

    The text rewriting primitive for asset renames: recognizes mentions the same way as ``_iter_mentions`` (including
    legacy bare ``@name``, upgraded to the wrapped form when rewritten); both the match and the rewritten name are
    decided by :func:`lib.references.reference_catalog.renamed_reference` -- a character rename also rewrites
    character/old derivative) only touches that look under that character. Name equality uses the comparison coordinate
    system (NFC), so same-name mentions stored as NFD are also matched and rewritten. No other normalization (no BOM
    removal, no whole-text NFC); unmatched characters are kept as-is: a rename should only change the name itself, not
    incidentally rewrite the text's encoding form. Mentions already in the target form don't count toward the rewrite
    count.

    covered by this rename.
    """
    pieces: list[str] = []
    last = 0
    count = 0
    for start, end, name in _iter_mentions(text):
        renamed = renamed_reference(name, old_name, new_name)
        if renamed is None:
            continue
        replacement = f"@[{renamed}]"
        if text[start:end] == replacement:
            continue
        pieces.append(text[last:start])
        pieces.append(replacement)
        last = end
        count += 1
    if not count:
        return text, 0
    pieces.append(text[last:])
    return "".join(pieces), count


def remap_mentions(text: str, remap: Callable[[str, bool], str | None]) -> str:
    """Rewrite ``@`` references in the text in one pass according to *remap*, returning the new text.

    *remap* receives the reference name (comparison coordinate system) and "whether it is in the speaker slot of an
    plain text), or ``None`` to keep it as-is. Multiple names are rewritten simultaneously in one pass without
    cross-contamination. Only changed lines are rebuilt: rebuilt lines go through the parser entry normalization,
    unchanged lines are kept verbatim.
    """
    pieces: list[str] = []
    for raw_line in text.splitlines(keepends=True):
        content = raw_line.rstrip("\r\n")
        ending = raw_line[len(content) :]
        rebuilt = _remap_line(content, remap)
        pieces.append((content if rebuilt is None else rebuilt) + ending)
    return "".join(pieces)


def _remap_line(line: str, remap: Callable[[str, bool], str | None]) -> str | None:
    changed = False
    out: list[str] = []
    for part in split_speech_line(line):
        if isinstance(part, SpeechMark):
            raw = part.raw
            first = next(_iter_mentions(raw), None) if part.speaker else None
            replacement = remap(asset_name_comparison_key(first[2]), True) if first and first[0] == 0 else None
            if first is not None and replacement is not None:
                raw = replacement + raw[first[1] :]
                changed = True
            out.append(raw)
            continue
        last = 0
        for start, end, name in _iter_mentions(part):
            replacement = remap(asset_name_comparison_key(name), False)
            if replacement is None:
                continue
            out.append(part[last:start])
            out.append(replacement)
            last = end
            changed = True
        out.append(part[last:])
    return "".join(out) if changed else None


def derive_references_from_text(
    text: str, project: dict, *, catalog: ReferenceCatalog | None = None
) -> tuple[list[ReferenceResource], list[str]]:
    """The single derivation entry point for writing-syntax text → ``(references, missing)``.

    Reference images are purely derived and not saved: machine output validation
    (``lib.script.reference_video.draft_validation.validate_unit_text``), editor preview and the execution-time request
    projection all derive from the same text through this function. Their **strictness** differs by "whether the
    artifact's source has author intent to protect" -- machine output always rejects ``missing`` and over-limit, human
    output only warns and generates as usual -- but **the derivation itself** must be one implementation: if each
    place did its own ``extract_mentions`` + ``resolve_references``, any convention change on one side (such as dialogue
    numbers in the editor and on the generation side.

    ``catalog`` is the reference catalog the caller already built from the same ``project``; passed in for batch
    derivation to avoid rebuilding per item.
    """
    return resolve_references(extract_mentions(text), project, catalog=catalog)


def render_mentions(text: str, render: Callable[[str], str]) -> str:
    """Replace each ``@[X]`` / ``@X`` in the text in place with the return value of ``render(X)``.

    Names are first normalized into the comparison coordinate system before being passed to ``render`` (so an
    touched by a single byte -- text without markers is returned as-is, and broken markers that can't be parsed are kept
    while :func:`render_mentions_as_subjects` is the subject marker form for the reference-to-video route.
    """
    if "@" not in text:
        return text
    parts: list[str] = []
    last = 0
    for start, end, name in _iter_mentions(text):
        parts.append(text[last:start])
        parts.append(render(asset_name_comparison_key(name)))
        last = end
    if last == 0:
        return text
    parts.append(text[last:])
    return "".join(parts)


def render_matched_mentions(text: str, render: Callable[[str], str | None]) -> str:
    """Same as :func:`render_mentions`, but mentions for which ``render`` returns ``None`` are kept as-is (including ``@`` and brackets)."""
    if "@" not in text:
        return text
    parts: list[str] = []
    last = 0
    for start, end, name in _iter_mentions(text):
        replacement = render(asset_name_comparison_key(name))
        if replacement is None:
            continue
        parts.append(text[last:start])
        parts.append(replacement)
        last = end
    if last == 0:
        return text
    parts.append(text[last:])
    return "".join(parts)


def render_mentions_as_subjects(text: str, names: Collection[str]) -> str:
    """Replace ``@[X]`` / ``@X`` in the prompt with the three-part subject marker ``<X>``.

    ``names`` are the names registered in the asset table -- ``<X>`` is a visual subject marker that doesn't point to a
    reference image number, so it is not narrowed by capability limit trimming. Mentions not among them are kept as-is
    and characters are never deleted (so "concatenated text is empty after stripping whitespace" is equivalent to "empty
    after rendering", and the empty prompt check can be done losslessly on the enqueue side).

    Both the text and ``names`` are normalized into the comparison coordinate system before checking membership:
    """
    normalized_names = {asset_name_comparison_key(name) for name in names}
    text = _normalize_source(text)
    parts: list[str] = []
    last = 0
    for start, end, name in _iter_mentions(text):
        parts.append(text[last:start])
        canonical = asset_name_comparison_key(name)
        parts.append(f"<{canonical}>" if canonical in normalized_names else text[start:end])
        last = end

    parts.append(text[last:])
    return "".join(parts)


def resolve_references(
    names: list[str],
    project: dict,
    *,
    catalog: ReferenceCatalog | None = None,
) -> tuple[list[ReferenceResource], list[str]]:
    """Dispatch mention names into ReferenceResource according to the reference catalog.

    The registration check and ownership resolution (including legacy duplicate names from before new projects shared a
    namespace, resolved product → character → scene → prop) are both defined by
    :func:`lib.references.reference_catalog.build_reference_catalog`; this function only handles order and dedup.

    The produced ``ReferenceResource.name`` and ``missing`` are always in the comparison coordinate system form
    (:func:`lib.project.asset_types.asset_name_comparison_key`): downstream uses them to look up the asset table,
    compare with speakers, and replace them with the subject marker ``<X>`` in the text, and all three must have the
    same form as the decision here, otherwise "registered here, not found downstream". The ``names`` input usually
    already comes from this module's parser (normalized); normalizing again is an idempotent safeguard covering callers
    that pass external names directly.

    Returns:
        (refs, missing): refs keep input order; missing are the names not in the catalog




    Returns:
    """
    if catalog is None:
        catalog = build_reference_catalog(project)
    refs: list[ReferenceResource] = []
    missing: list[str] = []
    seen: set[str] = set()
    for raw_name in names:
        name = asset_name_comparison_key(raw_name)
        if name in seen:
            continue
        seen.add(name)
        entry = catalog.resolve(name)
        if entry is not None:
            # the catalog entry's asset_type comes from the keys of ASSET_SPECS and is always one of the four asset types, but is carried as str
            refs.append(ReferenceResource(type=entry.asset_type, name=name))  # type: ignore[arg-type]  # 目录条目的 asset_type 取自 ASSET_SPECS 的键，恒为四种资产类型之一，但以 str 承载
        else:
            missing.append(name)
    return refs, missing
