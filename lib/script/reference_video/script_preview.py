"""Read-time derivation from video unit text: utterances + degradation visibility warnings.

The text is the single source of truth; utterances, like reference images, are derived mechanically and not saved
(see ADR 0064).

Dialogue syntax (same source as the inline splitting primitives of :mod:`lib.script.reference_video.text_parser`):

- Both may appear anywhere in a line, several per line; braces not recognized as utterance markers derive nothing
  and are kept as-is, only emitting a warning -- no "guess the speaker from the nearest mention in the line"
  heuristic, since a wrong guess would silently bind the dialogue line to the wrong character's reference audio

Warnings are locale-neutral ``{"key", "params"}`` entries (same shape as the existing ``result.warnings``),
rendered by the router / task list in the request language.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from lib.project.asset_types import BUCKET_KEY, asset_name_comparison_key, normalize_asset_bucket
from lib.references.reference_catalog import build_reference_catalog, split_derivative_reference
from lib.script.reference_video.text_parser import (
    derive_references_from_text,
    speech_line_description,
    speech_speaker_references,
    split_speech_line,
)
from lib.script.reference_video.voice_settings import VoiceRenderSettings
from lib.script.script_models import Utterance

_EXCERPT_LEN = 30

WARN_UNREGISTERED_MENTION = "ref_warn_unregistered_mention"
WARN_UNCLOSED_BRACE = "ref_warn_unclosed_brace"
WARN_BRACES_NOT_SPEECH = "ref_warn_braces_not_speech"
WARN_UNREGISTERED_SPEAKER = "ref_warn_unregistered_speaker"
WARN_SPEAKER_WITHOUT_AUDIO = "ref_warn_speaker_without_audio"
WARN_SPEAKER_AUDIO_UNAVAILABLE = "ref_warn_speaker_audio_unavailable"
WARN_REFERENCE_AUDIO_OVERFLOW = "ref_warn_reference_audio_overflow"
WARN_SILENT_MODEL = "ref_warn_silent_model"
WARN_SILENT_EPISODE = "ref_warn_silent_episode"
WARN_SPEAKER_AUDIO_NEEDS_IMAGE = "ref_warn_speaker_audio_needs_image"
WARN_UNIT_WITHOUT_SCENE = "ref_warn_unit_without_scene"


@dataclass(frozen=True)
class ScriptPreview:
    """The read-time derivation result of one video unit text, i.e. the content source of the editor's "parse preview panel"."""

    utterances: list[Utterance]
    warnings: list[dict[str, Any]] = field(default_factory=list)


def _warning(key: str, **params: Any) -> dict[str, Any]:
    return {"key": key, "params": params}


def derive_utterances(text: str) -> tuple[list[Utterance], list[dict[str, Any]]]:
    """Derive utterances line by line and collect syntax-level warnings (unclosed braces / unrecognized braces).

    Utterance markers may appear anywhere in a line, one line may derive several utterances, in the order they appear
    in the text. Warnings only look at the residual description **outside markers**: a marker already recognized in a
    line should not be swallowed because the same line also has other braces; the ``line`` parameter is a 1-based line
    number so the presentation layer can anchor the warning to a specific line of the text.

    Pure syntax layer: it doesn't know the project asset table; whether a speaker is registered is decided separately
    by :func:`build_script_preview`.
    """
    utterances: list[Utterance] = []
    warnings: list[dict[str, Any]] = []
    for index, line in enumerate(text.splitlines(), start=1):
        parts = split_speech_line(line)
        for part in parts:
            if isinstance(part, str):
                continue
            if part.speaker:
                utterances.append(Utterance(kind="dialogue", speaker=part.speaker, text=part.text))
            else:
                utterances.append(Utterance(kind="voiceover", text=part.text))
        rest = speech_line_description(parts)
        if rest.count("{") != rest.count("}"):
            warnings.append(_warning(WARN_UNCLOSED_BRACE, line=index, excerpt=line.strip()[:_EXCERPT_LEN]))
        elif "{" in rest or "}" in rest:
            warnings.append(_warning(WARN_BRACES_NOT_SPEECH, line=index))
    return utterances, warnings


@dataclass(frozen=True)
class VoiceBindings:
    """The voice derivation result of a text: who speaks and who is bound to which reference audio clip.

    ``speakers`` are the registered dialogue speakers (first-appearance order) -- part one's voice trait declarations
    are emitted in this order. ``audio_speakers`` is the subset actually bound to reference audio, **and its order is
    come from one derivation, not recomputed separately).
    """

    speakers: list[str]
    audio_speakers: list[str]
    warnings: list[dict[str, Any]]


