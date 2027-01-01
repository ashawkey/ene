import { ArrowDown, ArrowUp, History, MessagesSquare } from 'lucide-react'
import type { ReactNode, RefObject } from 'react'
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { shellLanguageForWorkspace } from '../lib/highlight'
import type { RoundStats } from '../lib/protocol'
import type { SessionView, TimelineItem } from '../lib/session'
import { groupItems } from '../lib/timeline'
import { type FindScope, type FindStatus, useConversationFind } from '../lib/useConversationFind'
import {
  ActivityGroup,
  AssistantMessage,
  CommandOutput,
  DiffCard,
  Notice,
  Output,
  RoundChip,
  Thinking,
  ToolCall,
  UserMessage,
} from './TimelineItems'
import type { TurnAction } from './TimelineItems'
import { OpenFileContext } from './Markdown'
import { Empty, Spinner } from './ui'

export type TimelineHandle = {
  scrollToSeq: (seq: number) => void
  /** Jump to where a round began; rounds from saved history match by prompt. */
  scrollToRound: (round: RoundStats) => void
  scrollToBottom: (smooth?: boolean) => void
  /** Request older history, keeping the view where it is. */
  loadOlder: () => void
}

// Following the tail is decided by the direction of travel, not by a
// tolerance band: a tolerance re-pins every small upward step (trackpads,
// smooth wheels, scrollbar drags), and the next streamed update or resize
// yanks the view back down, so the user can never leave the bottom.
// Any upward move off the bottom releases the tail; reaching it re-pins.
const PIN_DISTANCE = 24

/**
 * Where a session's transcript was left: following the tail, or the item at
 * the top of the view and its offset. Kept per session for the page's
 * lifetime, so switching sessions (or re-attaching one) returns to the same
 * spot. The item anchor survives history trimmed above it; `top` is the
 * fallback when that item is gone.
 */
type ScrollMemory = { pinned: boolean; key: string | null; offset: number; top: number }
const scrollMemory = new Map<string, ScrollMemory>()
// Positions are recorded once scrolling pauses, after lazily rendered items
// (content-visibility) have their real heights.
const SAVE_DELAY = 150
// Frames spent re-aligning a restored anchor while item heights settle.
const SETTLE_FRAMES = 12

/** The first `.t-item` whose bottom is below the scroller's top edge (binary search). */
function topItem(element: HTMLElement): { key: string | null; offset: number } {
  const items = element.querySelector('.timeline')?.children
  if (!items?.length) return { key: null, offset: 0 }
  const edge = element.getBoundingClientRect().top
  let low = 0
  let high = items.length - 1
  while (low < high) {
    const middle = (low + high) >> 1
    if (items[middle].getBoundingClientRect().bottom <= edge) low = middle + 1
    else high = middle
  }
  const item = items[low] as HTMLElement
  return { key: item.dataset.key ?? null, offset: item.getBoundingClientRect().top - edge }
}
// Jump buttons appear once the view is this far from the respective edge.
const EDGE_DISTANCE = 24
// Older history is requested once the top is this close to the view.
const PRELOAD_DISTANCE = 800
// Most of the view a live round may hold as empty room after steps fold.
const FLOOR_ROOM = 0.5

/** The top item if it is a transcript item, else the first one below it. */
function keyedTopItem(element: HTMLElement): { key: string; offset: number } | null {
  const top = topItem(element)
  if (top.key) return { key: top.key, offset: top.offset }
  const first = element.querySelector<HTMLElement>('.timeline > [data-key]')
  if (!first?.dataset.key) return null
  return { key: first.dataset.key, offset: first.getBoundingClientRect().top - element.getBoundingClientRect().top }
}

// Only split at user messages: a tool run or reply + round footer must stay
// together. Sequence buckets keep React keys stable when older pages arrive.
const BLOCK_EVENTS = 128
function timelineBlocks(items: TimelineItem[], pagedByTurn: boolean) {
  const blocks: Array<{ key: number; items: TimelineItem[] }> = []
  if (!items.length) return blocks
  // ProcessViewer can prepend part of a turn. Keep one stable parent there
  // so rows on either side of its page boundary never move between blocks.
  if (!pagedByTurn) return [{ key: 0, items }]
  let start = 0
  let key = Math.floor(items[0].seq / BLOCK_EVENTS)
  for (let i = 1; i < items.length; i++) {
    if (items[i].kind !== 'user') continue
    const next = Math.floor(items[i].seq / BLOCK_EVENTS)
    if (next <= key) continue
    blocks.push({ key, items: items.slice(start, i) })
    start = i
    key = next
  }
  blocks.push({ key, items: start ? items.slice(start) : items })
  return blocks
}

