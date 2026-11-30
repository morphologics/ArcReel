import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { API } from "@/api";
import { resetOpenReelProbeForTests } from "@/components/canvas/edit/open-in-openreel";
import { useAppStore } from "@/stores/app-store";

import { useDefaultEditor, useStudioOptionsStore, useUserOption } from "./user-options";

function serveOpenReel(served: boolean) {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(served ? "<title>OpenReel</title>" : "<title>Studio</title>", { status: 200 }),
  );
}

beforeEach(() => {
  useStudioOptionsStore.setState(useStudioOptionsStore.getInitialState(), true);
  useAppStore.setState({ toast: null });
  resetOpenReelProbeForTests();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("studio options saved on the server", () => {
  it("shows the default until the server answers, then the stored value", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    const { result } = renderHook(() => useUserOption("default_editor"));
    expect(result.current[0]).toBe("openreel");
    await waitFor(() => expect(result.current[0]).toBe("arcreel"));
  });

  it("saves a change with only that key and shows it at once", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({});
    const update = vi.spyOn(API, "updateUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    const { result } = renderHook(() => useUserOption("default_editor"));
    await waitFor(() => expect(useStudioOptionsStore.getState().status).toBe("ready"));

    act(() => result.current[1]("arcreel"));

    expect(result.current[0]).toBe("arcreel");
    expect(update).toHaveBeenCalledWith({ default_editor: "arcreel" });
  });

  it("a failed save goes back to the previous value and says so", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    vi.spyOn(API, "updateUserOptions").mockRejectedValue(new Error("offline"));
    const { result } = renderHook(() => useUserOption("default_editor"));
    await waitFor(() => expect(useStudioOptionsStore.getState().status).toBe("ready"));

    await act(async () => {
      result.current[1]("openreel");
    });

    await waitFor(() => expect(result.current[0]).toBe("arcreel"));
    expect(useAppStore.getState().toast).toMatchObject({ tone: "error" });
  });
});

describe("useDefaultEditor", () => {
  it("opens the built-in editor when OpenReel is chosen but this studio doesn't serve it", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({ default_editor: "openreel" });
    serveOpenReel(false);
    const { result } = renderHook(() => useDefaultEditor());

    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.editor).toBe("arcreel");
  });

  it("opens OpenReel when it is chosen and served", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({ default_editor: "openreel" });
    serveOpenReel(true);
    const { result } = renderHook(() => useDefaultEditor());

    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.editor).toBe("openreel");
  });

  it("is ready with the default, OpenReel, even when the options can't be loaded", async () => {
    vi.spyOn(API, "getUserOptions").mockRejectedValue(new Error("offline"));
    serveOpenReel(true);
    const { result } = renderHook(() => useDefaultEditor());

    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.editor).toBe("openreel");
  });

  it("a member who never chose gets OpenReel where it is served, the built-in editor elsewhere", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({});
    serveOpenReel(true);
    const served = renderHook(() => useDefaultEditor());
    await waitFor(() => expect(served.result.current.ready).toBe(true));
    expect(served.result.current.editor).toBe("openreel");
    served.unmount();

    resetOpenReelProbeForTests();
    useStudioOptionsStore.setState(useStudioOptionsStore.getInitialState(), true);
    serveOpenReel(false);
    const notServed = renderHook(() => useDefaultEditor());
    await waitFor(() => expect(notServed.result.current.ready).toBe(true));
    expect(notServed.result.current.editor).toBe("arcreel");
  });

  it("the built-in editor, once chosen, opens even where OpenReel is served", async () => {
    vi.spyOn(API, "getUserOptions").mockResolvedValue({ default_editor: "arcreel" });
    serveOpenReel(true);
    const { result } = renderHook(() => useDefaultEditor());

    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.editor).toBe("arcreel");
  });
});
