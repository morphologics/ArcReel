import { useCallback, useEffect, useId, useMemo, useRef, useState, type RefObject } from "react";
import { useTranslation } from "react-i18next";
import { AlertTriangle, Film, ImageIcon, StickyNote, Timer, Wand2 } from "lucide-react";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { ImageEditDialog } from "./ImageEditButton";
import type { DurationOutOfRangeReason } from "@/hooks/useModelCapabilities";
import type {
  NarrationSegment,
  DramaScene,
  AdShot,
  ImagePrompt,
  VideoPrompt,
  Dialogue,
  Utterance,
} from "@/types";
import { AD_SECTION_VALUES } from "@/types";
import { AssetMentionMenu } from "./AssetMentionMenu";
import { ImagePromptEditor } from "./ImagePromptEditor";
import { VideoPromptEditor } from "./VideoPromptEditor";
import { DialogueListEditor } from "./DialogueListEditor";
import { UtteranceListEditor } from "./UtteranceListEditor";
import { SourceTextReadonly } from "@/components/shared/SourceTextReadonly";
import { TruncatedText } from "@/components/shared/TruncatedText";
// import { ItemPositionOfTotal } from "@/components/shared/episode-item/ItemPositionOfTotal"; (the hidden "N / T" position)
import { ShotDetailLayout, ShotGroup, ShotMediaGrid, ShotSection, ShotSourceCollapsible } from "./ShotDetailLayout";
import { ShotDetailHeader } from "./ShotDetailHeader";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { PartialSaveError, useEditUnit } from "@/components/shared/edit-unit/useEditUnit";
import { UnsavedChangesBar } from "@/components/shared/edit-unit/UnsavedChangesBar";
import { useStaysInEpisodeView } from "@/components/canvas/episode-page/EpisodeViewScope";
import { MediaCard } from "./MediaCard";
import { StoryboardGenerateItems, VideoRegenerateItems, useStoryboardModel, useVideoModel } from "./VideoRegenerateItems";
import { EndFrameRow } from "./EndFrameRow";
import { NarrationAudioCard } from "./NarrationAudioCard";
import { NotesDrawer } from "./NotesDrawer";
import { PromptPreviewButton } from "@/components/shared/PromptPreviewButton";
import { ReferencesSection } from "./ReferencesSection";
import { statusFromAssets } from "./shot-status";
import { StatusBadge } from "./StatusBadge";
import { ShotStructureActions, type InsertShotHandler } from "./ShotStructureActions";
import { SegmentBreakToggle } from "./SegmentBreakToggle";
import { API, type VersionInfo } from "@/api";
import { useAppStore } from "@/stores/app-store";
import { isResourceBusy, isScriptFileBusy } from "@/stores/tasks-store";
import { useCostStore } from "@/stores/cost-store";
import { useProjectsStore } from "@/stores/projects-store";
import { useShotMediaStore } from "@/stores/shot-media-store";
import { speakerCandidates } from "@/utils/plan-new-assets";
import { durationIncompatibleLabel } from "@/components/canvas/shared/duration-incompatible";
import { errMsg } from "@/utils/async";
import { useItemPositionLabel } from "@/components/shared/episode-item/useEpisodeItem";
import { charactersFieldFor, type CharactersField } from "@/utils/script-shape";
import {
  emptyImagePrompt,
  emptyVideoPrompt,
  isStructuredImagePrompt,
  isStructuredVideoPrompt,
} from "@/utils/prompt-shape";
import { isContinuousIntegerRange } from "@/utils/duration_format";
import { PromptAuthoringButton } from "@/components/canvas/shared/PromptAuthoringButton";
import type { PreviewAspect } from "@/utils/preview-aspect";

type Segment = NarrationSegment | DramaScene | AdShot;
type DetailContentMode = "narration" | "drama" | "ad";

/** Prompt form switching and preview act separately on the storyboard image / video sides. / 提示词形态切换与预览按分镜图 / 视频两侧分别作用。 */
type PromptSide = "image" | "video";
/** `null` = pending authoring: an entry persisted by mechanical conversion has no prompt for this side yet. / `null` = 待编写：机械转换落盘的条目还没有这一侧提示词。 */
type ImagePromptValue = ImagePrompt | string | null;
type VideoPromptValue = VideoPrompt | string | null;

interface ShotDetailProps {
  segment: Segment;
  segmentId: string;
  contentMode: DetailContentMode;
  aspectRatio: PreviewAspect;
  projectName: string;
  /** Current episode number; only when given is the single-entry "Write prompt" entry offered / 当前集号；给了才提供单条「编写提示词」入口 */
  episode?: number;
  /** Script file name of the current episode; own uploads of storyboard images/videos need it to locate the script entry / 当前剧集剧本文件名，分镜图/视频自主上传需要它定位剧本条目 */
  scriptFile?: string;
  /** Total shot count for "1/N" indicator */
  selectedIndex: number;
  totalCount: number;
  onPrev: () => void;
  onNext: () => void;
  /**
   * Submit incremental changes to shot fields, throwing on failure. Resolves to whether the project was refreshed after saving:
   * when false the script on screen is still the old one, and "Save and generate" must not go on to generate. When omitted, read-only display.
   *
   * 提交分镜字段的增量修改，失败时抛错。resolve 为保存后项目是否已刷新：
   * 为 false 时界面上的剧本还是旧的，「保存并生成」不能接着生成。缺省时只读展示。
   */
  onUpdatePrompt?: (segmentId: string, patch: Record<string, unknown>) => Promise<boolean>;
  /** Shot reorder: move one position forward or backward / 分镜改序：向前或向后移动一位 */
  onMoveShot?: (shotId: string, direction: "earlier" | "later") => void | Promise<void>;
  /** A shot reorder request is in flight; move buttons are disabled / 分镜重排请求在途，移动按钮禁用 */
  movePending?: boolean;
  /** Add a shot after the current one (narration with body); resolves to whether it succeeded; when omitted, no entry is rendered. / 在当前分镜之后新增分镜（旁白带正文），resolve 为是否成功；缺省时不渲染入口。 */
  onInsertShot?: InsertShotHandler;
  /** Remove the current shot; resolves to whether it succeeded; when omitted, no entry is rendered. / 移除当前分镜，resolve 为是否成功；缺省时不渲染入口。 */
  onRemoveShot?: (itemId: string) => Promise<boolean>;
  /** A shot add / remove request is in flight; shot switching and add/remove entries are disabled / 分镜新增 / 移除请求在途，切镜与增删入口禁用 */
  structurePending?: boolean;
  /** `imageModel`: "provider/model" for this request only ("Generate with …"). */
  onGenerateStoryboard?: (segmentId: string, scriptFile?: string, imageModel?: string) => void;
  /** `videoModel`: "provider/model" for this request only ("Regenerate with …"). */
  onGenerateVideo?: (segmentId: string, scriptFile?: string, videoModel?: string) => void | Promise<void>;
  onGenerateNarration?: (segmentId: string) => void;
  /** Refresh the project after version restore and media upload; when it resolves false the refresh failed (the parent has reported it), so no success is reported. / 版本恢复与媒体上传之后刷新项目；resolve 为 false 时刷新没成功（父级已提示），不再报告成功。 */
  onRestoreStoryboard?: () => Promise<unknown> | void;
  onRestoreVideo?: () => Promise<unknown> | void;
  generatingStoryboard?: boolean;
  generatingVideo?: boolean;
  generatingNarration?: boolean;
  durationOptions?: number[];
  /** The options are empty because this dimension is fixed by the endpoint (the workflow sets its own clip length), not because the model has no registered durations. / 档位为空是因为这一维由端点固定（workflow 自己定片长），不是型号没登记时长。 */
  durationEndpointFixed?: boolean;
  lastFrame?: boolean | null;
  capabilitiesLoading?: boolean;
  /** Cause determination for a saved duration out of range; when omitted, fall back to the generic warning text that does not distinguish causes. / 已保存时长越界的成因判定；缺省时退回不区分成因的通用警告文案。 */
  durationWarningReason?: (seconds: number) => DurationOutOfRangeReason | null;
  /** The shot view reads through it whether the current shot has unsaved changes and saves with Cmd+S / Ctrl+S; cleared on unmount. / 分镜视图经它读当前分镜有无未保存修改、用 ⌘S / Ctrl+S 保存；卸载时清空。 */
  editRef?: RefObject<ShotEditHandle | null>;
  /**
   * Header with only notes and delete: no move, insert or previous / next buttons (the storyboard strip,
   * reorder mode and J / K cover those). Used by the split view.
   */
  minimalHeader?: boolean;
}

