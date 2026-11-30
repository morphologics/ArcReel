import { hasEpisodeDraft } from "@/utils/episode-display";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useParams, useSearchParams } from "wouter";

import { useConfirmLeave } from "@/components/shared/edit-unit/LeaveGuard";
import { RetainedEditUnit } from "@/components/shared/edit-unit/RetainedEditUnit";
import { openUnitPreview } from "@/actions/open-unit-preview";
import { EPISODE_SHOT_PARAM, EPISODE_VIEW_EDIT, EPISODE_VIEW_PARAM } from "@/app-routes";
import { EditTimelineEmptyState } from "@/components/canvas/edit-render/EditTimelineEmptyState";
import { createScriptEditTimeline } from "@/components/canvas/edit-render/create-script-timeline";
import { useAppStore } from "@/stores/app-store";
import { errMsg } from "@/utils/async";
import { EpisodeRenderShortcut } from "@/components/canvas/edit-render/EpisodeRenderShortcut";
import { RenderButton } from "@/components/canvas/edit-render/RenderButton";
import { EpisodeSourceReview } from "@/components/canvas/EpisodeSourceReview";
import { AdScriptHost } from "@/components/canvas/shared/AdScriptDialog";
import { PromptAuthoringHost } from "@/components/canvas/shared/PromptAuthoringDialog";
import { ScriptPlanHost } from "@/components/canvas/shared/ScriptPlanDialog";
import { TextTaskFailureNote } from "@/components/canvas/shared/TextTaskFailureNote";
import { LazyBoundary } from "@/components/shared/LazyBoundary";
import { WorkflowPanel } from "@/components/workflow/WorkflowPanel";
import { DemoEpisodePlaceholder } from "@/onboarding/DemoEpisodePlaceholder";
import { useEpisodeSurfaceRequest } from "@/stores/episode-surface-store";
import { usePromptAuthoringStore } from "@/stores/prompt-authoring-store";
import type { ProjectData } from "@/types";
import type { EpisodeScript } from "@/types/script";
import { LINK_TIME_PARAM, LINK_UNIT_PARAM, parseSeconds } from "@/utils/app-link";
import { gridStoryboardEnabled, normalizeRoute, type GenerationRoute } from "@/utils/generation-mode";
import { lazyNamed } from "@/utils/lazy-component";
import { previewAspect } from "@/utils/preview-aspect";

import {
  episodeViewTabId,
  episodeViewTabs,
  resolveEpisodeView,
  showsEpisodeSource,
  withEpisodeView,
  type CanvasView,
  type EpisodeView,
  type EpisodeViewFacts,
} from "./episode-view";
import { EpisodeHead } from "./EpisodeHead";
import { EpisodeHeaderActions, EpisodeHeaderSlotProvider } from "./EpisodeHeaderActions";
import { EpisodePageHeader } from "./EpisodePageHeader";
import { EpisodeSourceViewer } from "./EpisodeSourceViewer";
import { openEpisodeInOpenReel } from "@/components/canvas/edit/open-in-openreel";
import { useDefaultEditor } from "@/preferences/user-options";
import { EpisodeSwitcher } from "./EpisodeSwitcher";
import { useEditFocusStore } from "@/stores/edit-focus-store";
import { EpisodeViewFactsProvider } from "./EpisodeViewScope";
import { StorySettingView } from "./StorySettingView";

const EditTimelineView = lazyNamed(() => import("@/components/canvas/edit/EditTimelineView"), "EditTimelineView");

export interface EpisodeViewChangeOptions {
  replace?: boolean;
}

export interface EpisodeCanvasContext {
  view: CanvasView;
  onViewChange: (view: EpisodeView, options?: EpisodeViewChangeOptions) => void;
}

