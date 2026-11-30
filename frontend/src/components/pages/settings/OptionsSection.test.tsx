import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { API } from "@/api";
import { resetOpenReelProbeForTests } from "@/components/canvas/edit/open-in-openreel";
import { EDITOR_BRAND } from "@/branding";
import { CLIP_DRAG_STORAGE_KEY, EDITOR_OWN_TAB_STORAGE_KEY, useStudioOptionsStore } from "@/preferences/user-options";

import { OptionsSection } from "./OptionsSection";

function serveOpenReel(served: boolean) {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(served ? "<title>OpenReel</title>" : "<title>Studio</title>", { status: 200 }),
  );
}

describe("OptionsSection", () => {
  beforeEach(() => {
    useStudioOptionsStore.setState(useStudioOptionsStore.getInitialState(), true);
    resetOpenReelProbeForTests();
    vi.spyOn(API, "getUserOptions").mockResolvedValue({});
    vi.spyOn(API, "listClientErrors").mockResolvedValue({ entries: [], kept: 1000 });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("where the editor is not served, its options are not listed and the default editor offers only the built-in one", async () => {
    serveOpenReel(false);
    const user = userEvent.setup();
    render(<OptionsSection />);
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());

    expect(screen.queryByRole("heading", { name: EDITOR_BRAND })).not.toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "默认编辑器" }));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByRole("option").map((option) => option.textContent)).toEqual(["内置编辑器"]);
  });

  it("served OpenReel is the default editor; the built-in one can be chosen as the fallback and is saved", async () => {
    serveOpenReel(true);
    const update = vi.spyOn(API, "updateUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    const user = userEvent.setup();
    render(<OptionsSection />);

    expect(await screen.findByRole("heading", { name: EDITOR_BRAND })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "默认编辑器" })).toHaveTextContent(EDITOR_BRAND);
    await user.click(screen.getByRole("combobox", { name: "默认编辑器" }));
    await user.click(await screen.findByRole("option", { name: "内置编辑器" }));

    expect(update).toHaveBeenCalledWith({ default_editor: "arcreel" });
    expect(screen.getByRole("combobox", { name: "默认编辑器" })).toHaveTextContent("内置编辑器");
  });

  it("drag on clips set to move writes the key the editor reads", async () => {
    serveOpenReel(true);
    const user = userEvent.setup();
    render(<OptionsSection />);

    await user.click(await screen.findByRole("combobox", { name: "在片段上拖动" }));
    await user.click(await screen.findByRole("option", { name: "立即移动片段" }));

    expect(window.localStorage.getItem(CLIP_DRAG_STORAGE_KEY)).toBe("move");
  });

  it("the own-tab switch is on by default and is saved on this device when turned off", async () => {
    serveOpenReel(false);
    const user = userEvent.setup();
    render(<OptionsSection />);

    const toggle = screen.getByRole("switch", { name: "在单独的标签页中打开编辑器" });
    expect(toggle).toBeChecked();
    await user.click(toggle);

    expect(toggle).not.toBeChecked();
    expect(window.localStorage.getItem(EDITOR_OWN_TAB_STORAGE_KEY)).toBe("off");
  });

  it("the mode is Advanced by default and explains Easy", async () => {
    serveOpenReel(false);
    render(<OptionsSection />);

    expect(screen.getByRole("combobox", { name: "模式" })).toHaveTextContent("进阶");
    expect(screen.getByText(/简易模式会随功能逐步适配/)).toBeInTheDocument();
  });
});
