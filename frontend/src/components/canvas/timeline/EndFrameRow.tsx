import { useId, useState } from "react";
import { ChevronRight } from "lucide-react";
import { cn } from "cn";
import { Button } from "@/components/ui/button";
import { useTranslation } from "react-i18next";
import { API } from "@/api";
import { AspectFrame } from "@/components/canvas/shared/AspectFrame";
import { InlineWarning } from "@/components/shared/InlineWarning";
import { useModelCapabilities } from "@/hooks/useModelCapabilities";
import { useDemoWorkbench } from "@/onboarding/use-demo-workbench";
import { useAppStore } from "@/stores/app-store";
import { useProjectsStore } from "@/stores/projects-store";
import { isResourceBusy, useActiveResourceIds } from "@/stores/tasks-store";
import type { EditorContentMode } from "@/utils/script-shape";
import { errMsg } from "@/utils/async";
import { useItemPositionLabel } from "@/components/shared/episode-item/useEpisodeItem";
import { EndFramePicker } from "./EndFramePicker";
import type { PreviewAspect } from "@/utils/preview-aspect";
import { AspectMismatchNote, useAspectCheck } from "@/components/canvas/shared/aspect-mismatch";

interface EndFrameRowProps {
  projectName: string;
  lastFrame?: boolean | null;
  capabilitiesLoading?: boolean;
  segmentId: string;
  scriptFile: string;
  contentMode: EditorContentMode;
  aspectRatio: PreviewAspect;
  /** Path of the currently set end frame snapshot (project-relative), null when not set. / 当前已设置的尾帧快照路径（项目内相对路径），未设置为 null。 */
  endFramePath: string | null;
  /** Read-only context (e.g. when the script is not editable): display only, no write entry. / 只读上下文（如剧本不可编辑时）：仅展示，不给写入入口。 */
  readOnly?: boolean;
  /** Passes back the in-flight submit state, for the parent to disable the same card's video generate / upload / restore controls in sync. / 提交在途状态回传：供父级同步禁用同卡片的视频生成 / 上传 / 恢复控件。 */
  onSubmittingChange?: (submitting: boolean) => void;
  /** Manual upload occupancy of the video card: while this shot's video file is uploading, this row's write channels are disabled in turn, avoiding concurrent conflicts persisting the shared asset. / 视频卡的手动上传占用：同一分镜的视频文件正在上传时反向禁用本行的写入通道，避免与其共享的资产落盘并发冲突。 */
  videoUploadBusy?: boolean;
  /** This shot's changes are being saved: "Save and generate" enqueues the video right after saving, and changing the end frame meanwhile would make the video use the old end frame. / 本分镜的修改正在保存：「保存并生成」落定后紧接着入队视频，期间改尾帧会让视频用上旧尾帧。 */
  shotSaving?: boolean;
}

/**
 * Shot end frame row: collapsed it shows a summary (not set / set), expanded it shows preview + note + replace / clear.
 *
 * Occupancy follows the repo convention's three checks: when this shot's video task occupies, both write controls are disabled in sync (check on open +
 * sibling controls in sync), and at submit time the latest occupancy is read directly from the store again (state may have changed after opening the panel).
 * The source image side has zero occupancy: the end frame is a snapshot copy, unrelated to the source image's generation tasks; shot / grid tasks also take no part in the check.
 *
 * Lack of capability support does not block the controls; it is carried by a persistent inline warning instead: when the model does not support end frames and this shot already has one set,
 * a warning + a one-click "Clear" fix appear below the collapsed header, visible even when collapsed. This end frame would make video generation
 * rejected by the backend at execution time, and hiding it in a collapsed panel means users only learn after failing one by one. The capability value comes from useModelCapabilities,
 * taking the effective `lastFrame` value (including user overrides); the frontend builds no judgment of its own; a failed query is treated as "unknown",
 * never falsely claiming no support. Changing the model / capability overrides auto-invalidates and refetches through that pipeline, so adding or removing the warning does not depend on expanding the panel.
 *
 * 分镜尾帧设置行：收起显示摘要（未设置 / 已设置），展开为预览 + 说明 + 更换 / 清除。
 *
 * 占用态按仓库规范做三项检查：本分镜视频任务占用时两个写入控件同步禁用（开窗校验 +
 * 兄弟控件同步），提交时刻再从 store 直读一次最新占用态（打开面板后状态可能已变化）。
 * 源图侧零占用——尾帧是快照复制，与源图的生成任务无关；分镜 / 宫格任务同样不参与判定。
 *
 * 能力不支持不阻断控件，改由常驻的行内警告承载：模型不支持尾帧且本分镜已设过尾帧时，
 * 折叠头下方显示告警 + 「清除」一键修正入口，收起状态也可见——这条尾帧会让视频生成在
 * 执行期被后端拒绝，藏在折叠面板里等于让用户逐个失败后才知道。能力值经 useModelCapabilities
 * 取 `lastFrame` 生效值（已含用户覆盖），前端不自建判定；查询失败时按「未知」处理，
 * 不谎报不支持。改模型 / 改能力覆盖由该管线自动失效重取，警告的增减不依赖展开面板。
 */
