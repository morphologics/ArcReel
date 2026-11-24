import { type CSSProperties, useId } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "cn";

import { DurationTierPicker } from "@/components/shared/DurationTierPicker";
import { EpisodeTargetDurationField } from "@/components/shared/EpisodeTargetDurationField";
import { RouteLockBadge } from "@/components/shared/GenerationRouteCards";
import { ROUTE_META } from "@/components/shared/generation-route-meta";
import { GridStoryboardBar } from "@/components/shared/GridStoryboardBar";
import { InlineWarning } from "@/components/shared/InlineWarning";
import { SpeechRateField } from "@/components/shared/SpeechRateField";

import { ASPECT_GLYPH_CLASS, ASPECT_RATIOS, aspectGlyphPx } from "@/data/aspect-ratios";

import { gridToggleVisible, type ProjectFacts, type ProjectSettingsForm } from "./project-settings-form";
import { SettingsBlock, TabHeader } from "./SettingsBlock";

interface BasicsTabProps {
  value: ProjectSettingsForm;
  savedValue: ProjectSettingsForm;
  onChange: (update: (prev: ProjectSettingsForm) => ProjectSettingsForm) => void;
  facts: ProjectFacts & { sourceLanguage: string | null };
}

/** "Basics": aspect ratio, generation method (read-only, incl. grid toggle), voiceover speech rate estimate and target duration. / 「基础」：画面比例、生成方式（只读，含宫格开关）、口播语速估算与目标时长。 */
export function BasicsTab({ value, savedValue, onChange, facts }: BasicsTabProps) {
  const { t } = useTranslation("dashboard");
  const aspectId = useId();
  const route = ROUTE_META[facts.generationRoute];

  return (
    <div className="flex flex-col gap-6">
      <TabHeader title={t("project_settings_tab_basics")} />

      <SettingsBlock title={t("aspect_ratio")} titleId={aspectId}>
        <div role="radiogroup" aria-labelledby={aspectId} className="flex flex-wrap gap-2.5">
          {ASPECT_RATIOS.map(({ ratio, labelKey }) => {
            const selected = value.aspectRatio === ratio;
            return (
              <label
                key={ratio}
                className={cn(
                  "relative flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 transition-colors has-focus-visible:ring-3 has-focus-visible:ring-ring/50",
                  selected ? "border-primary/60 bg-primary/10" : "border-border hover:bg-accent",
                )}
              >
                <input
                  type="radio"
                  name={aspectId}
                  value={ratio}
                  checked={selected}
                  onChange={() => onChange((prev) => ({ ...prev, aspectRatio: ratio }))}
                  className="sr-only"
                />
                <span aria-hidden className={ASPECT_GLYPH_CLASS} style={{ "--glyph-w": `${aspectGlyphPx(ratio).w}px`, "--glyph-h": `${aspectGlyphPx(ratio).h}px` } as CSSProperties} />
                <span className="text-sm text-foreground">{t(labelKey)}</span>
              </label>
            );
          })}
        </div>
        {value.aspectRatio !== savedValue.aspectRatio && <InlineWarning message={t("aspect_ratio_change_warning")} />}
      </SettingsBlock>

      <SettingsBlock title={t("generation_route")} aside={<RouteLockBadge />}>
        <div className="rounded-lg border border-border px-3.5 py-2.5">
          <div className="flex items-baseline gap-2">
            <span className="text-sm font-medium text-foreground">{t(route.nameKey)}</span>
            <span className="text-xs text-muted-foreground">{route.tag}</span>
          </div>
          <p className="mt-0.5 text-xs text-muted-foreground">{t(route.descKey)}</p>
        </div>
        {gridToggleVisible(facts) && (
          <GridStoryboardBar
            checked={value.gridStoryboard}
            onToggle={(next) => onChange((prev) => ({ ...prev, gridStoryboard: next }))}
          />
        )}
      </SettingsBlock>

      <SettingsBlock title={t("project_settings_pacing_title")}>
        <div className="flex flex-col gap-5">
          <SpeechRateField
            value={value.speechRate}
            onChange={(next) => onChange((prev) => ({ ...prev, speechRate: next }))}
            sourceLanguage={facts.sourceLanguage}
          />
          {/* An ad project's whole-episode size is expressed by target total duration; per-episode target duration isn't shown (the server also rejects writing it) / 广告项目的整集体量由目标总时长表达，不呈现单集目标时长（服务端亦拒写） */}
          {facts.contentMode === "ad" ? (
            <DurationTierPicker
              value={value.adTargetDuration}
              onChange={(next) => onChange((prev) => ({ ...prev, adTargetDuration: next }))}
            />
          ) : (
            <EpisodeTargetDurationField
              value={value.episodeTargetDuration}
              onChange={(next) => onChange((prev) => ({ ...prev, episodeTargetDuration: next }))}
            />
          )}
        </div>
      </SettingsBlock>
    </div>
  );
}
