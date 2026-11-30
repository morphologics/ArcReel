import { useId, type ReactNode } from "react";
import { ArrowUpRight, Focus, Minimize } from "lucide-react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

import { episodeViewTabId, type EpisodeView, type EpisodeViewTab } from "./episode-view";

function DisabledViewTab({ view, label }: { view: EpisodeView; label: string }) {
  const { t } = useTranslation("dashboard");
  const hintId = useId();
  return (
    <Tooltip>
      <TooltipTrigger render={<span className="flex h-full" />}>
        <TabsTrigger value={view} id={episodeViewTabId(view)} disabled aria-describedby={hintId}>
          {label}
        </TabsTrigger>
        <span id={hintId} className="sr-only">
          {t("episode_view_needs_script")}
        </span>
      </TooltipTrigger>
      <TooltipContent>{t("episode_view_needs_script")}</TooltipContent>
    </Tooltip>
  );
}

/**
 * `compact`: one 44px row (head, view tabs, action slot, progress) for views that need the height for
 * their own content, such as the Edit view's player.
 */
export function EpisodePageHeader({
  head,
  sourceEntry,
  progress,
  tabs,
  view,
  onViewChange,
  boardLabel,
  onActionsSlot,
  compact = false,
  focus = null,
  editLaunches = false,
}: {
  head: ReactNode;
  sourceEntry: ReactNode;
  progress: ReactNode;
  tabs: EpisodeViewTab[];
  view: EpisodeView;
  onViewChange: (view: EpisodeView) => void;
  boardLabel: string;
  onActionsSlot: (node: HTMLDivElement | null) => void;
  /** One row instead of two (see above). */
  compact?: boolean;
  /**
   * Edit view focus mode (compact only): a Focus button right of the tabs; while `on`, the row holds only the episode
   * switcher and "Exit focus" (head, tabs, actions and progress hidden).
   */
  focus?: { on: boolean; onEnter: () => void; onExit: () => void; switcher: ReactNode } | null;
  /**
   * YouReel: the Edit tab opens the episode in the editor's own browser tab (the YouReel Editor is the default editor),
   * so it is a launcher, not a view of this page: it carries an "opens elsewhere" arrow. With the built-in editor it
   * stays a tab.
   */
  editLaunches?: boolean;
}) {
  const { t } = useTranslation("dashboard");
  const label: Record<EpisodeView, string> = {
    setting: t("episode_view_setting"),
    plan: t("episode_view_plan"),
    grid: t("episode_view_grid"),
    board: boardLabel,
    edit: t("episode_view_edit"),
  };
  const viewTabs = (
    <Tabs value={view} onValueChange={(next: EpisodeView) => onViewChange(next)} className="shrink-0">
      <TabsList aria-label={t("episode_view_aria")}>
        {tabs.map((tab) =>
          tab.disabled ? (
            <DisabledViewTab key={tab.view} view={tab.view} label={label[tab.view]} />
          ) : (
            <TabsTrigger key={tab.view} value={tab.view} id={episodeViewTabId(tab.view)}>
              {label[tab.view]}
              {tab.view === "edit" && editLaunches && <ArrowUpRight aria-hidden data-icon="inline-end" />}
            </TabsTrigger>
          ),
        )}
      </TabsList>
    </Tabs>
  );
  // Edit view: right of the tabs, the button into focus mode (the Edit view alone, full screen, no app chrome)
  const focusButton = focus && (
    <Tooltip>
      <TooltipTrigger
        render={<Button variant="ghost" size="icon-sm" aria-label={t("edit_focus")} onClick={focus.onEnter} />}
      >
        <Focus aria-hidden />
      </TooltipTrigger>
      <TooltipContent side="bottom">{t("edit_focus_hint")}</TooltipContent>
    </Tooltip>
  );
  if (compact) {
    return (
      <header className="shrink-0 border-b border-border">
        <div className="flex h-11 items-center gap-3 px-3">
          {focus?.on ? (
            <>
              {focus.switcher}
              <span className="flex-1" />
            </>
          ) : (
            <>
              {head}
              {viewTabs}
              {focusButton}
            </>
          )}
          {/* the actions slot stays mounted (the Edit view portals its Render button into it), hidden in focus mode */}
          <div
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- keyboard focus lets an overflowing action row scroll when every button is disabled
            tabIndex={0}
            className={cn("focus-ring relative flex min-w-0 shrink overflow-x-auto scroll-fade-x", focus?.on && "hidden")}
          >
            <div ref={onActionsSlot} className="ml-auto flex shrink-0 items-center gap-1.5" />
          </div>
          {focus?.on ? (
            <Button variant="ghost" size="sm" onClick={focus.onExit}>
              <Minimize aria-hidden data-icon="inline-start" />
              {t("edit_focus_exit")}
            </Button>
          ) : (
            progress
          )}
        </div>
      </header>
    );
  }
  return (
    <header className="shrink-0 border-b border-border">
      <div className="flex h-11 items-center gap-3 px-4">
        {head}
        {sourceEntry}
        {progress}
      </div>
      <div className="flex h-10 items-center gap-3 px-4">
        {viewTabs}
        <div
          // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- 操作栏按钮全部置灰时，超宽进度提示仍需键盘聚焦以横向滚动
          tabIndex={0}
          className="focus-ring relative flex min-w-0 flex-1 overflow-x-auto scroll-fade-x"
        >
          <div ref={onActionsSlot} className="ml-auto flex shrink-0 items-center gap-1.5" />
        </div>
      </div>
    </header>
  );
}
