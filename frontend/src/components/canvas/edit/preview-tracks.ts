/**
 * The three tracks besides the video track in the edit view: places the read result and preview asset layer on global time. All pure functions.
 *
 * Subtitle placement matches the JianYing draft (lib/jianying_draft/placement.py): subtitles following narration attach only to the clip carrying the narration;
 * other subtitles keep video source-media time and show only the part within in/out points; only one shows at a time, the earlier ends when the next starts.
 *
 * 剪辑视图里视频轨以外的三条轨道：把读取结果与预览素材层摆到全局时间上。全部是纯函数。
 *
 * 字幕的摆放与剪映草稿同口径（lib/jianying_draft/placement.py）：跟随旁白的字幕只挂在承载旁白的片段上，
 * 其余字幕按视频源素材时间保留、只显示落在入出点之内的部分；同一时刻只显示一条，后一条开始时前一条截止。
 */

import type { EditTimelinePreviewMedia, EditTimelineReadout } from "@/types/edit-timeline";
import { aspectParts, type PreviewAspect } from "@/utils/preview-aspect";

import type { PlaybackPlan } from "./playback-schedule";

/** A piece of audio played on global time: global range `[start, end)`, corresponding to source audio `sourceIn` at time `start`. / 一段按全局时间播放的音频：全局区间 `[start, end)`，在 `start` 时刻对应源音频的 `sourceIn`。 */
export interface AudioPlacement {
  id: string;
  kind: "narration" | "bgm";
  /** Video unit ID for narration, BGM ID for BGM. / 旁白为视频单元 ID，BGM 为 BGM ID。 */
  sourceId: string;
  start: number;
  end: number;
  sourceIn: number;
  volume: number;
  fadeIn: number;
  fadeOut: number;
  /** BGM name, null when the BGM is no longer in the project; not set for narration. / BGM 的名称，BGM 已不在项目里时为 null；旁白不带。 */
  name?: string | null;
}

/**
 * One narration on the narration track. In TTS projects without narration audio it holds the carrying clip's length as a placeholder, with `missingAudio` true;
 * in post-production voiceover projects narration is silent in preview and audio is not checked; it always holds as `postProduction`, with `missingAudio` always false.
 *
 * 旁白轨上的一段旁白。TTS 项目没有旁白配音时按承载片段的长度占位，`missingAudio` 为 true；
 * 后期配音项目的旁白不在预览里出声，也不检查配音，一律按 `postProduction` 占位，`missingAudio` 恒为 false。
 */
export interface NarrationSpan {
  clipId: string;
  unitId: string;
  start: number;
  end: number;
  missingAudio: boolean;
  postProduction: boolean;
  /** Moves down one row when overlapping earlier narration, 0-based. / 与前面的旁白重叠时下移一行，0 起。 */
  lane: number;
}

export interface PlacedSubtitle {
  start: number;
  end: number;
  text: string;
}

function round(value: number): number {
  return Math.round(value * 1e6) / 1e6;
}

function lanesFor<T extends { start: number; end: number }>(items: readonly T[]): number[] {
  const laneEnds: number[] = [];
  return items.map((item) => {
    let lane = laneEnds.findIndex((end) => end <= item.start);
    if (lane === -1) lane = laneEnds.length;
    laneEnds[lane] = item.end;
    return lane;
  });
}

/**
 * Narration shows at the actual start/end of the read result and may extend over later clips; the part past the timeline end is not drawn.
 * `ttsNarration` is whether the project's narration delivery is TTS voiceover, same rule as the read result's issue list: post-production voiceover projects do not report missing audio.
 *
 * 旁白按读取结果的实际起止显示，可以延伸到后续片段上；超出时间线末尾的部分不画。
 * `ttsNarration` 为项目的旁白交付方式是否为 TTS 配音，与读取结果的问题列表同口径：后期配音项目不报缺配音。
 */