function useEpisodeSearchParams(
  projectName: string,
  episode: number,
  route: GenerationRoute,
  hasEpisode: boolean,
  hasScript: boolean,
) {
  const search = useSearchParams();
  const [searchParams, setSearchParams] = search;
  const { projectName: routeProject, episodeId: routeEpisode } = useParams<{ projectName?: string; episodeId?: string }>();
  const linkForOtherEpisode =
    (routeProject !== undefined && routeProject !== projectName) ||
    (routeEpisode !== undefined && parseInt(routeEpisode, 10) !== episode);
  const consumedUnitLink = useRef<URLSearchParams | null>(null);

  useEffect(() => {
    if (!hasEpisode || !hasScript || linkForOtherEpisode || consumedUnitLink.current === searchParams) return;
    const unitId = searchParams.get(LINK_UNIT_PARAM);
    if (!unitId || searchParams.get(EPISODE_VIEW_PARAM) === EPISODE_VIEW_EDIT) return;

    consumedUnitLink.current = searchParams;
    openUnitPreview(route, unitId, parseSeconds(searchParams.get(LINK_TIME_PARAM)));
    setSearchParams((params) => {
      const remaining = new URLSearchParams(params);
      remaining.delete(LINK_UNIT_PARAM);
      remaining.delete(LINK_TIME_PARAM);
      return remaining;
    }, { replace: true });
  }, [hasEpisode, hasScript, linkForOtherEpisode, route, searchParams, setSearchParams]);
  return search;
}

