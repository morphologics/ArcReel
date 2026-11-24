import type { CSSProperties } from "react";
import { cn } from "cn";

// ---------------------------------------------------------------------------
// AspectFrame
// ---------------------------------------------------------------------------

interface AspectFrameProps {
  /** "W:H", e.g. "9:16", "4:5"; YouReel (owner 2026-11-24): any supported ratio, drawn exactly (was four fixed classes,
   * anything else 16:9). / 「宽:高」；YouReel：任何支持的比例都按实际比例绘制（原为四个固定类名，其余按 16:9）。 */
  ratio: string;
  children: React.ReactNode;
  className?: string;
}

export function AspectFrame({ ratio, children, className }: AspectFrameProps) {
  const [w, h] = ratio.split(":").map(Number);
  const css = w > 0 && h > 0 ? `${w} / ${h}` : "16 / 9";

  return (
    <div
      className={cn("aspect-(--ar) overflow-hidden rounded-lg bg-background/50", className)}
      style={{ "--ar": css } as CSSProperties}
    >
      {children}
    </div>
  );
}
