from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum

MAX_GENERATIONS = 3
WORKERS = (0, 1)


class ProjectionPhase(StrEnum):
    ABSENT = "absent"
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETE = "complete"
    STALE = "stale"


class ProjectionReceipt(StrEnum):
    NONE = "none"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"


class ProjectionOutcome(StrEnum):
    NONE = "none"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FAILED_BEFORE_SUBMISSION = "failed_before_submission"
    VOID_BEFORE_SUBMISSION = "void_before_submission"


class ProjectionAction(StrEnum):
    ENQUEUE = "enqueue"
    CLAIM_W0 = "claim_w0"
    CLAIM_W1 = "claim_w1"
    FAIL_BEFORE_SEND_W0 = "fail_before_send_w0"
    FAIL_BEFORE_SEND_W1 = "fail_before_send_w1"
    SEND_VERIFIED_W0 = "send_verified_w0"
    SEND_VERIFIED_W1 = "send_verified_w1"
    SEND_UNVERIFIED_W0 = "send_unverified_w0"
    SEND_UNVERIFIED_W1 = "send_unverified_w1"
    SETTLE_RECEIPT = "settle_receipt"
    RECOVER_STALE = "recover_stale"
    LATE_RECEIPT = "late_receipt"
    SUPERSEDE_QUEUED = "supersede_queued"


@dataclass(frozen=True)
class ProjectedGeneration:
    phase: ProjectionPhase = ProjectionPhase.ABSENT
    owner: int | None = None
    sent: bool = False
    receipt: ProjectionReceipt = ProjectionReceipt.NONE
    outcome: ProjectionOutcome = ProjectionOutcome.NONE
    late_evidence: bool = False


@dataclass(frozen=True)
class ProjectionState:
    generations: tuple[ProjectedGeneration, ...]


INITIAL_STATE = ProjectionState(tuple(ProjectedGeneration() for _ in range(MAX_GENERATIONS)))
ACTIVE_PHASES = {ProjectionPhase.QUEUED, ProjectionPhase.PROCESSING}
RETRYABLE_OUTCOMES = {
    ProjectionOutcome.FAILED_BEFORE_SUBMISSION,
    ProjectionOutcome.VOID_BEFORE_SUBMISSION,
}


def _replace_generation(
    state: ProjectionState,
    index: int,
    generation: ProjectedGeneration,
) -> ProjectionState:
    generations = list(state.generations)
    generations[index] = generation
    return ProjectionState(tuple(generations))


def _active_count(state: ProjectionState) -> int:
    return sum(generation.phase in ACTIVE_PHASES for generation in state.generations)


def _send_count(state: ProjectionState) -> int:
    return sum(generation.sent for generation in state.generations)


def _latest_index(state: ProjectionState) -> int | None:
    indexes = [
        index
        for index, generation in enumerate(state.generations)
        if generation.phase is not ProjectionPhase.ABSENT
    ]
    return indexes[-1] if indexes else None


def _first_index(
    state: ProjectionState,
    predicate: Callable[[ProjectedGeneration], bool],
) -> int | None:
    return next(
        (index for index, generation in enumerate(state.generations) if predicate(generation)),
        None,
    )


