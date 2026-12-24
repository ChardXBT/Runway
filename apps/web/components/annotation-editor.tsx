"use client";

import { FormEvent, useEffect, useRef, useState } from "react";

import { API_URL } from "@/lib/api";
import {
  actionError,
  hasUncertainOutcome,
  readApiJson,
} from "@/lib/client-api";
import { isRecord } from "@/lib/guards";
import {
  localJobHasUncertainOutcome,
  localJobIsPending,
  type LocalJobView,
} from "@/lib/local-job";

type Annotation = {
  effective: {
    franchise?: string | null;
    visible_characters?: string[];
    scene_description?: string;
    composition?: string;
    tone?: string;
  };
  review_status: string;
};

type AnnotationFields = {
  franchise: string | null;
  characters: string[];
  scene_description: string;
  composition: string;
  tone: string;
};

type AnnotationJobOperation = "load" | "save" | "check";
type AnnotationJobView = LocalJobView<AnnotationJobOperation, Annotation>;

function isAnnotation(value: unknown): value is Annotation {
  if (!isRecord(value) || !isRecord(value.effective)) return false;
  const effective = value.effective;
  return (
    (effective.franchise === undefined ||
      effective.franchise === null ||
      typeof effective.franchise === "string") &&
    (effective.visible_characters === undefined ||
      (Array.isArray(effective.visible_characters) &&
        effective.visible_characters.every(
          (character) => typeof character === "string",
        ))) &&
    (effective.scene_description === undefined ||
      typeof effective.scene_description === "string") &&
    (effective.composition === undefined ||
      typeof effective.composition === "string") &&
    (effective.tone === undefined || typeof effective.tone === "string") &&
    typeof value.review_status === "string"
  );
}

function annotationMatchesFields(
  annotation: Annotation,
  fields: AnnotationFields,
) {
  const effective = annotation.effective;
  return (
    (effective.franchise ?? null) === fields.franchise &&
    JSON.stringify(effective.visible_characters ?? []) ===
      JSON.stringify(fields.characters) &&
    (effective.scene_description ?? "") === fields.scene_description &&
    (effective.composition ?? "") === fields.composition &&
    (effective.tone ?? "") === fields.tone
  );
}

export function AnnotationEditor({ postId }: { postId: number }) {
  // An unsaved form and in-flight reconciliation belong to one post.
  return <AnnotationEditorRecord key={postId} postId={postId} />;
}

