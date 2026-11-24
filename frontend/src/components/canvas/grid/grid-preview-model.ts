import type { GridGeneration } from "@/types/grid";
import type { ProjectData } from "@/types/project";
import { ASPECT_RATIOS } from "@/data/aspect-ratios";
import { previewAspect } from "@/utils/preview-aspect";

/** "W:H" of the grid composite. / 联合图的「宽:高」。 */
export type GridImageAspect = string;

/**
 * Overall aspect ratio of the grid composite, same basis as backend grid_aspect_ratio_for: square layouts take the
 * project's ratio when it is a supported one (YouReel, owner 2026-11-24; cells then have exactly that ratio), any other
 * value the canonical orientation of the video ratio; legacy 3×2 / 2×3 records take 4:3 / 3:4. When the record has no
 * frozen video ratio, fall back to the project frame format.
 *
 * 联合图的整图比例，与后端 grid_aspect_ratio_for 同口径：方形档在项目比例属于支持清单时取之（YouReel，2026-11-24；
 * 单格恰为该比例），其他值取视频比例的规范朝向；存量 3×2 / 2×3 记录取 4:3 / 3:4。记录未冻结视频比例时按项目画幅回退。
 */
export function gridImageAspect(
  grid: Pick<GridGeneration, "rows" | "cols" | "video_aspect_ratio">,
  project: Pick<ProjectData, "aspect_ratio" | "content_mode"> | null | undefined,
): GridImageAspect {
  if (grid.rows === 3 && grid.cols === 2) return "4:3";
  if (grid.rows === 2 && grid.cols === 3) return "3:4";
  const video = grid.video_aspect_ratio ?? previewAspect(project);
  if (ASPECT_RATIOS.some((r) => r.ratio === video)) return video;
  const [w, h] = video.split(":").map(Number);
  return w > h ? "16:9" : "9:16";
}

/** Intrinsic placeholder size of a grid composite: the long edge 1920 px. / 联合图占位尺寸：长边 1920px。 */
export function gridImageBox(aspect: GridImageAspect): { width: number; height: number; widthPerHeight: string } {
  const [w, h] = aspect.split(":").map(Number);
  const r = w > 0 && h > 0 ? w / h : 16 / 9;
  return r >= 1
    ? { width: 1920, height: Math.round(1920 / r), widthPerHeight: String(r) }
    : { width: Math.round(1920 * r), height: 1920, widthPerHeight: String(r) };
}
