import { describe, expect, it } from "vitest";

import {
  localJobHasUncertainOutcome,
  localJobIsPending,
  type LocalJobView,
} from "./local-job";

type TestOperation = "load" | "save" | "check";
type TestJob = LocalJobView<TestOperation, { saved: boolean }>;

describe("LocalJobView", () => {
  it("narrows outcome uncertainty by kind without casts", () => {
    const pending: TestJob = {
      kind: "pending",
      operation: "save",
      message: "Saving…",
      value: null,
      uncertainOutcome: false,
    };
    const success: TestJob = {
      kind: "success",
      operation: "save",
      message: "Saved.",
      value: { saved: true },
    };
    const error: TestJob = {
      kind: "error",
      operation: "save",
      message: "Save failed.",
      value: null,
      uncertainOutcome: true,
    };

    expect(localJobHasUncertainOutcome(pending)).toBe(false);
    expect(localJobHasUncertainOutcome(success)).toBe(false);
    expect(localJobHasUncertainOutcome(error)).toBe(true);
  });

  it("distinguishes pending operations from completed jobs", () => {
    const savePending: TestJob = {
      kind: "pending",
      operation: "save",
      message: "Saving…",
      value: null,
      uncertainOutcome: false,
    };
    const loadPending: TestJob = {
      ...savePending,
      operation: "load",
    };
    const success: TestJob = {
      kind: "success",
      operation: "save",
      message: "Saved.",
      value: { saved: true },
    };

    expect(localJobIsPending(savePending, "save")).toBe(true);
    expect(localJobIsPending(loadPending, "save")).toBe(false);
    expect(localJobIsPending(success, "save")).toBe(false);
  });

  it("requires success values and explicit uncertainty in incomplete states", () => {
    // @ts-expect-error success jobs must carry the verified value.
    const missingSuccessValue: TestJob = {
      kind: "success",
      operation: "save",
      message: "Saved.",
    };
    // @ts-expect-error pending jobs must declare whether they are recovering uncertain work.
    const missingPendingUncertainty: TestJob = {
      kind: "pending",
      operation: "check",
      message: "Checking…",
      value: null,
    };
    // @ts-expect-error error jobs must declare whether the mutation outcome is uncertain.
    const missingErrorUncertainty: TestJob = {
      kind: "error",
      operation: "save",
      message: "Save failed.",
      value: null,
    };

    expect(missingSuccessValue.kind).toBe("success");
    expect(missingPendingUncertainty.kind).toBe("pending");
    expect(missingErrorUncertainty.kind).toBe("error");
  });
});
