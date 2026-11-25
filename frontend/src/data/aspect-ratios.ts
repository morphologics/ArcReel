/**
 * The aspect ratios a project may use (YouReel, owner 2026-11-24); the backend's list is lib/project/aspect_ratios.py,
 * keep the two in step. 21:9 stands for the cinema "scope" shapes (≈ 2.39:1); decimal ratios are not stored.
 */
// Order (owner 2026-11-25): 16:9, 9:16, 1:1, then each landscape shape next to its portrait one, 21:9 last
export const ASPECT_RATIOS = [
  { ratio: "16:9", labelKey: "landscape_16_9" },
  { ratio: "9:16", labelKey: "portrait_9_16" },
  { ratio: "1:1", labelKey: "square_1_1" },
  { ratio: "4:3", labelKey: "landscape_4_3" },
  { ratio: "3:4", labelKey: "portrait_3_4" },
  { ratio: "2:3", labelKey: "portrait_2_3" },
  { ratio: "4:5", labelKey: "portrait_4_5" },
  { ratio: "21:9", labelKey: "cinema_21_9" },
] as const;

export type AspectRatio = (typeof ASPECT_RATIOS)[number]["ratio"];

/** The label key of a supported ratio, or null for any other value (shown as written). */
export function aspectRatioLabelKey(ratio: string | null | undefined): string | null {
  return ASPECT_RATIOS.find((r) => r.ratio === ratio)?.labelKey ?? null;
}

/** Classes for the ratio glyph; its size comes from {@link aspectGlyphPx}. */
export const ASPECT_GLYPH_CLASS = "rounded-xs border border-muted-foreground w-(--glyph-w) h-(--glyph-h)";

/**
 * The small outline drawn beside a ratio's label, in pixels: the long side 14 px, the short side in proportion.
 * Callers pass it inline as the CSS custom properties `--glyph-w` / `--glyph-h` (the lint rule allows only those).
 */
export function aspectGlyphPx(ratio: string): { w: number; h: number } {
  const [w, h] = ratio.split(":").map(Number);
  if (!(w > 0) || !(h > 0)) return { w: 14, h: 14 };
  return w >= h ? { w: 14, h: Math.max(4, Math.round((14 * h) / w)) } : { w: Math.max(4, Math.round((14 * w) / h)), h: 14 };
}
