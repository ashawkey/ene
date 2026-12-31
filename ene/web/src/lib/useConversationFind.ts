import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { MAX_FIND_MATCHES, canHighlight, findInElement } from './codeFind'

/** What find reports: the 0-based current match (-1 for none), the match count, and whether it was capped. */
export type FindStatus = { index: number; count: number; truncated: boolean }

// Only what was written and replied: tool calls, reasoning, notices, and
// notifications are not searched.
const USER_BODY = '.t-item.k-user .user-text'
const ASSISTANT_BODY = '.t-item.k-assistant .markdown'

export type FindScope = { user: boolean; assistant: boolean }
export const ALL_FIND_ROLES: FindScope = { user: true, assistant: true }
// Streamed replies re-render many times a second; rescan at most this often.
const RESCAN_DELAY = 200
// The header and find bar float over the top of the transcript.
const TOP_INSET = 110
const BOTTOM_INSET = 24
const ALL = 'ene-chat-find'
const CURRENT = 'ene-chat-find-current'

type Hit = { key: string; nth: number; range: Range }
type Found = { hits: Hit[]; truncated: boolean }
const NONE: Found = { hits: [], truncated: false }

// Highlights are page-wide; only the pane that painted them clears them.
let owner: object | null = null

/** The first hit whose item ends below the top of *root*'s view, or -1. */
function firstInView(root: HTMLElement, hits: Hit[]): number {
  const top = root.getBoundingClientRect().top + TOP_INSET
  const bottoms = new Map<string, number>()
  return hits.findIndex((hit) => {
    let bottom = bottoms.get(hit.key)
    if (bottom === undefined) {
      bottom = hit.range.startContainer.parentElement?.closest('.t-item')?.getBoundingClientRect().bottom ?? 0
      bottoms.set(hit.key, bottom)
    }
    return bottom > top
  })
}

/**
 * Find *pattern* in the user messages and replies rendered in *scroller*,
 * painting matches with the CSS Custom Highlight API.
 * *step* is a counter whose changes move the current
 * match (+1 next, -1 previous). A new pattern starts at the first match at or
 * below the top of the view, like VS Code from the cursor; else the newest.
 */