/** Current shot edit state needed by the shot view. / 分镜视图需要的当前分镜编辑状态。 */
export interface ShotEditHandle {
  dirty: boolean;
  /** Save the current shot; does nothing when a save is in flight or there are no changes. / 保存当前分镜；保存在途或没有修改时什么都不做。 */
  save: () => void;
}

/**
 * Edit unit of shot details: prompts, voiceover copy and dialogue, narration body, duration, note, references and segment break.
 * All these fields go into unsaved changes first, saved or discarded together by the prompt bar. Optional fields exist only for the corresponding content mode.
 *
 * 分镜详情的编辑单元：提示词、口播与台词、旁白正文、时长、备注、引用与切分点。
 * 这些字段都先进入未保存修改，由提示条统一保存或放弃。可选字段只在对应内容类型下存在。
 */
interface ShotFields {
  image_prompt: ImagePromptValue;
  video_prompt: VideoPromptValue;
  duration_seconds: number;
  note: string;
  characters: string[];
  scenes: string[];
  props: string[];
  /** Narration / drama: segment break / 旁白 / 剧情演绎：章节切分点 */
  segment_break?: boolean;
  /** Ad / short: voiceover copy and the sales-framework section label / 广告 / 短片：口播文案与带货框架段落标签 */
  voiceover_text?: string;
  section?: string;
  /** Drama: shot-level ordered utterance sequence (dialogue lines + voiceover) / 剧情演绎：分镜级有序发声序列（台词 + 画外音） */
  utterances?: Utterance[];
  /** Narration / commentary: narration body / 旁白 / 解说：旁白正文 */
  novel_text?: string;
}

const SHOT_FIELD_KEYS = [
  "image_prompt",
  "video_prompt",
  "duration_seconds",
  "note",
  "characters",
  "scenes",
  "props",
  "segment_break",
  "voiceover_text",
  "section",
  "utterances",
  "novel_text",
] as const satisfies readonly (keyof ShotFields)[];

type ShotFieldKey = (typeof SHOT_FIELD_KEYS)[number];

const EMPTY_UTTERANCES: Utterance[] = [];

// A voiceover's speaker may be omitted or null; both spellings mean the same (no speaker). Normalize before comparing:
// voiceover speaker unified to null with fixed key order, so `{}` and `{ speaker: null }` are not judged different;
// otherwise after upstream normalizes the voiceover field, the modified flag could not be cleared.
// voiceover 的 speaker 允许缺省或 null，两种写法语义等价（无说话人）。比较前归一：
// voiceover speaker 统一为 null、并固定键序，避免 `{}` 与 `{ speaker: null }` 判成不同，
// 否则上游把画外音字段规范化后修改标记清不掉。
const canonicalUtterance = (u: Utterance): Utterance =>
  u.kind === "dialogue"
    ? { kind: "dialogue", speaker: u.speaker, text: u.text }
    : { kind: "voiceover", speaker: null, text: u.text };

/**
 * Equality signature of the fields. The field set is stable, so JSON is enough: key order differences can only come from the same construction path.
 * No prompt yet (null) equals empty text: there is no content to save, and PATCH does not accept clearing a prompt.
 *
 * 字段的等值签名。字段集合稳定，JSON 即可：键序差异只会来自同一构造路径。
 * 尚无提示词（null）与空文本等价：既没有内容可保存，PATCH 也不接受清空提示词。
 */
function fieldSig(key: ShotFieldKey, value: unknown): string {
  if (key === "image_prompt" || key === "video_prompt") return JSON.stringify(value ?? "");
  if (key === "utterances") return JSON.stringify(((value as Utterance[] | undefined) ?? []).map(canonicalUtterance));
  return JSON.stringify(value ?? null);
}

function fieldEqual(key: ShotFieldKey, a: ShotFields, b: ShotFields): boolean {
  return a[key] === b[key] || fieldSig(key, a[key]) === fieldSig(key, b[key]);
}

function shotFieldsEqual(a: ShotFields, b: ShotFields): boolean {
  return a === b || SHOT_FIELD_KEYS.every((key) => fieldEqual(key, a, b));
}

/** Submit only changed fields; character references are written back to the field name matching the content mode. / 只提交改过的字段；角色引用按内容类型写回对应的字段名。 */
function shotPatch(value: ShotFields, saved: ShotFields, charField: CharactersField): Record<string, unknown> {
  const patch: Record<string, unknown> = {};
  for (const key of SHOT_FIELD_KEYS) {
    if (fieldEqual(key, value, saved)) continue;
    patch[key === "characters" ? charField : key] = value[key];
  }
  return patch;
}

function shotFieldsOf(seg: Segment, mode: DetailContentMode): ShotFields {
  const base = {
    image_prompt: seg.image_prompt,
    video_prompt: seg.video_prompt,
    duration_seconds: seg.duration_seconds ?? 0,
    note: seg.note ?? "",
    scenes: seg.scenes ?? [],
    props: seg.props ?? [],
  };
  if (mode === "ad") {
    const shot = seg as AdShot;
    return {
      ...base,
      characters: shot.characters_in_shot ?? [],
      voiceover_text: shot.voiceover_text ?? "",
      section: shot.section ?? "",
    };
  }
  if (mode === "drama") {
    const scene = seg as DramaScene;
    return {
      ...base,
      characters: scene.characters_in_scene ?? [],
      segment_break: scene.segment_break === true,
      utterances: scene.utterances ?? EMPTY_UTTERANCES,
    };
  }
  const segment = seg as NarrationSegment;
  return {
    ...base,
    characters: segment.characters_in_segment ?? [],
    segment_break: segment.segment_break === true,
    novel_text: segment.novel_text ?? "",
  };
}

/** Text for voiceover: narration takes the body, ad takes the voiceover copy; drama takes the voiceover only when there are no dialogue lines. / 配音的文本：旁白取正文，广告取口播；剧情演绎只在没有台词时取画外音。 */
function narrationTextOf(fields: ShotFields, mode: DetailContentMode): string {
  if (mode === "narration") return fields.novel_text ?? "";
  if (mode === "ad") return fields.voiceover_text ?? "";
  const utterances = fields.utterances ?? EMPTY_UTTERANCES;
  if (utterances.some((utterance) => utterance.kind === "dialogue")) return "";
  return utterances
    .filter((utterance) => utterance.kind === "voiceover")
    .map((utterance) => utterance.text.trim())
    .filter(Boolean)
    .join("\n");
}

