import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DirectorLink, resetDirectorProbeForTests } from "./DirectorLink";

function answer(ok: boolean, body: string) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status: ok ? 200 : 404 })));
}

describe("DirectorLink", () => {
  afterEach(() => {
    resetDirectorProbeForTests();
    vi.unstubAllGlobals();
  });

  it("links to Director when this host serves it", async () => {
    answer(true, "<html><head><title>YouReel Director</title></head></html>");
    render(<DirectorLink />);
    const link = await screen.findByRole("link", { name: /YouReel Director/ });
    expect(link).toHaveAttribute("href", "/director/");
  });

  it("shows nothing when Director isn't served (404)", async () => {
    answer(false, "not found");
    const { container } = render(<DirectorLink />);
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("shows nothing when the page answers but isn't Director", async () => {
    answer(true, "<html><head><title>Something else</title></head></html>");
    const { container } = render(<DirectorLink />);
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
