import type { ProjectData } from "@/types/project";

/** The aspect ratios a project may use; the backend's list is lib/project/aspect_ratios.py, keep the two in step. */
const SUPPORTED_ASPECT_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "2:3", "4:5", "21:9"] as const;

/** One of the supported ratios. */
export type PreviewAspect = (typeof SUPPORTED_ASPECT_RATIOS)[number];

/**
 * Preview aspect for the shot timeline and edit view: the project's own ratio when it is one of the supported ones
 * (YouReel, owner 2026-11-24: eight ratios; it used to be two tiers, everything not 9:16 shown as 16:9). Any other
 * stored value keeps the old fallback: portrait for "9:16", else landscape. When the project has no aspect ratio set,
 * narration and ad use portrait and the rest landscape, same rule as the backend ScriptGenerator._resolve_aspect_ratio.
 * Old per-type values: the backend writes `storyboards`, older front-end code read `storyboard`; both are read.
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
  const supported = SUPPORTED_ASPECT_RATIOS.find((ratio) => ratio === raw);
  return supported ?? (raw === "9:16" ? "9:16" : "16:9");
}

/** Width and height of a ratio, e.g. "4:5" → [4, 5]. */
export function aspectParts(aspect: PreviewAspect): [number, number] {
  const [w, h] = aspect.split(":").map(Number);
  return [w, h];
}

/**
 * Whether a frame of this ratio is laid out by its height (portrait and square), not by its width (landscape). The two
 * layouts are the old 9:16 and 16:9 ones, so those two look exactly as before.
 */
export function isTallAspect(aspect: PreviewAspect): boolean {
  const [w, h] = aspectParts(aspect);
  return h >= w;
}

/**
 * The ratio for CSS. Call sites put it inline as custom properties, written out there because the lint rule only
 * accepts literal custom-property objects: `style={{ "--ar": aspectCss(a), "--ar-n": aspectNum(a) } as CSSProperties}`,
 * then `aspect-(--ar)` and `calc(… * var(--ar-n))`.
 */
export function aspectCss(aspect: PreviewAspect): string {
  const [w, h] = aspectParts(aspect);
  return `${w} / ${h}`;
}

/** Width / height as a number, e.g. "16:9" → 1.777…; for `calc()`. */
export function aspectNum(aspect: PreviewAspect): string {
  const [w, h] = aspectParts(aspect);
  return String(w / h);
}