/**
 * Whether the duration is locked by running tasks: storyboard image and video tasks have captured the old duration, so changing it would make the two sides inconsistent.
 * Grid tasks are judged by scriptFile instead: their resource_id is grid_id, and the split phase overwrites several shots in this episode.
 * Reads the current value of tasks-store, catching tasks started after render.
 *
 * 时长是否被在跑的任务锁住：分镜图与视频任务已捕获旧时长，改了两边就不一致。
 * 宫格任务另按 scriptFile 判：它的 resource_id 是 grid_id，切割阶段会覆写本集内多个分镜。
 * 读 tasks-store 的当前值，不吃渲染之后才启动的任务。
 */
function durationLockedByTasks(projectName: string, segmentId: string, scriptFile?: string): boolean {
  return (
    isResourceBusy("storyboard", projectName, segmentId) ||
    isResourceBusy("video", projectName, segmentId) ||
    isScriptFileBusy("grid", scriptFile, projectName)
  );
}

interface DurationPillProps {
  seconds: number;
  segmentId: string;
  projectName: string;
  /** Script file name of this episode; grid tasks use it for scriptFile-level occupancy checks. / 本集剧本文件名；宫格任务按它做 scriptFile 粒度的占用判定。 */
  scriptFile?: string;
  durationOptions: number[];
  durationEndpointFixed?: boolean;
  durationWarningReason?: ShotDetailProps["durationWarningReason"];
  /** The selected duration is written into unsaved changes; when omitted, read-only display. / 选中的时长写进未保存修改；缺省时只读展示。 */
  onChange?: (seconds: number) => void;
  /** This shot has a storyboard image / video task running; when true, changing the duration is forbidden. / 该分镜有分镜图 / 视频任务在跑；置真时禁止改时长。 */
  busy?: boolean;
}