type BlockProps = {
  items: TimelineItem[]
  live: boolean
  tail: boolean
  currentKey: string | null
  detailFrom: number | null
  render: (item: TimelineItem, live: boolean, round?: RoundStats) => ReactNode
}

// No DOM wrapper: scrolling, search and layout still see the same top-level
// rows. The reducer preserves item identity except where a frame made edits.
const TimelineBlock = memo(function TimelineBlock({ items, live, tail, currentKey, detailFrom, render }: BlockProps) {
  const nodes = useMemo(() => groupItems(items, live && tail), [items, live, tail])
  const rows = nodes.map((node) => {
    const first = node.kind === 'item' ? node.item : node.items[0]
    const key = node.kind === 'item' ? first.key : node.key
    const kind = node.kind === 'item' ? first.kind : 'group'
    return (
      <div className={`t-item k-${kind} ${currentKey === key ? 'current' : ''}`} key={key} data-key={key} data-seq={first.seq || undefined}>
        {node.kind === 'item' ? render(node.item, live, node.round?.round)
          : <ActivityGroup items={node.items} live={node.live} render={render} />}
      </div>
    )
  })
  if (detailFrom !== null) {
    const index = nodes.findIndex((node) => (node.kind === 'item' ? node.item.seq : node.items[0].seq) >= detailFrom)
    rows.splice(index < 0 ? rows.length : index, 0,
      <div className="notice debug" key="condensed">
        <History size={14} /><span>{index < 0 && tail ? 'Earlier tool activity is no longer retained.' : 'Earlier tool activity is no longer retained; only the conversation is shown above.'}</span>
      </div>,
    )
  }
  return rows
}, (a, b) => a.render === b.render && a.live === b.live && a.tail === b.tail &&
  a.currentKey === b.currentKey && a.detailFrom === b.detailFrom &&
  (a.items === b.items || (a.items.length === b.items.length && a.items.every((item, index) => item === b.items[index]))))

