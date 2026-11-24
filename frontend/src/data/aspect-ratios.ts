/**
 * The aspect ratios a project may use (YouReel, owner 2026-11-24); the backend's list is lib/project/aspect_ratios.py,
 * keep the two in step. 21:9 stands for the cinema "scope" shapes (≈ 2.39:1); decimal ratios are not stored.
 *
 * 项目可用的画面比例（YouReel，2026-11-24 所有者决定）；后端清单在 lib/project/aspect_ratios.py，两边保持一致。
 * 21:9 代表影院宽银幕画幅（≈ 2.39:1）；不存小数比例。
 */
export const ASPECT_RATIOS = [
  { ratio: "9:16", labelKey: "portrait_9_16" },
  { ratio: "16:9", labelKey: "landscape_16_9" },
  { ratio: "1:1", labelKey: "square_1_1" },
  { ratio: "4:5", labelKey: "portrait_4_5" },
  { ratio: "21:9", labelKey: "cinema_21_9" },
  { ratio: "2:3", labelKey: "portrait_2_3" },
  { ratio: "4:3", labelKey: "landscape_4_3" },
  { ratio: "3:4", labelKey: "portrait_3_4" },
] as const;

export type AspectRatio = (typeof ASPECT_RATIOS)[number]["ratio"];

/** The label key of a supported ratio, or null for any other value (shown as written). / 支持比例的文案 key，其他值返回 null。 */
export function aspectRatioLabelKey(ratio: string | null | undefined): string | null {
  return ASPECT_RATIOS.find((r) => r.ratio === ratio)?.labelKey ?? null;
}

/** Classes for the ratio glyph; its size comes from {@link aspectGlyphStyle}. / 比例小轮廓的类名，尺寸来自 aspectGlyphStyle。 */
export const ASPECT_GLYPH_CLASS = "rounded-xs border border-muted-foreground w-(--glyph-w) h-(--glyph-h)";

/**
 * The small outline drawn beside a ratio's label, in pixels: the long side 14 px, the short side in proportion.
 * Callers pass it inline as the CSS custom properties `--glyph-w` / `--glyph-h` (the lint rule allows only those).
 *
 * 比例文案旁的小轮廓（像素）：长边 14px，短边按比例。调用方以 CSS 自定义属性 `--glyph-w` / `--glyph-h` 内联传入
 * （lint 规则只允许这些）。
 */
export function aspectGlyphPx(ratio: string): { w: number; h: number } {
  const [w, h] = ratio.split(":").map(Number);
  if (!(w > 0) || !(h > 0)) return { w: 14, h: 14 };
  return w >= h ? { w: 14, h: Math.max(4, Math.round((14 * h) / w)) } : { w: Math.max(4, Math.round((14 * w) / h)), h: 14 };
}
