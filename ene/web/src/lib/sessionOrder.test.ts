import { describe, expect, it } from 'vitest'

import { moveWithinGroup, sortByOrder } from './sessionOrder'

describe('moveWithinGroup', () => {
  it('reorders a group in the slots it holds', () => {
    expect(moveWithinGroup(['a', 'x', 'b', 'y', 'c'], ['a', 'b', 'c'], 2, 0)).toEqual(['c', 'x', 'a', 'y', 'b'])
    expect(moveWithinGroup(['a', 'x', 'b', 'y', 'c'], ['a', 'b', 'c'], 0, 1)).toEqual(['b', 'x', 'a', 'y', 'c'])
  })

  it('returns the order unchanged for a move in place or out of range', () => {
    const ids = ['a', 'b']
    expect(moveWithinGroup(ids, ids, 1, 1)).toBe(ids)
    expect(moveWithinGroup(ids, ids, 0, 2)).toBe(ids)
  })
})

describe('sortByOrder', () => {
  it('puts listed ids first and keeps the rest in place after them', () => {
    const list = ['n1', 'a', 'n2', 'b'].map((id) => ({ id }))
    expect(sortByOrder(list, ['b', 'gone', 'a']).map((item) => item.id)).toEqual(['b', 'a', 'n1', 'n2'])
  })
})
