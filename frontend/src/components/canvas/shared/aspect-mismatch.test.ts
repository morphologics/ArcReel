import { describe, expect, it } from "vitest";

import { aspectMismatch, imageRatioLabel } from "./aspect-mismatch";

// YouReel (owner 2026-11-24): pictures made for another ratio are flagged "Aspect ratio 16:9 needs regeneration".
describe("imageRatioLabel", () => {
  it("names a measured shape by the nearest common ratio, within 2 %", () => {
    expect(imageRatioLabel(1920, 1080)).toBe("16:9");
    expect(imageRatioLabel(1280, 720)).toBe("16:9");
    expect(imageRatioLabel(1408, 768)).toBe("16:9"); // Grok's fixed 16:9 preset, 3.1 % off
    expect(imageRatioLabel(1080, 1350)).toBe("4:5");
    expect(imageRatioLabel(1024, 1024)).toBe("1:1");
  });

  it("picks the nearest name, and a decimal for shapes it has no name for", () => {
    expect(imageRatioLabel(1080, 1440)).toBe("3:4");
    expect(imageRatioLabel(2400, 1000)).toBe("21:9"); // cinema scope reads as 21:9 (2.33), 2.9 % off
    expect(imageRatioLabel(3000, 1000)).toBe("3.00:1");
    expect(imageRatioLabel(1000, 3000)).toBe("1:3.00");
  });
});

describe("aspectMismatch", () => {
  it("is null when the picture has the project's shape, model rounding included", () => {
    expect(aspectMismatch(1920, 1080, "16:9")).toBeNull();
    expect(aspectMismatch(1408, 768, "16:9")).toBeNull();
    expect(aspectMismatch(1440, 1080, "4:3")).toBeNull();
  });

  it("names the picture's own ratio when it differs", () => {
    expect(aspectMismatch(1920, 1080, "4:3")).toBe("16:9");
    expect(aspectMismatch(1080, 1920, "1:1")).toBe("9:16");
    expect(aspectMismatch(1080, 1440, "4:5")).toBe("3:4"); // the closest pair of supported ratios, 6.7 % apart
  });

  it("stays quiet for sizes it can't read", () => {
    expect(aspectMismatch(0, 0, "16:9")).toBeNull();
  });
});