def derive_voice_bindings(
    utterances: list[Utterance],
    characters: dict,
    settings: VoiceRenderSettings,
    *,
    speakers_with_reference_image: Collection[str] | None = None,
) -> VoiceBindings:
    """Mechanically derive voice bindings from utterances: speaker order, reference audio numbering and degradation warnings.

    ``settings`` gathers the voice input profile of this render (see :class:`~lib.script.reference_video.voice_settings
    .VoiceRenderSettings`). Only ``native`` (class A, native audio reference) involves reference audio binding and
    limits, so the "no reference audio set" and "over the clip limit" warnings are only emitted for that profile; for
    ``none`` (truly silent) a silent notice is emitted instead.

    When ``settings.requested_generate_audio`` is False, ``audio_speakers`` is never produced regardless of the model
    tier, and an "episode is silent" notice is emitted instead. Reference audio is gated only here, so the prompt's
    promises a voice reference but the request has no matching audio clip; dialogue rendering is independent of this
    switch (see also :func:`lib.script.reference_video.prompt_render
    ._render_segment_two`), and the provider can still use the dialogue text as a lip-sync reference. The silent
    notice takes precedence over the ``none`` profile's ``WARN_SILENT_MODEL``: both mean "this episode has no audible
    sound", and when the user deliberately turned audio off, saying the model produces no audio would point
    troubleshooting in the wrong direction.

    When ``settings.audio_ready`` is None, decide by the character asset's ``reference_audio`` field being non-empty;
    the execution layer passes the names of characters whose files are resolved and actually exist, so that the
    numbering is strictly the same length as the audio clips actually sent with the request -- if the field points to a
    function, avoiding divergence between the binding the preview promises and the one generation actually sends. When
    not None, two degradation reasons are distinguished: the character's ``reference_audio`` field unset emits
    ``WARN_SPEAKER_WITHOUT_AUDIO``; the field set but not in the set emits ``WARN_SPEAKER_AUDIO_UNAVAILABLE`` -- the
    former means add audio in the character settings, the latter means the field is filled and the audio it points to
    should be checked; different troubleshooting directions, so they can't be merged into one warning. The latter has
    more than one cause (a deleted file, or a field value pointing outside ``characters/refs_audio``, are both excluded
    by :func:`lib.script.reference_video.prompt_render.resolve_reference_audio_paths`), so the copy only says
    "unavailable" without asserting which.

    When ``settings.requires_reference_image`` is True (the target backend requires each audio clip to be attached to a
    specific reference item, e.g. wan2.7-r2v), off-screen-only (no reference image) speakers are not bound even with
    usable audio -- once bound, that character's audio clip would count toward ``max_reference_audio``, but the backend
    has no item to attach it to, so it would either be mismatched to another character/scene or fail hard. The
    degradation emits its own warning (rather than reusing "no reference audio set", since the cause differs: here the
    audio really is usable, there's just no visual to attach to). ``speakers_with_reference_image`` is the set of
    character names for the reference images actually sent with this request, read only when that flag is True.

    The character table and the two name-based sets (``audio_ready`` / ``speakers_with_reference_image``) are all
    first normalized into the asset-name comparison coordinate system
    (:func:`lib.project.asset_types.asset_name_comparison_key`). Missing normalization on one side doesn't error but
    silently degrades -- the character is judged "unregistered" and gets no voice declaration, or "no usable audio" and
    gets no reference audio binding, and the user gets a final cut with the wrong voice plus a non-blocking warning.
    """
    warnings: list[dict[str, Any]] = []
    characters = normalize_asset_bucket(characters)

    seen: list[str] = []
    for entry in utterances:
        speaker = asset_name_comparison_key(entry.speaker or "")
        if speaker and speaker not in seen:
            seen.append(speaker)

    registered: list[str] = []
    for speaker in seen:
        if speaker in characters:
            registered.append(speaker)
        else:
            warnings.append(_warning(WARN_UNREGISTERED_SPEAKER, name=speaker))

    audio_speakers: list[str] = []
    if settings.is_silent:
        # Only notify for attributed dialogue: unattributed narration never enters the prompt (see
        # :func:`lib.script.reference_video.prompt_render._render_segment_two`), and both messages say "dialogue is only used
        # as prompt reference", which would point troubleshooting the wrong way for a text with only narration. Unregistered
        # speakers count as attributed -- their lines are rendered as in the original. The "audio turned off for this
        # episode" notice takes precedence over "model produces no audio" -- the former is a switch the user can change now.
        if any(entry.speaker for entry in utterances):
            if not settings.requested_generate_audio:
                warnings.append(_warning(WARN_SILENT_EPISODE))
            else:
                warnings.append(_warning(WARN_SILENT_MODEL, provider=settings.provider_id, model=settings.model_id))
    elif settings.voice_consistency == "native":
        image_names = {asset_name_comparison_key(name) for name in speakers_with_reference_image or ()}
        audio_ready = (
            {asset_name_comparison_key(name) for name in settings.audio_ready}
            if settings.audio_ready is not None
            else None
        )
        # Audio numbering = dialogue speaker first-appearance order, truncated at the max_reference_audio limit.
        for speaker in registered:
            char_data = characters.get(speaker)
            audio_field_set = bool(char_data.get("reference_audio")) if isinstance(char_data, dict) else False
            has_audio = speaker in audio_ready if audio_ready is not None else audio_field_set
            if not has_audio:
                if audio_ready is not None and audio_field_set:
                    warnings.append(_warning(WARN_SPEAKER_AUDIO_UNAVAILABLE, name=speaker))
                else:
                    warnings.append(_warning(WARN_SPEAKER_WITHOUT_AUDIO, name=speaker))
            elif settings.requires_reference_image and speaker not in image_names:
                warnings.append(_warning(WARN_SPEAKER_AUDIO_NEEDS_IMAGE, name=speaker))
            elif settings.max_reference_audio is not None and len(audio_speakers) >= settings.max_reference_audio:
                warnings.append(
                    _warning(WARN_REFERENCE_AUDIO_OVERFLOW, limit=settings.max_reference_audio, name=speaker)
                )
            else:
                audio_speakers.append(speaker)

    return VoiceBindings(speakers=registered, audio_speakers=audio_speakers, warnings=warnings)