function DurationPill({
  seconds,
  segmentId,
  projectName,
  scriptFile,
  durationOptions,
  durationEndpointFixed = false,
  durationWarningReason,
  onChange,
  busy = false,
}: DurationPillProps) {
  const { t } = useTranslation("dashboard");
  const hintId = useId();
  const [open, setOpen] = useState(false);

  // Recheck occupancy both on open and on select: a task may only start after the panel opens, and the busy prop only reflects the last render.
  // 打开时与选中时都复核占用态：面板打开后任务可能才启动，busy prop 只反映上次渲染。
  const rejectIfBusy = useCallback(() => {
    if (!busy && !durationLockedByTasks(projectName, segmentId, scriptFile)) return false;
    useAppStore.getState().pushToast(t("duration_locked_generating"), "info");
    return true;
  }, [busy, projectName, segmentId, scriptFile, t]);

  const noOptions = durationOptions.length === 0;
  const locked = noOptions || busy;
  // When entering the locked state, actually close the panel rather than just masking it: if only visibility were derived, the old panel would reappear on its own after the task ends.
  // 转入锁定态时真正收起面板，而不只是遮蔽：只派生可见性的话，任务结束后旧面板会自行重现。
  const [prevLocked, setPrevLocked] = useState(locked);
  if (locked !== prevLocked) {
    setPrevLocked(locked);
    if (locked) setOpen(false);
  }

  const isIncompatible = durationOptions.length > 0 && !durationOptions.includes(seconds);
  // Same determination as the three hints for the project default duration (see useModelCapabilities.durationOutOfRangeReason).
  // 与项目默认时长的三种提示同一套判定（见 useModelCapabilities.durationOutOfRangeReason）。
  const incompatibleLabel = durationIncompatibleLabel(t, seconds, durationOptions, durationWarningReason?.(seconds));
  const useSlider = isContinuousIntegerRange(durationOptions) && durationOptions.length >= 5;

  const select = (next: number) => {
    if (rejectIfBusy()) {
      setOpen(false);
      return;
    }
    onChange?.(next);
  };

  const content = (
    <>
      <Timer aria-hidden className="size-3.5" />
      <span className="num">{t("duration_seconds_value_text", { value: seconds })}</span>
      {isIncompatible ? (
        <>
          <AlertTriangle aria-hidden className="size-3.5 text-warn" />
          <span className="sr-only">{incompatibleLabel}</span>
        </>
      ) : null}
    </>
  );

  if (!onChange) {
    return <span className="inline-flex items-center gap-1 text-xs text-subtle-foreground">{content}</span>;
  }

  if (locked) {
    const reason = busy
      ? t("duration_locked_generating")
      : t(durationEndpointFixed ? "duration_not_driven_notice" : "duration_no_options");
    return (
      <>
        <Tooltip>
          <TooltipTrigger render={<span className="inline-flex" />}>
            <Button variant="outline" size="xs" disabled aria-describedby={hintId}>
              {content}
            </Button>
          </TooltipTrigger>
          <TooltipContent>{reason}</TooltipContent>
        </Tooltip>
        <span id={hintId} hidden>
          {reason}
        </span>
      </>
    );
  }

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        if (next && rejectIfBusy()) return;
        setOpen(next);
      }}
    >
      <PopoverTrigger render={<Button variant="outline" size="xs" />}>{content}</PopoverTrigger>
      {/* The popover covers controls of the edit column and media column; fixed positioning makes it a floating layer like dialogs / 弹层盖在编辑栏与媒体栏的控件上，fixed 定位与对话框同属浮层 */}
      <PopoverContent
        align="start"
        positionMethod="fixed"
        aria-label={t("duration_selector_aria")}
        className="w-auto max-w-80"
      >
        {isIncompatible ? (
          <p className="flex items-start gap-1.5 text-xs text-subtle-foreground">
            <AlertTriangle aria-hidden className="mt-px size-3.5 shrink-0 text-warn" />
            {incompatibleLabel}
          </p>
        ) : null}
        {useSlider ? (
          <div className="flex items-center gap-2">
            <input
              type="range"
              aria-label={t("duration_selector_aria")}
              aria-valuetext={t("duration_seconds_value_text", { value: seconds })}
              min={durationOptions[0]}
              max={durationOptions[durationOptions.length - 1]}
              step={1}
              value={seconds}
              onChange={(e) => select(Number(e.target.value))}
              className="w-40 accent-primary"
            />
            <span className="num min-w-9 text-right text-xs text-subtle-foreground">
              {t("duration_seconds_value_text", { value: seconds })}
            </span>
          </div>
        ) : (
          <div className="num flex flex-wrap gap-1" role="radiogroup" aria-label={t("duration_selector_aria")}>
            {durationOptions.map((d) => {
              const checked = d === seconds;
              return (
                <Button
                  key={d}
                  role="radio"
                  aria-checked={checked}
                  variant={checked ? "default" : "outline"}
                  size="xs"
                  onClick={() => {
                    select(d);
                    setOpen(false);
                  }}
                >
                  {t("duration_seconds_value_text", { value: d })}
                </Button>
              );
            })}
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}

export function ShotDetail({
  segment,
  segmentId,
  contentMode,
  aspectRatio,
  projectName,
  episode,
  scriptFile,
  selectedIndex,
  totalCount,
  onPrev,
  onNext,
  onUpdatePrompt,
  onMoveShot,
  movePending,
  onInsertShot,
  onRemoveShot,
  structurePending,
  onGenerateStoryboard,
  onGenerateVideo,
  onGenerateNarration,
  onRestoreStoryboard,
  onRestoreVideo,
  generatingStoryboard,
  generatingVideo,
  generatingNarration,
  durationOptions = [],
  durationEndpointFixed,
  lastFrame,
  capabilitiesLoading,
  durationWarningReason,
  editRef,
  minimalHeader = false,
}: ShotDetailProps) {
  const { t } = useTranslation("dashboard");
  const itemLabel = useItemPositionLabel(segmentId);
  const status = statusFromAssets(segment.generated_assets?.status);
  const segCost = useCostStore((s) => s.getSegmentCost(segmentId));
  const isAd = contentMode === "ad";
  const isDrama = contentMode === "drama";
  const isNarration = contentMode === "narration";
  const readOnly = !onUpdatePrompt;
  const charField = charactersFieldFor(contentMode);

  // The parent ShotSplitView mounts keyed by segmentId: before switching shots the leave guard asks.
  // 父级 ShotSplitView 按 segmentId 作 key 挂载：切换分镜前由离开拦截询问。
  const source = useMemo(() => shotFieldsOf(segment, contentMode), [segment, contentMode]);
  const save = useCallback(
    async (value: ShotFields, saved: ShotFields) => {
      if (!onUpdatePrompt) return;
      const patch = shotPatch(value, saved, charField);
      if (Object.keys(patch).length === 0) return;
      // Running tasks have captured the old duration: recheck once more on save, catching tasks started after the duration was changed
      // 在跑的任务已捕获旧时长：保存时再复核一次，不吃改完时长之后才启动的任务
      if (
        "duration_seconds" in patch &&
        (generatingStoryboard || generatingVideo || durationLockedByTasks(projectName, segmentId, scriptFile))
      ) {
        throw new Error(t("duration_locked_generating"));
      }
      const refreshed = await onUpdatePrompt(segmentId, patch);
      // Persisted but the on-screen script was not refreshed: must not count as a successful save, otherwise "Save and generate" would go on to generate with the old script
      // 已落盘但界面上的剧本没刷新：不能当作保存成功，否则「保存并生成」会接着用旧剧本生成
      if (!refreshed) throw new PartialSaveError(t("shot_saved_not_refreshed"), { saved: value });
    },
    [onUpdatePrompt, charField, generatingStoryboard, generatingVideo, projectName, segmentId, scriptFile, t],
  );
  const allowNavigation = useStaysInEpisodeView();
  const unit = useEditUnit({
    source,
    save,
    isEqual: shotFieldsEqual,
    leaveTitle: t("shot_leave_title", { id: itemLabel }),
    allowNavigation,
  });
  const { value: fields, setValue, dirty } = unit;
  const saving = unit.status === "saving";
  // Structured -> text switch in flight: on return, this side's prompt is replaced wholesale, and edits to this side meanwhile would be overwritten.
  // Like saving, it occupies the edit unit: the structured edit entry and all save entries are disabled together.
  // 结构化 → 文本切换在途：返回后整体替换该侧提示词，期间该侧的编辑会被覆盖。
  // 与保存中一样占用编辑单元：结构化编辑入口与各保存入口一并禁用。
  const [formSwitching, setFormSwitching] = useState<PromptSide | null>(null);
  const editBusy = saving || formSwitching !== null;
  // When PATCH persisted but the refresh failed, savedValue is ahead of the script; regenerating or previewing is allowed only after the new source arrives.
  // PATCH 已落盘但刷新失败时 savedValue 领先于剧本；直到新 source 到达才允许再生成或预览。
  const refreshPending = !shotFieldsEqual(source, unit.savedValue);
  const saveForPreview = unit.save;
  const preparePreview = useCallback(async () => !refreshPending && await saveForPreview(), [refreshPending, saveForPreview]);

  const saveUnit = unit.save;
  useEffect(() => {
    if (!editRef) return;
    editRef.current = {
      dirty,
      save: () => {
        if (!editBusy) void saveUnit();
      },
    };
    return () => {
      editRef.current = null;
    };
  }, [editRef, dirty, saveUnit, editBusy]);

  const setField = <K extends keyof ShotFields>(key: K, next: ShotFields[K]) =>
    setValue((prev) => ({ ...prev, [key]: next }));

  const narrationText = narrationTextOf(fields, contentMode);
  const hasNarrationText = narrationText.trim().length > 0;

  const [restoringMedia, setRestoringMedia] = useState(false);
  // opened from the storyboard image's right-click menu (the buttons open them too)
  const [notesOpen, setNotesOpen] = useState(false);
  const [imageEditOpen, setImageEditOpen] = useState(false);
  const [uploadingKind, setUploadingKind] = useState<"storyboard" | "video" | null>(null);
  const [endFrameSubmitting, setEndFrameSubmitting] = useState(false);
  const handleUpload = async (kind: "storyboard" | "video", file: File) => {
    // Only one upload per shot at a time: both cards write the same backend resource family, avoiding concurrent overwrites
    // 单个分镜同时只允许一个上传：两张卡写同一后端资源族，避免并发覆写
    if (!scriptFile || uploadingKind || restoringMedia || isResourceBusy(kind, projectName, segmentId) || isScriptFileBusy("grid", scriptFile, projectName)) return;
    setUploadingKind(kind);
    try {
      const result = await API.uploadShotMedia(projectName, scriptFile, segmentId, kind, file);
      useProjectsStore.getState().updateAssetFingerprints(result.asset_fingerprints);
      // Reuses the version restore refresh pipeline (refreshProject etc. carried by the parent callback); when the refresh fails the parent has reported it, so do not also report success
      // 复用版本恢复的刷新管线（refreshProject 等由父级回调承载）；刷新失败时父级已提示，不同时报告成功
      const refreshed = kind === "storyboard" ? await onRestoreStoryboard?.() : await onRestoreVideo?.();
      if (refreshed === false) return;
      useAppStore.getState().pushToast(t("media_upload_success", { id: itemLabel }), "success");
    } catch (err) {
      useAppStore.getState().pushToast(t("media_upload_failed", { message: errMsg(err) }), "error");
    } finally {
      setUploadingKind(null);
    }
  };

  const projectCharacters = useProjectsStore((s) => s.currentProjectData?.characters);
  const speakerNames = useMemo(() => speakerCandidates(projectCharacters ?? {}), [projectCharacters]);

  const imgValue = isStructuredImagePrompt(fields.image_prompt) ? fields.image_prompt : null;
  const vidValue = isStructuredVideoPrompt(fields.video_prompt) ? fields.video_prompt : null;

  const handleImgUpdate = (patch: Partial<ImagePrompt>) => {
    setValue((prev) => {
      if (!isStructuredImagePrompt(prev.image_prompt)) return prev;
      const merged: ImagePrompt = {
        ...prev.image_prompt,
        ...patch,
        composition: { ...prev.image_prompt.composition, ...(patch.composition ?? {}) },
      };
      return { ...prev, image_prompt: merged };
    });
  };

  const handleVidUpdate = (patch: Partial<VideoPrompt>) => {
    setValue((prev) => {
      if (!isStructuredVideoPrompt(prev.video_prompt)) return prev;
      return { ...prev, video_prompt: { ...prev.video_prompt, ...patch } };
    });
  };

  const handleDialogueChange = (dialogue: Dialogue[]) => handleVidUpdate({ dialogue });

  // Prompt form switching. Structured -> text uses the backend-rendered result as the initial value (the frontend does not replicate rendering logic);
  // text -> structured does no parsing and requires explicit confirmation to discard the text.
  // 提示词形态切换。结构化 → 文本以后端渲染结果为初值（前端不复刻渲染逻辑）；
  // 文本 → 结构化不做解析，须显式确认丢弃文本。
  const [pendingStructSwitch, setPendingStructSwitch] = useState<PromptSide | null>(null);
  const [formSwitchError, setFormSwitchError] = useState<{ side: PromptSide; message: string } | null>(null);
  const formHintId = useId();

  const switchToTextForm = async (side: PromptSide) => {
    if (!scriptFile || formSwitching) return;
    setFormSwitching(side);
    setFormSwitchError(null);
    try {
      const preview = await API.previewScriptItemPrompts(projectName, segmentId, scriptFile);
      const rendered = side === "image" ? preview.storyboard_image : preview.video;
      if (rendered.text === null) {
        // When the final text cannot be rendered (the entry lacks this prompt field, or the shape is invalid), do not switch: landing in text form with an empty body
        // would both lose the reason it is unavailable and only get rejected on save by the backend's non-empty check with an unrelated message.
        // 渲染不出最终文本（条目缺该提示词字段、或形状不合规）时不切换：以空正文落进文本形态，
        // 既丢掉了不可用的原因，也只会在保存时被后端的非空校验以无关文案拒掉。
        setFormSwitchError({ side, message: rendered.unavailable ?? t("prompt_form_switch_unavailable") });
        return;
      }
      const text = rendered.text;
      setField(side === "image" ? "image_prompt" : "video_prompt", text);
    } catch (e) {
      setFormSwitchError({ side, message: errMsg(e) });
    } finally {
      setFormSwitching(null);
    }
  };

  const renderFormSwitchError = (side: PromptSide) =>
    formSwitchError?.side === side ? <p className="text-xs text-warn">{formSwitchError.message}</p> : null;

  const confirmStructuredForm = () => {
    const side = pendingStructSwitch;
    if (!side) return;
    if (side === "image") setField("image_prompt", emptyImagePrompt());
    else setField("video_prompt", emptyVideoPrompt(isDrama));
    setPendingStructSwitch(null);
  };

  const renderFormToggle = (side: PromptSide, isStructured: boolean) => {
    // The initial value for structured -> text comes from saved content; switching with unsaved changes would silently discard them, so save first;
    // text -> structured discards the text anyway, guarded by the confirmation dialog.
    // 结构化 → 文本的初值取自已保存内容，带着未保存修改切换会静默丢弃它们，须先保存；
    // 文本 → 结构化本就丢弃文本，由确认框把关。
    const needsSave = isStructured && dirty;
    const blocked = readOnly || !scriptFile || formSwitching !== null || needsSave;
    const current = isStructured ? "structured" : "text";
    const group = (
      <ToggleGroup
        aria-label={t("prompt_form_group_label")}
        aria-describedby={needsSave ? formHintId : undefined}
        variant="outline"
        size="sm"
        spacing={0}
        value={[current]}
        onValueChange={(next: string[]) => {
          // Clicking the current form again would clear the selection; ignore / 再点当前形态会清空选择，忽略
          if (next[0] === "text") void switchToTextForm(side);
          else if (next[0] === "structured") setPendingStructSwitch(side);
        }}
      >
        <ToggleGroupItem value="structured" disabled={readOnly || (!isStructured && blocked)}>
          {t("prompt_form_structured")}
        </ToggleGroupItem>
        <ToggleGroupItem value="text" disabled={readOnly || (isStructured && blocked)}>
          {t("prompt_form_text")}
        </ToggleGroupItem>
      </ToggleGroup>
    );
    if (!needsSave) return group;
    return (
      <Tooltip>
        <TooltipTrigger render={<span className="inline-flex" />}>{group}</TooltipTrigger>
        <TooltipContent>{t("prompt_form_switch_needs_save")}</TooltipContent>
      </Tooltip>
    );
  };

  // Preview and generation share the saved script; unsaved changes must first be saved and refreshed successfully.
  // 预览与生成共用已保存剧本；未保存修改必须先保存并刷新成功。
  const renderPromptPreview = (side: PromptSide) => {
    if (!scriptFile) return null;
    const previewSide = side === "image" ? "storyboard_image" : "video";
    return (
      <PromptPreviewButton
        title={t(side === "image" ? "prompt_preview_title_storyboard_image" : "prompt_preview_title_video")}
        load={async (signal) =>
          (await API.previewScriptItemPrompts(projectName, segmentId, scriptFile, { signal }))[previewSide]
        }
        beforeOpen={preparePreview}
        saveFirst={dirty}
        disabled={editBusy || refreshPending}
      />
    );
  };

  const sbEstimate = segCost?.estimate?.image;
  const vidEstimate = segCost?.estimate?.video;
  const narrationEstimate = segCost?.estimate?.audio;

  const assets = segment.generated_assets;
  const hasStoryboard = !!assets?.storyboard_image;

  // Dedup for display: products_in_shot has no uniqueness constraint (the same product appearing multiple times is valid), and duplicate names used directly as keys would collide
  // 展示用去重：products_in_shot 无唯一性约束（同一商品多次入画合法），重复名直接作 key 会撞
  const productNames = isAd ? Array.from(new Set((segment as AdShot).products_in_shot ?? [])) : [];

  // The reference dialog's "OK" only writes changes into unsaved changes, saved together with the other fields
  // 引用弹窗的「确定」只把改动写进未保存修改，与其他字段一起保存
  const handleRefsApply = (patch: Record<string, string[]>) => {
    setValue((prev) => ({
      ...prev,
      ...(patch[charField] !== undefined ? { characters: patch[charField] } : {}),
      ...(patch.scenes !== undefined ? { scenes: patch.scenes } : {}),
      ...(patch.props !== undefined ? { props: patch.props } : {}),
    }));
  };

  // The ad/short section label, voiceover copy and products belong with references to the "References" group at the top of the middle column.
  // 广告/短片的段落标签、口播与商品与引用同属中栏顶部的「引用」组。
  const refsGroup = (
    <ShotGroup>
      {isAd && (
        <>
          <ShotSection title={t("detail_section_shot_section")} htmlFor={`shot-section-${segmentId}`}>
            <Input
              id={`shot-section-${segmentId}`}
              list={`shot-section-options-${segmentId}`}
              value={fields.section ?? ""}
              onChange={(e) => setField("section", e.target.value)}
              readOnly={readOnly}
              placeholder={t("detail_shot_section_placeholder")}
            />
            <datalist id={`shot-section-options-${segmentId}`}>
              {AD_SECTION_VALUES.map((v) => (
                <option key={v} value={v} />
              ))}
            </datalist>
          </ShotSection>
          <ShotSection
            title={t("detail_section_voiceover")}
            htmlFor={`shot-voiceover-${segmentId}`}
            actions={
              <span className="num text-xs text-muted-foreground">
                {t("detail_field_chars_count", { count: (fields.voiceover_text ?? "").length })}
              </span>
            }
          >
            <Textarea
              id={`shot-voiceover-${segmentId}`}
              value={fields.voiceover_text ?? ""}
              onChange={(e) => setField("voiceover_text", e.target.value)}
              readOnly={readOnly}
              placeholder={t("detail_voiceover_placeholder")}
              className="max-h-none min-h-24"
            />
          </ShotSection>
          {productNames.length > 0 && (
            <ShotSection title={t("detail_section_products")}>
              <div className="flex flex-wrap gap-1.5">
                {productNames.map((name) => (
                  <Badge key={name} variant="outline">
                    {name}
                  </Badge>
                ))}
              </div>
            </ShotSection>
          )}
        </>
      )}
      <ReferencesSection
        projectName={projectName}
        contentMode={contentMode}
        characterNames={fields.characters}
        sceneNames={fields.scenes}
        propNames={fields.props}
        onSave={handleRefsApply}
        disabled={editBusy || readOnly}
      />
    </ShotGroup>
  );

  const promptsGroup = (
    <ShotGroup>
      {segment.pending_authoring === true && (
        <div role="status" className="rounded-lg border border-border/50 bg-warn/5 px-3 py-2 text-xs text-subtle-foreground">
          {t("detail_pending_authoring_hint")}
        </div>
      )}

      <ShotSection
        title={t("detail_image_prompt_title")}
        icon={<ImageIcon aria-hidden className="size-3.5" />}
        afterTitle={
          episode !== undefined && (
            <PromptAuthoringButton
              projectName={projectName}
              episode={episode}
              scope="current"
              currentEntryId={segmentId}
              iconOnly
            />
          )
        }
        actions={
          <>
            {imgValue && (
              <span className="num text-xs text-muted-foreground">
                {t("detail_field_chars_count", { count: imgValue.scene.length })}
              </span>
            )}
            {renderPromptPreview("image")}
            {renderFormToggle("image", imgValue !== null)}
          </>
        }
      >
        {imgValue ? (
          <ImagePromptEditor prompt={imgValue} onUpdate={handleImgUpdate} readOnly={readOnly || formSwitching === "image"} />
        ) : (
          <AssetMentionMenu
            value={typeof fields.image_prompt === "string" ? fields.image_prompt : ""}
            onChange={(text) => setField("image_prompt", text)}
            disabled={readOnly}
          >
            <Textarea
              aria-label={t("detail_image_prompt_title")}
              value={typeof fields.image_prompt === "string" ? fields.image_prompt : ""}
              onChange={(e) => setField("image_prompt", e.target.value)}
              readOnly={readOnly}
              placeholder={t("detail_image_prompt_placeholder")}
              className="max-h-none min-h-31"
            />
          </AssetMentionMenu>
        )}
        {renderFormSwitchError("image")}
      </ShotSection>

      <ShotSection
        title={t("detail_video_prompt_title")}
        icon={<Film aria-hidden className="size-3.5" />}
        actions={
          <>
            {vidValue && (
              <span className="num text-xs text-muted-foreground">
                {t("detail_field_chars_count", { count: vidValue.action.length })}
              </span>
            )}
            {renderPromptPreview("video")}
            {renderFormToggle("video", vidValue !== null)}
          </>
        }
      >
        {vidValue ? (
          <VideoPromptEditor prompt={vidValue} onUpdate={handleVidUpdate} readOnly={readOnly || formSwitching === "video"} />
        ) : (
          <Textarea
            aria-label={t("detail_video_prompt_title")}
            value={typeof fields.video_prompt === "string" ? fields.video_prompt : ""}
            onChange={(e) => setField("video_prompt", e.target.value)}
            readOnly={readOnly}
            placeholder={t("detail_video_prompt_placeholder")}
            className="max-h-none min-h-22"
          />
        )}
        {renderFormSwitchError("video")}
      </ShotSection>
      <span id={formHintId} hidden>
        {t("prompt_form_switch_needs_save")}
      </span>
    </ShotGroup>
  );

  // Dialogue: ad edits the flat video_prompt.dialogue; drama edits shot-level utterances (dialogue lines + voiceover).
  // narration offers no dialogue editing (the narration body is the voiceover, and coexisting with dialogue would be judged mixed utterance): existing dialogue is listed read-only and can be cleared.
  // When the draft is in text form, dialogue stays in the rendered text and does not count as cleared.
  // 台词：ad 编辑扁平 video_prompt.dialogue；drama 编辑分镜级 utterances（台词 + 画外音）。
  // narration 不提供台词编辑（旁白正文即画外音，与台词并存会被判为混合发声）：已有台词只读列出，可清除。
  // 草稿是文本形态时台词留在渲染文本里，不算清除。
  const savedLegacyDialogue = isNarration && isStructuredVideoPrompt(unit.savedValue.video_prompt)
    ? unit.savedValue.video_prompt.dialogue ?? []
    : [];
  const legacyDialogue = isNarration ? vidValue?.dialogue ?? [] : [];
  const legacyDialogueCleared = vidValue !== null && savedLegacyDialogue.length > 0 && legacyDialogue.length === 0;
  const speechGroup = (
    <ShotGroup>
      {isDrama ? (
        <ShotSection title={t("detail_section_utterances")}>
          <UtteranceListEditor
            utterances={fields.utterances ?? EMPTY_UTTERANCES}
            onChange={(utterances) => setField("utterances", utterances)}
            disabled={editBusy || readOnly}
            speakerCandidates={speakerNames}
          />
        </ShotSection>
      ) : isNarration ? (
        (legacyDialogue.length > 0 || legacyDialogueCleared) && (
          <ShotSection
            title={t("detail_section_dialogue")}
            actions={
              legacyDialogue.length > 0 && !readOnly ? (
                <Button variant="outline" size="xs" disabled={editBusy} onClick={() => handleDialogueChange([])}>
                  {t("detail_legacy_dialogue_clear")}
                </Button>
              ) : undefined
            }
          >
            {legacyDialogue.length > 0 ? (
              <>
                <p className="mb-2 text-xs text-muted-foreground">{t("detail_legacy_dialogue_hint")}</p>
                <ul className="flex flex-col gap-1.5">
                  {legacyDialogue.map((d, i) => (
                    // react-doctor-disable-next-line react-doctor/no-array-index-as-key -- legacy dialogue is shown read-only and can only be cleared wholesale, never reordered, added or removed; no row state, and entries have no ID / 旧版对白只读展示、只能整体清空，不重排增删，行内无状态，条目没有 ID
                    <li key={i} className="flex items-start gap-2 text-sm">
                      <TruncatedText text={d.speaker} className="w-20 shrink-0 text-muted-foreground" />
                      <span className="min-w-0 flex-1 wrap-break-word whitespace-pre-wrap">{d.line}</span>
                    </li>
                  ))}
                </ul>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">{t("detail_legacy_dialogue_cleared")}</p>
            )}
          </ShotSection>
        )
      ) : (
        <ShotSection title={t("detail_section_dialogue")}>
          {vidValue ? (
            <DialogueListEditor
              dialogue={vidValue.dialogue ?? []}
              onChange={handleDialogueChange}
              readOnly={readOnly || formSwitching === "video"}
            />
          ) : (
            <p className="rounded-lg border border-dashed border-border py-3 text-center text-xs text-muted-foreground">
              {t("detail_dialogue_empty")}
            </p>
          )}
        </ShotSection>
      )}
      {isNarration && (
        <ShotSection
          title={t("detail_section_narration_text")}
          htmlFor={`shot-narration-text-${segmentId}`}
          actions={
            <span className="num text-xs text-muted-foreground">
              {t("detail_field_chars_count", { count: (fields.novel_text ?? "").length })}
            </span>
          }
        >
          {/* The narration body uses a serif font, consistent with the body in the voiceover card; the font is inherited from the outer element / 旁白正文用衬线字体，与配音卡里的正文一致；字体由外层继承 */}
          <div className="display-serif">
            <Textarea
              id={`shot-narration-text-${segmentId}`}
              value={fields.novel_text ?? ""}
              onChange={(e) => setField("novel_text", e.target.value)}
              readOnly={readOnly}
              placeholder={t("detail_narration_text_placeholder")}
              className="max-h-none min-h-30"
            />
          </div>
        </ShotSection>
      )}
    </ShotGroup>
  );

  const savedNarrationText = narrationTextOf(unit.savedValue, contentMode).trim();
  const hasSource = isDrama || (isAd && savedNarrationText.length > 0);
  const sourceGroup = hasSource ? (
    <ShotGroup>
      <ShotSourceCollapsible>
        {isDrama && <SourceTextReadonly text={(segment as DramaScene).source_text} />}
        {isAd && savedNarrationText && (
          <ShotSection title={t("detail_section_novel")}>
            <p className="display-serif max-w-[40em] border-l-2 border-primary/25 pl-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground">
              {savedNarrationText}
            </p>
          </ShotSection>
        )}
      </ShotSourceCollapsible>
    </ShotGroup>
  ) : null;

  // With unsaved changes, the generate button saves first then generates; no generation if the save fails / 有未保存修改时生成按钮先保存再生成；保存失败不生成
  const generateLabel = dirty ? t("common:save_and_generate") : undefined;
  // the configured models, named on the Generate buttons with their estimated cost
  const storyboardModel = useStoryboardModel(projectName, segmentId, scriptFile ?? null);
  const videoModel = useVideoModel(projectName, segmentId, scriptFile ?? null, fields.duration_seconds || 4);
  // Make current on a version also puts back the prompt it was made from (a video also its length), through the
  // same save as an edit, so the left pane shows what made the current media.
  const restorePrompt = readOnly
    ? undefined
    : async (version: VersionInfo, kind: "storyboard" | "video") => {
        const isVideo = kind === "video";
        const patch: Record<string, unknown> = { [isVideo ? "video_prompt" : "image_prompt"]: version.script_prompt };
        if (isVideo && version.duration_seconds && version.duration_seconds !== segment.duration_seconds) {
          patch.duration_seconds = version.duration_seconds;
        }
        if (!(await onUpdatePrompt?.(segmentId, patch))) throw new Error(t("shot_saved_not_refreshed"));
      };
  // The strip's right-click Generate on this shot goes through here, so unsaved edits are saved first.
  const stripGenerate = useRef<{ storyboard?: () => void; video?: () => void }>({});
  useEffect(() => {
    stripGenerate.current = {
      storyboard: onGenerateStoryboard
        ? () => void unit.saveAndGenerate(() => onGenerateStoryboard(segmentId))
        : undefined,
      video: onGenerateVideo ? () => void unit.saveAndGenerate(() => onGenerateVideo(segmentId)) : undefined,
    };
  });
  useEffect(() => {
    const setOpenShot = useShotMediaStore.getState().setOpenShot;
    setOpenShot({
      segmentId,
      generateStoryboard: () => stripGenerate.current.storyboard?.(),
      generateVideo: () => stripGenerate.current.video?.(),
    });
    return () => setOpenShot(null);
  }, [segmentId]);
  const savingHint = saving ? t("common:save_status_saving") : undefined;

  // Shot switching must also be locked while a reorder is in flight: ShotSplitView offsets by the current selectedIndex in the move-complete callback,
  // and switching shots mid-flight would apply the offset to the newly selected item, making the selection jump to the wrong shot. With unsaved changes, shot switching is asked by the leave guard.
  // 重排在途也要锁定切镜：ShotSplitView 在移动完成回调里按当前 selectedIndex 偏移，
  // 在途切换分镜会让偏移作用到新选中项，选中态跳到错误分镜。有未保存修改时切镜由离开拦截询问。
  const navDisabled = !!movePending || !!structurePending;
  const navDisabledHint = movePending
    ? t("shot_move_pending")
    : structurePending
      ? t("shot_structure_pending")
      : undefined;
  // Add/remove refreshes the whole script and changes the selected item; with unsaved changes, save or discard first
  // 增删会刷新整份剧本并改变选中项，有未保存修改时先保存或放弃
  const structureDisabled = navDisabled || dirty || saving;
  const structureDisabledHint = navDisabledHint ?? (dirty || saving ? t("shot_detail_save_first") : undefined);

  // Delete and notes: in the header, or (minimal header, under the storyboard strip) beside the storyboard
  // image's upload button.
  const structureActions = (
    <ShotStructureActions
      segmentId={segmentId}
      contentMode={contentMode}
      disabled={structureDisabled}
      disabledHint={structureDisabledHint}
      removeBlockedHint={
        generatingStoryboard || generatingVideo || generatingNarration
          ? t("shot_remove_blocked_generating")
          : undefined
      }
      onInsert={minimalHeader ? undefined : onInsertShot}
      onRemove={onRemoveShot}
      beforeInsert={
        // A note is only meaningful once persisted: no entry in read-only display, so a typed note is not silently discarded
        // 备注只有落库才有意义：只读展示下不给入口，免得输入的备注静默丢弃
        readOnly ? null : (
          <NotesDrawer
            shotId={segmentId}
            value={fields.note}
            onChange={(note) => setField("note", note)}
            open={notesOpen}
            onOpenChange={setNotesOpen}
          />
        )
      }
    />
  );

  const durationBusy = !!generatingStoryboard || !!generatingVideo;
  // Right-click menu on the storyboard image: the same note and edit-region actions as the title row's buttons.
  const imageEditBusy = !!generatingStoryboard || uploadingKind !== null || restoringMedia;
  const canEditImage = !readOnly && Boolean(scriptFile);
  const imageMenuItems = readOnly ? undefined : (
    <>
      <DropdownMenuItem onClick={() => setNotesOpen(true)}>
        <StickyNote aria-hidden />
        {t("shot_notes_add")}
      </DropdownMenuItem>
      {canEditImage && (
        <DropdownMenuItem
          disabled={imageEditBusy || !assets?.storyboard_image}
          onClick={() => setImageEditOpen(true)}
        >
          <Wand2 aria-hidden />
          {t("image_edit_action")}
        </DropdownMenuItem>
      )}
    </>
  );
  // the scene (chapter) break switch: in the storyboard image's top-right corner, on a half-transparent chip so it reads over
  // any picture
  const segmentBreak =
    (isNarration || isDrama) && !readOnly ? (
      <span className="rounded-md bg-popover/50 px-2 py-0.5 whitespace-nowrap shadow-overlay">
        <SegmentBreakToggle
          checked={fields.segment_break === true}
          onChange={(next) => setField("segment_break", next)}
          disabled={durationBusy}
        />
      </span>
    ) : null;
  // The shot's facts (duration, status, chapter break): in the shot header, or (minimal header, under the
  // storyboard strip) with the position, centred in the video's title row (YouReel; upstream: the storyboard image's).
  const shotMeta = (
    <>
      <DurationPill
        seconds={fields.duration_seconds}
        segmentId={segmentId}
        projectName={projectName}
        scriptFile={scriptFile}
        durationOptions={durationOptions}
        durationEndpointFixed={durationEndpointFixed}
        durationWarningReason={durationWarningReason}
        onChange={readOnly ? undefined : (seconds) => setField("duration_seconds", seconds)}
        busy={durationBusy}
      />
      <StatusBadge status={status} />
      {/* no storyboard image yet: the scene break switch stays with the shot's facts */}
      {!hasStoryboard && segmentBreak}
    </>
  );

  // the model choices of the storyboard image and the video: the right-click menu, and (flat: only the other
  // models) the Generate button's ▾
  const storyboardGenerateItems = (flat = false) =>
    !readOnly && scriptFile && onGenerateStoryboard ? (
      <StoryboardGenerateItems
        flat={flat}
        projectName={projectName}
        segmentId={segmentId}
        scriptFile={scriptFile}
        hasImage={Boolean(assets?.storyboard_image)}
        disabled={Boolean(generatingStoryboard) || editBusy || refreshPending}
        onGenerate={(imageModel) =>
          void unit.saveAndGenerate(() => onGenerateStoryboard(segmentId, undefined, imageModel ?? undefined))
        }
      />
    ) : null;
  const videoGenerateItems = (flat = false) =>
    !readOnly && scriptFile && onGenerateVideo ? (
      <VideoRegenerateItems
        flat={flat}
        projectName={projectName}
        segmentId={segmentId}
        scriptFile={scriptFile}
        durationSeconds={fields.duration_seconds || 4}
        hasVideo={Boolean(assets?.video_clip)}
        disabled={generatingVideo || !hasStoryboard || editBusy || refreshPending}
        onGenerate={(videoModel) =>
          void unit.saveAndGenerate(() => onGenerateVideo(segmentId, undefined, videoModel ?? undefined))
        }
      />
    ) : undefined;

  const storyboardMedia = (
    <MediaCard
      kind="storyboard"
      projectName={projectName}
      segmentId={segmentId}
      assetPath={assets?.storyboard_image ?? null}
      aspectRatio={aspectRatio}
      generating={generatingStoryboard}
      estimatedCost={sbEstimate ?? undefined}
      onGenerate={
        onGenerateStoryboard ? () => void unit.saveAndGenerate(() => onGenerateStoryboard(segmentId)) : undefined
      }
      generateLabel={generateLabel}
      generateModelName={storyboardModel?.name}
      generateMenu={storyboardGenerateItems(true)}
      restoring={restoringMedia}
      onRestoringChange={setRestoringMedia}
      checkBusy={() => uploadingKind !== null || saving || isScriptFileBusy("grid", scriptFile, projectName)}
      onRestore={onRestoreStoryboard}
      onUpload={scriptFile && !readOnly ? (file) => handleUpload("storyboard", file) : undefined}
      uploading={uploadingKind === "storyboard"}
      uploadDisabled={uploadingKind !== null}
      editScriptFile={readOnly ? undefined : scriptFile}
      generateDisabled={editBusy || refreshPending}
      generateDisabledHint={savingHint}
      leadingActions={minimalHeader ? structureActions : undefined}
      contextMenuItems={
        readOnly ? undefined : (
          <>
            {storyboardGenerateItems()}
            {imageMenuItems}
          </>
        )
      }
      onRestorePrompt={restorePrompt}
      unsavedEdits={dirty}
      previewCorner={segmentBreak}
    />
  );

  const videoMedia = (
    <>
      <MediaCard
        kind="video"
        projectName={projectName}
        segmentId={segmentId}
        assetPath={assets?.video_clip ?? null}
        posterPath={assets?.video_thumbnail ?? null}
        aspectRatio={aspectRatio}
        generating={generatingVideo}
        generateDisabled={!hasStoryboard || editBusy || refreshPending}
        generateDisabledHint={hasStoryboard ? savingHint : undefined}
        estimatedCost={vidEstimate ?? undefined}
        onGenerate={onGenerateVideo ? () => void unit.saveAndGenerate(() => onGenerateVideo(segmentId)) : undefined}
        generateLabel={generateLabel}
        generateModelName={videoModel?.name}
        generateMenu={videoGenerateItems(true)}
        restoring={restoringMedia}
        onRestoringChange={setRestoringMedia}
        checkBusy={() => uploadingKind !== null || saving || endFrameSubmitting || isScriptFileBusy("grid", scriptFile, projectName)}
        onRestore={onRestoreVideo}
        onUpload={scriptFile && !readOnly ? (file) => handleUpload("video", file) : undefined}
        uploading={uploadingKind === "video"}
        uploadDisabled={uploadingKind !== null || endFrameSubmitting}
        onRestorePrompt={restorePrompt}
        unsavedEdits={dirty}
        belowPreview={
          scriptFile && onGenerateVideo ? (
            <EndFrameRow
              projectName={projectName}
              lastFrame={lastFrame}
              capabilitiesLoading={capabilitiesLoading}
              segmentId={segmentId}
              scriptFile={scriptFile}
              contentMode={contentMode}
              aspectRatio={aspectRatio}
              endFramePath={segment.end_frame_image ?? null}
              readOnly={readOnly}
              onSubmittingChange={setEndFrameSubmitting}
              videoUploadBusy={uploadingKind === "video"}
              shotSaving={saving}
            />
          ) : undefined
        }
        contextMenuItems={videoGenerateItems()}
        // YouReel (owner 2026-11-21): the shot's facts (clip length, status, chapter break) in the video's title row,
        // not the storyboard image's: the length matters for the video and its model
        centerContent={
          minimalHeader ? (
            <>
              {/* the "N / T" shot position, hidden for now (operator 2026-11-12); restore with its import:
              <ItemPositionOfTotal itemId={segmentId} kind="shot" position={selectedIndex + 1} total={totalCount} /> */}
              {shotMeta}
            </>
          ) : undefined
        }
      />
    </>
  );

  const audioMedia =
    isNarration || hasNarrationText || Boolean(assets?.narration_audio) ? (
      <NarrationAudioCard
        readOnly={readOnly}
        projectName={projectName}
        segmentId={segmentId}
        novelText={narrationText}
        assetPath={assets?.narration_audio ?? null}
        generating={generatingNarration}
        generateDisabled={!hasNarrationText || editBusy || refreshPending}
        generateDisabledHint={!hasNarrationText ? t("no_original_text") : savingHint}
        generateLabel={generateLabel}
        estimatedCost={narrationEstimate ?? undefined}
        onGenerate={
          onGenerateNarration ? () => void unit.saveAndGenerate(() => onGenerateNarration(segmentId)) : undefined
        }
      />
    ) : null;


  const header = minimalHeader ? null : (
    <ShotDetailHeader
      segmentId={segmentId}
      index={selectedIndex}
      total={totalCount}
      meta={shotMeta}
      onMoveEarlier={onMoveShot ? () => void onMoveShot(segmentId, "earlier") : undefined}
      onMoveLater={onMoveShot ? () => void onMoveShot(segmentId, "later") : undefined}
      structureActions={structureActions}
      onPrev={onPrev}
      onNext={onNext}
      navDisabled={navDisabled}
      navDisabledHint={navDisabledHint}
    />
  );

  return (
    <>
      {canEditImage && (
        <ImageEditDialog
          projectName={projectName}
          resourceType="storyboard"
          resourceId={segmentId}
          scriptFile={scriptFile}
          hasImage={Boolean(assets?.storyboard_image)}
          busy={imageEditBusy}
          open={imageEditOpen}
          onOpenChange={setImageEditOpen}
        />
      )}
      <ShotDetailLayout
        header={header}
        footer={<UnsavedChangesBar unit={unit} busy={formSwitching !== null} className="mx-5 my-3 shrink-0" />}
        main={
          <>
            {refsGroup}
            {promptsGroup}
            {speechGroup}
            {sourceGroup}
          </>
        }
        media={
          <ShotMediaGrid aspectRatio={aspectRatio} storyboard={storyboardMedia} video={videoMedia} audio={audioMedia} />
        }
      />
      <AlertDialog open={pendingStructSwitch !== null} onOpenChange={(next) => !next && setPendingStructSwitch(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("prompt_form_to_structured_title")}</AlertDialogTitle>
            <AlertDialogDescription>{t("prompt_form_to_structured_desc")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("common:cancel")}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={confirmStructuredForm}>
              {t("prompt_form_to_structured_confirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