export function useConversationFind({ scroller, pattern, scope = ALL_FIND_ROLES, step, onReveal }: {
  scroller: RefObject<HTMLElement | null>
  pattern: RegExp | null
  scope?: FindScope
  step: number
  /** Called before scrolling to a match (to stop following the tail). */
  onReveal: () => void
}): { currentKey: string | null; status: FindStatus } {
  const [found, setFound] = useState<Found>(NONE)
  const [cursor, setCursor] = useState({ index: -1, reveal: 0 })
  const token = useRef({}).current
  const hits = useRef<Hit[]>([])
  const index = useRef(-1)
  const bodies = [scope.user && USER_BODY, scope.assistant && ASSISTANT_BODY].filter(Boolean).join(', ')

  const select = useCallback((next: number, reveal: boolean) => {
    index.current = next
    setCursor((value) => ({ index: next, reveal: reveal ? value.reveal + 1 : value.reveal }))
  }, [])

  // Ranges belong to rendered text nodes, not just the message string. Keep
  // results for unchanged bodies until the query, scope or their DOM changes.
  const cache = useMemo(() => new WeakMap<Element, Range[]>(), [pattern, bodies])
  const scan = useCallback((fresh: boolean) => {
    const root = scroller.current
    const list: Hit[] = []
    let truncated = false
    if (root && pattern && bodies) {
      for (const body of root.querySelectorAll<HTMLElement>(bodies)) {
        const key = body.closest<HTMLElement>('.t-item')?.dataset.key
        if (!key) continue
        const remaining = MAX_FIND_MATCHES - list.length
        let ranges = cache.get(body)
        if (!ranges) {
          // One extra match detects truncation. Never reuse a partial result
          // if earlier edits later free up room in the global match budget.
          const result = findInElement(body, pattern, remaining + 1)
          ranges = result.ranges
          if (!result.truncated) cache.set(body, ranges)
        }
        for (let nth = 0; nth < Math.min(remaining, ranges.length); nth++) {
          list.push({ key, nth, range: ranges[nth] })
        }
        if (ranges.length > remaining) {
          truncated = true
          break
        }
      }
    }
    // Keep the current match across rescans (streaming, older pages).
    const kept = fresh ? undefined : hits.current[index.current]
    let next = kept ? list.findIndex((hit) => hit.key === kept.key && hit.nth === kept.nth) : -1
    if (fresh && root && list.length) next = firstInView(root, list)
    if (next < 0) next = list.length - 1
    hits.current = list
    setFound(list.length || truncated ? { hits: list, truncated } : NONE)
    select(next, fresh)
  }, [scroller, select, bodies, pattern, cache])

  useEffect(() => {
    scan(true)
    const timeline = scroller.current?.querySelector('.timeline')
    if (!pattern || !bodies || !timeline) return
    let timer: number | undefined
    // Watch only while searching. A tool update need not rescan the transcript;
    // a reply changing from plain text to a resolved file link does.
    const observer = new MutationObserver((records) => {
      let changed = false
      for (const record of records) {
        if (record.target === timeline) {
          changed ||= [...record.addedNodes, ...record.removedNodes].some((node) =>
            node instanceof Element && node.querySelector(bodies) !== null)
        } else {
          const target = record.target instanceof Element ? record.target : record.target.parentElement
          const body = target?.closest(bodies)
          if (body) {
            cache.delete(body)
            changed = true
          }
        }
      }
      if (changed && timer === undefined) timer = window.setTimeout(() => {
        timer = undefined
        scan(false)
      }, RESCAN_DELAY)
    })
    observer.observe(timeline, { childList: true, characterData: true, subtree: true })
    return () => {
      observer.disconnect()
      window.clearTimeout(timer)
    }
  }, [scan, pattern, bodies, scroller, cache])

  const lastStep = useRef(step)
  useEffect(() => {
    const delta = step - lastStep.current
    lastStep.current = step
    const count = hits.current.length
    if (!delta || !count) return
    select((((index.current + delta) % count) + count) % count, true)
  }, [step, select])

  useEffect(() => {
    if (!canHighlight()) return
    if (found.hits.length) {
      CSS.highlights.set(ALL, new Highlight(...found.hits.map((hit) => hit.range)))
      owner = token
    } else if (owner === token) {
      CSS.highlights.delete(ALL)
    }
  }, [found, token])

  const hit = found.hits[cursor.index]
  useEffect(() => {
    if (!canHighlight()) return
    if (hit) {
      const current = new Highlight(hit.range)
      current.priority = 1
      CSS.highlights.set(CURRENT, current)
      owner = token
    } else if (owner === token) {
      CSS.highlights.delete(CURRENT)
    }
  }, [hit, token])

  // Scroll a match into view only when the user moved to it or typed a new
  // query, not when a rescan keeps it.
  useEffect(() => {
    const root = scroller.current
    const target = hits.current[index.current]
    if (!cursor.reveal || !root || !target) return
    onReveal()
    const view = root.getBoundingClientRect()
    // Off-screen items skip layout (content-visibility), so their ranges have
    // no position yet: bring the item in first, then place the match.
    const item = target.range.startContainer.parentElement?.closest('.t-item')
    const itemBox = item?.getBoundingClientRect()
    if (item && itemBox && (itemBox.bottom < view.top || itemBox.top > view.bottom)) item.scrollIntoView?.({ block: 'center' })
    const place = () => {
      if (typeof target.range.getBoundingClientRect !== 'function') return
      const box = target.range.getBoundingClientRect()
      if (!box.width && !box.height) return
      if (box.top < view.top + TOP_INSET || box.bottom > view.bottom - BOTTOM_INSET) {
        root.scrollTop += box.top + box.height / 2 - (view.top + view.height / 2)
      }
    }
    place()
    // Items around it render at their real height next frame and may move it.
    const frame = requestAnimationFrame(place)
    return () => cancelAnimationFrame(frame)
  }, [cursor.reveal, scroller, onReveal])

  useEffect(() => () => {
    if (owner === token && canHighlight()) {
      CSS.highlights.delete(ALL)
      CSS.highlights.delete(CURRENT)
      owner = null
    }
  }, [token])

  const count = found.hits.length
  const shown = hit ? cursor.index : -1
  const status = useMemo(() => ({ index: shown, count, truncated: found.truncated }), [shown, count, found.truncated])
  return { currentKey: hit?.key ?? null, status }
}