def unit_lacks_scene_reference(text: str, project: dict) -> bool:
    """The unit text references no registered scene asset at all (only applies when the project has registered scenes).

    Without a scene reference the model freely decides the location, and adjacent units alternating indoors/outdoors
    each improvise and don't match up; when the project has not registered any scene asset this is always False --
    there is no scene to reference and the hint could suggest no action (product-centered ad projects fall into this
    case).

    The single exit for this criterion: the editor preview's read-time warning and the per-unit hint in the split
    receipt both go through this function; if each decided separately, the same text would give opposite conclusions in
    the two panels. Decided on the untrimmed derived result: this asks whether the author wrote a scene reference, not
    which images the capability limit trimmed.
    """
    if not (project.get(BUCKET_KEY["scene"]) or {}):
        return False
    references, _missing = derive_references_from_text(text, project)
    return not any(ref.type == "scene" for ref in references)


def build_script_preview(
    text: str,
    project: dict,
    settings: VoiceRenderSettings,
) -> ScriptPreview:
    """把视频单元正文派生成 utterances + 降级可见性 warning。

    ``settings`` 必填无兜底（同 ``render_unit_prompt``），须与执行层拿到的同一份声音输入档同步，
    否则预览会显示音频已绑定、实际请求却不带音频段。其中 ``requires_reference_image``（目标 backend 是否
    要求音频逐段挂图）不涉及 IO，预览虽不碰文件系统也须一并同步，遗漏会让预览显示已绑定、
    执行时才降级，用户直到生成后才发现声音没生效。``settings.audio_ready`` 在预览侧留 None：
    预览不解析文件，按角色资产的 ``reference_audio`` 字段非空判定。

    未登记的 ``@[名称]`` 只发 warning、不阻断：正文是作者写的，预览没有可保护的机器契约。
    说话人位写了该角色没有的衍生时同判——那个 ``@[角色/衍生]`` 不进参考图派生（说话人位一律
    不进），未登记的事实要另行报出来，否则编辑器对它完全沉默。本体本身未登记时不在此重复：
    那条由 ``derive_voice_bindings`` 的未登记说话人 warning 报出。
    """
    references, missing = derive_references_from_text(text, project)

    character_references = build_reference_catalog(project).reference_names("character")
    # The same name may be written both outside markers and in a speaker slot; the two are deduplicated separately and
    # don't exclude each other; without subtracting missing, the same unregistered derivative would show two identical
    # hints in the preview panel.
    already_reported = set(missing)
    unknown_derivatives = [
        reference
        for reference, (base, derivative) in (
            (reference, split_derivative_reference(reference)) for reference in speech_speaker_references(text)
        )
        if derivative
        and base in character_references
        and reference not in character_references
        and reference not in already_reported
    ]
    warnings = [_warning(WARN_UNREGISTERED_MENTION, name=name) for name in [*missing, *unknown_derivatives]]
    if unit_lacks_scene_reference(text, project):
        warnings.append(_warning(WARN_UNIT_WITHOUT_SCENE))
    utterances, syntax_warnings = derive_utterances(text)
    warnings.extend(syntax_warnings)

    character_image_names = {ref.name for ref in references if ref.type == "character"}

    bindings = derive_voice_bindings(
        utterances,
        project.get(BUCKET_KEY["character"]) or {},
        settings,
        speakers_with_reference_image=character_image_names,
    )
    warnings.extend(bindings.warnings)

    return ScriptPreview(utterances=utterances, warnings=warnings)
