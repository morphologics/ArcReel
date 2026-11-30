import type { CSSProperties, MouseEvent, ReactNode, RefObject } from "react";
import { ContextMenu } from "@base-ui/react/context-menu";
import { cn } from "cn";
import { AlertTriangle, Captions, Loader2, Pause, Play } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { DropdownMenuContent } from "@/components/ui/dropdown-menu";
import { useEditFocusStore } from "@/stores/edit-focus-store";
import { Toggle } from "@/components/ui/toggle";
import type { EditClip } from "@/types/edit-timeline";
import { aspectCss, aspectNum, type PreviewAspect } from "@/utils/preview-aspect";

import { transitionOpacity, type PlaybackPlan } from "./playback-schedule";
import { unitPositionLabel } from "./timeline-view";
import { subtitleAt, subtitleLayout, type PlacedSubtitle } from "./preview-tracks";
import { formatClock } from "./timeline-view";
import { SpeedPopover } from "./SpeedControl";
import type { TimelinePlayback } from "./useTimelinePlayback";

/** Menu items built when the menu opens: they act on the clip on screen at that moment. */
function LazyItems({ render }: { render: () => ReactNode }) {
  return <>{render()}</>;
}

interface EditTimelinePlayerProps {
  plan: PlaybackPlan;
  playback: TimelinePlayback;
  aspect: PreviewAspect;
  current: EditClip | undefined;
  positions: ReadonlyMap<string, number>;
  trimIgnored: boolean;
  subtitles: readonly PlacedSubtitle[];
  showSubtitles: boolean;
  onToggleSubtitles: () => void;
  /** Right-click on the picture: menu items for the clip on screen (built when the menu opens); none = no menu. */
  clipMenu?: () => ReactNode;
}

/**
 * The play controls sit over the bottom of the picture (shown while paused, on hover and on keyboard focus)
 * instead of in a row below it, so the picture gets that height too.
 */