function AnnotationEditorRecord({ postId }: { postId: number }) {
  const [job, setJob] = useState<AnnotationJobView>({
    kind: "pending",
    operation: "load",
    message: "Loading annotation…",
    value: null,
    uncertainOutcome: false,
  });
  const actionLock = useRef(false);
  const lastAttempt = useRef<AnnotationFields | null>(null);
  const saving =
    localJobIsPending(job, "save") || localJobIsPending(job, "check");
  const uncertain = localJobHasUncertainOutcome(job);
  const statusIsError = job.kind === "error";
  const status = job.message;
  const annotation = job.value;

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch(`${API_URL}/api/annotations/${postId}`, {
          signal: controller.signal,
        });
        const value = await readApiJson(response, {
          validate: isAnnotation,
          failureMessage: "Run historical analysis to create this annotation.",
          malformedMessage:
            "The annotation response was unreadable. Reload before editing this record.",
        });
        if (controller.signal.aborted) return;
        setJob({
          kind: "success",
          operation: "load",
          message: "",
          value,
        });
      } catch (error) {
        if (controller.signal.aborted) return;
        const message = actionError(
          error,
          "Run historical analysis to create this annotation.",
        );
        setJob((current) => ({
          kind: "error",
          operation: "load",
          message,
          value: current.value,
          uncertainOutcome: localJobHasUncertainOutcome(current),
        }));
      }
    }
    void load();
    return () => controller.abort();
  }, [postId]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (actionLock.current || uncertain) return;
    const data = new FormData(event.currentTarget);
    const fields: AnnotationFields = {
      franchise: String(data.get("franchise") || "") || null,
      characters: String(data.get("characters") || "")
        .split(",")
        .map((value) => value.trim())
        .filter(Boolean),
      scene_description: String(data.get("scene_description") || ""),
      composition: String(data.get("composition") || ""),
      tone: String(data.get("tone") || ""),
    };
    lastAttempt.current = fields;
    actionLock.current = true;
    setJob((current) => ({
      kind: "pending",
      operation: "save",
      message: "Saving…",
      value: current.value,
      uncertainOutcome: false,
    }));
    try {
      const response = await fetch(`${API_URL}/api/annotations/${postId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          fields,
          review_note: "Reviewed in the local catalogue annotation editor.",
        }),
        signal: AbortSignal.timeout(15_000),
      });
      const saved = await readApiJson(response, {
        validate: isAnnotation,
        failureMessage: "Correction could not be saved.",
      });
      setJob({
        kind: "success",
        operation: "save",
        message:
          "Review saved. Any correction overlays preserve the original model output.",
        value: saved,
      });
    } catch (error) {
      const uncertainOutcome = hasUncertainOutcome(error);
      const message = actionError(
        error,
        "Correction could not be saved. Your entries are preserved.",
        "The save response could not be verified. Your entries are preserved; reload before trying again.",
      );
      setJob((current) => ({
        kind: "error",
        operation: "save",
        message,
        value: current.value,
        uncertainOutcome,
      }));
    } finally {
      actionLock.current = false;
    }
  }

  async function reconcile() {
    if (actionLock.current || !lastAttempt.current) return;
    actionLock.current = true;
    setJob((current) => ({
      kind: "pending",
      operation: "check",
      message: "Checking the saved annotation…",
      value: current.value,
      uncertainOutcome: localJobHasUncertainOutcome(current),
    }));
    try {
      const response = await fetch(`${API_URL}/api/annotations/${postId}`, {
        cache: "no-store",
      });
      const saved = await readApiJson(response, {
        validate: isAnnotation,
        failureMessage: "The saved annotation could not be checked.",
        malformedMessage:
          "The saved annotation response was unreadable. Your entries are still preserved.",
      });
      if (annotationMatchesFields(saved, lastAttempt.current)) {
        setJob({
          kind: "success",
          operation: "check",
          message: "Save verified. The reviewed annotation is stored.",
          value: saved,
        });
      } else {
        setJob({
          kind: "error",
          operation: "check",
          message:
            "The save did not take effect. Your unsaved entries are still here; review them and try again.",
          value: saved,
          uncertainOutcome: false,
        });
      }
    } catch (error) {
      const message = actionError(
        error,
        "The saved annotation could not be checked. Your entries are still preserved.",
      );
      setJob((current) => ({
        kind: "error",
        operation: "check",
        message,
        value: current.value,
        uncertainOutcome: localJobHasUncertainOutcome(current),
      }));
    } finally {
      actionLock.current = false;
    }
  }

  if (!annotation) {
    return (
      <section className="panel" aria-busy={!statusIsError}>
        <h2>Annotation</h2>
        <p role={statusIsError ? "alert" : "status"}>{status}</p>
      </section>
    );
  }
  const current = annotation.effective;
  return (
    <form
      className="panel annotation-form"
      onSubmit={save}
      aria-busy={saving}
    >
      <div className="section-heading">
        <div><p className="eyebrow">Reviewed overlay</p><h2>Annotation</h2></div>
        <span className="pill">{annotation.review_status}</span>
      </div>
      <label><span>Franchise / show</span><input className="field" name="franchise" defaultValue={current.franchise ?? ""} disabled={saving || uncertain} /></label>
      <label><span>Characters, comma separated</span><input className="field" name="characters" defaultValue={(current.visible_characters ?? []).join(", ")} disabled={saving || uncertain} /></label>
      <label><span>Scene description</span><textarea name="scene_description" rows={3} defaultValue={current.scene_description ?? ""} disabled={saving || uncertain} /></label>
      <div className="two-fields">
        <label><span>Composition</span><input className="field" name="composition" defaultValue={current.composition ?? ""} disabled={saving || uncertain} /></label>
        <label><span>Tone</span><input className="field" name="tone" defaultValue={current.tone ?? ""} disabled={saving || uncertain} /></label>
      </div>
      <div className="form-actions">
        <button className="button" type="submit" disabled={saving || uncertain}>
          {saving ? "Saving review…" : "Save review"}
        </button>
        {uncertain && (
          <button
            type="button"
            className="text-link"
            onClick={reconcile}
            disabled={saving}
          >
            Check saved state
          </button>
        )}
        <small role={statusIsError ? "alert" : "status"}>{status}</small>
      </div>
    </form>
  );
}