def projection_transition(
    state: ProjectionState,
    action: ProjectionAction,
) -> ProjectionState | None:
    """One effectful transition in the bounded publishing-operation projection.

    ``None`` means the action is disabled. In particular, a duplicate enqueue
    while any generation is active never creates another generation, and an
    enqueue after a verified, unverified, or stale uncertain outcome is closed.
    """
    if action is ProjectionAction.ENQUEUE:
        if _active_count(state):
            return None
        latest = _latest_index(state)
        if latest is None:
            target = 0
        else:
            newest = state.generations[latest]
            if (
                newest.phase is not ProjectionPhase.COMPLETE
                or newest.outcome not in RETRYABLE_OUTCOMES
            ):
                return None
            target = latest + 1
        if target >= len(state.generations):
            return None
        if state.generations[target].phase is not ProjectionPhase.ABSENT:
            return None
        return _replace_generation(
            state,
            target,
            ProjectedGeneration(phase=ProjectionPhase.QUEUED),
        )

    if action in (ProjectionAction.CLAIM_W0, ProjectionAction.CLAIM_W1):
        index = _first_index(state, lambda generation: generation.phase is ProjectionPhase.QUEUED)
        if index is None:
            return None
        worker = 0 if action is ProjectionAction.CLAIM_W0 else 1
        return _replace_generation(
            state,
            index,
            replace(
                state.generations[index],
                phase=ProjectionPhase.PROCESSING,
                owner=worker,
            ),
        )

    for worker in WORKERS:
        if action is getattr(ProjectionAction, f"FAIL_BEFORE_SEND_W{worker}"):
            index = _first_index(
                state,
                lambda generation, worker=worker: (
                    generation.phase is ProjectionPhase.PROCESSING
                    and generation.owner == worker
                    and not generation.sent
                    and generation.receipt is ProjectionReceipt.NONE
                ),
            )
            if index is None:
                return None
            return _replace_generation(
                state,
                index,
                replace(
                    state.generations[index],
                    phase=ProjectionPhase.COMPLETE,
                    owner=None,
                    outcome=ProjectionOutcome.FAILED_BEFORE_SUBMISSION,
                ),
            )
        for receipt in (ProjectionReceipt.VERIFIED, ProjectionReceipt.UNVERIFIED):
            if action is getattr(ProjectionAction, f"SEND_{receipt.name}_W{worker}"):
                index = _first_index(
                    state,
                    lambda generation, worker=worker: (
                        generation.phase is ProjectionPhase.PROCESSING
                        and generation.owner == worker
                        and not generation.sent
                        and generation.receipt is ProjectionReceipt.NONE
                    ),
                )
                if index is None:
                    return None
                return _replace_generation(
                    state,
                    index,
                    replace(
                        state.generations[index],
                        sent=True,
                        receipt=receipt,
                    ),
                )

    if action is ProjectionAction.SETTLE_RECEIPT:
        index = _first_index(
            state,
            lambda generation: (
                generation.phase is ProjectionPhase.PROCESSING
                and generation.receipt is not ProjectionReceipt.NONE
            ),
        )
        if index is None:
            return None
        generation = state.generations[index]
        outcome = (
            ProjectionOutcome.VERIFIED
            if generation.receipt is ProjectionReceipt.VERIFIED
            else ProjectionOutcome.UNVERIFIED
        )
        return _replace_generation(
            state,
            index,
            replace(
                generation,
                phase=ProjectionPhase.COMPLETE,
                owner=None,
                receipt=ProjectionReceipt.NONE,
                outcome=outcome,
            ),
        )

    if action is ProjectionAction.RECOVER_STALE:
        index = _first_index(
            state,
            lambda generation: generation.phase is ProjectionPhase.PROCESSING,
        )
        if index is None:
            return None
        return _replace_generation(
            state,
            index,
            replace(
                state.generations[index],
                phase=ProjectionPhase.STALE,
                owner=None,
            ),
        )

    if action is ProjectionAction.LATE_RECEIPT:
        index = _first_index(
            state,
            lambda generation: (
                generation.phase is ProjectionPhase.STALE
                and generation.receipt is not ProjectionReceipt.NONE
                and not generation.late_evidence
            ),
        )
        if index is None:
            return None
        return _replace_generation(
            state,
            index,
            replace(
                state.generations[index],
                receipt=ProjectionReceipt.NONE,
                late_evidence=True,
            ),
        )

    if action is ProjectionAction.SUPERSEDE_QUEUED:
        index = _first_index(state, lambda generation: generation.phase is ProjectionPhase.QUEUED)
        if index is None:
            return None
        return _replace_generation(
            state,
            index,
            replace(
                state.generations[index],
                phase=ProjectionPhase.COMPLETE,
                outcome=ProjectionOutcome.VOID_BEFORE_SUBMISSION,
            ),
        )

    raise AssertionError(f"unknown projection action: {action}")


def explore_projection() -> tuple[
    set[ProjectionState],
    list[tuple[ProjectionState, ProjectionAction, ProjectionState]],
]:
    seen = {INITIAL_STATE}
    edges: list[tuple[ProjectionState, ProjectionAction, ProjectionState]] = []
    pending = deque([INITIAL_STATE])
    while pending:
        state = pending.popleft()
        for action in ProjectionAction:
            next_state = projection_transition(state, action)
            if next_state is None:
                continue
            edges.append((state, action, next_state))
            if next_state not in seen:
                seen.add(next_state)
                pending.append(next_state)
    return seen, edges


