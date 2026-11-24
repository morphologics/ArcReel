import { describe, expect, it } from "vitest";

import { gridImageAspect, gridImageBox } from "./grid-preview-model";

// YouReel (owner 2026-11-24, step 5 of the aspect ratio work): square grids take the project's supported ratio, so
// every cell has exactly that ratio; anything else keeps the old orientation rule. Same basis as the backend's
// grid_aspect_ratio_for. / 方形宫格取项目的支持比例；其他值沿用原朝向规则，与后端同口径。
describe("gridImageAspect", () => {
  const square = { rows: 2, cols: 2 } as const;

  it("takes a supported ratio as it is", () => {
    for (const ratio of ["9:16", "16:9", "1:1", "4:5", "21:9", "2:3", "4:3", "3:4"]) {
      expect(gridImageAspect({ ...square, video_aspect_ratio: ratio }, null)).toBe(ratio);
    }
  });

  it("snaps other ratios to the orientation and keeps legacy 3x2 / 2x3 grids", () => {
    expect(gridImageAspect({ ...square, video_aspect_ratio: "5:3" }, null)).toBe("16:9");
    expect(gridImageAspect({ ...square, video_aspect_ratio: "3:5" }, null)).toBe("9:16");
    expect(gridImageAspect({ rows: 3, cols: 2, video_aspect_ratio: "1:1" }, null)).toBe("4:3");
    expect(gridImageAspect({ rows: 2, cols: 3, video_aspect_ratio: "1:1" }, null)).toBe("3:4");
  });

  it("falls back to the project's ratio when the record has none", () => {
    expect(gridImageAspect({ ...square, video_aspect_ratio: null }, { content_mode: "drama", aspect_ratio: "4:5" })).toBe("4:5");
  });
});

describe("gridImageBox", () => {
  it("gives the placeholder a 1920 px long edge in the ratio", () => {
    expect(gridImageBox("16:9")).toMatchObject({ width: 1920, height: 1080 });
    expect(gridImageBox("4:5")).toMatchObject({ width: 1536, height: 1920 });
    expect(gridImageBox("1:1")).toMatchObject({ width: 1920, height: 1920 });
  });
});
