import { useCallback, useEffect } from "react";
import { create } from "zustand";

import { API } from "@/api";
import { EDITOR_BRAND } from "@/branding";
import { useOpenReelAvailable } from "@/components/canvas/edit/open-in-openreel";
import i18n from "@/i18n";
import { useAppStore } from "@/stores/app-store";
import type { StudioUserOptions } from "@/types";

/**
 * The user options registry: every option the Settings "Options" panel shows, with its labels, allowed values and
 * default. The options are saved for the studio on the server (`/user-options`) and shared by every device the
 * member opens the studio on.
 *
 * Read and change an option with `useUserOption(id)`; the panel and every feature that reads an option go through
 * it, so the registry is the only place an option's values and default are defined (the server validates the
 * values against the same sets, see `server/routers/user_options.py`).
 */

/** Panel heading an option is listed under, in this order. */
export const USER_OPTION_GROUPS = ["workflow"] as const;
export type UserOptionGroup = (typeof USER_OPTION_GROUPS)[number];
/** Something the studio must serve for an option (or one of its values) to be offered. */
export type UserOptionRequirement = "openreel";

export interface UserOptionChoice<V extends string> {
  value: V;
  /** Translation key of the value's label; `label` instead for names that are never translated. */
  labelKey?: string;
  label?: string;
  requires?: UserOptionRequirement;
}

export interface UserOptionDef<V extends string = string> {
  group: UserOptionGroup;
  labelKey: string;
  descriptionKey?: string;
  /** Key in the server's options object. */
  key: keyof StudioUserOptions;
  choices: readonly UserOptionChoice<V>[];
  default: V;
  /** The whole option is shown only where the studio serves this. */
  requires?: UserOptionRequirement;
}

function studioOption<const K extends keyof StudioUserOptions>(
  key: K,
  def: Omit<UserOptionDef<NonNullable<StudioUserOptions[K]>>, "key">,
): UserOptionDef<NonNullable<StudioUserOptions[K]>> {
  return { ...def, key };
}

// ---------- registry ----------

export const USER_OPTIONS = {
  default_editor: studioOption("default_editor", {
    group: "workflow",
    labelKey: "dashboard:options_default_editor",
    descriptionKey: "dashboard:options_default_editor_desc",
    choices: [
      { value: "arcreel", labelKey: "dashboard:options_default_editor_arcreel" },
      { value: "openreel", label: EDITOR_BRAND, requires: "openreel" },
    ],
    // YouReel (owner 2026-11-16): OpenReel is every member's editor; the built-in one is the fallback a member can
    // choose here, and what opens wherever OpenReel isn't served (useDefaultEditor)
    default: "openreel",
  }),
} satisfies Record<string, UserOptionDef>;

export type UserOptionId = keyof typeof USER_OPTIONS;
export type UserOptionValue<I extends UserOptionId> = (typeof USER_OPTIONS)[I]["default"];
export const USER_OPTION_IDS = Object.keys(USER_OPTIONS) as UserOptionId[];

// ---------- studio storage ----------

interface StudioOptionsState {
  /** Options the member has set; a missing key means the registry default. */
  values: StudioUserOptions;
  /** `failed` keeps the defaults; the next consumer that mounts asks again. */
  status: "idle" | "loading" | "ready" | "failed";
  load: () => Promise<void>;
  save: <K extends keyof StudioUserOptions>(key: K, value: NonNullable<StudioUserOptions[K]>) => Promise<void>;
}

export const useStudioOptionsStore = create<StudioOptionsState>((set, get) => ({
  values: {},
  status: "idle",

  load: async () => {
    const { status } = get();
    if (status === "loading" || status === "ready") return;
    set({ status: "loading" });
    try {
      const stored = await API.getUserOptions();
      // A change made while the request was in flight wins over the older stored value
      set((state) => ({ values: { ...stored, ...state.values }, status: "ready" }));
    } catch (err) {
      console.warn("[user-options] load failed; using defaults", err);
      set({ status: "failed" });
    }
  },

  save: async (key, value) => {
    const previous = get().values[key];
    set((state) => ({ values: { ...state.values, [key]: value } }));
    try {
      await API.updateUserOptions({ [key]: value });
    } catch (err) {
      console.warn("[user-options] save failed", err);
      // Roll back only if no newer change to the same option came in meanwhile
      if (get().values[key] === value) {
        set((state) => {
          const values = { ...state.values };
          if (previous === undefined) delete values[key];
          else values[key] = previous;
          return { values };
        });
      }
      useAppStore.getState().pushToast(i18n.t("dashboard:options_save_failed"), "error");
    }
  },
}));

// ---------- hooks ----------

/** Current value of an option and its setter. Options show their default until the server has answered. */
export function useUserOption<I extends UserOptionId>(
  id: I,
): readonly [UserOptionValue<I>, (value: UserOptionValue<I>) => void] {
  const def: UserOptionDef = USER_OPTIONS[id];
  const key = def.key;
  const stored = useStudioOptionsStore((s) => s.values[key]);
  const load = useStudioOptionsStore((s) => s.load);
  const save = useStudioOptionsStore((s) => s.save);

  useEffect(() => {
    void load();
  }, [load]);

  const setValue = useCallback(
    // The registry types the value per key; the store's generic cannot narrow `key`
    (value: UserOptionValue<I>) => void save(key, value as never),
    [key, save],
  );

  const value = def.choices.some((choice) => choice.value === stored) ? stored : def.default;
  return [value as UserOptionValue<I>, setValue] as const;
}

/** What the studio serves for options that need it; null while it is still being found out. */
export function useUserOptionRequirements(): Record<UserOptionRequirement, boolean | null> {
  return { openreel: useOpenReelAvailable() };
}

/**
 * The editor the Edit route opens. Falls back to the built-in one while OpenReel isn't served; `ready` turns true once
 * both the studio options and the OpenReel probe have answered (the editor won't change after that on its own).
 */
export function useDefaultEditor(): { editor: UserOptionValue<"default_editor">; ready: boolean } {
  const [chosen] = useUserOption("default_editor");
  const openreel = useOpenReelAvailable();
  const status = useStudioOptionsStore((s) => s.status);
  const loaded = status === "ready" || status === "failed";
  const editor = chosen === "openreel" && openreel ? "openreel" : "arcreel";
  return { editor, ready: loaded && (chosen !== "openreel" || openreel !== null) };
}
