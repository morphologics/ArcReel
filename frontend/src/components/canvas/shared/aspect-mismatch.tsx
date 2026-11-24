import { useCallback, useState, type SyntheticEvent } from "react";
import { useTranslation } from "react-i18next";
import { TriangleAlertIcon } from "lucide-react";

/**
 * YouReel (owner 2026-11-24): a picture made for another aspect ratio (e.g. a 16:9 storyboard left from before the
 * project switched to 4:3) is flagged in red, "Aspect ratio 16:9 needs regeneration", instead of quietly passing for
 * the project's ratio inside its frame. The picture's own shape is read when it loads (naturalWidth / naturalHeight).
 * Per the studio's preview rule the warning sits under a preview, never on top of the picture; small thumbnails get a
 * red outline with the warning as their tooltip.
 */

// Names for a measured shape: the supported ratios and a few common camera / platform ones.
const NAMED_RATIOS = ["9:16", "16:9", "1:1", "4:5", "21:9", "2:3", "4:3", "3:4", "3:2", "5:4", "1.91:1"];
// Shapes within 5 % count as the same: models round sizes (multiples of 8 / 16 px) and fixed-size models snap to their
// nearest preset (Grok's 16:9 is 1408x768, 3.1 % off). The closest two supported ratios, 4:5 and 3:4, are 6.7 % apart,
// so 5 % still tells every supported ratio apart.
const TOLERANCE = 0.05;

function value(ratio: string): number {
  const [w, h] = ratio.split(":").map(Number);
  return w > 0 && h > 0 ? w / h : NaN;
}

/** A picture's shape as a ratio name ("16:9"), or "1.85:1" style when it matches none of the named ones. */
export function imageRatioLabel(width: number, height: number): string {
  const r = width / height;
  let best: string | null = null;
  let bestOff = Infinity;
  for (const n of NAMED_RATIOS) {
    const off = Math.abs(value(n) / r - 1);
    if (off <= TOLERANCE && off < bestOff) [best, bestOff] = [n, off];
  }
  return best ?? (r >= 1 ? `${r.toFixed(2)}:1` : `1:${(1 / r).toFixed(2)}`);
}

/** The picture's ratio name when its shape differs from `expected` ("W:H"), else null (also for unknown sizes). */
export function aspectMismatch(width: number, height: number, expected: string): string | null {
  const want = value(expected);
  if (!(width > 0) || !(height > 0) || !(want > 0)) return null;
  return Math.abs(width / height / want - 1) > TOLERANCE ? imageRatioLabel(width, height) : null;
}

/** For one picture: pass `onLoad` to the <img>; `label` is the mismatching ratio for the current `src`, or null. */
export function useAspectCheck(expected: string, src: string | null | undefined) {
  const [seen, setSeen] = useState<{ src: string; label: string | null } | null>(null);
  const onLoad = useCallback(
    (event: SyntheticEvent<HTMLImageElement>) => {
      const img = event.currentTarget;
      if (src) setSeen({ src, label: aspectMismatch(img.naturalWidth, img.naturalHeight, expected) });
    },
    [expected, src],
  );
  return { onLoad, label: seen && seen.src === src ? seen.label : null };
}

/** For many pictures (a strip or list): `onLoadFor(src)` per <img>, `labelFor(src)` the mismatching ratio or null. */
export function useAspectChecks(expected: string) {
  const [labels, setLabels] = useState<ReadonlyMap<string, string | null>>(() => new Map());
  const onLoadFor = useCallback(
    (src: string) => (event: SyntheticEvent<HTMLImageElement>) => {
      const img = event.currentTarget;
      const label = aspectMismatch(img.naturalWidth, img.naturalHeight, expected);
      setLabels((prev) => (prev.get(src) === label ? prev : new Map(prev).set(src, label)));
    },
    [expected],
  );
  const labelFor = useCallback((src: string | null | undefined) => (src ? (labels.get(src) ?? null) : null), [labels]);
  return { onLoadFor, labelFor };
}

/** Classes for a small thumbnail whose picture has the wrong shape: a red outline. */
export const ASPECT_MISMATCH_RING = "ring-2 ring-destructive";

/** The red warning line shown under a preview: "Aspect ratio 16:9 needs regeneration". Renders nothing for null. */
export function AspectMismatchNote({ label, className }: { label: string | null; className?: string }) {
  const { t } = useTranslation("dashboard");
  if (!label) return null;
  return (
    <p role="status" className={`flex items-center gap-1.5 text-xs font-medium text-destructive ${className ?? ""}`}>
      <TriangleAlertIcon aria-hidden className="size-3.5 shrink-0" />
      {t("aspect_ratio_needs_regeneration", { ratio: label })}
    </p>
  );
}

/** The same warning as plain text, for a thumbnail's tooltip and accessible name. */
export function useAspectMismatchText() {
  const { t } = useTranslation("dashboard");
  return useCallback((label: string | null) => (label ? t("aspect_ratio_needs_regeneration", { ratio: label }) : undefined), [t]);
}
