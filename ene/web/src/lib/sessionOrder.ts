/**
 * Move one group member from `from` to `to` (indices within the group) and
 * return the new full order. Group members refill the positions they held in
 * `allIds`, so sessions in other groups keep their places.
 */
export function moveWithinGroup(allIds: string[], groupIds: string[], from: number, to: number): string[] {
  if (from === to || from < 0 || to < 0 || from >= groupIds.length || to >= groupIds.length) return allIds
  const moved = [...groupIds]
  const [id] = moved.splice(from, 1)
  moved.splice(to, 0, id)
  const members = new Set(groupIds)
  let next = 0
  return allIds.map((item) => (members.has(item) ? moved[next++] : item))
}

/** Sort sessions by `ids`, as the hub does: listed first, the rest after in their current order. */
export function sortByOrder<T extends { id: string }>(list: T[], ids: string[]): T[] {
  const rank = new Map(ids.map((id, index) => [id, index]))
  return [...list].sort((a, b) => (rank.get(a.id) ?? rank.size) - (rank.get(b.id) ?? rank.size))
}
