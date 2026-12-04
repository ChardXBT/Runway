# Offline publishing operation projection

This note records the bounded model used to re-verify duplicate-operation exclusion for
successive YouTube publishing generations. It is evidence for issue #220. It is not a proof
of the whole production system and it does not exercise YouTube, OAuth, browser-profile
leases, token storage, active learning, or token quarantine.

## Modeled boundary

A **job generation** means one `PublishAttempt` row for one fixed logical operation: the
same proposal payload and publisher. A retry after a definite pre-submission failure is a
new generation. A manual resume of a blocked pre-send generation is not a new generation.

The abstract projection deliberately compresses implementation detail:

| Abstract projection | Concrete `PublishAttemptStatus` values |
| --- | --- |
| `QUEUED` | `prepared`, `queued`, `blocked_session` |
| `PROCESSING` | `submitting` |
| `COMPLETE` | `verified`, `failed_before_submission`, `expired`, `invalidated`, `superseded` |
| `STALE` / externally uncertain | `submitted_unverified`, corrupt/read-only `unknown` |

`submitted_unverified` is terminal in the concrete state machine, but it is intentionally
treated as an externally uncertain generation in this projection because the excluded
operation is an automatic duplicate submission, not every possible future operator action.
A read-only verification path may resolve the evidence; ordinary requeue must not silently
create a duplicate external send. Corrupt rows resolving to `UNKNOWN` fail closed in the
same way.

## State and bounds

The executable model is in `tests/unit/test_publish_operation_projection.py`. Each modeled
generation records:

- projection phase (`ABSENT`, `QUEUED`, `PROCESSING`, `COMPLETE`, or `STALE`),
- claimant worker (`w0` or `w1`, or no owner),
- whether the external send side effect occurred,
- whether a receipt is absent, partial (`submitted=True`, `verified=False`), or verified,
- the recorded outcome (`none`, `failed_before_submission`, `verified`,
  `unverified` for the concrete `submitted_unverified` outcome, or `void_before_submission`
  for superseded, expired, or invalidated pre-send endings),
- whether late evidence arrived after stale recovery.

The finite bounds are one logical fixed-payload operation, at most three generations, two
independent workers, and one outstanding receipt per generation. Three generations are
sufficient to exercise a first attempt, one ordinary retry successor, and one additional
successor; enqueue beyond that explicit finite bound is disabled rather than silently
treated as unbounded retry capacity.

For these bounds the exhaustive explorer reaches **106 states** and **154 effectful edges**.
Across every reached state, at most one generation is active (`QUEUED` or `PROCESSING`),
at most one external send is recorded across the entire generation chain, and no more than
three generations exist.

## Assumptions

1. Queue creation and state advances use the database's conditional/unique-row mechanisms;
   independent workers can race, but a loser cannot overwrite an already advanced row.
2. The browser adapter honestly reports post-click ambiguity. In particular, the real
   adapter marks a submission as externally ambiguous before the final click and returns
   `submitted=True, verified=False` for failures after that point instead of raising an
   ordinary pre-send failure. Therefore an exception classified as
   `failed_before_submission` means no external send occurred. The baseline did not fully
   satisfy this assumption for browser-cleanup exceptions; see the counterexample note below.
3. The model excludes cancellation and cross-process browser-profile lease loss. That
   overlapping boundary is tracked by open issues #124/#125 and pull requests #140/#141
   around persistent-profile browser serialization and cancellation lease ownership; it is
   not claimed here.
4. OAuth, token storage, active-learning selection, token quarantine, live YouTube behavior,
   deployment, account state, and spending decisions are outside the model.
5. “Partial receipt” means an adapter receipt with `submitted=True` and `verified=False`,
   whether or not external identifiers or screenshots are present. It is evidence of possible
   external success, not a safely retryable pre-submission failure.

## Checked properties

The exhaustive model checks these safety properties in every reached state and on every
enqueue edge:

- there is never more than one active generation;
- there is never more than one external send across all generations;
- generation order is append-only and terminal generations are immutable;
- no new generation is enqueued while an existing generation is active or externally
  uncertain;
- no new generation is enqueued after a verified external completion;
- a failed generation may be retried only when its outcome is
  `failed_before_submission` and it has no external send;
- late receipts after stale recovery are recorded as evidence and do not reopen or mutate
  the settled generation.

The witnesses checked by the executable model include:

- **ordinary retry:** enqueue → worker `w0` claims → definite pre-send failure → enqueue a
  successor → worker `w1` claims → verified send → settle receipt. The first generation is
  complete with no send; exactly one send occurs in the successor.
- **partial/stale receipt:** worker `w0` sends but verification is inconclusive, stale
  recovery closes the generation as uncertain, late evidence is retained, and enqueue is
  disabled. No duplicate external send occurs.
- **mutant counterexample:** if the singleton-enqueue guard is removed, two enqueue actions
  can produce two simultaneous queued generations. This demonstrates why the guard is a
  load-bearing model assumption. It is **not** a counterexample in the current
  implementation.

No ordinary correctness counterexample was found within the stated bounds and assumptions.

## Baseline adapter counterexample and correction

The implementation review found one concrete violation of the adapter-honesty assumption in
the starting revision. `_schedule_sync` marked the operation as submitted immediately before
the final Schedule click, but an exception raised by browser cleanup or Playwright shutdown
after that click could still escape the adapter. `YouTubeBrowserPublisher` classifies adapter
exceptions as `failed_before_submission`, so that escape could have made an externally
ambiguous submission eligible for an ordinary retry.

`tests/unit/test_publisher_chrome.py::test_schedule_cleanup_failure_after_click_is_an_unverified_submission`
is the minimal offline counterexample: it drives the adapter through a fake successful click
and then makes browser cleanup fail. On the starting revision it failed by raising the
cleanup error. The correction in this revision keeps post-click cleanup/shutdown exceptions
inside the adapter contract by returning `submitted=True, verified=False`; cleanup errors
before the click still propagate as pre-send failures. This regression is implementation
evidence for the model assumption, not part of the finite abstract state count.

No further ordinary correctness counterexample is currently known within the stated bounds
and assumptions.

## Implementation evidence and non-guarantees

The abstract model is anchored by executable integration coverage in
`tests/integration/test_youtube_publisher.py`, using `FakeYouTubeAdapter` and an offline
projection adapter. That coverage exercises duplicate enqueue requests, a definite pre-send
retry, a partial/unverified receipt followed by read-only verification, interrupted stale
recovery, blocked-session resume on the same generation, and the normal Lineup retry API
entry point with a patched offline adapter.

Prior merged implementation fixes provide the concrete mechanisms behind the assumptions:
atomic queue creation and claiming, conditional compare-and-set state transitions,
interrupted-submission recovery, browser-attempt serialization, race-safe manual
verification, and verification lineage. Those implementation tests are evidence for the
modeled mechanisms, but the finite model does not prove all database interleavings, browser
behavior, deployment configurations, cancellation paths, live service behavior, or future
code changes. In particular, a whole-system duplicate-publication guarantee cannot be
inferred from this finite offline model.

## Verification record

Exact commands and counts for this revision are recorded in the issue/fleet report rather
than duplicated here, so the documentation cannot drift into stale test-count claims.
