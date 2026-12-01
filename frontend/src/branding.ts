// Brand configuration — single source of truth for product naming.
// Override at build time via Vite env vars
// (VITE_BRAND_NAME / VITE_BRAND_TAGLINE / VITE_BRAND_DESCRIPTION).
//
// Source code references BRAND.name (or the [[brand]] placeholder in i18n
// resources) so the displayed product name is not hardcoded across files.
// Upstream defaults to "ArcReel"; this fork defaults to YouReel (owner 2026-12-01: "just YouReel"; the ArcReel name and logo are not
// licensed under AGPL-3.0, see NOTICE). The "Powered by ArcReel" credit is separate and must stay.

const env = import.meta.env as Record<string, string | undefined>;

// the Docs links (lobby, workspace top bar, Settings → About; upstream 0.38) open YouReel's help, not ArcReel's docs
// site (owner 2026-12-01; members see YouReel); English opens /help/en/, Chinese /help/ (getDocsUrl)
const DEFAULT_DOCS_URL = "https://youreel.net/help";

function fallback(value: string | undefined, defaultValue: string): string {
  if (typeof value !== "string") return defaultValue;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : defaultValue;
}

function normalizeBaseUrl(value: string | undefined, defaultValue: string): string {
  const normalized = fallback(value, defaultValue).replace(/\/+$/, "");
  return normalized.length > 0 ? normalized : defaultValue;
}

export const BRAND = {
  name: fallback(env.VITE_BRAND_NAME, "YouReel"),
  tagline: fallback(env.VITE_BRAND_TAGLINE, "AI video creation studio"),
  description: fallback(
    env.VITE_BRAND_DESCRIPTION,
    "AI video creation studio: projects, scripts, storyboards, video generation and the agent in one place.",
  ),
  docsUrl: normalizeBaseUrl(env.VITE_BRAND_DOCS_URL, DEFAULT_DOCS_URL),
} as const;

// The editor the studio opens in its own tab (our fork of OpenReel, MIT: its copyright notice stays with that code),
// shown under this name everywhere in the app. Override with VITE_EDITOR_BRAND. i18n resources write it as the
// [[editor]] placeholder.
export const EDITOR_BRAND = fallback(env.VITE_EDITOR_BRAND, "YouReel Editor");

export const BRAND_DOCUMENT_TITLE = `${BRAND.name} · ${BRAND.tagline}`;

export function getDocsUrl(language: string | undefined, baseUrl: string = BRAND.docsUrl): string {
  const base = normalizeBaseUrl(baseUrl, DEFAULT_DOCS_URL);
  const normalizedLanguage = (language ?? "").trim().toLowerCase();
  if (
    normalizedLanguage === "zh"
    || normalizedLanguage.startsWith("zh-")
    || normalizedLanguage.startsWith("zh_")
  ) {
    return `${base}/`;
  }
  return `${base}/en/`;
}

