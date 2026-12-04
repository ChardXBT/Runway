import { cleanup, fireEvent, render } from "@testing-library/react";
import { bench } from "vitest";

import { zonedScheduleIso } from "@/lib/datetime";
import type { LineupSchedule, Proposal } from "@/lib/types";
import { LineupCalendar } from "./lineup-calendar";

const BENCHMARK_OPTIONS = {
  time: 0,
  iterations: 40,
  warmupTime: 0,
  warmupIterations: 3,
};

function makeProposal(
  id: number,
  iso: string,
  status: Proposal["status"],
  caption: string,
): Proposal {
  return {
    id,
    generation_run_id: 1,
    planned_publish_at: iso,
    scheduled_publish_at: iso,
    status,
    candidate_image_id: id,
    backup_candidate_ids: [],
    recommended_caption: caption,
    alternative_captions: [],
    caption_rationale: "",
    caption_confidence: 0.9,
    caption_reference_post_ids: [],
    factual_uncertainty_warning: null,
    final_caption: caption,
    selection_reason: "",
    scores: { style: 0.8, novelty: 0.7, quality: 0.9 },
    closest_historical_matches: [],
    warnings: [],
    rights_decision: null,
    rights_reviewed_at: null,
    external_post_id: null,
    external_post_url: null,
    scheduled_verified_at: null,
    latest_publish_attempt: null,
    candidate: {
      original_url: null,
      preview_url: null,
      source_page_url: null,
      direct_image_url: null,
      source_domain: null,
      rights_status: "unknown",
      detected_topic: {},
    },
  };
}

function isoInToronto(year: number, month: number, day: number) {
  const date = `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
  const iso = zonedScheduleIso(date, "10:00", "America/Toronto");
  if (!iso) throw new Error(`invalid synthetic Toronto date: ${date}`);
  return iso;
}

function addDays(year: number, month: number, day: number, offset: number) {
  const date = new Date(Date.UTC(year, month - 1, day + offset));
  return {
    year: date.getUTCFullYear(),
    month: date.getUTCMonth() + 1,
    day: date.getUTCDate(),
  };
}

function syntheticLineup(totalPosts: number) {
  const scheduledCount = Math.ceil(totalPosts * 0.7);
  const publishedCount = totalPosts - scheduledCount;
  const scheduled = Array.from({ length: scheduledCount }, (_, index) => {
    const date = addDays(2026, 1, 15, index);
    return makeProposal(
      index + 1,
      isoInToronto(date.year, date.month, date.day),
      "internally_scheduled",
      `Synthetic scheduled post ${index + 1}`,
    );
  });
  const published = Array.from({ length: publishedCount }, (_, index) => {
    const date = addDays(2025, 11, 20, -index);
    return makeProposal(
      scheduledCount + index + 1,
      isoInToronto(date.year, date.month, date.day),
      "published",
      `Synthetic published post ${index + 1}`,
    );
  });
  const lineup: LineupSchedule = {
    generated_at: "2026-01-10T12:00:00-05:00",
    timezone: "America/Toronto",
    default_time: "10:00",
    posts_per_day: 1,
    coverage: scheduledCount,
    next_available_at: isoInToronto(
      addDays(2026, 1, 15, scheduledCount).year,
      addDays(2026, 1, 15, scheduledCount).month,
      addDays(2026, 1, 15, scheduledCount).day,
    ),
    scheduled,
  };
  return { lineup, published };
}

function renderSyntheticLineup(totalPosts: number) {
  const { lineup, published } = syntheticLineup(totalPosts);
  return render(
    <LineupCalendar
      initialLineup={lineup}
      initialPublished={published}
      publishingEnabled={false}
    />,
  );
}

for (const totalPosts of [60, 365, 1095]) {
  bench(
    `lineup mount+unmount ${totalPosts} posts`,
    () => {
      const view = renderSyntheticLineup(totalPosts);
      view.unmount();
      view.container.remove();
    },
    BENCHMARK_OPTIONS,
  );
}

for (const totalPosts of [365, 1095]) {
  let view: ReturnType<typeof renderSyntheticLineup> | undefined;
  let first: HTMLButtonElement | undefined;
  let last: HTMLButtonElement | undefined;
  let selectFirst = false;

  function teardownHarness() {
    view?.unmount();
    view?.container.remove();
    view = undefined;
    cleanup();
  }

  bench(
    `lineup selection update ${totalPosts} posts`,
    () => {
      selectFirst = !selectFirst;
      fireEvent.click((selectFirst ? first : last)!);
    },
    {
      ...BENCHMARK_OPTIONS,
      setup: () => {
        teardownHarness();
        view = renderSyntheticLineup(totalPosts);
        const upcoming = view.container.querySelector(
          '[aria-label="Upcoming posts"]',
        );
        const buttons = Array.from(
          upcoming?.querySelectorAll<HTMLButtonElement>("button") ?? [],
        );
        first = buttons[0];
        last = buttons.at(-1);
        selectFirst = false;
        if (!first || !last) {
          throw new Error("synthetic lineup did not render upcoming posts");
        }
      },
      teardown: teardownHarness,
    },
  );
}
