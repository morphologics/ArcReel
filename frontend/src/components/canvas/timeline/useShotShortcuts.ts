import type { RefObject } from "react";
import { useHotkeys } from "@/preferences/hotkeys";

export { isApplePlatform } from "@/preferences/hotkeys";

interface ShotShortcutsOptions {
  rootRef: RefObject<HTMLElement | null>;
  onPrev: () => void;
  onNext: () => void;
  onSave?: () => void;
  navDisabled: boolean;
}

/**
 * Storyboard shortcuts on the hot key registry (`storyboard` scope; defaults J / K switch to the next and previous
 * shot, ⌘S / Ctrl+S saves the current shot, also inside text fields). Bindings come from this device's Hot keys
 * settings; the rules (popovers, IME composition, typing targets, modifiers) are the dispatcher's, see `useHotkeys`.
 */
export function useShotShortcuts({ rootRef, onPrev, onNext, onSave, navDisabled }: ShotShortcutsOptions): void {
  useHotkeys("storyboard", {
    rootRef,
    handlers: {
      "storyboard.prev_shot": navDisabled ? undefined : onPrev,
      "storyboard.next_shot": navDisabled ? undefined : onNext,
      "storyboard.save_shot": onSave,
    },
  });
}