def _run_trace(
    actions: list[ProjectionAction],
) -> tuple[ProjectionState, list[ProjectionState | None]]:
    state = INITIAL_STATE
    results: list[ProjectionState | None] = []
    for action in actions:
        state_or_none = projection_transition(state, action)
        results.append(state_or_none)
        if state_or_none is not None:
            state = state_or_none
    return state, results


def test_bounded_projection_state_space_excludes_duplicate_operations() -> None:
    states, edges = explore_projection()

    assert len(states) == 106
    assert len(edges) == 154
    assert max(_active_count(state) for state in states) == 1
    assert max(_send_count(state) for state in states) == 1
    assert max((_latest_index(state) or -1) + 1 for state in states) == MAX_GENERATIONS
    assert not [state for state in states if _active_count(state) > 1]
    assert not [state for state in states if _send_count(state) > 1]

    def unsafe_enqueue_source(state: ProjectionState) -> bool:
        if _active_count(state):
            return True
        latest = _latest_index(state)
        if latest is None:
            return False
        newest = state.generations[latest]
        return (
            newest.phase is not ProjectionPhase.COMPLETE or newest.outcome not in RETRYABLE_OUTCOMES
        )

    unsafe_enqueue_edges = [
        edge
        for edge in edges
        if edge[1] is ProjectionAction.ENQUEUE and unsafe_enqueue_source(edge[0])
    ]
    assert unsafe_enqueue_edges == []


def test_projection_models_an_ordinary_retry_after_definite_pre_submission_failure() -> None:
    final, results = _run_trace(
        [
            ProjectionAction.ENQUEUE,
            ProjectionAction.CLAIM_W0,
            ProjectionAction.FAIL_BEFORE_SEND_W0,
            ProjectionAction.ENQUEUE,
            ProjectionAction.CLAIM_W1,
            ProjectionAction.SEND_VERIFIED_W1,
            ProjectionAction.SETTLE_RECEIPT,
        ]
    )

    assert all(result is not None for result in results)
    first, second, third = final.generations
    assert first.phase is ProjectionPhase.COMPLETE
    assert first.outcome is ProjectionOutcome.FAILED_BEFORE_SUBMISSION
    assert first.sent is False
    assert second.phase is ProjectionPhase.COMPLETE
    assert second.outcome is ProjectionOutcome.VERIFIED
    assert second.sent is True
    assert third.phase is ProjectionPhase.ABSENT
    assert _active_count(final) == 0
    assert _send_count(final) == 1


def test_projection_partial_receipts_and_stale_recovery_close_ordinary_retries() -> None:
    final, results = _run_trace(
        [
            ProjectionAction.ENQUEUE,
            ProjectionAction.CLAIM_W0,
            ProjectionAction.SEND_UNVERIFIED_W0,
            ProjectionAction.RECOVER_STALE,
            ProjectionAction.LATE_RECEIPT,
            ProjectionAction.ENQUEUE,
        ]
    )

    assert all(result is not None for result in results[:-1])
    assert results[-1] is None
    generation = final.generations[0]
    assert generation.phase is ProjectionPhase.STALE
    assert generation.sent is True
    assert generation.late_evidence is True
    assert generation.outcome is ProjectionOutcome.NONE
    assert final.generations[1].phase is ProjectionPhase.ABSENT
    assert _send_count(final) == 1


def test_projection_counterexample_requires_removing_the_singleton_guard() -> None:
    first = projection_transition(INITIAL_STATE, ProjectionAction.ENQUEUE)
    assert first is not None
    assert projection_transition(first, ProjectionAction.ENQUEUE) is None

    generations = list(first.generations)
    generations[1] = ProjectedGeneration(phase=ProjectionPhase.QUEUED)
    mutant = ProjectionState(tuple(generations))

    # This two-enqueue mutant is the minimal counterexample shape the real
    # singleton exclusion must prevent. It is not a reachable state in the
    # checked model above.
    assert _active_count(mutant) == 2
    assert mutant.generations[0].phase is ProjectionPhase.QUEUED
    assert mutant.generations[1].phase is ProjectionPhase.QUEUED