export function narrationSpans(readout: EditTimelineReadout, ttsNarration: boolean): NarrationSpan[] {
  const spans = readout.clips.flatMap((clip) => {
    if (clip.status === "unit_deleted" || !clip.narration) return [];
    const start = clip.narration.start;
    const end = Math.min(clip.narration.end ?? clip.start + clip.duration, readout.duration);
    if (end <= start) return [];
    return [
      {
        clipId: clip.id,
        unitId: clip.unit_id,
        start,
        end,
        missingAudio: ttsNarration && clip.narration.end === null,
        postProduction: !ttsNarration,
      },
    ];
  });
  spans.sort((a, b) => a.start - b.start);
  const lanes = lanesFor(spans);
  return spans.map((span, index) => ({ ...span, lane: lanes[index] }));
}

function unitMediaOf(media: EditTimelinePreviewMedia | null) {
  return new Map((media?.units ?? []).map((unit) => [unit.unit_id, unit]));
}

/** Only narration with audio, presented in the with-narration version, is audible; overlapping narrations are stacked as they are. / 有旁白配音、且按带旁白版本呈现的旁白才出声；旁白之间重叠时如实叠放。 */
export function narrationPlacements(
  readout: EditTimelineReadout,
  media: EditTimelinePreviewMedia | null,
): AudioPlacement[] {
  const units = unitMediaOf(media);
  return readout.clips.flatMap((clip) => {
    const narration = clip.narration;
    if (clip.status === "unit_deleted" || !narration || narration.end === null) return [];
    if (!units.get(clip.unit_id)?.narration_audio) return [];
    const end = Math.min(narration.end, readout.duration);
    if (end <= narration.start) return [];
    return [
      {
        id: `narration-${clip.id}`,
        kind: "narration" as const,
        sourceId: clip.unit_id,
        start: narration.start,
        end,
        sourceIn: 0,
        volume: 1,
        fadeIn: 0,
        fadeOut: 0,
      },
    ];
  });
}

/**
 * BGM clips are placed at the read result's actual start/end and fades (truncation and fade shrinking are computed by the server, the same placement as the final cut and JianYing draft).
 * Volume is clip volume times the BGM loudness gain; when the preview asset layer lacks this BGM, it is placed at clip volume, shown on the track but silent.
 *
 * BGM 片段按读取结果的实际起止与淡入淡出摆放（截断与淡入淡出的收缩由服务端算好，与成片、剪映草稿同一份摆放）。
 * 音量是片段音量乘以 BGM 的响度增益；预览素材层还没有这首 BGM 时按片段音量摆放，只显示在轨上、不出声。
 */
export function bgmPlacements(
  readout: EditTimelineReadout,
  media: EditTimelinePreviewMedia | null,
): AudioPlacement[] {
  const gains = new Map((media?.bgm ?? []).map((item) => [item.bgm_id, item.gain]));
  return readout.bgm.flatMap((item) => {
    if (item.end <= item.start) return [];
    return [
      {
        id: `bgm-${item.id}`,
        kind: "bgm" as const,
        sourceId: item.bgm_id,
        name: item.name,
        start: item.start,
        end: item.end,
        sourceIn: item.source_in,
        volume: round(item.volume * (gains.get(item.bgm_id) ?? 1)),
        fadeIn: item.fade_in,
        fadeOut: item.fade_out,
      },
    ];
  });
}

