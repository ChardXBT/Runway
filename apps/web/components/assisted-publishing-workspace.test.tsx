import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AssistedPublishingWorkspace } from "@/components/assisted-publishing-workspace";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const SAMPLE_ITEM = {
  proposal_id: 7,
  created_at: "2026-12-23T00:00:00Z",
  status: "ready",
  platform: "instagram",
  format: "image",
  caption: "Test caption",
  hashtags: ["#runway"],
  image_url: "/media/sample.jpg",
  visual_direction: "Clean studio shot",
  rationale: "High engagement",
  published_at: null,
  published_url: null,
  notes: null,
};

describe("AssistedPublishingWorkspace fetch timeout", () => {
  it("passes an AbortSignal timeout when downloading an image and shows failure state on TimeoutError", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      expect(init?.signal).toBeInstanceOf(AbortSignal);
      return Promise.reject(new DOMException("The operation timed out.", "TimeoutError"));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<AssistedPublishingWorkspace items={[SAMPLE_ITEM as never]} />);
    fireEvent.click(screen.getByRole("button", { name: /download exact image/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /download failed/i })).toBeTruthy();
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
