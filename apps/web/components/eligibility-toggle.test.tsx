import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { EligibilityToggle } from "@/components/eligibility-toggle";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("EligibilityToggle", () => {
  it("passes an AbortSignal timeout to eligibility PATCH requests", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ is_training_eligible: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<EligibilityToggle postId={42} initial={true} />);
    fireEvent.click(screen.getByRole("button"));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined;
    expect(init?.method).toBe("PATCH");
    expect(init?.signal).toBeInstanceOf(AbortSignal);
  });
});