// Memoized: parent re-renders (session list updates, composer typing) must
// not walk the whole transcript.
export const Timeline = memo(function Timeline({
  view,
  active,
  handle,
  workspace,
  find = null,
  findScope,
  findStep = 0,
  onFindStatus,
  onOpenFile,
  onTurn,
  canTranslate = false,
  forkTimes,
  onLoadOlder,
  pagedByTurn = true,
  memoryKey,
}: {
  view: SessionView
  active: boolean
  /** Remember the scroll position under this key (the session ID). */
  memoryKey?: string
  /** Session workspace path, used as a fallback to pick bash vs PowerShell highlighting. */
  workspace?: string
  handle: RefObject<TimelineHandle | null>
  /** Find this in user messages and replies; null when find is closed. */
  find?: RegExp | null
  findScope?: FindScope
  /** Moves the current match when it changes: +1 next, -1 previous. */
  findStep?: number
  onFindStatus?: (status: FindStatus) => void
  onOpenFile?: (path: string) => void
  /** Run a turn command on a reply; omitted when the commands are unavailable. */
  onTurn?: (action: TurnAction, at: number) => void
  /** Offer per-reply CN/EN translation toggles (disabled for read-only guests). */
  canTranslate?: boolean
  forkTimes?: ReadonlySet<number>
  /** Request the page of history before the oldest loaded item. */
  onLoadOlder?: () => void
  /** False when older pages can start in the middle of a turn. */
  pagedByTurn?: boolean
}) {
  const scroller = useRef<HTMLDivElement>(null)
  const memory = useRef<ScrollMemory>(
    (memoryKey ? scrollMemory.get(memoryKey) : undefined) ?? { pinned: true, key: null, offset: 0, top: 0 },
  )
  // Mirrors memory.pinned; kept as its own ref because most code reads only it.
  const pinned = useRef(memory.current.pinned)
  // Last scrollTop seen or set here; an upward move from it is the user's.
  const lastTop = useRef(0)
  // Set while a remembered position still has to be applied (the anchor may
  // not have been rendered yet, e.g. right after re-attaching).
  const restorePending = useRef(false)
  const saveTimer = useRef<number | null>(null)
  const settleFrame = useRef<number | null>(null)
  const stopSettling = useCallback(() => {
    if (settleFrame.current !== null) cancelAnimationFrame(settleFrame.current)
    settleFrame.current = null
  }, [])
  // While an older page loads, the item the reader is looking at; prepending
  // the page re-aligns it so the view does not jump.
  const olderAnchor = useRef<{ key: string; offset: number } | null>(null)
  const firstKey = useRef<string | null>(null)
  const sentinel = useRef<HTMLDivElement>(null)
  const [canUp, setCanUp] = useState(false)
  const [canDown, setCanDown] = useState(false)
  const live = view.operationId !== null
  const blocks = useMemo(() => timelineBlocks(view.items, pagedByTurn), [view.items, pagedByTurn])

  // Show each jump button only while the view is away from that edge.
  const measure = useCallback(() => {
    const element = scroller.current
    if (!element) return
    const distance = element.scrollHeight - element.clientHeight - element.scrollTop
    setCanUp(element.scrollTop > EDGE_DISTANCE)
    setCanDown(distance > EDGE_DISTANCE)
  }, [])

  const toTop = useCallback(() => {
    const element = scroller.current
    if (!element) return
    stopSettling()
    pinned.current = false
    element.scrollTo({ top: 0, behavior: 'smooth' })
  }, [stopSettling])

  const toBottom = useCallback((smooth = false) => {
    const element = scroller.current
    if (!element) return
    stopSettling()
    pinned.current = true
    element.scrollTo({ top: element.scrollHeight, behavior: smooth ? 'smooth' : 'auto' })
    // Not for smooth scrolls, which only start moving here.
    if (!smooth) lastTop.current = element.scrollTop
  }, [stopSettling])

  const reveal = useCallback((target: HTMLElement | null) => {
    if (target) {
      stopSettling()
      pinned.current = false
      target.scrollIntoView({ block: 'start', behavior: 'smooth' })
      target.classList.add('flash')
      window.setTimeout(() => target?.classList.remove('flash'), 1400)
    }
  }, [stopSettling])

  const scrollToSeq = useCallback((seq: number) => {
    const candidates = scroller.current?.querySelectorAll<HTMLElement>('[data-seq]') ?? []
    reveal([...candidates].find((candidate) => Number(candidate.dataset.seq) >= seq) ?? null)
  }, [reveal])

  const items = view.items
  const scrollToRound = useCallback((round: RoundStats) => {
    if (round.start_seq) {
      scrollToSeq(round.start_seq)
      return
    }
    const prompt = round.prompt.slice(0, 80)
    if (!prompt) return
    const match = [...items].reverse().find(
      (item) => item.kind === 'user' && item.text.split(/\s+/).join(' ').startsWith(prompt),
    )
    if (match) {
      reveal(scroller.current?.querySelector<HTMLElement>(`[data-key="${CSS.escape(match.key)}"]`) ?? null)
    }
  }, [items, reveal, scrollToSeq])

  const loadOlder = useCallback(() => {
    const element = scroller.current
    if (!element || !onLoadOlder) return
    olderAnchor.current = pinned.current ? null : keyedTopItem(element)
    onLoadOlder()
  }, [onLoadOlder])

  useEffect(() => {
    handle.current = { scrollToSeq, scrollToRound, scrollToBottom: toBottom, loadOlder }
  }, [handle, scrollToSeq, scrollToRound, toBottom, loadOlder])

  /** Record the current position; skipped while hidden (display: none reads as 0). */
  const save = useCallback(() => {
    const element = scroller.current
    if (!element || !element.clientHeight) return
    const anchor = pinned.current ? { key: null, offset: 0 } : topItem(element)
    memory.current = { pinned: pinned.current, ...anchor, top: element.scrollTop }
    if (memoryKey) scrollMemory.set(memoryKey, memory.current)
  }, [memoryKey])

  /** Scroll the remembered anchor back into place; false when it is not rendered. */
  const align = useCallback((): boolean => {
    const element = scroller.current
    const saved = memory.current
    const anchor = element && saved.key
      ? element.querySelector<HTMLElement>(`[data-key="${CSS.escape(saved.key)}"]`)
      : null
    if (!element || !anchor) return false
    const delta = anchor.getBoundingClientRect().top - element.getBoundingClientRect().top - saved.offset
    if (Math.abs(delta) >= 1) element.scrollTop += delta
    return true
  }, [])

  /** Apply the remembered position; false while its anchor is not rendered yet. */
  const restore = useCallback((): boolean => {
    const element = scroller.current
    if (!element) return true
    const saved = memory.current
    pinned.current = saved.pinned
    stopSettling()
    if (saved.pinned) {
      toBottom()
      return true
    }
    if (!align()) {
      element.scrollTop = saved.top
      return false
    }
    // Items near the anchor render at their real height over the next
    // frames and push it around; hold it in place until the user takes over.
    let frames = SETTLE_FRAMES
    const tick = () => {
      align()
      settleFrame.current = --frames > 0 ? requestAnimationFrame(tick) : null
    }
    settleFrame.current = requestAnimationFrame(tick)
    return true
  }, [toBottom, align, stopSettling])

  // While a round runs, the transcript only grows: steps fold as they finish
  // (long output, live thoughts, tool runs collapsing into a group), and each
  // shrink under a view following the tail would bounce everything above it.
  // The tallest height so far is held as a floor, leaving room below that new
  // activity fills. The room is capped so a big fold never blanks the view,
  // and it is released once the round ends or the width reflows the text.
  const floor = useRef(0)
  const holdFloor = useCallback(() => {
    const element = scroller.current
    const content = element?.firstElementChild as HTMLElement | null | undefined
    if (!element || !content) return
    const last = content.lastElementChild
    if (!live || !last || !element.clientHeight) {
      floor.current = 0
      content.style.minHeight = ''
      return
    }
    const natural = last.getBoundingClientRect().bottom - content.getBoundingClientRect().top +
      (parseFloat(getComputedStyle(content).paddingBottom) || 0)
    floor.current = Math.max(floor.current, natural)
    const held = Math.min(floor.current, natural + element.clientHeight * FLOOR_ROOM)
    content.style.minHeight = held > natural + 1 ? `${Math.ceil(held)}px` : ''
  }, [live])

  // Follow new output while pinned to the tail.
  useLayoutEffect(() => {
    holdFloor()
    const first = view.items[0]?.key ?? null
    const previousFirst = firstKey.current
    firstKey.current = first
    const prepended = previousFirst !== null && first !== previousFirst &&
      view.items.some((item) => item.key === previousFirst)
    const anchor = olderAnchor.current
    if (prepended) olderAnchor.current = null
    if (active && prepended && anchor && !pinned.current) {
      memory.current = { pinned: false, ...anchor, top: scroller.current?.scrollTop ?? 0 }
      restore()
    } else if (active && restorePending.current && view.items.length) {
      // One more try now that the transcript has loaded; then settle.
      restore()
      restorePending.current = false
    } else if (active && pinned.current) toBottom()
    measure()
  }, [view.items, view.indicator, active, toBottom, measure, restore, holdFloor])

  // Hidden panes keep their position; restore it when shown again.
  useLayoutEffect(() => {
    if (active) restorePending.current = !restore()
  }, [active, restore])

  useEffect(() => () => {
    if (saveTimer.current !== null) window.clearTimeout(saveTimer.current)
    stopSettling()
  }, [stopSettling])

  // Load older history as the top comes near. Re-observing after each page
  // reports the sentinel again, so a short page that leaves it in view keeps
  // loading until the view is filled.
  const historyBefore = view.historyBefore
  // Where full detail begins: above it, only the conversation was retained.
  // Marked once the condensed part is loaded, or when nothing is older.
  const detailFrom = view.detailFrom
  const condensedBlock = useMemo(() => {
    if (detailFrom === null || !blocks.length) return -1
    const index = blocks.findIndex((block) => block.items[0].seq >= detailFrom)
    if (index === 0) return historyBefore === null ? 0 : -1
    return index < 0 ? blocks.length - 1 : index - 1
  }, [blocks, detailFrom, historyBefore])
  useEffect(() => {
    const element = scroller.current
    const target = sentinel.current
    if (!active || !onLoadOlder || historyBefore === null || !element || !target) return
    if (typeof IntersectionObserver === 'undefined') return
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) loadOlder()
    }, { root: element, rootMargin: `${PRELOAD_DISTANCE}px 0px 0px 0px` })
    observer.observe(target)
    return () => observer.disconnect()
  }, [active, onLoadOlder, historyBefore, loadOlder])

  // Keep the bottom in view when the composer grows or the viewport shrinks
  // (mobile keyboards); content resizes (expanding cards) can change which
  // jump buttons apply without any scroll event.
  useEffect(() => {
    const element = scroller.current
    if (!element || typeof ResizeObserver === 'undefined') return
    let width = element.clientWidth
    const observer = new ResizeObserver(() => {
      if (element.clientWidth !== width) {
        // Reflowed text has a new natural height; measure it afresh.
        width = element.clientWidth
        floor.current = 0
      }
      holdFloor()
      if (pinned.current) {
        element.scrollTop = element.scrollHeight
        lastTop.current = element.scrollTop
      }
      measure()
    })
    observer.observe(element)
    if (element.firstElementChild) observer.observe(element.firstElementChild)
    return () => observer.disconnect()
  }, [measure, holdFloor])

  const onScroll = useCallback(() => {
    const element = scroller.current
    if (!element) return
    // A hidden pane has no layout; its scroll events carry no position.
    if (!element.clientHeight) return
    const top = element.scrollTop
    const distance = element.scrollHeight - element.clientHeight - top
    // Content shrinking under a pinned view clamps scrollTop upward too, but
    // it stays at the bottom (distance ~0), so it does not count as leaving.
    if (top < lastTop.current - 0.5 && distance > 1) pinned.current = false
    else if (distance <= PIN_DISTANCE) pinned.current = true
    lastTop.current = top
    // Track what the reader looks at until the requested page arrives.
    if (olderAnchor.current) olderAnchor.current = pinned.current ? null : keyedTopItem(element)
    measure()
    // A restore still settling is not a new position.
    if (settleFrame.current !== null) return
    // Keep the raw offset current right away (a quick switch may hide the
    // pane before the anchor is measured); the anchor refines it below.
    memory.current = { pinned: pinned.current, key: null, offset: 0, top: element.scrollTop }
    if (memoryKey) scrollMemory.set(memoryKey, memory.current)
    if (saveTimer.current !== null) window.clearTimeout(saveTimer.current)
    saveTimer.current = window.setTimeout(() => {
      saveTimer.current = null
      save()
    }, SAVE_DELAY)
  }, [measure, save, memoryKey])

  const releaseTail = useCallback(() => {
    stopSettling()
    pinned.current = false
  }, [stopSettling])
  const { currentKey, status } = useConversationFind({
    scroller, pattern: find, scope: findScope, step: findStep, onReveal: releaseTail,
  })
  useEffect(() => { onFindStatus?.(status) }, [status, onFindStatus])

  const startSeq = view.activeRound?.start_seq || view.roundStartSeq
  const shell = shellLanguageForWorkspace(view.info.workspace || workspace)
  const renderItem = useCallback((item: TimelineItem, isLive: boolean, round?: RoundStats) => {
    switch (item.kind) {
      case 'user': return <UserMessage item={item} />
      case 'assistant': return <AssistantMessage item={item} round={round} forkOnly={live}
        canFork={item.at != null && forkTimes?.has(item.at)}
        canTranslate={canTranslate}
        onTurn={live && startSeq && item.seq >= startSeq ? undefined : onTurn} />
      case 'thinking': return <Thinking item={item} />
      case 'tool': return <ToolCall item={item} live={isLive} shell={shell} onOpenFile={onOpenFile} />
      case 'diff': return <DiffCard diff={item} onOpenFile={onOpenFile} />
      case 'output': return <Output item={item} />
      case 'command': return <CommandOutput item={item} />
      case 'notice': return <Notice item={item} />
      case 'round': return <div className="reply-foot"><RoundChip round={item.round} /></div>
    }
  }, [onOpenFile, shell, onTurn, canTranslate, live, startSeq, forkTimes])

  return (
    <OpenFileContext.Provider value={onOpenFile ?? null}>
      <div
        className="timeline-scroller"
        ref={scroller}
        onScroll={onScroll}
        // Any user input ends a settling restore.
        onWheel={stopSettling}
        onTouchStart={stopSettling}
        onPointerDown={stopSettling}
        onKeyDown={stopSettling}
      >
        <div className="timeline" aria-live="polite">
          {historyBefore !== null && onLoadOlder ? (
            <div className="notice debug" ref={sentinel}><Spinner size={14} /><span>Loading earlier history…</span></div>
          ) : null}
          {blocks.length === 0 && historyBefore === null ? (
            <Empty icon={MessagesSquare}>{onOpenFile ? 'Send a message to start.' : 'No messages yet.'}</Empty>
          ) : null}
          {blocks.map((block, index) => (
            <TimelineBlock
              key={block.key}
              items={block.items}
              live={live}
              tail={index === blocks.length - 1}
              currentKey={currentKey && block.items.some((item) => item.key === currentKey) ? currentKey : null}
              detailFrom={index === condensedBlock ? detailFrom : null}
              render={renderItem}
            />
          ))}
        </div>
        {canUp || canDown ? (
          <div className="jump-stack">
            {canUp ? (
              <button type="button" className="jump-btn glass" onClick={toTop} aria-label="Jump to top">
                <ArrowUp size={16} />
              </button>
            ) : null}
            {canDown ? (
              <button type="button" className="jump-btn glass" onClick={() => toBottom(true)} aria-label="Jump to latest">
                <ArrowDown size={16} />
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
    </OpenFileContext.Provider>
  )
})
