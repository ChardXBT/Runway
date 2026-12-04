export type LocalJobPending<Operation extends string, Value> = {
  kind: "pending";
  operation: Operation;
  message: string;
  value: Value | null;
  uncertainOutcome: boolean;
};

export type LocalJobSuccess<Operation extends string, Value> = {
  kind: "success";
  operation: Operation;
  message: string;
  value: Value;
};

export type LocalJobError<Operation extends string, Value> = {
  kind: "error";
  operation: Operation;
  message: string;
  value: Value | null;
  uncertainOutcome: boolean;
};

export type LocalJobView<Operation extends string, Value> =
  | LocalJobPending<Operation, Value>
  | LocalJobSuccess<Operation, Value>
  | LocalJobError<Operation, Value>;

export function localJobHasUncertainOutcome<Operation extends string, Value>(
  job: LocalJobView<Operation, Value>,
) {
  if (job.kind === "success") return false;
  return job.uncertainOutcome;
}

export function localJobIsPending<Operation extends string, Value>(
  job: LocalJobView<Operation, Value>,
  operation: Operation,
) {
  return job.kind === "pending" && job.operation === operation;
}