export function EndFrameRow({
  projectName,
  lastFrame,
  capabilitiesLoading,
  segmentId,
  scriptFile,
  contentMode,
  aspectRatio,
  endFramePath,
  readOnly = false,
  onSubmittingChange,
  videoUploadBusy = false,
  shotSaving = false,
}: EndFrameRowProps) {
  const { t } = useTranslation("dashboard");
  const itemLabel = useItemPositionLabel(segmentId);
  const panelId = useId();
  const [expanded, setExpanded] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const viewOnly = useDemoWorkbench() || readOnly;

  const standaloneCapabilities = useModelCapabilities({ projectName, enabled: lastFrame === undefined });
  const effectiveLastFrame = lastFrame === undefined ? standaloneCapabilities.lastFrame : lastFrame;
  const capsLoading = capabilitiesLoading ?? standaloneCapabilities.loading;

  // When capability is not found (loading / failed), do not falsely claim no support: only an explicit false gates.
  // 未查到能力（加载中 / 失败）时不谎报不支持：仅明确的 false 才门控。
  const unsupported = effectiveLastFrame === false;

  const videoBusyIds = useActiveResourceIds("video", projectName);
  // Occupancy does not distinguish source (task queue running / video card manual upload in flight): both write the same project.json,
  // and concurrent writes must both be blocked. Lack of capability support is not included: it disables no control, only shows a warning.
  // 占用不区分来源（任务队列在跑 / 视频卡手动上传在途）：二者都在写同一份 project.json，
  // 并发写入都要拦。能力不支持不在此列——它不禁用任何控件，只出警告。
  const videoBusy = videoBusyIds.has(segmentId) || videoUploadBusy;
  const fp = useProjectsStore((s) => (endFramePath ? s.getAssetFingerprint(endFramePath) : null));

  // Sibling controls in sync: the submit entries of replace / clear / picker all read this one value.
  // It includes only the occupancy dimension; the capability dimension (unsupported, and "not yet found") never gates: since even unsupported does not
  // block, waiting for a query result has even less reason to; otherwise after changing the model the capability pipeline would briefly gray out the write controls again.
  // 兄弟控件同步：更换 / 清除 / 选图器的提交入口共读这一个值。
  // 只含占用维度——能力维度（不支持、以及「尚未查到」）一律不参与门控：既然不支持都不
  // 拦，等待查询结果更没有可拦的理由，否则换模型后又会凭能力管线短暂灰掉写入控件。
  const controlsDisabled = videoBusy || shotSaving || submitting || viewOnly;

  // Hover reason for disabled controls. / 灰化控件的 hover 原因。
  const disabledHint = viewOnly
    ? undefined
    : videoBusy
      ? t("end_frame_busy_hint")
      : shotSaving
        ? t("common:save_status_saving")
        : undefined;

  // Warn only when an end frame is set + the model explicitly does not support it: a shot without an end frame has nothing to be rejected and should not be bothered.
  // 已设尾帧 + 模型明确不支持才告警：未设尾帧的分镜没有会被拒绝的东西，不该打扰。
  const showUnsupportedNotice = unsupported && !!endFramePath;

  /**
   * Recheck the latest occupancy at submit time: after the panel / picker opens this shot may have been enqueued, and checking only at open time would leave
   * a race window. If it hits, refuse and give visible feedback.
   *
   * 提交时刻复核最新占用态：面板 / 选图器打开后本分镜可能已被入队，只查开窗时刻会留
   * 一个竞态窗口。命中则拒绝并给出可见反馈。
   */
  const rejectIfDisabled = (): boolean => {
    if (shotSaving) {
      useAppStore.getState().pushToast(t("common:save_status_saving"), "info");
      return true;
    }
    if (videoUploadBusy) {
      useAppStore.getState().pushToast(t("end_frame_busy_hint"), "info");
      return true;
    }
    if (!isResourceBusy("video", projectName, segmentId)) return false;
    useAppStore.getState().pushToast(t("end_frame_busy_hint"), "info");
    return true;
  };

  const updateSubmitting = (value: boolean) => {
    setSubmitting(value);
    onSubmittingChange?.(value);
  };

  // Setting and clearing the end frame are instant actions; no toast on success / 设置与清除尾帧是即时动作，成功不弹提示
  const runWrite = async (action: () => Promise<unknown>) => {
    if (rejectIfDisabled()) return;
    updateSubmitting(true);
    try {
      await action();
    } catch (err) {
      useAppStore
        .getState()
        .pushToast(t("end_frame_action_failed", { message: errMsg(err) }), "error");
      return;
    } finally {
      updateSubmitting(false);
    }
    setPickerOpen(false);
    // The snapshot path is fixed and image replacement overwrites in place, so project data must be refetched for the new asset fingerprint to cache-bust.
    // refreshProject swallows request errors internally and expresses the result via its return value (never rejects): the write already succeeded,
    // so a refresh failure must be reported separately and not misreported as an end frame write failure; a refresh cancelled by a project switch is not an error,
    // skip silently, otherwise switching projects right after setting an end frame would misreport a refresh failure.
    // 快照路径固定、换图原地覆盖，须重取项目数据拿新的资产指纹才能 cache-bust。
    // refreshProject 内部吞掉请求错误、以返回值表达结果（从不 reject）：写入已经成功，
    // 刷新失败要单独提示，不能把它误报成尾帧写入失败；刷新被项目切换取消则不代表出错，
    // 静默跳过，否则设置尾帧后立刻切项目会误报一条刷新失败。
    const refreshResult = await useProjectsStore.getState().refreshProject(projectName);
    if (refreshResult === "failed") {
      useAppStore.getState().pushToast(t("end_frame_refresh_failed"), "error");
    }
  };

  const handlePickProjectImage = (sourcePath: string) =>
    void runWrite(() => API.selectEndFrame(projectName, segmentId, scriptFile, sourcePath));

  const handlePickUpload = (file: File) =>
    void runWrite(() => API.uploadEndFrame(projectName, segmentId, scriptFile, file));

  const handleClear = () =>
    void runWrite(() => API.clearEndFrame(projectName, segmentId, scriptFile));

  // Both the summary row and the expanded panel only show small images, so take the 160-wide thumbnail / 摘要行与展开面板里都只是小图，取 160 宽的缩略图
  const previewUrl = endFramePath ? API.getFileUrl(projectName, endFramePath, fp, { width: 160 }) : null;
  // YouReel (owner 2026-11-24): an end frame of another ratio: uncropped, red warning beside it
  const endFrameCheck = useAspectCheck(aspectRatio, previewUrl);

  // The summary only says whether the end frame itself is set: lack of capability support is carried by the warning bar below; mixing it into the summary would cover "Set",
  // leaving users unable to see they set an end frame that needs clearing.
  // 摘要只说尾帧本身设没设：能力不支持由下方警告条承载，混进摘要会盖掉「已设置」，
  // 让用户看不出自己设过一张待清除的尾帧。
  const summary = capsLoading
    ? t("end_frame_capability_checking")
    : endFramePath
      ? t("end_frame_summary_set")
      : t("end_frame_summary_unset");

  return (
    <div className="mb-2.5 rounded-lg border border-border bg-muted/30">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        aria-controls={panelId}
        className="group/end-frame focus-ring flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left"
      >
        <ChevronRight
          aria-hidden
          className="size-3.5 text-muted-foreground transition-transform group-aria-expanded/end-frame:rotate-90"
        />
        <span className="text-xs font-medium text-subtle-foreground">{t("end_frame_title")}</span>
        <span className="flex-1" />
        {previewUrl && (
          <img
            src={previewUrl}
            alt=""
            aria-hidden
            decoding="async"
            onLoad={endFrameCheck.onLoad}
            className={cn(
              "h-4 w-2.5 rounded-xs border object-cover",
              endFrameCheck.label ? "border-destructive" : "border-primary/25",
            )}
          />
        )}
        <span
          // The summary changes asynchronously with the capability query (checking -> set / not set), and screen readers need to keep up
          // 摘要随能力查询异步变化（检查中 → 已设置 / 未设置），朗读器需要跟上
          aria-live="polite"
          className={cn("text-xs", endFramePath ? "text-primary" : "text-muted-foreground")}
        >
          {summary}
        </span>
      </button>

      {/* Persistent warning: visible even when collapsed, so "switched to an unsupported model after setting an end frame" is exposed before enqueueing. / 常驻警告：收起状态也可见，让「已设尾帧后切到不支持的模型」在入队前就暴露。 */}
      {showUnsupportedNotice && (
        <InlineWarning
          className="px-3 pb-2"
          message={t("end_frame_unsupported_notice")}
          action={
            viewOnly
              ? undefined
              : {
                  // When expanded, the panel has another "Clear", so both buttons are on screen: use the full name here,
                  // otherwise screen readers read two buttons with the same name and cannot tell them apart.
                  // 展开时面板内另有一个「清除」，两个按钮同屏：这里用全称，
                  // 否则屏幕阅读器读到两个同名按钮无从区分。
                  label: t("end_frame_clear_end_frame"),
                  onClick: handleClear,
                  disabled: controlsDisabled,
                  title: disabledHint,
                }
          }
        />
      )}

      {expanded && (
        <div id={panelId} className="flex items-start gap-3 border-t border-border/50 px-3 pt-2.5 pb-3">
          <div
            className={cn(
              "w-16 shrink-0 overflow-hidden rounded-sm border",
              previewUrl ? "border-primary/25" : "border-dashed border-input bg-muted/50",
            )}
          >
            <AspectFrame ratio={aspectRatio}>
              {previewUrl ? (
                <img
                  src={previewUrl}
                  alt={t("end_frame_preview_alt", { id: itemLabel })}
                  onLoad={endFrameCheck.onLoad}
                  className={cn("size-full", endFrameCheck.label ? "object-contain" : "object-cover")}
                  decoding="async"
                />
              ) : (
                <div className="grid size-full place-items-center text-xs text-muted-foreground">
                  {t("end_frame_summary_unset")}
                </div>
              )}
            </AspectFrame>
          </div>
          <div className="flex flex-1 flex-col gap-2">
            <AspectMismatchNote label={endFrameCheck.label} />
            <p className="text-xs leading-relaxed text-muted-foreground">{t("end_frame_description")}</p>
            {/*
             * The expanded panel explains the recovery path (change model / adjust capability overrides), complementing the warning bar's "consequence + clear";
             * it is shown even without an end frame set, so users know before setting one that it would be useless with this model.
             */}
            {/* 展开面板讲恢复路径（改模型 / 调能力覆盖），与警告条的「后果 + 清除」互补；
                未设尾帧时也给，让用户在动手设之前就知道这个模型设了也白设。 */}
            {unsupported && (
              <p className="text-xs leading-relaxed text-muted-foreground">{t("end_frame_unsupported_hint")}</p>
            )}
            {!viewOnly && (
              <div className="flex items-center gap-1.5">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    if (rejectIfDisabled()) return;
                    setPickerOpen(true);
                  }}
                  disabled={controlsDisabled}
                  title={disabledHint}
                >
                  {endFramePath ? t("end_frame_replace") : t("end_frame_choose")}
                </Button>
                {endFramePath && (
                  <Button variant="ghost" size="sm" onClick={handleClear} disabled={controlsDisabled} title={disabledHint}>
                    {t("end_frame_clear")}
                  </Button>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {pickerOpen && (
        <EndFramePicker
          projectName={projectName}
          scriptFile={scriptFile}
          contentMode={contentMode}
          aspectRatio={aspectRatio}
          submitting={submitting}
          disabled={videoBusy}
          onClose={() => setPickerOpen(false)}
          onPickProjectImage={handlePickProjectImage}
          onPickUpload={handlePickUpload}
        />
      )}
    </div>
  );
}