function EpisodePageContent({
  projectName,
  episode,
  projectData,
  script,
  demo,
  onSaveTitle,
  onViewUnit,
  onRegenerate,
  renderCanvas,
}: {
  projectName: string;
  episode: number;
  projectData: ProjectData | null;
  script: EpisodeScript | null;
  scriptLoading?: boolean;
  demo: boolean;
  onSaveTitle: (title: string) => Promise<void>;
  onViewUnit: (unitId: string) => void;
  onRegenerate?: (stepId: string, unitIds: string[]) => void;
  renderCanvas: (context: EpisodeCanvasContext) => ReactNode;
}) {
  const { t } = useTranslation("dashboard");
  const [actionsSlot, setActionsSlot] = useState<HTMLDivElement | null>(null);

  const meta = projectData?.episodes?.find((entry) => entry.episode === episode);
  // the Edit view prefetches these episodes' streams (list order = play order): the next one first, then the previous
  const episodeOrder = projectData?.episodes;
  const neighbourEpisodes = useMemo(() => {
    const order = episodeOrder ?? [];
    const at = order.findIndex((entry) => entry.episode === episode);
    if (at < 0) return [];
    return [order[at + 1], order[at - 1]].flatMap((entry) => (entry ? [entry.episode] : []));
  }, [episodeOrder, episode]);
  const isAd = projectData?.content_mode === "ad";
  const route = normalizeRoute(projectData?.generation_mode);
  const hasScript = Boolean(script);
  const [searchParams, setSearchParams] = useEpisodeSearchParams(projectName, episode, route, Boolean(meta), hasScript);
  const hasDraft = hasEpisodeDraft(meta);
  const grid = gridStoryboardEnabled(projectData);
  const sourceReview = showsEpisodeSource(projectData, episode, script, demo);
  const facts = useMemo<EpisodeViewFacts>(
    () => ({ isAd, route, grid, hasScript, hasDraft, sourceReview, demo }),
    [isAd, route, grid, hasScript, hasDraft, sourceReview, demo],
  );
  const tabs = useMemo(() => episodeViewTabs(facts), [facts]);
  const view = resolveEpisodeView(searchParams.get(EPISODE_VIEW_PARAM), facts);
  // Edit view focus mode (useEditFocusStore): ends when leaving the Edit view or this page
  const focusOn = useEditFocusStore((s) => s.on);
  const enterFocus = useEditFocusStore((s) => s.enter);
  const exitFocus = useEditFocusStore((s) => s.exit);
  useEffect(() => {
    if (view !== "edit") exitFocus();
  }, [view, exitFocus]);
  useEffect(() => () => exitFocus(), [exitFocus]);

  // A link to a shot (`?shot=E9S19`, e.g. from the editor): show it in the shot view, then drop the parameter
  const linkedShot = searchParams.get(EPISODE_SHOT_PARAM);
  useEffect(() => {
    if (!linkedShot || !hasScript) return;
    onViewUnit(linkedShot);
    setSearchParams((params) => {
      const next = new URLSearchParams(params);
      next.delete(EPISODE_SHOT_PARAM);
      return next;
    }, { replace: true });
  }, [linkedShot, hasScript, onViewUnit, setSearchParams]);

  // With the YouReel Editor as the default editor (Settings → Options), the Edit tab opens the episode in its own tab
  const { editor: defaultEditor, ready: defaultEditorReady } = useDefaultEditor();
  const changeView = useCallback(
    (next: EpisodeView, options?: EpisodeViewChangeOptions) => {
      if (next === view || !tabs.some((tab) => tab.view === next && !tab.disabled)) return;
      setSearchParams((params) => withEpisodeView(params, next, facts), { replace: options?.replace });
    },
    [view, tabs, facts, setSearchParams],
  );
  // The Edit tab itself (not links that open the Edit view for a purpose, e.g. "Show issues")
  const selectTab = useCallback(
    (next: EpisodeView, options?: EpisodeViewChangeOptions) => {
      if (next === "edit" && defaultEditorReady && defaultEditor === "openreel") {
        // YouReel: without a timeline one is made first; when none can be, the built-in Edit view says why
        openEpisodeInOpenReel(projectName, episode, {
          createTimeline: async () => (await createScriptEditTimeline(projectName, episode, t)).created.timeline.id,
          onError: (error, creating) =>
            useAppStore
              .getState()
              .pushToast(t(creating ? "edit_timeline_create_failed" : "openreel_open_failed", { message: errMsg(error) }), "error"),
          onNoTimeline: () => changeView("edit", options),
        });
        return;
      }
      changeView(next, options);
    },
    [changeView, defaultEditor, defaultEditorReady, projectName, episode, t],
  );

  const confirmLeave = useConfirmLeave();
  const viewUnit = useCallback(
    (unitId: string) => {
      if (view === "board") {
        onViewUnit(unitId);
        return;
      }
      confirmLeave(() => {
        changeView("board", { replace: true });
        onViewUnit(unitId);
      });
    },
    [view, changeView, onViewUnit, confirmLeave],
  );

  useEpisodeSurfaceRequest(projectName, episode, "script_plan", () => changeView("plan"));

  const openAuthorPrompts = useCallback(
    () => usePromptAuthoringStore.getState().open({ projectName, episode, scope: "pending" }),
    [projectName, episode],
  );

  const ttsNarration = projectData?.narration_delivery === "use_tts";
  // prefix of the final cut's download name: project title and episode (RenderDialog adds timeline, version, time)
  const renderFileStem = `${projectData?.title || projectName} - E${episode}`;
  let body: ReactNode;
  if (view === "edit") {
    body = (
      <LazyBoundary variant="pane">
        <EditTimelineView
          key={`${projectName}::${episode}`}
          projectName={projectName}
          episode={episode}
          script={script}
          aspect={previewAspect(projectData)}
          ttsNarration={ttsNarration}
          onViewUnit={viewUnit}
          neighbourEpisodes={neighbourEpisodes}
          renderActions={({ timelineId, timelineName, issues, showIssues }) =>
            issues === null ? null : (
              <EpisodeHeaderActions>
                <RenderButton
                  projectName={projectName}
                  timelineId={timelineId}
                  timelineName={timelineName}
                  issues={issues}
                  narrationAvailable={ttsNarration}
                  onShowIssues={showIssues}
                  fileStem={renderFileStem}
                />
              </EpisodeHeaderActions>
            )
          }
          renderEmptyState={({ reload }) => (
            <EditTimelineEmptyState projectName={projectName} episode={episode} onCreated={reload} />
          )}
        />
      </LazyBoundary>
    );
  } else if (view === "setting") {
    body = (
      <EpisodeViewFactsProvider value={facts}>
        <StorySettingView projectName={projectName} overview={projectData?.overview} readOnly={demo} />
      </EpisodeViewFactsProvider>
    );
  } else if (demo && !script) {
    body = <DemoEpisodePlaceholder />;
  } else if (sourceReview) {
    body = <EpisodeViewFactsProvider value={facts}><EpisodeSourceReview projectName={projectName} episode={episode} episodes={projectData?.episodes ?? []} /></EpisodeViewFactsProvider>;
  } else {
    body = <EpisodeViewFactsProvider value={facts}>{renderCanvas({ view, onViewChange: changeView })}</EpisodeViewFactsProvider>;
  }

  return (
    <EpisodeHeaderSlotProvider value={actionsSlot}>
      <div className="flex min-h-0 flex-1 flex-col">
        <EpisodePageHeader
          head={
            <EpisodeHead
              key={`${projectName}::${episode}`}
              projectName={projectName}
              episode={episode}
              meta={meta}
              route={route}
              canEditTitle={Boolean(meta) && !demo}
              onSaveTitle={onSaveTitle}
              canDelete={!isAd && !demo}
            />
          }
          sourceEntry={
            <EpisodeSourceViewer
              key={`source::${projectName}::${episode}`}
              projectName={projectName}
              episode={episode}
              projectData={projectData}
              script={script}
              demo={demo}
            />
          }
          progress={
            demo ? null : (
              <WorkflowPanel
                projectName={projectName}
                episode={episode}
                onViewUnit={viewUnit}
                onRegenerate={onRegenerate}
                onAuthorPrompts={script ? openAuthorPrompts : undefined}
              />
            )
          }
          tabs={tabs}
          view={view}
          onViewChange={selectTab}
          boardLabel={t(route === "reference_video" ? "episode_view_units" : "episode_view_board")}
          onActionsSlot={setActionsSlot}
          // the Edit view needs the height for its player
          compact={view === "edit"}
          editLaunches={defaultEditorReady && defaultEditor === "openreel"}
          focus={
            view === "edit"
              ? {
                  on: focusOn,
                  onEnter: enterFocus,
                  onExit: exitFocus,
                  switcher: (
                    <EpisodeSwitcher projectName={projectName} episodes={projectData?.episodes ?? []} current={episode} />
                  ),
                }
              : null
          }
        />
        {/* Render shortcut on the views other than Edit (the Edit view places its own via EditTimelineView) */}
        {!demo && view !== "edit" && (
          <EpisodeHeaderActions>
            <EpisodeRenderShortcut
              projectName={projectName}
              episode={episode}
              narrationAvailable={ttsNarration}
              fileStem={renderFileStem}
              onShowIssues={() => changeView("edit")}
            />
          </EpisodeHeaderActions>
        )}
        {!demo && (
          <>
            <TextTaskFailureNote projectName={projectName} episode={episode} isAd={isAd} hasScript={hasScript} />
            <ScriptPlanHost
              projectName={projectName}
              episode={episode}
              savedInstructions={meta?.script_plan_instructions}
            />
            {isAd && <AdScriptHost projectName={projectName} episode={episode} />}
            <PromptAuthoringHost
              projectName={projectName}
              episode={episode}
              script={script}
              savedInstructions={meta?.prompt_authoring_instructions}
            />
          </>
        )}
        <div role="tabpanel" aria-labelledby={episodeViewTabId(view)} className="flex min-h-0 flex-1 flex-col">
          {body}
        </div>
      </div>
    </EpisodeHeaderSlotProvider>
  );
}

export function EpisodePage(props: Parameters<typeof EpisodePageContent>[0]) {
  const { t } = useTranslation("dashboard");
  const meta = props.projectData?.episodes?.find((entry) => entry.episode === props.episode);
  const source = showsEpisodeSource(props.projectData, props.episode, props.script, props.demo);
  const identity = `${props.projectName}:${props.episode}:${!meta ? "missing" : source ? "source" : props.scriptLoading ? "loading" : props.script ? meta.script_file : "draft"}`;
  const message = !meta ? "episode_externally_removed" : props.script || hasEpisodeDraft(meta) ? "episode_source_replaced" : "episode_script_removed";
  return (
    <RetainedEditUnit identity={identity} value={props} message={t(message)}>
      {(shown) => shown.scriptLoading ? (
        <div className="flex h-full items-center justify-center text-muted-foreground">
          {t("loading_placeholder")}
        </div>
      ) : <EpisodePageContent {...shown} />}
    </RetainedEditUnit>
  );
}
