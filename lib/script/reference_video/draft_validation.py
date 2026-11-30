"""按视频单元校验参考生视频的提示词语法与内容约束。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Container
from typing import Any

from lib.project.asset_types import asset_name_comparison_key
from lib.references.reference_catalog import build_reference_catalog
from lib.script.draft_violation import (
    DraftViolation,
    DraftViolations,
    collect_violations,
    render_violation_report,
    speech_problem_violation,
    violation_items,
)
from lib.script.reference_video.text_parser import (
    SpeechMark,
    derive_references_from_text,
    find_malformed_mention,
    leading_mention_before_colon,
    line_speech_marks,
    speech_line_description,
    speech_speaker_references,
    split_speech_line,
    strip_speech_marks,
)
from lib.script.script_models import ReferenceResource
from lib.speech.speech_composition import admit_script_unit
from lib.speech.speech_rate import estimate_spoken_seconds

#: Tolerance factor of dialogue speaking time relative to unit duration: overload only when the estimate exceeds
#: the unit duration by this ratio. Speech rate is a statistical estimate (``lib.speech.speech_rate``), so
#: per-character counting will inevitably differ from real voice-over pacing; without tolerance, normal output that
#: "just fills" the unit would be flagged. Same order of magnitude as the 20% of the drama save-time upper-bound
#: warning -- both compare "the same speech rate estimate vs a fixed duration", so there is no reason for different tolerance.
SPEECH_OVERFLOW_TOLERANCE = 0.20


def _normalize_for_anchor(text: str) -> str:
    """Apply Unicode NFC normalization, then collapse runs of whitespace into a single space; only removes encoding and
    whitespace differences, does not delete whitespace itself.

    Same convention as ``_normalize_for_coverage`` in narration coverage validation: models don't reliably
    reproduce line breaks and indentation when copying the source, but deleted or changed characters must be
    caught. NFC matches the source coordinate system defined by ``lib.episode.episode_ledger.normalize_source_text``
    -- for languages with combining marks (e.g. vi) the source may be stored as NFD while the model writes back NFC,
    and a pure encoding-form difference should not be judged as a rewrite.
    """
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip()


def is_verbatim_source_anchor(source_text: str, novel_text: str) -> bool:
    """Whether ``source_text`` is a verbatim substring of the source after whitespace normalization (an empty anchor is not a hit)."""
    anchor = _normalize_for_anchor(source_text)
    return bool(anchor) and anchor in _normalize_for_anchor(novel_text)


def validate_source_text_anchor(label: str, source_text: str, novel_text: str) -> None:
    """Check that ``source_text`` is a verbatim substring of the source (after whitespace normalization).

    script_plan unit boundaries must be traceable back to the source; an anchor mismatch means the model rewrote or
    invented source text while splitting -- a fundamental content-level violation that must be stopped earlier than
    any downstream visual problem. Only substring is checked, not order or full coverage: a unit is a visual unit,
    not a reading unit, so dialogue tags and paraphrased passages in the source may stay out of every unit's anchor.
    """
    anchor = _normalize_for_anchor(source_text)
    if not anchor:
        raise DraftViolation(
            f"{label} has an empty source_text: every unit must quote the source passage it is based on as a traceability anchor",
            code="source_text_empty",
            label=label,
            params={"label": label},
        )
    if not is_verbatim_source_anchor(source_text, novel_text):
        raise DraftViolation(
            f"{label} source_text is not a verbatim excerpt of the novel (rewritten, translated or invented): "
            f"{source_text.strip()[:40]!r}; copy the source text exactly, do not paraphrase",
            code="source_text_not_verbatim",
            label=label,
            params={"label": label, "excerpt": repr(source_text.strip()[:40])},
        )


#: Full-width curly braces. The syntax only accepts half-width, but with a Chinese IME models easily write the
#: full-width form; when a line contains full-width braces, that segment is not an utterance marker and passes as
#: visual description -- the dialogue line silently degrades into description, and the speaker gets derived into
#: a reference image instead. So they are explicitly recognized and rejected in the syntax check: not silently,
#: and without rewriting for the model.
_FULLWIDTH_BRACES = "｛｝"


def _assert_line_syntax(label: str, text: str, character_references: Container[str]) -> None:
    """Check writing syntax line by line: curly brace usage, broken ``@[`` references, dialogue lines missing braces.

    What the three have in common is "the parser doesn't error, but the derived result is the opposite of author
    intent": dialogue degrades into visual description, the speaker gets derived into a reference image, a broken
    token goes as-is into the provider request. Machine output has no author intent to protect, so all are
    rejected loudly in the syntax check: not silently, and without rewriting for the model.
    """
    for idx, line in enumerate(text.splitlines()):
        if any(ch in line for ch in _FULLWIDTH_BRACES):
            raise DraftViolation(
                f"{label} uses full-width curly braces: {line.strip()[:40]!r}; "
                "dialogue and voiceover braces must be half-width `{}`; full-width braces are not recognized as dialogue",
                code="fullwidth_braces",
                label=label,
                line=idx,
                params={"label": label, "excerpt": repr(line.strip()[:40])},
            )
        malformed = find_malformed_mention(line)
        if malformed is not None:
            raise DraftViolation(
                f"{label} has a malformed asset reference: {malformed!r}; "
                "references must be written as `@[asset name]` with closed brackets and a non-empty name, otherwise "
                "they are left out of references and sent as-is in the video request",
                code="malformed_mention",
                label=label,
                line=idx,
                params={"label": label, "excerpt": repr(malformed)},
            )
        parts = split_speech_line(line)
        leads_with_speech = bool(parts) and isinstance(parts[0], SpeechMark) and bool(parts[0].speaker)
        # Only a registered character + colon counts as a broken dialogue line: a scene / prop as a subheading
        # normal script_plan output.
        if not leads_with_speech and (leading_mention_before_colon(line) or "") in character_references:
            raise DraftViolation(
                f"{label} has invalid dialogue syntax: {line.strip()[:40]!r}; "
                "dialogue must be written as `@[character]{line}` with a non-empty speaker and the line wrapped in half-width braces, "
                "otherwise it is treated as visual description and the whole line is lost",
                code="dialogue_line_syntax",
                label=label,
                line=idx,
                params={"label": label, "excerpt": repr(line.strip()[:40])},
            )
        # Only check what remains outside markers: a dialogue line already recognized on a line is not penalized because the same line has other braces.
        rest = speech_line_description(parts)
        if "{" not in rest and "}" not in rest:
            continue
        excerpt = line.strip()[:40]
        if rest.count("{") != rest.count("}"):
            raise DraftViolation(
                f"{label} has an unclosed curly brace: {excerpt!r}",
                code="unclosed_brace",
                label=label,
                line=idx,
                params={"label": label, "excerpt": repr(excerpt)},
            )
        raise DraftViolation(
            f"{label} uses curly braces in visual description: {excerpt!r}; "
            "braces are reserved for speech: write dialogue as `@[character]{line}` and voiceover as `{voiceover}`; "
            "the speaker must be non-empty and braces must not be nested",
            code="braces_in_description",
            label=label,
            line=idx,
            params={"label": label, "excerpt": repr(excerpt)},
        )


def _has_description_line(text: str) -> bool:
    """Whether the unit has visual description: some line still has non-empty text after stripping all utterance markers."""
    return any(strip_speech_marks(line).strip() for line in text.splitlines())


def dialogue_speakers(text: str) -> list[str]:
    """Speakers of dialogue markers in order of appearance (deduplicated) -- registration validation uses this to check
    whether a speaker is a registered character.

    Speakers come from ``split_speech_line`` and are already normalized at the parser entry into the asset-name
    comparison coordinate system (``_normalize_source`` in ``lib.script.reference_video.text_parser``), the same
    form as the normalized asset table keys; this function uses that result directly without further normalization.

    voice belongs to the identity, and a derivative shares the base look's reference audio and voice (see
    ``docs/adr/0072``). The written appearance is covered by ``speech_speaker_references``.
    """
    seen: set[str] = set()
    speakers: list[str] = []
    for line in text.splitlines():
        for mark in line_speech_marks(line):
            if mark.speaker and mark.speaker not in seen:
                seen.add(mark.speaker)
                speakers.append(mark.speaker)
    return speakers


def normative_lines(text: str) -> list[tuple[str, str, str]]:
    """All utterance markers in order of appearance: ``(kind, speaker, line text)``, ``kind`` is dialogue / voiceover.

    prompt_authoring's structure-preserving diff compares these: visual description may expand freely, utterance
    markers must stay verbatim.

    Dialogue lines and speakers are already normalized to NFC at the parser entry (``_normalize_source`` in
    ``lib.script.reference_video.text_parser``): the source may be stored as NFD while the model writes back NFC;
    the two forms look identical but differ under verbatim comparison, so the structure-preserving diff would judge
    a pure encoding difference as a rewrite; speaking time estimation also requires NFC (in word-counted languages
    combining marks split one word into several reading units). Normalizing once in the parser keeps both consumers
    consistent by construction.
    """
    result: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        result.extend(
            ("dialogue" if mark.speaker else "voiceover", mark.speaker, mark.text) for mark in line_speech_marks(line)
        )
    return result


def validate_unit_text(
    label: str,
    text: str,
    project: dict[str, Any],
    *,
    unit_id: str | None = None,
    max_refs: int | None,
    max_speakers: int | None = None,
    tolerated_speakers: Collection[str] = (),
) -> list[ReferenceResource]:
    """校验一个 unit 的正文并机械派生参考图引用。

    覆盖的阻断违约：正文为空或只有发声记号、引用语法误用（花括号、写坏的引用、缺花
    括号的台词）、``@[名称]`` 未登记（含台词记号的说话人位与它写下的衍生）、参考图数超模型
    上限、说话人数超规划期上限。正文是唯一落盘物，派生结果只服务本次校验与能力判定，不写回。

    ``max_speakers`` 是规划期单个视频单元的说话人数上限，取
    :attr:`~lib.script.reference_video.voice_settings.VoiceRenderSettings.planning_speaker_limit`（参考音频
    会随请求挂出时才非 None）；None 不约束。说话人按 :func:`dialogue_speakers` 计数：按角色本体去重，
    角色未设参考音频时同样计入，口径比渲染层截断更严，补设参考音频后不必重新拆分。

    ``tolerated_speakers`` 里的说话人不要求已登记：正式正文里确认过的说话人可以是未登记的
    群演，执行时该行不绑声音、按原文发送。
    """
    if not text.strip():
        raise DraftViolation(
            f"{label} has empty text",
            code="empty_text",
            label=label,
            params={"label": label},
        )

    # Registered names are always taken from the reference catalog: catalog names are already in the comparison
    # coordinate system, the text side is normalized at the parser entry, and only same-form sides compare correctly.
    catalog = build_reference_catalog(project)
    _assert_line_syntax(label, text, catalog.reference_names("character"))

    # Text with only dialogue and voiceover has no visual to generate: the empty-text check above can't catch it when the whole text is non-empty.
    if not _has_description_line(text):
        raise DraftViolation(
            f"{label} has no visual description; a unit with only dialogue and voiceover has nothing to render",
            code="blank_description",
            label=label,
            params={"label": label},
        )

    # Shares ``derive_references_from_text`` with the editor preview: strictness differs (here missing and over-limit
    refs, missing = derive_references_from_text(text, project)
    if missing:
        raise DraftViolation(
            f"{label} references unregistered asset names: {missing}; asset names must match the three project.json tables exactly",
            code="unregistered_asset",
            label=label,
            params={"label": label, "field": "text", "names": missing},
        )

    # The speaker slot asks not "can it be referenced" but "is it a character asset": that decides which reference audio the line binds to.
    tolerated = {asset_name_comparison_key(name) for name in tolerated_speakers}
    registered_speakers = catalog.asset_names("character")
    bad_speakers = sorted({s for s in dialogue_speakers(text) if s not in registered_speakers and s not in tolerated})
    if bad_speakers:
        raise DraftViolation(
            f"{label} has dialogue speakers not registered as character assets: {bad_speakers}; the speaker decides which reference audio the line uses, so it must be a registered character",
            code="unregistered_speaker",
            label=label,
            params={"label": label, "names": bad_speakers},
        )

    # The base look is registered but the speaker slot is still not among the reference names, so that character can
    # only lack this derivative. Split into two violations: one says register the character, the other says register
    # the derivative or rename; merging them into one sentence would point the fix in the wrong direction.
    character_references = catalog.reference_names("character")
    bad_forms = sorted(
        {name for name in speech_speaker_references(text) if name not in character_references and name not in tolerated}
    )
    if bad_forms:
        raise DraftViolation(
            f"{label} has dialogue speakers using a variant the character does not have: {bad_forms}; "
            "register the variant under that character first, or use the base name `@[character]{line}`",
            code="unregistered_speaker_derivative",
            label=label,
            params={"label": label, "names": bad_forms},
        )

    if max_refs is not None and len(refs) > max_refs:
        raise DraftViolation(
            f"{label} uses {len(refs)} reference images, above the model limit of {max_refs}; fold minor characters into the background description (without `@` references)",
            code="refs_over_limit",
            label=label,
            params={"label": label, "count": len(refs), "limit": max_refs},
        )
    if max_speakers is not None and (speaker_count := len(dialogue_speakers(text))) > max_speakers:
        raise DraftViolation(
            f"{label} has {speaker_count} speakers, above the model limit of {max_speakers} reference audio clips; "
            "split the shot by speaker so no video unit exceeds the limit",
            code="speakers_over_limit",
            label=label,
            params={"label": label, "count": speaker_count, "limit": max_speakers},
        )
    canonical_unit_id = unit_id if unit_id is not None else label.removeprefix("unit ").strip()
    admission = admit_script_unit("video_units", {"unit_id": canonical_unit_id, "text": text})
    if not admission.allowed:
        raise DraftViolations(
            [speech_problem_violation(problem, label=f"unit {problem.unit_id}") for problem in admission.problems]
        )
    return refs


def dialogue_spoken_seconds(text: str, language: object, speech_rate_override: float | None = None) -> float:
    """Estimated speaking seconds of all dialogue in the unit; when ``speech_rate_override`` is None the language default speech rate is used."""
    # language comes from project.json and may be dirty non-string data; non-strings fall back to None (default speech
    # rate estimate), same convention as the prompt construction side -- otherwise ``language.strip()`` in
    # ``count_reading_units`` would raise AttributeError after an already-paid call, losing the draft too.
    language = language if isinstance(language, str) else None
    # Dialogue comes from normative_lines, already NFC-normalized: the en / vi branches of ``count_reading_units``
    # count words with ``\b\w+\b``, and in NFD form combining marks don't count as word characters, so one Vietnamese
    # word would be split into several units (a 9-word sentence counted as 16), inflating the estimate and flagging a
    # unit that can be spoken in time as overloaded.
    return sum(estimate_spoken_seconds(line[2], language, speech_rate_override) for line in normative_lines(text))


def validate_dialogue_load(
    label: str,
    text: str,
    duration_seconds: int,
    language: object,
    speech_rate_override: float | None = None,
) -> None:
    """Check that the unit's dialogue can be spoken in time: a violation when the speaking estimate exceeds the unit
    duration (with tolerance factor).

    Duration is billing, and unit duration is finalized in script_plan; overwritten dialogue means the final cut will
    inevitably swallow words or rush, and this is fixable at the script_plan stage (re-split units or cut dialogue),
    whereas finding it after generation means starting over. ``speech_rate_override`` is the project-level speech
    rate override, None falls back to the language default -- same source as the prompt construction side, so the
    lower bound the prompt gives and the upper bound checked here always use the same ruler.
    """
    spoken = dialogue_spoken_seconds(text, language, speech_rate_override)
    budget = duration_seconds * (1 + SPEECH_OVERFLOW_TOLERANCE)
    if spoken > budget:
        raise DraftViolation(
            f"{label} dialogue takes about {spoken:.1f}s to speak, longer than the unit's {duration_seconds}s "
            f"(limit {budget:.1f}s with {SPEECH_OVERFLOW_TOLERANCE:.0%} tolerance); "
            "choose a longer duration, split the unit, or shorten the dialogue",
            code="dialogue_overload",
            label=label,
            params={
                "label": label,
                "spoken": f"{spoken:.1f}",
                "duration": duration_seconds,
                "tolerance": f"{SPEECH_OVERFLOW_TOLERANCE:.0%}",
                "budget": f"{budget:.1f}",
            },
        )


def assert_dialogue_preserved(label: str, script_plan_text: str, prompt_authoring_text: str) -> None:
    """prompt_authoring structure-preserving diff: the sequence of utterance markers must match script_plan verbatim.

    prompt_authoring's job is prompt authoring; dialogue is part of the content contract for which the user already
    completed content review in script_plan. Changed words, additions, deletions and reordering all fail loudly and
    are never silently accepted -- when dialogue doesn't fit the visuals, the right way out is to error back to
    script_plan, not to have prompt_authoring rewrite the dialogue to fit.
    """

    def _speech_syntax(line: tuple[str, str, str]) -> str:
        _kind, speaker, spoken = line
        return f"@[{speaker}]{{{spoken}}}" if speaker else f"{{{spoken}}}"

    before = normative_lines(script_plan_text)
    after = normative_lines(prompt_authoring_text)
    if before == after:
        return
    if len(before) != len(after):
        raise DraftViolation(
            f"{label} dialogue line count changed (script_plan has {len(before)}, prompt_authoring produced {len(after)}); "
            "prompt_authoring only writes prompts, dialogue must be kept verbatim",
            code="dialogue_line_count_changed",
            label=label,
            params={"label": label, "before": len(before), "after": len(after)},
        )
    for index, (old, new) in enumerate(zip(before, after, strict=True), start=1):
        if old != new:
            raise DraftViolation(
                f"{label} dialogue line {index} was rewritten (was: {old[1] or 'voiceover'} '{old[2]}', "
                f"now: {new[1] or 'voiceover'} '{new[2]}'); prompt_authoring only writes prompts, dialogue must be kept verbatim",
                code="dialogue_rewritten",
                label=label,
                params={"label": label, "index": index, "before": _speech_syntax(old), "after": _speech_syntax(new)},
            )


__all__ = [
    "SPEECH_OVERFLOW_TOLERANCE",
    "DraftViolation",
    "DraftViolations",
    "assert_dialogue_preserved",
    "collect_violations",
    "dialogue_speakers",
    "dialogue_spoken_seconds",
    "is_verbatim_source_anchor",
    "normative_lines",
    "render_violation_report",
    "validate_dialogue_load",
    "validate_source_text_anchor",
    "validate_unit_text",
    "violation_items",
]
