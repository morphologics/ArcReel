import { describe, expect, it } from "vitest";

import { aspectCss, aspectNum, isTallAspect, previewAspect, type PreviewAspect } from "./preview-aspect";

describe("previewAspect", () => {
  it("uses the project's configured aspect ratio, including the storyboard entry of legacy settings", () => {
    expect(previewAspect({ content_mode: "narration", aspect_ratio: "16:9" })).toBe("16:9");
    expect(previewAspect({ content_mode: "drama", aspect_ratio: { storyboard: "9:16" } })).toBe("9:16");
  });

  it("falls back to portrait for narration and ads and to landscape otherwise", () => {
    expect(previewAspect({ content_mode: "narration" })).toBe("9:16");
    expect(previewAspect({ content_mode: "ad" })).toBe("9:16");
    expect(previewAspect({ content_mode: "drama" })).toBe("16:9");
  });

  // YouReel (owner 2026-11-24): every supported ratio previews as itself (it used to be "other ratios in landscape")
  it("previews every supported ratio as itself", () => {
    for (const ratio of ["9:16", "16:9", "1:1", "4:5", "21:9", "2:3", "4:3", "3:4"] as const) {
      expect(previewAspect({ content_mode: "narration", aspect_ratio: ratio })).toBe(ratio);
    }
    expect(previewAspect({ content_mode: "drama", aspect_ratio: { storyboards: "4:5" } as never })).toBe("4:5");
  });

  it("keeps the old fallback for values outside the supported list", () => {
    expect(previewAspect({ content_mode: "narration", aspect_ratio: "5:7" })).toBe("16:9");
    expect(previewAspect({ content_mode: "drama", aspect_ratio: "2.39:1" })).toBe("16:9");
  });

  it("tells tall frames (portrait, square) from wide ones and gives the ratio for CSS", () => {
    expect(["9:16", "4:5", "1:1", "3:4", "2:3"].every((r) => isTallAspect(r as PreviewAspect))).toBe(true);
    expect(["16:9", "21:9", "4:3"].some((r) => isTallAspect(r as PreviewAspect))).toBe(false);
    expect(aspectCss("4:5")).toBe("4 / 5");
    expect(Number(aspectNum("16:9"))).toBeCloseTo(16 / 9);
  });
});