/** Place subtitles on global time. Only clips with playable video carry subtitles; units the presentation model cannot materialize have no subtitle entries. / 字幕摆到全局时间。只有可播放视频的片段带字幕；呈现模型物化不出的单元没有字幕条目。 */
export function placeSubtitles(
  readout: EditTimelineReadout,
  plan: PlaybackPlan,
  media: EditTimelinePreviewMedia | null,
): PlacedSubtitle[] {
  const units = unitMediaOf(media);
  const clips = new Map(readout.clips.map((clip) => [clip.id, clip]));
  const placed: PlacedSubtitle[] = [];
  for (const segment of plan.segments) {
    const unit = units.get(segment.unitId);
    const clip = clips.get(segment.clipId);
    if (!segment.hasVideo || !unit || !clip) continue;
    if (unit.subtitles_follow_narration) {
      if (!clip.carries_narration) continue;
      for (const cue of unit.subtitles) {
        placed.push({ start: round(segment.start + cue.start), end: round(segment.start + cue.start + cue.duration), text: cue.text });
      }
      continue;
    }
    for (const cue of unit.subtitles) {
      const start = Math.max(cue.start, segment.sourceIn);
      const end = Math.min(cue.start + cue.duration, segment.sourceOut);
      if (end > start) {
        placed.push({
          start: round(segment.start + start - segment.sourceIn),
          end: round(segment.start + end - segment.sourceIn),
          text: cue.text,
        });
      }
    }
  }
  placed.sort((a, b) => a.start - b.start);
  return placed.flatMap((item, index) => {
    const limit = index + 1 < placed.length ? placed[index + 1].start : plan.duration;
    const end = Math.min(item.end, limit, plan.duration);
    return end > item.start ? [{ ...item, end }] : [];
  });
}

/** Subtitle shown at global time `t`; null when none. / 全局时间 `t` 上显示的字幕；没有时为 null。 */
export function subtitleAt(subtitles: readonly PlacedSubtitle[], t: number): PlacedSubtitle | null {
  return subtitles.find((item) => t >= item.start && t < item.end) ?? null;
}

export interface SubtitleLayout {
  /** Font size, as a percentage of the picture's short side. / 字号，以画面短边的百分比计。 */
  fontSizePercentOfShortSide: number;
  /** Subtitle center distance from the picture top, as a percentage. / 字幕中心距画面顶部的百分比。 */
  centerFromTopPercent: number;
  /** Maximum line width, as a percentage of picture width. / 最大行宽，以画面宽度的百分比计。 */
  maxWidthPercent: number;
}

/**
 * Approximate subtitle position and size on the preview picture, converted from the JianYing draft subtitle style (lib/jianying_draft/archive.py `_subtitle_style`):
 * portrait size 12, landscape size 8, JianYing size 1 ≈ 5px on a 1080 short side; vertical offset -0.75 / -0.8 is relative to picture center in half-height units;
 * line width 0.82 / 0.6 is a fraction of picture width. The font is approximated with a bold system sans-serif.
 *
 * 字幕在预览画面上的近似位置与字号，按剪映草稿的字幕样式（lib/jianying_draft/archive.py `_subtitle_style`）换算：
 * 竖屏字号 12、横屏字号 8，剪映字号 1 约等于 1080 短边上的 5px；纵向偏移 -0.75 / -0.8 是相对画面中心、以半高为单位；
 * 行宽 0.82 / 0.6 是画面宽度的比例。字体用系统黑体粗体近似。
 */
export function subtitleLayout(aspect: PreviewAspect): SubtitleLayout {
  // YouReel (owner 2026-11-24): blended by width / height between the portrait style (9:16 and taller) and the
  // landscape style (16:9 and wider), same as lib/subtitle_style/baseline.py; 9:16 / 16:9 unchanged, 1:1 / 4:5 between.
  // YouReel：按宽 / 高在竖屏样式与横屏样式之间插值，与 lib/subtitle_style/baseline.py 一致；9:16 / 16:9 不变。
  const [w, h] = aspectParts(aspect);
  const t = Math.min(1, Math.max(0, (w / h - 9 / 16) / (16 / 9 - 9 / 16)));
  const mix = (a: number, b: number) => a + (b - a) * t;
  const size = mix(12, 8);
  const offset = mix(0.75, 0.8);
  return {
    fontSizePercentOfShortSide: round(((size * 5) / 1080) * 100),
    centerFromTopPercent: round(50 + offset * 50),
    maxWidthPercent: round(mix(82, 60)),
  };
}
