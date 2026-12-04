import { describe, expect, it } from "vitest";

import {
  indexProposalsByLocalDate,
  proposalSlotMs,
  sortProposalsBySlot,
  sortProposalsBySlotDescending,
} from "./lineup";

function slotted(iso: string, label: string) {
  return {
    planned_publish_at: iso,
    scheduled_publish_at: iso,
    label,
  };
}

describe("lineup list derivations", () => {
  it("sorts ascending by the effective slot and keeps equal slots in input order", () => {
    const firstTie = slotted("2026-08-08T14:00:00Z", "first tie");
    const later = slotted("2026-08-09T14:00:00Z", "later");
    const secondTie = slotted("2026-08-08T14:00:00Z", "second tie");
    const earlier = slotted("2026-08-07T14:00:00Z", "earlier");

    expect(sortProposalsBySlot([firstTie, later, secondTie, earlier])).toEqual([
      earlier,
      firstTie,
      secondTie,
      later,
    ]);
  });

  it("sorts descending without reversing the input order of equal slots", () => {
    const firstTie = slotted("2026-08-08T14:00:00Z", "first tie");
    const newer = slotted("2026-08-09T14:00:00Z", "newer");
    const secondTie = slotted("2026-08-08T14:00:00Z", "second tie");
    const older = slotted("2026-08-07T14:00:00Z", "older");

    expect(
      sortProposalsBySlotDescending([firstTie, newer, secondTie, older]),
    ).toEqual([newer, firstTie, secondTie, older]);
  });

  it("uses the scheduled slot before the planned slot", () => {
    const item = {
      planned_publish_at: "2026-08-08T14:00:00Z",
      scheduled_publish_at: "2026-08-10T14:00:00Z",
    };

    expect(proposalSlotMs(item)).toBe(Date.parse("2026-08-10T14:00:00Z"));
  });

  it("indexes posts by configured local date without dropping same-date collisions", () => {
    const morning = slotted("2026-08-08T14:00:00Z", "morning");
    const evening = slotted("2026-08-09T01:30:00Z", "evening");
    const nextDay = slotted("2026-08-09T14:00:00Z", "next day");
    const invalid = slotted("not-a-date", "invalid");

    const index = indexProposalsByLocalDate(
      [morning, evening, nextDay, invalid],
      "America/Toronto",
    );

    expect(index.get("2026-08-08")).toEqual([morning, evening]);
    expect(index.get("2026-08-09")).toEqual([nextDay]);
    expect([...index.keys()]).toEqual(["2026-08-08", "2026-08-09"]);
  });
});
