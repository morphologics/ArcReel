"""Three-part rendering for the reference-to-video path: unit content + asset table + capability tier → the prompt
sent to the video model.

Part one (subject binding + voice declarations) and part three (style block + negative constraints) are
generated mechanically at render time, not left to the LLM's diligence; the whole prompt is rendered by the
built-in template ``reference_video/unit``, and this module produces the slot values for the first two parts.
Rendering is a pure function and the result is not saved, so existing content gets the new rendering without
migration.

Division of the three parts:

  i.e. "X's dialogue voice reference @audioN, take only timbre, pace and emotion, dialogue follows the text,
  voice traits: ..."). Audible classes A/B both get voice traits injected; neither silent path (class C models
  that produce no audio, audio turned off for this episode) gets them
- **Part three**: shared style block + ``Avoid`` line (the video negative prompt; all negative constraints on this
  path are carried by it); when two or more distinct characters appear in the frame, clone or twin exclusions are
  appended. With product reference images, a product high-fidelity statement follows

The input for every content mode is the unit text, a single free-text block, and the text only covers part two;
subject binding and reference image order are both derived by parsing ``@[X]`` mentions
(:func:`render_unit_prompt`). The text contains no absolute seconds; duration goes through the request field.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.project.asset_types import BUCKET_KEY, asset_name_comparison_key, normalize_asset_bucket
from lib.prompts.prompt_style import normalize_style_value
from lib.prompts.prompt_templates.builtin import builtin_templates
from lib.references.reference_catalog import ReferenceCatalog, build_reference_catalog
from lib.script.reference_video.script_preview import (
    WARN_UNREGISTERED_MENTION,
    derive_utterances,
    derive_voice_bindings,
)
from lib.script.reference_video.text_parser import (
    SpeechMark,
    derive_references_from_text,
    extract_mentions,
    render_mentions_as_subjects,
    resolve_references,
    split_speech_line,
)
from lib.script.reference_video.voice_settings import VoiceRenderSettings
from lib.script.script_models import ReferenceResource
from lib.speech.audio_utils import resolve_audio_ref_path

#: Fixed in-project directory for character reference audio (same convention as upload / TTS sample storage).
ASSET_AUDIO_SUBDIR = "characters/refs_audio"


def _character_bucket(project: dict) -> dict[str, Any]:
    """The project character table, keys already normalized into the asset-name comparison coordinate system; non-dict
    (project.json broken by external editing) is treated as empty.

    The validator only checks inner entries when the field itself is a dict (see ``lib.project.data_validator``), so a
    malformed project whose whole field is not a dict is not rejected; this module indexes the character table by name
    in several places, so it normalizes once where the value is taken, to avoid each call site adding its own
    isinstance check.

    Name-side normalization likewise lives here (see :func:`lib.project.asset_types.normalize_asset_bucket`): the
    speakers and mention names compared against the character table come from the parser and are already normalized,
    while the form in which the character table is stored is out of our control.
    """
    return normalize_asset_bucket(project.get(BUCKET_KEY["character"]))


@dataclass(frozen=True)
class RenderedUnitPrompt:
    """The rendered output of one unit.

    ``VideoGenerationRequest.reference_audio_files`` in the same order -- this is the only binding contract between
    the prompt text and the request fields (which character maps to which audio is not in the request).

    ``audio_speaker_reference_index`` has the same length and order as ``audio_speakers``: item i is the
    ``reference_images`` index (0-based) for that speaker, None when there is no reference image (off-screen-only
    character). Reference audio order (first appearance of dialogue speakers) and reference image order (first
    appearance of mentions) are derived independently; if the backend requires each audio clip to be attached to a
    specific reference item (``VideoCapabilities.reference_audio_per_image``), callers must assemble
    ``VideoGenerationRequest.reference_audio_targets`` from this field and must not assume the two lists are
    naturally in the same order.
    """

    prompt: str
    audio_speakers: list[str]
    audio_speaker_reference_index: list[int | None] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)


def render_unit_prompt(
    text: str,
    project: dict,
    references: list[ReferenceResource],
    settings: VoiceRenderSettings,
) -> RenderedUnitPrompt:
    """把一个 unit 的书写文稿渲染成三段论 backend prompt。

    ``references`` 是**实际随请求发出**的参考图列表，其顺序即
    ``图片N`` 编号——与 ``reference_images`` 严格等长同序，被裁掉的名字退化为原文不产生
    悬空绑定。参考图顺序由调用方从同一份正文派生（``@mention`` 首现、台词记号的 speaker 位
    不计入），本函数只消费不重算。

    ``settings`` 是渲染所用的声音输入档（见 :class:`~lib.script.reference_video.voice_settings
    .VoiceRenderSettings`），必填无兜底：这一档决定这一集听不听得到声音，缺省成任何一个方向都是
    替调用方猜——猜有声会给无声项目注入声音特征，漏传时报错才让新调用方在接线阶段就发现。
    ``requires_reference_image`` 为 True 时（backend 要求音频逐段挂在
    具体参考素材项上），纯画外 speaker 不绑定音频（降级 + warning）——绑定后 ``@音频N`` 编号会
    写进 prompt 文本，若随后才在 backend 层过滤会让文本承诺的绑定与实际发出的
    ``reference_audio_files`` 分叉，必须在编号生成前就排除。

    无声路径（``settings.is_silent``）不产出任何音频绑定：``@音频N`` 与「声音特征：…」都不进
    prompt、``audio_speakers`` 为空，调用方组装出的 ``reference_audio_files`` 随之为空。第二段的
    台词渲染不看这一位——无声视频里台词文本照常下发，供应商可用作口型参考。

    warning 与解析预览面板同一批 ``{key, params}`` 条目，由调用方并入任务 ``result.warnings``。

    第三段的风格块取 ``project`` 的 ``style`` 与 ``style_description``。分身排除项按正文中已登记的
    完整角色列表判断，不随供应商参考图上限裁剪；同一角色的本体与衍生仍合并计一个（见 ``docs/adr/0072``）。
    商品高保真声明只在商品参考图实际随请求发出时注入——声明指向「商品参考图」，参考缺席时
    注入只会误导模型。
    """
    mentions = extract_mentions(text)
    utterances, warnings = derive_utterances(text)

    # ``references`` is an input (derived results persisted upstream), and the encoding form its names were stored in
    # is out of our control; the text side comes from the parser and is already normalized. Only when both sides have the
    # same form do subject markers and image numbers match -- without normalization that character's binding line would
    # be missing and the audio could not attach to an image, all without any error.
    references = [ReferenceResource(type=ref.type, name=asset_name_comparison_key(ref.name)) for ref in references]

    registered, missing = resolve_references(mentions, project)
    warnings = [_warning_unregistered(name) for name in missing] + warnings
    # Subject markers are decided by **asset table registration**, decoupled from reference image numbering: a name
    # trimmed by the capability limit is still a subject in the frame, it just didn't get an image sent this time (same
    # for off-screen-only characters -- subject, no image). Only unregistered mentions stay as plain text.
    subjects = {ref.name for ref in registered}

    # Audio can only attach to character reference images; filter by type, then build the name → index map.
    character_image_no = {ref.name: i for i, ref in enumerate(references, start=1) if ref.type == "character"}

    characters = _character_bucket(project)
    catalog = build_reference_catalog(project)
    bindings = derive_voice_bindings(
        utterances,
        characters,
        settings,
        speakers_with_reference_image=set(character_image_no),
    )
    warnings.extend(bindings.warnings)

    audio_no, audio_speaker_reference_index = _number_audio_speakers(bindings.audio_speakers, character_image_no)

    request_character_forms = _character_forms_by_entity(references, catalog)
    co_present_characters = list(_character_forms_by_entity(registered, catalog))
    prompt = builtin_templates.render(
        "reference_video/unit",
        declarations=_render_segment_one(
            [ref.name for ref in references],
            bindings.speakers,
            audio_no,
            characters,
            settings,
            request_character_forms,
        ),
        body=_render_segment_two(text, subjects, characters, catalog),
        style=normalize_style_value(project.get("style")),
        style_description=normalize_style_value(project.get("style_description")),
        co_present_characters=co_present_characters if len(co_present_characters) >= 2 else [],
        products=list(dict.fromkeys(ref.name for ref in references if ref.type == "product" and ref.name)),
    )
    return RenderedUnitPrompt(
        prompt=prompt,
        audio_speakers=list(bindings.audio_speakers),
        audio_speaker_reference_index=audio_speaker_reference_index,
        warnings=warnings,
    )


def render_video_unit_prompt(
    unit: dict,
    project: dict,
    settings: VoiceRenderSettings,
    *,
    request_references: list[ReferenceResource] | None = None,
) -> RenderedUnitPrompt:
    """Render the exact reference-video prompt from one current projected unit."""

    raw_text = unit.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    if not text.strip():
        raise ValueError("reference video unit prompt is empty: text is blank")
    references = request_references
    if references is None:
        references, _missing = derive_references_from_text(text, project)
    return render_unit_prompt(text, project, references, settings)


def _warning_unregistered(name: str) -> dict[str, Any]:
    return {"key": WARN_UNREGISTERED_MENTION, "params": {"name": name}}


def _render_voice_declarations(
    speakers: list[str],
    audio_no: dict[str, int],
    characters: dict,
    settings: VoiceRenderSettings,
) -> list[str]:
    """声音声明行：``<X>的台词音色参考 @音频N，只取音色、语速与情绪，台词以正文为准，声音特征：…``。剧集与 ad 路径共用——两者的
    主体绑定行统一使用 mention 派生的 ``ReferenceResource``；声音声明只认「已登记的
    dialogue speaker」，与主体绑定行解耦，可整段复用。

    两条无声路径（``settings.is_silent``：模型不产音的 C 类、本集关闭音频）都不注入声音声明；
    听得到声音的 A/B 类均注入声音特征——官方建议音色还原不佳时补描述。台词渲染不受影响，
    照常进第二段（见 :func:`_render_segment_two`）。

    角色记录非 dict（外部编辑写坏的 project.json）按无声音特征处理，不索引脏值，保持
    软降级口径而非崩溃。
    """
    if settings.is_silent:
        return []
    lines: list[str] = []
    for name in speakers:
        parts: list[str] = []
        if name in audio_no:
            parts.append(f"台词音色参考 @音频{audio_no[name]}，只取音色、语速与情绪，台词以正文为准")
        char_data = characters.get(name)
        voice_style = str((char_data.get("voice_style") if isinstance(char_data, dict) else None) or "").strip()
        if voice_style:
            parts.append(f"声音特征：{voice_style}")
        if parts:
            lines.append(f"<{name}>的" + "，".join(parts) + "。")
    return lines


def _number_audio_speakers(
    audio_speakers: list[str], character_image_no: dict[str, int]
) -> tuple[dict[str, int], list[int | None]]:
    """``@音频N`` 编号与「每段音频对应哪张参考图」的下标，两条路径共用同一份派生口径。

    编号即 ``audio_speakers`` 的位置（speaker 首现顺序），也是 ``reference_audio_files``
    的请求字段顺序；下标列表与之等长同序，无参考图的纯画外 speaker 落 None。两者必须在
    同一处派生：分开算会让 prompt 文本里的 ``@音频N`` 与请求字段的下标各自漂移。
    """
    audio_no = {name: i for i, name in enumerate(audio_speakers, start=1)}
    reference_index = [
        (character_image_no[name] - 1) if name in character_image_no else None for name in audio_speakers
    ]
    return audio_no, reference_index


def _render_segment_one(
    labels: list[str],
    speakers: list[str],
    audio_no: dict[str, int],
    characters: dict,
    settings: VoiceRenderSettings,
    character_forms: dict[str, list[str]],
) -> str:
    """Subject binding + voice declarations.

    Part one of the official three-part structure is the reference source declaration area (face / camera movement /
    voice references side by side), so voice references and voice traits are concentrated here and dialogue only
    keeps a uniform sentence pattern. Declarations iterate over "registered characters with dialogue" rather than the
    reference image list: off-screen-only characters have no reference image (speaker slots don't count toward
    reference image derivation), but still get a voice declaration.

    ``labels`` are mention-derived subject marker texts, one per reference image sent with the request. Image numbers
    are assigned directly by position (not by name lookup); an empty label placeholder produces no binding line but
    the number still advances, so later image numbers don't fall out of step with the request order.

    ``character_forms`` is the grouping from :func:`_character_forms_by_entity`, used to declare multiple forms of
    the same character; it is grouped by asset entry and has a different source than the position-numbered ``labels``.

    Returns the ``declarations`` slot value of the ``reference_video/unit`` template.
    """
    lines: list[str] = []
    bindings = "、".join(f"<{label}>@图片{i}" for i, label in enumerate(labels, start=1) if label)
    if bindings:
        lines.append(bindings + "。")
    lines.extend(_render_form_declarations(character_forms))
    lines.extend(_render_voice_declarations(speakers, audio_no, characters, settings))
    return "\n".join(lines)


def _character_forms_by_entity(references: list[ReferenceResource], catalog: ReferenceCatalog) -> dict[str, list[str]]:
    """Group character reference images by the asset entry carrying them: ``base look name → [form markers of that
    entry]``, in reference image order.

    A derivative and its base look are two reference names with two reference images, yet refer to the same person
    (see ``docs/adr/0072``). Part one calls this function on the reference images actually sent with the request, part
    three on the complete registered references in the text; both merge character identity by the same project
    catalog. An unregistered name stands alone: it points to no entry and should not be merged with other names.

    Only ``character`` type references are considered: in legacy projects with names duplicated across types, looking
    up a same-named scene in the character table would find an entry and describe two unrelated images as two looks of
    the same character.
    """
    grouped: dict[str, list[str]] = {}
    for reference in references:
        if reference.type != "character" or not reference.name:
            continue
        entry = catalog.lookup("character", reference.name)
        grouped.setdefault(entry.asset_name if entry else reference.name, []).append(reference.name)
    return grouped


def _render_form_declarations(character_forms: dict[str, list[str]]) -> list[str]:
    """When multiple forms of the same character appear together, declare that they are different looks of the same person.

    A character's base look and derivatives are separate reference names, each with its own sheet (see
    ``docs/adr/0072``), and may appear together without limit. Without a declaration the model only sees two similar
    character reference images and treats them as two people in the frame, so ownership is made clear in the reference
    source declaration area. Characters appearing in only one form produce no declaration.
    """
    lines: list[str] = []
    for forms in character_forms.values():
        if len(forms) < 2:
            continue
        marks = [f"<{form}>" for form in forms]
        lines.append("、".join(marks[:-1]) + f"与{marks[-1]}是同一角色的不同形态，各自按对应参考图呈现。")
    return lines


#: Separator punctuation and whitespace (Chinese and English forms) used to decide whether both sides need merging after
#: a narration marker is dropped. Terminal punctuation is listed separately: at line end it legitimately closes the
#: sentence, whereas connecting punctuation in the middle of a line would dangle at line end.
_MARK_JOINERS = "，,、；;：:"
_MARK_TERMINATORS = "。.！!？?"
_MARK_SEPARATORS = _MARK_JOINERS + _MARK_TERMINATORS
_MARK_SPACES = " \t\u3000"


def _render_segment_two(text: str, subjects: Collection[str], characters: dict, catalog: ReferenceCatalog) -> str:
    """单元正文段：画面描述做 mention 替换，发声记号就地重组为官方句式。

    ``subjects`` 是已登记的 mention 名（未经能力上限裁剪）——主体记号 ``<X>`` 表达「画面里的
    这个人 / 物」，不指向图号，故与参考图编号解耦：裁掉图的名字照样是主体，只有未登记的
    mention 才留编辑器原文（配 ``ref_warn_unregistered_mention``）。

    正文逐行原样渲染，不再重排或加分段前缀：正文是作者写下的唯一真相，行文顺序即传达顺序。
    记号可写在行内任意位置，重组按位置就地替换、描述部分留在原处。说话人按**资产表**判定
    而非参考图列表：纯画外角色无参考图，台词照常重组。未登记的说话人按原文发送（warning 已由
    :func:`derive_voice_bindings` 发出），未被识别成记号的花括号同样原样发送——不做剥除，
    作者能在成片里看见自己写坏的那一段。

    说话人位写下的形态与描述位同形：``@[张三/劲装]{台词}`` 渲染成 ``<张三/劲装>说 {台词}``，
    同一角色在一条 prompt 里只有一种主体记号（见 ``docs/adr/0072``）。声音仍绑本体——那是
    ``SpeechMark.speaker`` 的职责，与画面上呈现哪套外观无关。写下的衍生没登记时退回本体记号，
    与描述位「未登记的 mention 留原文」不同：说话人位的记号是渲染期重组出来的，没有原文可留。

    无归属旁白（裸 ``{台词}``）整段丢弃、不进 prompt：叙述旁白只经 TTS 与后期配音交付
    （ADR 0089），会产音的视频模型拿到这段文本会连提示语一起念出、或让画面人物对着
    旁白对口型。同一行的画面描述照常渲染，只有记号本身消失。
    """
    lines: list[str] = []
    for line in text.splitlines():
        pieces: list[str | None] = []
        for part in split_speech_line(line):
            if isinstance(part, str):
                pieces.append(render_mentions_as_subjects(part, subjects))
            elif not part.speaker:
                pieces.append(None)
            elif part.speaker in characters:
                pieces.append(f"<{_speaker_subject(part, catalog)}>说 {{{part.text}}}")
            else:
                pieces.append(render_mentions_as_subjects(part.raw, subjects))
        lines.append(_join_line_pieces(pieces))
    return "\n".join(line for line in lines if line.strip())


def _speaker_subject(mark: SpeechMark, catalog: ReferenceCatalog) -> str:
    """说话人位的主体记号：写下且已登记的衍生取 ``本体/衍生``，否则取本体名。"""
    reference = mark.speaker_reference
    if mark.derivative and catalog.lookup("character", reference) is not None:
        return reference
    return mark.speaker


def _join_line_pieces(pieces: list[str | None]) -> str:
    """Join the rendered pieces of a line; ``None`` is a dropped narration marker, and the extra separator punctuation and
    whitespace on its two sides are merged here.

    right one; if both sides are only whitespace, merge them into one.

    When the marker is at line start or end, only one side has description, and the remaining separator has nothing
    """
    rendered = ""
    dropped = False
    for piece in pieces:
        if piece is None:
            dropped = True
            continue
        if dropped:
            dropped = False
            head = rendered.rstrip()
            if not head or head[-1] in _MARK_SEPARATORS:
                rendered = head
                piece = piece.lstrip(_MARK_SEPARATORS + _MARK_SPACES)
            elif rendered[-1:].isspace():
                # Both sides are only whitespace: merge into one; multiple spaces should not remain in the text just because the marker vanished.
                rendered = head
                piece = piece.lstrip()
                if piece and piece[0] not in _MARK_SEPARATORS:
                    rendered += " "
        rendered += piece
    if dropped:
        rendered = rendered.rstrip(_MARK_JOINERS + _MARK_SPACES)
    return rendered


def resolve_reference_audio_paths(project: dict, project_path: Path) -> dict[str, Path]:
    """Map of characters in the project whose "reference audio is actually usable" → absolute path.

    Only entries whose field points inside ``characters/refs_audio`` and whose file actually exists are included
    (out-of-bounds paths are blocked by :func:`lib.speech.audio_utils.resolve_audio_ref_path` -- this field can be set
    to any in-project string via asset PATCH). The render layer decides binding from this, so the numbering and the
    number of audio clips actually sent are strictly the same length.

    Keys are normalized character names (already normalized by ``_character_bucket``): this map is passed as
    ``audio_ready`` to :func:`lib.script.reference_video.script_preview.derive_voice_bindings` and compared with
    speakers; only same-form sides avoid misjudging "audio actually usable" as "unusable" and silently not binding.
    """
    audio_refs_dir = project_path / ASSET_AUDIO_SUBDIR
    resolved: dict[str, Path] = {}
    for name, item in _character_bucket(project).items():
        if not isinstance(item, dict):
            continue
        path = resolve_audio_ref_path(project_path, audio_refs_dir, item.get("reference_audio"))
        if path is not None and path.exists():
            resolved[name] = path
    return resolved
