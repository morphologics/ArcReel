"""
script_models.py - script data models

Defines the script data structures with Pydantic, used for:
1. Gemini API response_schema (Structured Outputs)
2. Output validation
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

from lib.script.script_skeleton import resolve_declared_kind

# All script models forbid extra fields by default: the Agent's `patch_episode_script` lets `_set_nested` create leaves out of
# thin air on the dict (so the Agent can fill optional fields the LLM left out); if Pydantic used the default
# `extra="ignore"`, any typo / hallucinated field would be silently dropped, yet the dict has already been persisted by
# atomic_write_json, the junk field lives on in the JSON file, and the "not worse" error-set diff never catches it (before/after Pydantic
# both ignore -> same error sets on both sides -> new_errors=∅ -> allowed). `extra="forbid"` makes Pydantic
# explicitly list a typo write as a new ValidationError, so "not worse" can block it.
# The ScriptGenerator path (LLM output goes through model_validate + model_dump) is protected by this layer too: under
# Structured Outputs the LLM rarely produces extra fields, so any it does produce are hallucinations; rejecting is safer than silently dropping.
_STRICT_CONFIG = ConfigDict(extra="forbid")


ShotType = Literal[
    "Extreme Close-up",
    "Close-up",
    "Medium Close-up",
    "Medium Shot",
    "Medium Long Shot",
    "Long Shot",
    "Extreme Long Shot",
    "Over-the-shoulder",
    "Point-of-view",
]

# Values must be spellings recognized by the providers' official camera movement vocabularies (aligned with the motion entries of
# the MiniMax Hailuo [command] table and Alibaba Wan's basic/advanced camera movement tables); downstream interpolates them verbatim into the video prompt without re-translating.
CameraMotion = Literal[
    "Static",
    "Pan Left",
    "Pan Right",
    "Tilt Up",
    "Tilt Down",
    "Zoom In",
    "Zoom Out",
    "Push In",
    "Pull Out",
    "Truck Left",
    "Truck Right",
    "Pedestal Up",
    "Pedestal Down",
    "Orbit",
    "Tracking Shot",
    "Shake",
]

logger = logging.getLogger(__name__)


def _canon_enum_key(value: str) -> str:
    """Normalization key for enum drift: underscores/hyphens folded to spaces, multiple spaces merged, casefold."""
    return " ".join(value.replace("_", " ").replace("-", " ").split()).casefold()


# A schema enum is only a hard constraint when the provider runs constrained decoding; when a proxy gateway / OpenAI-compatible
# channel drops wire-level structured parameters, the model writes enums in upper/lower snake case (MEDIUM_SHOT / medium_shot)
# or even out-of-vocabulary values (e.g. wide_shot / dolly_in). Mechanical normalization (case /
# separators) pulls style drift back into the vocabulary; out-of-vocabulary values get no semantic synonym mapping (semantic
# mapping can never be exhaustive) and are always degraded to a neutral default with a warning -- downstream these two fields
# are only text interpolation for the generation prompt, and vocabulary drift in a single shot is not worth failing the whole episode's script generation.
_DEFAULT_SHOT_TYPE: ShotType = "Medium Shot"
_DEFAULT_CAMERA_MOTION: CameraMotion = "Static"

_SHOT_TYPE_BY_KEY: dict[str, str] = {_canon_enum_key(v): v for v in get_args(ShotType)}
_CAMERA_MOTION_BY_KEY: dict[str, str] = {_canon_enum_key(v): v for v in get_args(CameraMotion)}


def _normalize_shot_type(value: object) -> object:
    if not isinstance(value, str):
        return value
    hit = _SHOT_TYPE_BY_KEY.get(_canon_enum_key(value))
    if hit is not None:
        return hit
    logger.warning("shot_type enum value drifted and cannot be normalized, falling back to %s: %r", _DEFAULT_SHOT_TYPE, value)
    return _DEFAULT_SHOT_TYPE


def _normalize_camera_motion(value: object) -> object:
    if not isinstance(value, str):
        return value
    hit = _CAMERA_MOTION_BY_KEY.get(_canon_enum_key(value))
    if hit is not None:
        return hit
    logger.warning("camera_motion enum value drifted and cannot be normalized, falling back to %s: %r", _DEFAULT_CAMERA_MOTION, value)
    return _DEFAULT_CAMERA_MOTION


def _none_to_empty_list(value: object) -> object:
    """Drift tolerance: non-constrained-decoding channels may write optional list fields as null instead of omitting them."""
    return [] if value is None else value


class Dialogue(BaseModel):
    """对话条目"""

    model_config = _STRICT_CONFIG

    speaker: str = Field(description="说话人名称")
    line: str = Field(description="对话内容")


class Composition(BaseModel):
    """构图信息"""

    model_config = _STRICT_CONFIG

    shot_type: Annotated[ShotType, BeforeValidator(_normalize_shot_type)] = Field(description="镜头类型")
    lighting: str = Field(description="光线描述")
    ambiance: str = Field(description="整体氛围")


class ImagePrompt(BaseModel):
    """分镜图生成 Prompt"""

    model_config = _STRICT_CONFIG

    scene: str = Field(description="画面静态描述；动态内容由 video_prompt.action 承载")
    composition: Composition = Field(description="构图信息")


class _VideoPromptCore(BaseModel):
    """video_prompt 的画面层公共字段（动作 / 运镜 / 环境音）；dialogue 由具体变体决定是否携带。"""

    model_config = _STRICT_CONFIG

    action: str = Field(description="该分镜时长内的动作描述；镜头运动由 camera_motion 承载")
    camera_motion: Annotated[CameraMotion, BeforeValidator(_normalize_camera_motion)] = Field(description="镜头运动")
    ambiance_audio: str = Field(description="环境音效（画内音）")


class VideoPrompt(_VideoPromptCore):
    """narration / ad 视频生成 Prompt：含角色对话 dialogue。

    narration 片段落盘仍按本模型读入，存量带台词的片段由发声准入判为混合；提示词编写的
    视觉层改用不产台词的 ``NarrationVideoPrompt``。

    drama 的有序发声由 ``DramaScene.utterances`` 承载，video_prompt 使用无-dialogue 的
    ``DramaVideoPrompt``（见 ADR 0089）。
    """

    dialogue: Annotated[list[Dialogue], BeforeValidator(_none_to_empty_list)] = Field(
        default_factory=list, description="对话列表，仅当原文有引号对话时填写"
    )


def _require_no_dialogue(value: list[Dialogue]) -> list[Dialogue]:
    if value:
        raise PydanticCustomError(
            "narration_dialogue_forbidden", "Value error, Narration segments carry no dialogue: what characters say is retold by the narrator in the text"
        )
    return value


class NarrationVideoPrompt(_VideoPromptCore):
    """旁白/解说提示词编写的视频提示词：``dialogue`` 不进 response_schema，恒为空。

    片段正文必填且就是画外音，再带台词即为混合发声（ADR 0089），所以模型不能写台词。
    漂移通道写出的 ``null`` 或 ``[]`` 归一为空；非空 dialogue 校验即拒。落盘形状与
    ``VideoPrompt`` 一致（``dialogue: []``）。
    """

    dialogue: SkipJsonSchema[
        Annotated[list[Dialogue], BeforeValidator(_none_to_empty_list), AfterValidator(_require_no_dialogue)]
    ] = Field(default_factory=list, description="恒为空：旁白/解说片段不写台词")


class DramaVideoPrompt(_VideoPromptCore):
    """drama 视频生成 Prompt：无 dialogue，口播由分镜级 ``DramaScene.utterances`` 统一承载。

    ``extra="forbid"`` 下任何残留的 ``dialogue`` 键会被 ``DramaScene`` 读时迁移先行剥离。
    """


def _require_non_blank_prompt(value: str) -> str:
    """A text-form prompt must not be blank: an empty string equals "no prompt", and the render layer likewise rejects it with ValueError."""
    if not value.strip():
        raise ValueError("prompt text must not be empty")
    return value


#: Text form of a prompt: the field itself is the prompt body sent to the model; the render layer only does the necessary injection without a structural template.
#: Excluded from response_schema via ``SkipJsonSchema`` -- structured output still only lets the LLM produce the structured form;
#: the text form is an authoring style the creator switches to explicitly in the timeline, not an output shape the model may choose.
PromptText = SkipJsonSchema[Annotated[str, AfterValidator(_require_non_blank_prompt)]]

#: The "to be generated" state of a prompt: when the script plan is mechanically converted to the final script, the visual layer
#: is not written and the entry is persisted with ``None`` awaiting prompt authoring or manual filling. ``SkipJsonSchema`` keeps
#: ``null`` out of response_schema -- to-be-generated is written only by the conversion path, not an output shape the model may
#: choose; empty strings are still rejected by ``PromptText``.
PendingPrompt = SkipJsonSchema[None]

#: Field name of the entry-level pending-authoring marker; see ``pending_authoring`` in each entry model.
PENDING_AUTHORING_FIELD = "pending_authoring"


def is_pending_authoring(item: object) -> bool:
    """Whether the entry is explicitly marked as pending authoring (missing or false counts as not pending, for older entries)."""
    return isinstance(item, Mapping) and item.get(PENDING_AUTHORING_FIELD) is True


class GeneratedAssets(BaseModel):
    """生成资源状态（初始化为空）"""

    model_config = _STRICT_CONFIG

    storyboard_image: str | None = Field(default=None, description="分镜图路径")
    storyboard_last_image: str | None = Field(default=None, description="分镜图最后一帧路径")
    grid_id: str | None = Field(default=None, description="关联的网格图生成 ID")
    grid_cell_index: int | None = Field(default=None, description="在网格图中的单元格索引")
    video_clip: str | None = Field(default=None, description="视频片段路径")
    # video_thumbnail is extracted by reference_video_tasks / generation_tasks after video generation via
    # lib.infra.thumbnail.extract_video_thumbnail and written to ga["video_thumbnail"];
    # if undeclared, extra="forbid" would make "not worse" detect an extra_forbidden difference and reject the whole episode write.
    video_thumbnail: str | None = Field(default=None, description="视频缩略图路径")
    video_uri: str | None = Field(default=None, description="视频 URI")
    # narration_audio is written back by the TTS task (generation_tasks.execute_tts_task) after synthesis;
    # declared explicitly so it passes extra="forbid" + the "not worse" guard; only narration segments write it, drama/refvideo are always None.
    narration_audio: str | None = Field(default=None, description="旁白配音路径")
    status: Literal["pending", "storyboard_ready", "completed"] = Field(default="pending", description="生成状态")
    # When video_clip is written back (single write point apply_unit_video_assets), the generation time is stamped mechanically; it is
    # compared with the character's `voice_updated_at` to decide whether the clip was generated before the current reference audio settings.
    # Missing counts as earlier than any setting, falling under "generated before the settings". Hidden from the LLM.
    video_generated_at: SkipJsonSchema[str | None] = Field(default=None, description="视频生成完成时间（ISO8601 UTC）")
    # Only for losslessly accepting historical records from before the migration; at runtime this key is never read, compared or added.
    source_signature: SkipJsonSchema[str | None] = Field(default=None, description="历史产物来源签名")


def get_generated_assets(item: dict) -> dict:
    """Normalized access to an item's ``generated_assets`` container.

    The field comes from script JSON on disk and is untrusted: external edits may corrupt it into a non-dict (e.g.
    list/string). It is normalized to an empty dict instead of raising, so callers take their existing "asset not generated"
    branch (skip the single item / readable refusal), and one dirty record doesn't raise an uncaught ``AttributeError`` that
    aborts a whole batch enqueue.
    """
    assets = item.get("generated_assets")
    return assets if isinstance(assets, dict) else {}


class NarrationSegment(BaseModel):
    """旁白/解说的分镜

    注意：不设独立 `episode` 字段。集号已经编码在 `segment_id`（格式 E{集}S{序号}）中，
    与 `DramaScene.scene_id` / `ReferenceVideoUnit.unit_id` 保持一致。避免 AI 在每个
    segment 上重复生成集号造成幻觉污染（详见 `NarrationEpisodeScript` docstring）。
    """

    model_config = _STRICT_CONFIG

    # Fields that are obsolete but may linger in existing JSON: pop them explicitly before extra="forbid" rejects them.
    # clues_in_segment is a field removed by the v0->v1 migration (lib/project/project_migrations/
    # v0_to_v1_clues_to_scenes_props.py); the archive flow already pops it via project_archive.py,
    # but a direct NarrationSegment.model_validate(legacy_dict) call (outside the _guard_no_worse lenient
    # wrapper) needs this fallback, same pattern as DramaScene.LEGACY_DROPPED_FIELDS.
    LEGACY_DROPPED_FIELDS: ClassVar[frozenset[str]] = frozenset({"clues_in_segment"})

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_fields(cls, data: object) -> object:
        if isinstance(data, dict):
            for k in cls.LEGACY_DROPPED_FIELDS:
                data.pop(k, None)
        return data

    segment_id: str = Field(description="分镜 ID，格式 E{集}S{序号} 或 E{集}S{序号}_{子序号}")
    duration_seconds: int = Field(ge=1, le=60, description="分镜时长（秒）")
    segment_break: bool = Field(default=False, description="是否为场景切换点")
    novel_text: str = Field(description="小说原文（必须原样保留，用于后期配音）")
    characters_in_segment: list[str] = Field(description="出场角色名称列表")
    scenes: list[str] = Field(default_factory=list, description="出场场景名称列表")
    props: list[str] = Field(default_factory=list, description="出场道具名称列表")
    image_prompt: ImagePrompt | PromptText | PendingPrompt = Field(default=None, description="分镜图生成提示词")
    video_prompt: VideoPrompt | PromptText | PendingPrompt = Field(default=None, description="视频生成提示词")
    # The following fields are hidden from the LLM (SkipJsonSchema): note is a manual note, generated_assets is post-LLM runtime state.
    # They stay in the Pydantic model for storage / validation but are not in response_schema, so the LLM can't fill them with polluting data.
    note: SkipJsonSchema[str | None] = Field(default=None, description="用户备注（不参与生成）")
    # Project-relative path of the end frame snapshot (``end_frames/scene_{id}.png``). User intent rather than runtime output,
    # so it is not in generated_assets; written only by the end frame set/clear endpoints (the generic PATCH whitelist excludes it,
    # to avoid bypassing the snapshot copy and writing dangling references or out-of-bounds paths); not kept on whole-episode script regeneration (same as note).
    end_frame_image: SkipJsonSchema[str | None] = Field(default=None, description="尾帧快照路径（项目内相对路径）")
    generated_assets: SkipJsonSchema[GeneratedAssets] = Field(
        default_factory=GeneratedAssets, description="生成资源状态"
    )
    needs_replan: SkipJsonSchema[bool] = Field(default=False, description="该单元需要人工重新规划")
    # Pending authoring: the visual layer is not filled in yet. Set on new entries without a visual layer, cleared when prompt authoring writes back or the visual layer is completed by hand;
    # hidden from the LLM and not in any PATCH whitelist. Only appears on disk when set.
    pending_authoring: SkipJsonSchema[bool] = Field(default=False, description="该条目待编写")


class NovelInfo(BaseModel):
    """小说来源信息

    title/chapter 都带 default,以便 SkipJsonSchema[NovelInfo] 的 default_factory=NovelInfo 构造。
    真实值由 ``ScriptGenerator._add_metadata`` setdefault 注入(项目 title + 分集账本标题,账本标题为空时留空);
    LLM 不再被引导填写,避免虚构章节名污染下游消费方。
    """

    model_config = _STRICT_CONFIG

    title: str = Field(default="", description="小说标题")
    chapter: str = Field(default="", description="章节名称")


class NarrationEpisodeScript(BaseModel):
    """旁白/解说剧本

    注意：`episode` 字段不在 schema 中。CLI 参数 `--episode N` 是集号的唯一真相源，
    由 `ScriptGenerator._add_metadata` 写入。不让 AI 生成该字段，避免幻觉写错集号
    进而污染 project.json（曾导致 episode_10.json 内部 episode=1 覆盖第 1 集条目）。

    顶层**不**走 ``extra="forbid"``:``episode`` / ``metadata`` 等字段由运行时注入
    (``_add_metadata`` / ``_write_script_unlocked``)而非 schema 内字段,顶层 forbid
    会让现有写盘流程崩;``generation_mode`` 不在其列——生成模式的真相源是 project.json,剧本
    不留戳,生成写盘前由 ``ScriptGenerator._add_metadata`` 剥离,存量在制品里的残留字段按
    未知字段忽略。typo 防护靠子模型(VideoPrompt / ImagePrompt /
    NarrationSegment 等)的 ``extra="forbid"`` 在嵌套字段路径上挡。
    """

    title: str = Field(description="剧集标题")
    # content_mode is injected with the project-level true value by _add_metadata setdefault; a single-value Literal makes LLM writing it meaningless
    content_mode: SkipJsonSchema[Literal["narration"]] = Field(default="narration", description="创作类型")
    # novel is injected by _add_metadata as {project title, episode ledger title}; letting the LLM improvise would be unpredictable
    novel: SkipJsonSchema[NovelInfo] = Field(default_factory=NovelInfo, description="小说来源信息")
    # hook / next_episode_teaser are injected by _add_metadata from the episode ledger (the ledger is the single source of truth
    # for hook design; the LLM does not fill them); null when the ledger has no planning data.
    hook: SkipJsonSchema[str | None] = Field(default=None, description="集尾钩子（来自分集账本）")
    next_episode_teaser: SkipJsonSchema[str | None] = Field(default=None, description="下集预告语（来自分集账本）")
    segments: list[NarrationSegment] = Field(description="分镜列表")


NewAssetType = Literal["character", "scene", "prop"]
#: Field name at the top level of the script plan holding this episode's new assets list (``list[PlanNewAsset]``).
NEW_ASSETS_FIELD = "new_assets"
NewAssetDecision = Literal["register", "merge", "derivative", "skip"]


class PlanNewAsset(BaseModel):
    """脚本规划带出的一项本集新增资产与它的处理决定（见 ``docs/adr/0092``）。

    规划条目里的引用一律写 ``name``，确认时按决定改写：``register`` 登记为新资产，``merge`` 归到
    ``target``（已登记的同类资产或本集另一项新增资产）并把 ``name`` 记为别名，``derivative`` 登记为
    ``target`` 角色的衍生，``skip`` 不登记、只用文字描述。处理决定由 :mod:`lib.script.plan_new_assets` 解析。
    """

    model_config = _STRICT_CONFIG

    type: NewAssetType = Field(description="资产类型：character / scene / prop")
    name: str = Field(min_length=1, description="本集规划的引用里写的称呼，不含「/」")
    decision: NewAssetDecision = Field(
        description="处理决定：register 登记为新资产 / merge 归到已有资产 / derivative 登记为角色衍生 / skip 不登记"
    )
    reason: str = Field(description="一句话依据")
    description: str = Field(default="", description="register：视觉外观描述；derivative：相对本体的外观变化；其余留空")
    aliases: list[str] = Field(default_factory=list, description="register：原文中的其他称呼；其余留空")
    target: str = Field(default="", description="merge：归入的同类资产名；derivative：本体角色名；其余留空")
    asset_name: str = Field(default="", description="register：登记名；derivative：衍生名；留空即取 name")


class _NarrationPlanSegmentFields(BaseModel):
    """旁白/解说 script_plan（分镜拆分）产出的结构化分镜：内容层。

    只承载脚本规划确定的内容字段。服务端另行分配 segment_id，提示词编写按该 ID 合并视觉层。
    characters_in_segment / scenes / props 由 script_plan 登记（内容层是资产引用的单一真相源）：
    prompt_authoring 视觉层 schema 不含资产字段、只读消费、不补登记不改写，故三者必填——无资产须显式写 []，
    缺字段即 fail-loud，杜绝把漏登记静默吞成空数组。合并后落到同一 NarrationSegment。
    """

    model_config = _STRICT_CONFIG

    novel_text: str = Field(min_length=1, description="小说原文（逐字保留，用于配音与透传）")
    duration_seconds: int = Field(ge=1, le=60, description="分镜时长（秒）")
    segment_break: bool = Field(default=False, description="是否为场景切换点")
    characters_in_segment: list[str] = Field(description="出场角色名称列表；无则显式写 []")
    scenes: list[str] = Field(description="出场场景名称列表；无则显式写 []")
    props: list[str] = Field(description="出场道具名称列表；无则显式写 []")


NARRATION_PLAN_SEGMENT_ID_PATTERN = r"^E[1-9]\d*S\d{2,}$"


class NarrationScriptPlanSegment(_NarrationPlanSegmentFields):
    segment_id: str = Field(pattern=NARRATION_PLAN_SEGMENT_ID_PATTERN, description="分镜 ID，格式 E{集}S##")


class _NarrationModelOutputSegment(_NarrationPlanSegmentFields):
    @model_validator(mode="before")
    @classmethod
    def discard_model_id(cls, value: Any) -> Any:
        return _without_fields(value, "segment_id")


def _without_fields(value: Any, *excluded: str) -> Any:
    if isinstance(value, dict):
        return {key: field for key, field in value.items() if key not in excluded}
    return value


class NarrationScriptPlanDraft(BaseModel):
    """旁白/解说 script_plan 结构化中间态（``drafts/episode_N/script_plan_segments.json`` 的 schema）。

    顶层容忍存量附加字段（如 ``episode``），并允许暂存空分镜列表。
    """

    model_config = ConfigDict(extra="ignore")

    segments: list[NarrationScriptPlanSegment] = Field(description="分镜列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


class NarrationVisualSegment(BaseModel):
    """prompt_authoring（generate-script）按 segment_id 产出的视觉层。

    LLM 只产视觉字段（image_prompt / video_prompt）+ 对齐锚 segment_id；novel_text、时长、
    segment_break、characters_in_segment / scenes / props 等非视觉字段由 script_plan 已定、经后端
    按 segment_id 合并——不进 LLM 输出，从工程上杜绝其经 Structured Outputs 漂移。
    ``extra="forbid"`` 兜底：非结构化输出后端若混入 novel_text 等字段，校验即拒、不静默覆盖。
    """

    model_config = _STRICT_CONFIG

    segment_id: str = Field(min_length=1, description="对齐锚：必须取自 script_plan 分镜表，逐一对应、不增不减")
    image_prompt: ImagePrompt = Field(description="分镜图生成提示词")
    video_prompt: NarrationVideoPrompt = Field(description="视频生成提示词（不含台词）")


class NarrationVisualEpisodeScript(BaseModel):
    """prompt_authoring 视觉层的 LLM ``response_schema``：剧集标题 + 各分镜视觉层。

    顶层不走 ``extra="forbid"``（与 NarrationEpisodeScript 同口径）；逐分镜视觉层由
    NarrationVisualSegment 的 ``extra="forbid"`` 在嵌套路径上挡 typo / 漂移。
    """

    title: str = Field(description="剧集标题")
    segments: list[NarrationVisualSegment] = Field(description="各分镜的视觉层，按 segment_id 一一对齐 script_plan")


UtteranceKind = Literal["dialogue", "voiceover"]


class Utterance(BaseModel):
    """drama 分镜级有序发声条目：插入顺序即幕内时序（台词与画外音的先后）。

    判别式联合 ``{kind, speaker, text}``，``kind`` 决定下游路由与 ``kind ⇄ speaker`` 约束：
    - ``dialogue``：角色发声（对白、内心独白、角色画外解说），必带非空 ``speaker``，
      进视频 YAML 交供应商出口型音轨；
    - ``voiceover``：无说话人的旁白解说，``speaker`` 必为 ``None``，不作视频提示词（留给字幕 / TTS）。

    取显式 ``kind`` 而非「speaker 有无隐式判别」：与 ``ReferenceResource.type`` 既有判别式风格一致、
    LLM 结构化输出更稳（见 ADR 0089）。
    """

    model_config = _STRICT_CONFIG

    kind: UtteranceKind = Field(description="发声类型：dialogue=带角色归属的角色发声、voiceover=无角色归属的叙述旁白")
    speaker: str | None = Field(default=None, description="说话角色名；dialogue 必填非空、voiceover 必须为 null")
    text: str = Field(description="发声内容原文，逐字保留")

    @model_validator(mode="before")
    @classmethod
    def _normalize_speaker(cls, data: object) -> object:
        # Empty / whitespace-only speaker is normalized to None: a voiceover's "no speaker" can be written as null or "", and once unified
        # to None the kind ⇄ speaker validation below decides (so an empty speaker on dialogue is judged invalid).
        if isinstance(data, dict):
            speaker = data.get("speaker")
            if isinstance(speaker, str) and not speaker.strip():
                data = {**data, "speaker": None}
        return data

    @model_validator(mode="after")
    def _check_kind_speaker(self) -> "Utterance":
        if self.kind == "dialogue":
            if not self.speaker:
                raise PydanticCustomError(
                    "dialogue_speaker_required", "Value error, dialogue utterance must have a non-empty speaker"
                )
        elif self.speaker is not None:
            raise PydanticCustomError("voiceover_speaker_forbidden", "Value error, voiceover utterance must not have a speaker")
        return self


class DramaScene(BaseModel):
    """剧情演绎的分镜。"""

    model_config = _STRICT_CONFIG

    # Fields that are obsolete but may linger in existing JSON: pop them explicitly before extra="forbid" rejects them,
    # coexisting with "unknown fields (typo / hallucination) are always rejected" -- the former are known deprecated,
    # the latter are the real problem forbid is meant to block. When deprecating a field, add its name to this set.
    # - scene_type: the removed scene type field
    # - clues_in_scene: the clue field removed by the v0->v1 migration (same as NarrationSegment.clues_in_segment)
    LEGACY_DROPPED_FIELDS: ClassVar[frozenset[str]] = frozenset({"scene_type", "clues_in_scene"})

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy(cls, data: object) -> object:
        """Read-time migration: strip obsolete fields and merge the old two-field voice-over (``video_prompt.dialogue`` + ``voiceover``)
        into ordered ``utterances``.

        Criterion "no utterances key" = legacy data: when merging, the dialogue part comes first and the voiceover part after (old data
        has no interleaving info; deterministic best-effort, without pretending to restore it), and ``voiceover`` and
        ``video_prompt.dialogue`` are stripped so ``DramaVideoPrompt``'s ``extra="forbid"`` doesn't error. Old dialogue lines missing
        a speaker become speakerless voiceover (keep the content, don't invent a speaker). New data (``utterances`` already present)
        takes the fast path without rewriting. The caller's dict is not modified in place.
        """
        if not isinstance(data, dict):
            return data
        legacy_present = any(k in data for k in cls.LEGACY_DROPPED_FIELDS)
        needs_spoken_migration = "utterances" not in data
        if not legacy_present and not needs_spoken_migration:
            return data
        data = dict(data)
        for k in cls.LEGACY_DROPPED_FIELDS:
            data.pop(k, None)
        if needs_spoken_migration:
            data["utterances"] = cls._synthesize_utterances(data)
            data.pop("voiceover", None)
            video_prompt = data.get("video_prompt")
            if isinstance(video_prompt, dict) and "dialogue" in video_prompt:
                data["video_prompt"] = {k: v for k, v in video_prompt.items() if k != "dialogue"}
        return data

    @staticmethod
    def _synthesize_utterances(scene: dict[str, object]) -> list[dict[str, object]]:
        """Merge ordered utterances from the old ``video_prompt.dialogue`` + scene ``voiceover`` (dialogue part first)."""
        utterances: list[dict[str, object]] = []
        video_prompt = scene.get("video_prompt")
        if isinstance(video_prompt, dict):
            dialogue = video_prompt.get("dialogue")
            if isinstance(dialogue, list):
                for entry in dialogue:
                    if not isinstance(entry, dict):
                        continue
                    text = str(entry.get("line") or "").strip()
                    if not text:
                        continue
                    speaker = str(entry.get("speaker") or "").strip()
                    if speaker:
                        utterances.append({"kind": "dialogue", "speaker": speaker, "text": text})
                    else:
                        # Old dialogue line missing a speaker -> becomes speakerless voiceover (best-effort, keep the content, don't invent a speaker)
                        utterances.append({"kind": "voiceover", "speaker": None, "text": text})
        voiceover = scene.get("voiceover")
        if isinstance(voiceover, list):
            utterances.extend(
                {"kind": "voiceover", "speaker": None, "text": line.strip()}
                for line in voiceover
                if isinstance(line, str) and line.strip()
            )
        return utterances

    scene_id: str = Field(min_length=1, description="分镜 ID，格式 E{集}S{序号} 或 E{集}S{序号}_{子序号}")
    duration_seconds: int = Field(default=8, ge=1, le=60, description="分镜时长（秒）")
    segment_break: bool = Field(default=False, description="是否为场景切换点")
    characters_in_scene: list[str] = Field(description="出场角色名称列表")
    scenes: list[str] = Field(default_factory=list, description="出场场景名称列表")
    props: list[str] = Field(default_factory=list, description="出场道具名称列表")
    image_prompt: ImagePrompt | PromptText | PendingPrompt = Field(default=None, description="分镜图生成提示词")
    # drama's video_prompt only carries on-screen action, camera movement and ambient sound; voice-over is carried by utterances below.
    video_prompt: DramaVideoPrompt | PromptText | PendingPrompt = Field(default=None, description="视频生成提示词")
    # utterances uniformly carry shot-level character dialogue and voiceover; entry order is the speaking order within the scene (see ADR 0040).
    utterances: list[Utterance] = Field(
        default_factory=list,
        description="分镜级有序发声序列：角色台词（dialogue）与画外音（voiceover）按时序排列",
    )
    # Verbatim source excerpt (traceability anchor, like narration novel_text, but purely for traceability: not read aloud, no audio, best-effort).
    # Filled by script_plan, passed through unchanged by prompt_authoring (visual); defaults to an empty string when missing in legacy data (the not-worse guard allows it).
    source_text: str = Field(default="", description="逐字原文摘录（追溯锚，不朗读、不出音，best-effort）")
    # Visual adaptation description: passed through from the script plan at content-review conversion, as the visual base for prompt authoring; hidden from the LLM.
    # Empty string when legacy final scripts lack this field.
    scene_description: SkipJsonSchema[str] = Field(default="", description="视觉改编描述")
    note: SkipJsonSchema[str | None] = Field(default=None, description="用户备注（不参与生成）")
    end_frame_image: SkipJsonSchema[str | None] = Field(default=None, description="尾帧快照路径（项目内相对路径）")
    generated_assets: SkipJsonSchema[GeneratedAssets] = Field(
        default_factory=GeneratedAssets, description="生成资源状态"
    )
    needs_replan: SkipJsonSchema[bool] = Field(default=False, description="该单元需要人工重新规划")
    # Pending authoring: the visual layer is not filled in yet. Set on new entries without a visual layer, cleared when prompt authoring writes back or the visual layer is completed by hand;
    # hidden from the LLM and not in any PATCH whitelist. Only appears on disk when set.
    pending_authoring: SkipJsonSchema[bool] = Field(default=False, description="该条目待编写")


class DramaEpisodeScript(BaseModel):
    """剧情演绎剧本

    注意：`episode` 字段不在 schema 中，集号由 CLI 真相源通过 `_add_metadata` 写入。
    详见 `NarrationEpisodeScript` docstring。顶层不走 ``extra="forbid"`` 同理。
    """

    title: str = Field(description="剧集标题")
    content_mode: SkipJsonSchema[Literal["drama"]] = Field(default="drama", description="创作类型")
    novel: SkipJsonSchema[NovelInfo] = Field(default_factory=NovelInfo, description="小说来源信息")
    hook: SkipJsonSchema[str | None] = Field(default=None, description="集尾钩子（来自分集账本）")
    next_episode_teaser: SkipJsonSchema[str | None] = Field(default=None, description="下集预告语（来自分集账本）")
    scenes: list[DramaScene] = Field(description="分镜列表")


class _DramaPlanSceneFields(BaseModel):
    """script_plan（normalize）产出的分镜内容层：除视觉层（image_prompt / video_prompt）外的全部字段。

    作为 prompt_authoring 视觉生成、以及后续 web 审阅 / 编辑的结构化中间态契约（落盘于
    ``drafts/episode_N/script_plan_normalized_script.json``，外层为 ``DramaNormalizedScript``）。
    三个文本字段职责严格区分、不可混填：

    - ``scene_description``：**视觉改编自由文本**——只承载画面可见内容（角色动作、神态、环境、光影），
      供 prompt_authoring 生成 image_prompt / video_prompt 作画面基底；**不内嵌任何口播**，允许相对原文创作改编
      （丢失 / 漂移可容忍，非保真字段）。
    - ``utterances``：**逐字口播**——分镜内"说出来的话"的有序序列（台词 dialogue 带 speaker、画外音
      voiceover 无 speaker），下游字幕 / TTS 的单一真相源，prompt_authoring 透传不改、不重识别。
    - ``source_text``：**逐字原文追溯锚**——本分镜所源自的原文片段摘录，供人工对照、失真定位、单分镜
      重生成；不被朗读、不出音，与 utterances 分属两事（utterances 是发声、source_text 是溯源）。
    """

    model_config = _STRICT_CONFIG

    duration_seconds: int = Field(default=8, ge=1, le=60, description="分镜时长（秒）")
    segment_break: bool = Field(default=False, description="是否为场景切换点")
    characters_in_scene: list[str] = Field(description="出场角色名称列表")
    scenes: list[str] = Field(default_factory=list, description="出场场景名称列表")
    props: list[str] = Field(default_factory=list, description="出场道具名称列表")
    scene_description: str = Field(
        description="分镜视觉改编描述（自由文本，仅承载视觉内容，供 prompt_authoring 生成视觉层）"
    )
    utterances: list[Utterance] = Field(
        default_factory=list,
        description="分镜级有序发声序列：角色台词（dialogue）与画外音（voiceover）按时序排列，逐字保留",
    )
    source_text: str = Field(default="", description="逐字原文摘录（追溯锚，不朗读、不出音，best-effort）")


class DramaSceneContent(_DramaPlanSceneFields):
    scene_id: str = Field(min_length=1, description="分镜 ID，格式 E{集}S{序号} 或 E{集}S{序号}_{子序号}")
    needs_replan: SkipJsonSchema[bool] = Field(default=False, description="该分镜需要人工重新规划")


class _DramaModelOutputScene(_DramaPlanSceneFields):
    @model_validator(mode="before")
    @classmethod
    def discard_model_id(cls, value: Any) -> Any:
        return _without_fields(value, "scene_id", "needs_replan")


class DramaNormalizedScript(BaseModel):
    """script_plan 规范化剧本：分镜内容列表。作为 prompt_authoring 视觉生成与后续 web 审阅 / 编辑的唯一基底。

    顶层不走 ``extra="forbid"``（同 ``DramaEpisodeScript``）：避免落盘时附带的运行时字段触发拒绝。
    """

    title: str = Field(description="剧集标题")
    scenes: list[DramaSceneContent] = Field(description="分镜内容列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


class DramaSceneVisual(BaseModel):
    """prompt_authoring（generate-script）产出的分镜视觉层：仅 scene_id（对齐锚）+ 视觉字段。

    ``scene_id`` 必须等于 script_plan 已定分镜的 scene_id，后端按它（非列表顺序）合并回内容层。
    """

    model_config = _STRICT_CONFIG

    scene_id: str = Field(min_length=1, description="对齐锚：必须等于 script_plan 已定分镜的 scene_id")
    image_prompt: ImagePrompt = Field(description="分镜图生成提示词")
    video_prompt: DramaVideoPrompt = Field(description="视频生成提示词（无 dialogue，口播在 script_plan utterances）")


class DramaVisualScript(BaseModel):
    """prompt_authoring 视觉层剧本：各分镜视觉字段（按 scene_id 与 script_plan 内容对齐）。

    顶层不走 ``extra="forbid"`` 同 ``DramaNormalizedScript``。``title`` 可选、不采用，集标题取分集账本。
    """

    title: str = Field(default="", description="剧集标题（可选，最终以 script_plan 内容为准）")
    scenes: list[DramaSceneVisual] = Field(description="各分镜视觉层（按 scene_id 对齐 script_plan 内容）")


class AdShot(BaseModel):
    """广告/短片的分镜——平铺 shots[] 的最小单元。

    ``section`` 是带货框架段落标签（hook/pain_point/product_reveal/selling_point/
    demo/trust/price_promo/cta 八值引导，不硬枚举，留给 prompt 资产约束）；
    ``voiceover_text`` 是一等口播文案，字幕导出与后续 TTS 的单一来源。商品按名字
    引用 ``products_in_shot``（对应 project.json 的 products bucket），氛围分镜该列表为空。
    """

    model_config = _STRICT_CONFIG

    @model_validator(mode="before")
    @classmethod
    def _fill_pending_prompts(cls, data: object) -> object:
        """Shots pending authoring may lack prompt fields: fill them with null; other shots must still have both."""
        if isinstance(data, dict) and data.get("pending_authoring") is True:
            data = {"image_prompt": None, "video_prompt": None, **data}
        return data

    shot_id: str = Field(description="分镜 ID，格式 E{集}S{序号} 或 E{集}S{序号}_{子序号}")
    section: str = Field(
        description="带货框架段落标签（如 hook/pain_point/product_reveal/selling_point/demo/trust/price_promo/cta）"
    )
    duration_seconds: int = Field(ge=1, le=60, description="分镜时长（秒）")
    voiceover_text: str = Field(description="口播文案（必须完整可照稿配音，可为空字符串）")
    characters_in_shot: list[str] = Field(default_factory=list, description="出场角色名称列表")
    scenes: list[str] = Field(default_factory=list, description="出场场景名称列表")
    props: list[str] = Field(default_factory=list, description="出场道具名称列表")
    products_in_shot: list[str] = Field(default_factory=list, description="出场商品名称列表，非空即商品分镜")
    # The response_schema of whole-episode generation still requires both prompts; only shots pending authoring (added manually) may default to null,
    # to be filled by prompt authoring (see _fill_pending_prompts and structure validation).
    image_prompt: ImagePrompt | PromptText | PendingPrompt = Field(description="分镜图生成提示词")
    video_prompt: VideoPrompt | PromptText | PendingPrompt = Field(description="视频生成提示词")
    note: SkipJsonSchema[str | None] = Field(default=None, description="用户备注（不参与生成）")
    end_frame_image: SkipJsonSchema[str | None] = Field(default=None, description="尾帧快照路径（项目内相对路径）")
    generated_assets: SkipJsonSchema[GeneratedAssets] = Field(
        default_factory=GeneratedAssets, description="生成资源状态"
    )
    needs_replan: SkipJsonSchema[bool] = Field(default=False, description="该单元需要人工重新规划")
    # Pending authoring: the visual layer is not filled in yet. Set on new entries without a visual layer, cleared when prompt authoring writes back or the visual layer is completed by hand;
    # hidden from the LLM and not in any PATCH whitelist. Only appears on disk when set.
    pending_authoring: SkipJsonSchema[bool] = Field(default=False, description="该条目待编写")


class AdShotVisual(BaseModel):
    """提示词编写为已有广告分镜补出的视觉层：仅 shot_id（对齐锚）+ 视觉字段。

    口播、时长、段落与出场资产已在正式剧本里，按 shot_id 原样保留，不进 LLM 输出。
    """

    model_config = _STRICT_CONFIG

    shot_id: str = Field(min_length=1, description="对齐锚：必须逐字等于待编写分镜的 shot_id")
    image_prompt: ImagePrompt = Field(description="分镜图生成提示词")
    video_prompt: VideoPrompt = Field(description="视频生成提示词")


class AdVisualScript(BaseModel):
    """广告分镜提示词编写的 LLM ``response_schema``：各待编写分镜的视觉层。"""

    shots: list[AdShotVisual] = Field(description="各待编写分镜的视觉层，按 shot_id 一一对齐")


class AdEpisodeScript(BaseModel):
    """广告/短片剧本（恒单集，剧本即第 1 集脚本文件）。

    注意：`episode` 字段不在 schema 中，集号由 CLI 真相源通过 `_add_metadata` 写入。
    详见 `NarrationEpisodeScript` docstring。顶层不走 ``extra="forbid"`` 同理。
    """

    title: str = Field(description="短片标题")
    content_mode: SkipJsonSchema[Literal["ad"]] = Field(default="ad", description="创作类型")
    novel: SkipJsonSchema[NovelInfo] = Field(default_factory=NovelInfo, description="小说来源信息")
    shots: list[AdShot] = Field(description="分镜列表")


#: Structural range (seconds) of a video unit's planned duration (``ReferenceVideoUnit.duration_seconds``).
#: The static model only blocks non-positive integers and obviously distorted magnitudes; the generation pre-check then projects onto
#: the requested tier per the executing model's capabilities and shows the offset as a warning. The upper bound is not derived from
#: the number of shot descriptions in the body: shot descriptions carry no duration; the unit is one generation call.
#: The only exception is the problem shell from legacy migration, which may be saved with zero seconds under ``needs_replan``.
REFERENCE_UNIT_DURATION_RANGE: tuple[int, int] = (1, 300)

#: Observation threshold (ratio) for the deviation of an ad script's total duration from the project target_duration. The
#: quantization error of provider duration enums (e.g. [4,6,8]) makes the sum hard to hit exactly, so the threshold is loosened to catch only clear drift; above it
#: we only warn (generation-side logger, validation-side warnings list), without blocking saves or pushing to the frontend.
#: ``ScriptGenerator`` and ``DataValidator`` share this source of truth.
AD_TARGET_DURATION_DRIFT_THRESHOLD = 0.20


def ad_shot_duration_seconds(shot: object) -> int:
    """Normalization rule for dirty data in an ad shot's duration (seconds): non-dict entries and non-positive-integer durations
    (bool excluded as an int subclass) count as 0, without raising.

    The storyboard-mode total duration deviation observation shares this rule via ``ad_script_total_duration``.
    """
    if not isinstance(shot, dict):
        return 0
    value = shot.get("duration_seconds")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def ad_script_total_duration(shots: object) -> int:
    """Total duration (seconds) of an ad script's shots.

    Single source of truth for the summation used in the target_duration deviation observation (shared by the ``ScriptGenerator`` probe
    and ``DataValidator``): dirty data counts as 0, without raising (see ``ad_shot_duration_seconds``) --
    the sum serves the lightweight "warn only" observation and metadata stats, so it must be robust even for raw dicts saved as a degraded fallback.
    """
    if not isinstance(shots, list):
        return 0
    return sum(ad_shot_duration_seconds(shot) for shot in shots)


#: Fallback duration (seconds) by skeleton kind when duration_seconds is missing -- the single source of truth for script entry duration.
#: segments/scenes keep the historical default; shots (ad) and video_units (reference-to-video) have no per-shot default duration
#: preference (planned entry by entry by target/budget), so missing counts as 0, avoiding made-up values polluting the comparison with the target total.
#: All four skeletons are registered; adding a fifth skeleton makes the ``item_duration`` lookup raise KeyError.
_ITEM_FALLBACK_DURATIONS: dict[str, int] = {"segments": 4, "scenes": 8, "shots": 0, "video_units": 0}


def item_duration(kind: str, item: object) -> int:
    """Normalization rule for dirty data in a single script entry's duration (seconds) -- the ``ad_shot_duration_seconds`` precedent generalized to the four skeletons.

    Non-dict entries have no duration semantics and count as 0; within a dict, a missing ``duration_seconds`` or a dirty value
    (None / bool / non-positive integer / float / string) always falls back to the fallback duration looked up in
    ``_ITEM_FALLBACK_DURATIONS`` by ``kind``. Only real positive integers are accepted (bool excluded as an int subclass), consistent with the validator's "``duration <= 0`` is invalid".
    """
    if not isinstance(item, dict):
        return 0
    value = item.get("duration_seconds")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return _ITEM_FALLBACK_DURATIONS[kind]


def script_duration_total(kind: str, items: object) -> int:
    """Total duration (seconds) of script entries by skeleton kind -- robust to dirty data, never raises (see ``item_duration``).

    ``items`` that is not a list (including dirty values like null from a degraded save) is treated as empty and returns 0. Read-time
    computation and write-time recomputation share this single source of truth, avoiding three places each maintaining the same fallback table and guards.
    """
    if not isinstance(items, list):
        return 0
    return sum(item_duration(kind, item) for item in items)


class ReferenceResource(BaseModel):
    """参考图引用——只存名称 + 类型，具体路径从 project.json 对应 bucket 读时解析。

    执行期派生物，不落盘：视频单元只持久化正文，参考图由正文的 ``@[名称]`` 在渲染与请求
    投影时解析（见 :func:`lib.script.reference_video.text_parser.derive_references_from_text`）。
    """

    model_config = _STRICT_CONFIG

    type: Literal["product", "character", "scene", "prop"] = Field(description="引用的资源类型")
    name: str = Field(description="商品/角色/场景/道具名称，必须在 project.json 对应 bucket 中已注册")


@dataclass(frozen=True)
class ResolvedReferenceAsset:
    """一个逻辑引用展开出的图片候选；可用性由注入的资产适配器判断。"""

    path: Path
    reference: ReferenceResource
    kind: str = "asset"


class ReferenceVideoUnit(BaseModel):
    """视频单元——一个视频文件的最小生成粒度。

    ``text`` 是这个单元的唯一持久化内容真相：一段自由书写的正文，参考图与发声归属都从它
    读时或执行期派生，不另存结构（见 ADR 0064）。unit 是一次生成调用的单元，一个 unit 一个
    编排时长：``duration_seconds`` 是剧本时长的唯一真相，执行前预检再把它投影到供应商申请档位。
    """

    model_config = _STRICT_CONFIG

    unit_id: str = Field(description="格式 E{集}U{序号}")
    text: str = Field(description="单元正文，可包含 @[商品]/@[角色]/@[场景]/@[道具] 引用；迁移问题壳可为空")
    duration_seconds: int = Field(
        ge=0,
        le=REFERENCE_UNIT_DURATION_RANGE[1],
        description="该单元时长（秒）",
    )
    # note / generated_assets are UI / runtime / manual fields, hidden from the LLM.
    note: SkipJsonSchema[str | None] = Field(default=None, description="用户备注")
    generated_assets: SkipJsonSchema[GeneratedAssets] = Field(
        default_factory=GeneratedAssets, description="生成资源状态"
    )
    needs_replan: SkipJsonSchema[bool] = Field(default=False, description="该单元需要人工重新规划")
    # Source text: passed through from the script plan unit at content review, for the creator to compare with the source. Hidden from the LLM, not in the web PATCH
    # whitelist; the Agent may rewrite it via batch edit, and when the project has a source it must be a verbatim substring of the episode source. Empty for manually added units.
    source_text: SkipJsonSchema[str] = Field(default="", description="该单元所依据的逐字原文摘录")
    # Pending authoring: the visual layer is not filled in yet. Set on new entries without a visual layer, cleared when prompt authoring writes back or the visual layer is completed by hand;
    # hidden from the LLM and not in any PATCH whitelist. Only appears on disk when set.
    pending_authoring: SkipJsonSchema[bool] = Field(default=False, description="该条目待编写")

    @model_validator(mode="after")
    def _validate_replan_shell(self) -> "ReferenceVideoUnit":
        """A fully dangling migration shell may be empty and 0 seconds; all other units must still be executable."""
        if not self.text.strip():
            if not self.needs_replan or self.duration_seconds != 0:
                raise PydanticCustomError(
                    "empty_video_unit_replan",
                    "Value error, An empty video unit is only allowed with needs_replan=true and duration_seconds=0",
                )
        elif self.duration_seconds < REFERENCE_UNIT_DURATION_RANGE[0]:
            raise PydanticCustomError(
                "non_empty_video_unit_duration", "Value error, duration_seconds of a non-empty video unit must be a positive integer"
            )
        return self


class ReferenceVideoScript(BaseModel):
    """参考生视频剧集脚本。

    注意：`episode` 字段不在 schema 中，集号由 CLI 真相源通过 `_add_metadata` 写入。
    详见 `NarrationEpisodeScript` docstring。顶层不走 ``extra="forbid"`` 同理。

    ``content_mode`` 仅承担"内容类型"维度（narration/drama/ad）；"视频来源"维度是项目级事实
    （``project.json`` 的 ``generation_mode``），剧本不携带——生成模式创建时锁定，剧本骨架种类
    本身即生成模式的体现。
    """

    title: str = Field(description="剧集标题")
    content_mode: SkipJsonSchema[Literal["narration", "drama", "ad"]] = Field(
        default="narration", description="内容类型（narration/drama/ad）"
    )
    novel: SkipJsonSchema[NovelInfo] = Field(default_factory=NovelInfo, description="小说来源信息")
    hook: SkipJsonSchema[str | None] = Field(default=None, description="集尾钩子（来自分集账本）")
    next_episode_teaser: SkipJsonSchema[str | None] = Field(default=None, description="下集预告语（来自分集账本）")
    video_units: list[ReferenceVideoUnit] = Field(description="视频单元列表")


def resolve_content_mode(script: dict[str, Any], project: dict[str, Any]) -> str:
    """When the script-level ``content_mode`` is missing (legacy episode not stamped), fall back to the project-level config, consistent
    with the established rule already validated by ``lib.project.data_validator._validate_episode_payload`` -- legacy
    episodes may omit the field and the project value fills in; the read side (generation tasks) must not invent a stricter check of its own.
    """
    return script.get("content_mode", project.get("content_mode", "narration"))


class ReferenceScriptPlanUnit(BaseModel):
    """参考生视频 script_plan（video_unit 拆分）产出的结构化单元：内容层。

    ``text`` 是正文唯一真相，参考图不在此落盘（见 :class:`ReferenceVideoUnit`）。
    ``duration_seconds`` 的档位枚举依赖运行时视频能力值，由
    ``build_reference_units_script_plan_model`` 动态收紧；参考图数上限同样依赖运行时能力值，
    由拆分工具按正文派生结果后校验，不进本模型。
    """

    model_config = _STRICT_CONFIG

    unit_id: str = Field(min_length=1, description="格式 E{集}U{序号}")
    text: str = Field(min_length=1, description="单元正文，用 @[名称] 引用已注册资产")
    duration_seconds: int = Field(
        ge=REFERENCE_UNIT_DURATION_RANGE[0],
        le=REFERENCE_UNIT_DURATION_RANGE[1],
        description="该单元时长（秒）",
    )
    # Verbatim source anchor: persisted as is after the split tool checks it is a substring of the source, for comparison and distortion location at content review.
    # Defaults to an empty string: legacy drafts without this field still pass validation.
    source_text: SkipJsonSchema[str] = Field(default="", description="该 unit 所依据的逐字原文摘录（追溯锚）")


class ReferenceScriptPlanDraft(BaseModel):
    """参考生视频 script_plan 结构化中间态（``drafts/episode_N/script_plan_reference_units.json`` 的 schema）。

    顶层容忍附加字段（与 NarrationScriptPlanDraft 同口径），读时按本模型校验。
    """

    model_config = ConfigDict(extra="ignore")

    units: list[ReferenceScriptPlanUnit] = Field(description="video_unit 列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


def _normalize_fullwidth_braces(value: object) -> object:
    return value.translate(str.maketrans("｛｝", "{}")) if isinstance(value, str) else value


class ReferenceScriptPlanFlatUnit(BaseModel):
    """参考生视频扁平单元的公共字段。"""

    model_config = _STRICT_CONFIG

    duration_seconds: int = Field(
        ge=REFERENCE_UNIT_DURATION_RANGE[0],
        le=REFERENCE_UNIT_DURATION_RANGE[1],
        description="该单元时长（秒）",
    )
    source_text: str = Field(min_length=1, description="该单元所依据的小说原文逐字摘录（不转述、不翻译）")
    text: Annotated[str, BeforeValidator(_normalize_fullwidth_braces)] = Field(
        min_length=1, description="该单元的引用语法正文：画面描述 + 行内的台词 / 画外音记号"
    )


class ReferenceScriptPlanFlatDraft(BaseModel):
    """script_plan 的 LLM 产出顶层形状。"""

    model_config = ConfigDict(extra="ignore")

    units: list[ReferenceScriptPlanFlatUnit] = Field(min_length=1, description="按叙事顺序排列的 unit 列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


class ReferencePromptAuthoringFlatUnit(BaseModel):
    """prompt_authoring 的 LLM 产出单元：只有展开后的引用语法正文。

    时长与 unit 顺序是 script_plan 已定稿、用户已完成内容确认的内容契约，不进 prompt_authoring 输出——
    不给 LLM 写的字段就没有漂移可校验。
    """

    model_config = _STRICT_CONFIG

    text: str = Field(min_length=1, description="提示词编写后的引用语法正文：画面描述 + 行内的台词 / 画外音记号")


class ReferencePromptAuthoringFlatScript(BaseModel):
    """prompt_authoring 的 LLM 产出顶层形状：标题 + 与 script_plan 等长、同序的 unit 正文列表。"""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(description="剧集标题")
    units: list[ReferencePromptAuthoringFlatUnit] = Field(
        min_length=1, description="与 script_plan units 一一对应、顺序不变"
    )


class AuthoredReferenceUnit(BaseModel):
    model_config = _STRICT_CONFIG

    unit_id: str = Field(min_length=1)
    text: Annotated[str, BeforeValidator(_normalize_fullwidth_braces)] = Field(min_length=1)


class ReferenceAuthoringResponse(BaseModel):
    """供应商按显式 ID 返回正文，单条坏数据留给业务层逐单元诊断。"""

    units: list[AuthoredReferenceUnit | SkipJsonSchema[Any]]


class AdReferenceFlatUnit(BaseModel):
    """广告/短片的参考生视频一次生成产出的自包含书写单元。"""

    model_config = _STRICT_CONFIG

    duration_seconds: int = Field(
        ge=REFERENCE_UNIT_DURATION_RANGE[0],
        le=REFERENCE_UNIT_DURATION_RANGE[1],
        description="该单元的编排时长（秒），不按供应商档位量化",
    )
    text: str = Field(min_length=1, description="引用语法正文：画面描述 + 行内的台词 / 画外音记号")


class AdReferenceFlatScript(BaseModel):
    """广告/短片的参考生视频的单阶段 LLM 输出；ID 与状态均由机器派生。"""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(description="短片标题")
    units: list[AdReferenceFlatUnit] = Field(min_length=1, description="按播放顺序排列的视频单元")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本片引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


def _coerce_digit_string(value: object) -> object:
    """Mechanical coercion: pure digit string -> int; everything else passes through to ``Literal`` validation.

    The ``enum`` of Gemini's ``responseSchema`` channel only supports strings, so integer duration enums are turned into string enums
    at the wire layer (``["4","6","8"]``, see ``lib/backends/text_backends/gemini.py``), and under constrained decoding the model
    outputs ``"4"``; int is restored here so ``Literal[4,6,8]`` matches as usual on both the re-validation and parsing sides.
    """
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return value


def _duration_literal(supported_durations: list[int]) -> Any:
    """De-duplicate and sort supported_durations and build a ``Literal[...]`` that digit strings can be coerced into.

    Multiple values render as a JSON-schema ``enum`` in ``model_json_schema()``, a single value as ``const``; both are hard constraints.
    Normalized with ``int(d)``, same as ``ConfigResolver`` (see the custom branch of ``lib/config/resolver.py``). An empty set raises ValueError.
    """
    values = tuple(sorted({int(d) for d in supported_durations}))
    if not values:
        raise ValueError("supported_durations is empty; cannot build the duration enum constraint")
    return Annotated[Literal[values], BeforeValidator(_coerce_digit_string)]


def _list_of(item: type[BaseModel]) -> Any:
    """``list[item]``, for use in ``create_model`` field definitions.

    Since pydantic 2.14 the field arguments of ``create_model`` are annotated as ``TypeForm``, and type checkers evaluate the argument
    as a type expression; writing ``list[<variable>]`` directly reports reportInvalidTypeForm; returning ``Any`` through this function avoids type expression evaluation, with unchanged runtime behaviour.
    """
    return list[item]


def _constrained_duration_item(item_base: type[BaseModel], duration_type: Any, description: str) -> type[BaseModel]:
    """Narrow ``duration_seconds`` on ``item_base`` to ``duration_type`` (the field constraint skeleton shared by the three factories)."""
    return create_model(
        item_base.__name__,
        __base__=item_base,
        duration_seconds=(duration_type, Field(description=description)),
    )


def build_episode_script_model(content_mode: str, supported_durations: list[int]) -> type[BaseModel]:
    """Build an episode script model whose ``duration_seconds`` is hard-constrained by the ``supported_durations`` enum.

    In the static NarrationSegment / DramaScene definitions ``duration_seconds`` is the open range ``Field(ge=1, le=60)``;
    an LLM picking a non-member value in that range (e.g. writing 5/7 when the model supports [4,6,8]) passes Pydantic but fails late
    at the execution layer's ``assert_duration_supported``, or even leaks through to a provider API error. Here the field is narrowed
    to ``Literal[*supported_durations]`` per the current video model's ``supported_durations``:
    - rendered as a JSON-schema ``enum`` (``const`` for a single value) in response_schema (structured output) -> the LLM is locked in at generation;
    - membership is enforced at ``model_validate``.

    Serves the three content modes narration / drama / ad: the skeleton kind goes through canonical resolution
    (``resolve_declared_kind``; unknown/missing content_mode fails loud with ``ValueError``, no drama
    fallback), and the kind -> model mapping stays local (behaviour is not in the registry). reference_video doesn't go this way: its API consumes
    ``unit.duration_seconds`` (sum of its shots), which doesn't correspond to a per-shot enum, so it keeps the static ``ReferenceVideoScript``.
    """
    duration_type = _duration_literal(supported_durations)
    # storyboard schema generation doesn't involve the reference path, so generation_mode is passed as None (narration->segments,
    # drama->scenes, ad->shots); an unknown content_mode raises ValueError here.
    kind = resolve_declared_kind(content_mode, None)
    if kind == "segments":
        segment = _constrained_duration_item(
            NarrationSegment, duration_type, "分镜时长（秒），必须取 supported_durations 中的值"
        )
        return create_model(
            "NarrationEpisodeScript",
            __base__=NarrationEpisodeScript,
            segments=(_list_of(segment), Field(description="分镜列表")),
        )
    if kind == "shots":
        return _ad_episode_model(duration_type, "分镜时长（秒），必须取 supported_durations 中的值")
    scene = _constrained_duration_item(DramaScene, duration_type, "分镜时长（秒），必须取 supported_durations 中的值")
    return create_model(
        "DramaEpisodeScript",
        __base__=DramaEpisodeScript,
        scenes=(_list_of(scene), Field(description="分镜列表")),
    )


class DramaScriptPlanOutput(BaseModel):
    title: str = Field(description="剧集标题")
    scenes: list[_DramaModelOutputScene] = Field(min_length=1, description="分镜内容列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


class NarrationScriptPlanOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    segments: list[_NarrationModelOutputSegment] = Field(min_length=1, description="分镜列表")
    new_assets: list[PlanNewAsset] = Field(
        default_factory=list, description="本集规划引用的、尚未登记的角色 / 场景 / 道具及其处理决定"
    )


def build_drama_script_plan_model(supported_durations: list[int]) -> type[BaseModel]:
    scene = _constrained_duration_item(
        _DramaModelOutputScene,
        _duration_literal(supported_durations),
        "分镜时长（秒），必须取 supported_durations 中的值",
    )
    return create_model(
        "DramaScriptPlanOutput",
        __base__=DramaScriptPlanOutput,
        scenes=(_list_of(scene), Field(min_length=1, description="分镜内容列表")),
    )


def build_narration_script_plan_model(supported_durations: list[int]) -> type[BaseModel]:
    segment = _constrained_duration_item(
        _NarrationModelOutputSegment,
        _duration_literal(supported_durations),
        "分镜时长（秒），必须取 supported_durations 中的值",
    )
    return create_model(
        "NarrationScriptPlanOutput",
        __base__=NarrationScriptPlanOutput,
        segments=(_list_of(segment), Field(min_length=1, description="分镜列表")),
    )


def _ad_episode_model(duration_type: Any, description: str) -> type[BaseModel]:
    """Dynamic wrapper skeleton for ad episode scripts: shared by both generation paths, differing only in the ``duration_seconds`` constraint type."""
    shot = _constrained_duration_item(AdShot, duration_type, description)
    return create_model(
        "AdEpisodeScript",
        __base__=AdEpisodeScript,
        shots=(_list_of(shot), Field(description="分镜列表")),
    )


def with_new_assets_field(model: type[BaseModel]) -> type[BaseModel]:
    """Add this run's new assets to the ``response_schema`` of whole-episode generation; the persisted script model doesn't have this field."""
    return create_model(
        model.__name__,
        __base__=model,
        new_assets=(
            list[PlanNewAsset],
            Field(default_factory=list, description="本片引用的、尚未登记的角色 / 场景 / 道具及其处理决定"),
        ),
    )


def build_reference_units_script_plan_model(supported_durations: list[int]) -> type[BaseModel]:
    """构造 unit 时长被 ``supported_durations`` 枚举硬约束的参考生视频 script_plan 模型（扁平形状）。

    unit 是一次生成调用的单元，拆分阶段决定的就是发给供应商的那个秒数，故枚举约束加在
    ``ReferenceScriptPlanFlatUnit.duration_seconds`` 上（response_schema 渲染为 enum / const，LLM
    生成层即被卡死），与 prompt_authoring 同口径衔接：prompt_authoring 沿用 script_plan 的 unit 时长，只做提示词编写。
    参考图数上限与文本内语法依赖运行时能力值 / 项目登记表，不进 schema，由拆分工具后校验。

    prompt_authoring 无对应工厂：它不产出时长，没有需要按能力收窄的枚举字段，直接用静态
    ``ReferenceAuthoringResponse``。
    """
    unit = _constrained_duration_item(
        ReferenceScriptPlanFlatUnit,
        _duration_literal(supported_durations),
        "该单元时长（秒），必须取 supported_durations 中的值",
    )
    return create_model(
        "ReferenceScriptPlanFlatDraft",
        __base__=ReferenceScriptPlanFlatDraft,
        units=(_list_of(unit), Field(min_length=1, description="按叙事顺序排列的 unit 列表")),
    )
