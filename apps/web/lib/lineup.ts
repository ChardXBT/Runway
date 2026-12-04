import { localDate } from "./datetime";

export type Slotted = {
  planned_publish_at: string;
  scheduled_publish_at: string | null;
};

export function proposalSlot(proposal: Slotted) {
  return proposal.scheduled_publish_at ?? proposal.planned_publish_at;
}

export function proposalSlotMs(proposal: Slotted) {
  return Date.parse(proposalSlot(proposal));
}

export function sortProposalsBySlot<T extends Slotted>(
  proposals: readonly T[],
) {
  return [...proposals].sort(
    (first, second) => proposalSlotMs(first) - proposalSlotMs(second),
  );
}

export function sortProposalsBySlotDescending<T extends Slotted>(
  proposals: readonly T[],
) {
  return [...proposals].sort(
    (first, second) => proposalSlotMs(second) - proposalSlotMs(first),
  );
}

export function indexProposalsByLocalDate<T extends Slotted>(
  proposals: readonly T[],
  timeZone: string,
) {
  const map = new Map<string, T[]>();
  for (const proposal of proposals) {
    const key = localDate(proposalSlot(proposal), timeZone);
    if (!key) continue;
    const existing = map.get(key);
    if (existing) existing.push(proposal);
    else map.set(key, [proposal]);
  }
  return map;
}
