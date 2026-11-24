import { ASPECT_RATIOS, type AspectRatio } from "@/data/aspect-ratios";
import type { ProjectData } from "@/types/project";

/** One of the supported ratios (data/aspect-ratios.ts). / 支持的比例之一。 */
export type PreviewAspect = AspectRatio;

/**
 * Preview aspect for the shot timeline and edit view: the project's own ratio when it is one of the supported ones
 * (YouReel, owner 2026-11-24: eight ratios; it used to be two tiers, everything not 9:16 shown as 16:9). Any other
 * stored value keeps the old fallback: portrait for "9:16", else landscape. When the project has no aspect ratio set,
 * narration and ad use portrait and the rest landscape, same rule as the backend ScriptGenerator._resolve_aspect_ratio.
 * Old per-type values: the backend writes `storyboards`, older front-end code read `storyboard`; both are read.
 *
 * 分镜时间线与剪辑视图的预览画幅：项目比例在支持清单内时按项目比例（YouReel，2026-11-24：八种比例；原先只有两档，
 * 非 9:16 一律按 16:9）。其他存值沿用旧回退：「9:16」为竖屏，否则横屏。项目未设置画幅时，narration 与 ad 按竖屏，
 * 其余按横屏，与后端 ScriptGenerator._resolve_aspect_ratio 同口径。旧的按类型存值：后端写 `storyboards`，旧前端读
 * `storyboard`，两者都读。
 */
export function previewAspect(
  project: Pick<ProjectData, "aspect_ratio" | "content_mode"> | null | undefined,
): PreviewAspect {
  const contentMode = project?.content_mode ?? "narration";
  const stored = project?.aspect_ratio as unknown;
  const perType = stored && typeof stored === "object" ? (stored as Record<string, unknown>) : null;
  const raw =
    typeof stored === "string"
      ? stored
      : ((perType?.storyboards ?? perType?.storyboard) as string | undefined) ??
        (contentMode === "narration" || contentMode === "ad" ? "9:16" : "16:9");
  const supported = ASPECT_RATIOS.find((r) => r.ratio === raw)?.ratio;
  return supported ?? (raw === "9:16" ? "9:16" : "16:9");
}

/** Width and height of a ratio, e.g. "4:5" → [4, 5]. / 比例的宽高。 */
export function aspectParts(aspect: PreviewAspect): [number, number] {
  const [w, h] = aspect.split(":").map(Number);
  return [w, h];
}

/**
 * Whether a frame of this ratio is laid out by its height (portrait and square), not by its width (landscape). The two
 * layouts are the old 9:16 and 16:9 ones, so those two look exactly as before.
 *
 * 该比例的画框是否按高度排版（竖屏与方形），而非按宽度（横屏）。两种排版即原 9:16 与 16:9 的排版，二者外观不变。
 */
export function isTallAspect(aspect: PreviewAspect): boolean {
  const [w, h] = aspectParts(aspect);
  return h >= w;
}

/**
 * The ratio for CSS. Call sites put it inline as custom properties, written out there because the lint rule only
 * accepts literal custom-property objects: `style={{ "--ar": aspectCss(a), "--ar-n": aspectNum(a) } as CSSProperties}`,
 * then `aspect-(--ar)` and `calc(… * var(--ar-n))`.
 *
 * 供 CSS 用的比例。调用处以自定义属性内联写出（lint 只接受字面量的自定义属性对象），再用 `aspect-(--ar)` 与
 * `calc(… * var(--ar-n))`。
 */
export function aspectCss(aspect: PreviewAspect): string {
  const [w, h] = aspectParts(aspect);
  return `${w} / ${h}`;
}

/** Width / height as a number, e.g. "16:9" → 1.777…; for `calc()`. / 宽 / 高的数值，供 `calc()`。 */
export function aspectNum(aspect: PreviewAspect): string {
  const [w, h] = aspectParts(aspect);
  return String(w / h);
}
