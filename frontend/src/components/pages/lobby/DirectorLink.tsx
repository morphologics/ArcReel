import { useEffect, useState } from "react";

/**
 * YouReel (owner 2026-11-24, "for dev convenience and demo"): a small link to YouReel Director at the top of the Projects
 * page. Shown only when this host serves Director to the signed-in member (its page answers and is Director's), the same
 * way the edit view checks for the YouReel Editor: members without Director access never see a link that would 404.
 *
 * YouReel（所有者 2026-11-24，“方便开发与演示”）：项目页顶部的 YouReel Director 小链接。仅当本站向当前成员提供 Director
 * （其页面有应答且确为 Director）时显示，与剪辑视图检查 YouReel Editor 的方式相同：无 Director 权限的成员不会看到会 404 的链接。
 */
const DIRECTOR_PAGE = "/director/";

let available: Promise<boolean> | null = null;
function directorAvailable(): Promise<boolean> {
  available ??= fetch(DIRECTOR_PAGE, { credentials: "same-origin", cache: "no-cache" })
    .then(async (response) => response.ok && (await response.text()).includes("<title>YouReel Director</title>"))
    .catch(() => false);
  return available;
}

/** Forget the cached probe so the next caller asks again. / 清除缓存的探测结果，下次调用重新询问。 */
export function resetDirectorProbeForTests(): void {
  available = null;
}

export function DirectorLink() {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    let live = true;
    void directorAvailable().then((ok) => {
      if (live) setShown(ok);
    });
    return () => {
      live = false;
    };
  }, []);
  if (!shown) return null;
  return (
    <div className="flex justify-end pb-2">
      <a className="text-sm text-muted-foreground hover:text-foreground" href={DIRECTOR_PAGE} target="_blank" rel="noreferrer">
        YouReel Director ↗
      </a>
    </div>
  );
}
