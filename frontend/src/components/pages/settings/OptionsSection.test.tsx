import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { API } from "@/api";
import { EDITOR_BRAND } from "@/branding";
import { resetOpenReelProbeForTests } from "@/components/canvas/edit/open-in-openreel";
import { useStudioOptionsStore } from "@/preferences/user-options";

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
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("offers only the built-in editor where the studio doesn't serve the editor", async () => {
    serveOpenReel(false);
    const user = userEvent.setup();
    render(<OptionsSection />);
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());

    await user.click(screen.getByRole("combobox", { name: "默认编辑器" }));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByRole("option").map((option) => option.textContent)).toEqual(["内置编辑器"]);
  });

  it("the editor is the default where it is served; the built-in one can be chosen as the fallback and is saved", async () => {
    serveOpenReel(true);
    const update = vi.spyOn(API, "updateUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    const user = userEvent.setup();
    render(<OptionsSection />);
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());

    await waitFor(() => expect(screen.getByRole("combobox", { name: "默认编辑器" })).toHaveTextContent(EDITOR_BRAND));
    await user.click(screen.getByRole("combobox", { name: "默认编辑器" }));
    await user.click(await screen.findByRole("option", { name: "内置编辑器" }));

    expect(update).toHaveBeenCalledWith({ default_editor: "arcreel" });
    expect(screen.getByRole("combobox", { name: "默认编辑器" })).toHaveTextContent("内置编辑器");
  });
});