export function EditTimelinePlayer({
  plan,
  playback,
  aspect,
  current,
  positions,
  trimIgnored,
  subtitles,
  showSubtitles,
  onToggleSubtitles,
  clipMenu,
}: EditTimelinePlayerProps) {
  const { t } = useTranslation("dashboard");
  const segment = plan.segments[playback.index];
  const showVideo = Boolean(segment?.hasVideo);
  const opacity = segment ? transitionOpacity(segment, playback.t) : 1;
  const hasTransitions = plan.segments.some((item) => item.fadeOut > 0);
  const subtitle = showSubtitles ? subtitleAt(subtitles, playback.t) : null;
  const layout = subtitleLayout(aspect);

  const toggleFocusFromPicture = (event: MouseEvent) => {
    // double-clicks on the player's own controls (Play, speed, subtitles) are theirs
    if ((event.target as Element).closest("button, input, [role=slider], [role=radiogroup], a")) return;
    const focus = useEditFocusStore.getState();
    if (focus.on) focus.exit();
    else focus.enter();
  };

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      <div className="flex min-h-0 flex-1 gap-2">
      <div className="@container-size relative flex min-h-0 min-w-0 flex-1 items-center justify-center">
        <ContextMenu.Root disabled={!clipMenu}>
        <ContextMenu.Trigger
          render={
            <div
                role="region"
                aria-label={t("edit_view_player_aria")}
                // double-click on the picture: into focus mode, or back out (like Esc); the Focus button beside the
                // view tabs is the keyboard way
                onDoubleClick={toggleFocusFromPicture}
                className={cn(
                  // YouReel (2026-11-24): the frame takes the project's real ratio (was 9:16 or 16:9)
                  "group/player @container-size relative aspect-(--ar) w-[min(100cqw,calc(100cqh*var(--ar-n)))] overflow-hidden rounded-lg bg-black",
                )}
                style={{ "--ar": aspectCss(aspect), "--ar-n": aspectNum(aspect) } as CSSProperties}
            />
          }
        >
          {playback.videoRefs.map((ref, slot) => {
            const visible = showVideo && !playback.streamActive && playback.visibleSlot === slot;
            return (
              // react-doctor-disable-next-line react-doctor/media-has-caption -- 字幕由剪辑时间线的字幕轨叠加显示，不走 <track>
              <video // eslint-disable-line jsx-a11y/media-has-caption -- 字幕由字幕轨叠加显示
                key={slot}
                ref={ref}
                playsInline
                // Before the first play only metadata and the frame at the playhead load; once playing, the whole clip buffers
                // for seamless switches. A click on the timeline (primed) also buffers the clip there, so Play does not wait
                preload={playback.started || playback.primed ? "auto" : "metadata"}
                data-testid={`edit-player-video-${slot}`}
                className="absolute inset-0 size-full object-contain opacity-(--stage-opacity)"
                style={{ "--stage-opacity": visible ? opacity : 0 } as CSSProperties}
              />
            );
          })}
          {/* gapless mode: the timeline's prepared stream in one element (fades and holds are in the picture) */}
          <StreamVideo element={playback.streamElement} active={playback.streamActive} />
          {segment && !segment.hasVideo && !playback.streamActive && (
            <div
              className="absolute inset-0 flex items-center justify-center text-sm text-muted-foreground opacity-(--stage-opacity)"
              style={{ "--stage-opacity": opacity } as CSSProperties}
            >
              {t("edit_view_stage_video_missing")}
            </div>
          )}
          {subtitle && (
            <p
              data-testid="edit-player-subtitle"
              className="pointer-events-none absolute top-(--subtitle-top) left-1/2 m-0 w-(--subtitle-width) -translate-x-1/2 -translate-y-1/2 text-center burned-subtitle"
              style={
                {
                  "--subtitle-top": `${layout.centerFromTopPercent}%`,
                  "--subtitle-width": `${layout.maxWidthPercent}%`,
                  "--subtitle-size": `${layout.fontSizePercentOfShortSide}cqmin`,
                } as CSSProperties
              }
            >
              {subtitle.text}
            </p>
          )}
          {current && (
            <div className="pointer-events-none absolute inset-x-2.5 top-2.5 flex flex-wrap gap-1.5 text-xs">
              <span className="max-w-full truncate rounded-sm bg-black/60 px-1.5 py-0.5 text-white tabular-nums">
                {current.id} · {unitPositionLabel(positions, current.unit_id, t)}
              </span>
              {trimIgnored && (
                <span className="inline-flex max-w-full items-center gap-1 rounded-sm bg-warn px-1.5 py-0.5 text-black">
                  <AlertTriangle aria-hidden className="size-3 shrink-0" />
                  <span className="truncate">{t("edit_view_stage_trim_ignored")}</span>
                </span>
              )}
            </div>
          )}
          <div
            data-testid="edit-player-controls"
            className={cn(
              "absolute inset-x-0 bottom-0 flex items-center gap-3 bg-linear-to-t from-black/75 to-transparent px-3 pt-6 pb-2 transition-opacity duration-fast",
              playback.playing &&
                "opacity-0 group-hover/player:opacity-100 group-focus-within/player:opacity-100",
            )}
          >
            <Button
              size="icon-sm"
              onClick={playback.toggle}
              disabled={plan.segments.length === 0}
              aria-label={playback.playing ? t("edit_view_pause") : t("edit_view_play")}
            >
              {playback.playing ? <Pause aria-hidden /> : <Play aria-hidden />}
            </Button>
            <span className="text-sm text-subtle-foreground tabular-nums">
              <span data-testid="edit-playback-clock">{formatClock(playback.t)}</span>{" "}
              <span className="text-muted-foreground">/ {formatClock(plan.duration)}</span>
            </span>
            <span className="text-xs text-muted-foreground">
              {t("edit_view_clip_count", { count: plan.segments.length })}
            </span>
            <span className="ml-auto">
              <SpeedPopover speed={playback.speed} onChange={playback.setSpeed} />
            </span>
            <Toggle size="sm" pressed={showSubtitles} onPressedChange={onToggleSubtitles}>
              <Captions data-icon="inline-start" aria-hidden />
              {t("edit_view_subtitles_toggle")}
            </Toggle>
          </div>
          {playback.buffering && (
            <span
              role="status"
              className="pointer-events-none absolute top-2.5 right-2.5 inline-flex items-center gap-1 rounded-sm bg-black/60 px-1.5 py-0.5 text-xs text-white"
            >
              <Loader2 aria-hidden className="size-3 animate-spin" />
              {t("edit_view_buffering")}
            </span>
          )}
        </ContextMenu.Trigger>
        {clipMenu && (
          <DropdownMenuContent className="w-auto min-w-44">
            <LazyItems render={clipMenu} />
          </DropdownMenuContent>
        )}
        </ContextMenu.Root>
      </div>
      </div>
      {(playback.blocked || hasTransitions) && (
        <div className="flex shrink-0 flex-col gap-1 text-xs">
          {playback.blocked && (
            <p role="status" className="m-0 text-warn">
              {t("edit_view_playback_blocked")}
            </p>
          )}
          {hasTransitions && <p className="m-0 text-muted-foreground">{t("edit_view_transition_note")}</p>}
        </div>
      )}
    </div>
  );
}

/** The gapless stream's `<video>` (useTimelinePlayback attaches the stream and drives it); shown only while active. */
function StreamVideo({ element, active }: { element: RefObject<HTMLVideoElement | null>; active: boolean }) {
  return (
    // react-doctor-disable-next-line react-doctor/media-has-caption -- subtitles are drawn from the edit timeline's subtitle track, not a <track>
    <video // eslint-disable-line jsx-a11y/media-has-caption -- subtitles come from the subtitle track overlay
      ref={element}
      playsInline
      preload="auto"
      data-testid="edit-player-stream"
      data-active={active || undefined}
      className="absolute inset-0 size-full object-contain opacity-(--stage-opacity)"
      style={{ "--stage-opacity": active ? 1 : 0 } as CSSProperties}
    />
  );
}
