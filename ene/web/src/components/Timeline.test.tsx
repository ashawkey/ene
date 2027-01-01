import { act, fireEvent, render, waitFor } from '@testing-library/react'
import { createRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { clearTranslationCache } from '../lib/translate'
import type { SessionView, TimelineItem } from '../lib/session'
import { initialView } from '../lib/session'
import { SessionIdContext } from './Markdown'
import type { TimelineHandle } from './Timeline'
import { Timeline } from './Timeline'

const CLIENT = 400

// jsdom has no layout: give the scroller a controllable geometry.
let contentHeight = 1000
let top = 0
const clamp = (value: number) => Math.max(0, Math.min(value, contentHeight - CLIENT))

beforeEach(() => {
  contentHeight = 1000
  top = 0
  vi.stubGlobal('ResizeObserver', undefined)
  HTMLElement.prototype.scrollTo = () => {}
})

function geometry(element: HTMLElement) {
  Object.defineProperty(element, 'scrollHeight', { configurable: true, get: () => contentHeight })
  Object.defineProperty(element, 'clientHeight', { configurable: true, get: () => CLIENT })
  Object.defineProperty(element, 'scrollTop', {
    configurable: true,
    get: () => top,
    set: (value: number) => { top = clamp(value) },
  })
  element.scrollTo = ((options: ScrollToOptions) => { top = clamp(options.top ?? top) }) as typeof element.scrollTo
}

const message = (n: number): TimelineItem =>
  ({ kind: 'assistant', key: `a${n}`, seq: n, ts: 0, text: `reply ${n}`, streaming: false })

const viewWith = (count: number): SessionView =>
  ({ ...initialView(), items: Array.from({ length: count }, (_, n) => message(n + 1)) })

function setup() {
  const props = {
    active: true,
    handle: createRef<TimelineHandle>(),
    onOpenFile: () => {},
  }
  // Mount empty so the geometry is in place before the first follow.
  const result = render(<Timeline view={viewWith(0)} {...props} />)
  const scroller = result.container.querySelector<HTMLElement>('.timeline-scroller')!
  geometry(scroller)
  const show = (count: number) => result.rerender(<Timeline view={viewWith(count)} {...props} />)
  const scrollTo = (value: number) => {
    top = clamp(value)
    fireEvent.scroll(scroller)
  }
  return { show, scrollTo }
}

describe('Timeline tail following', () => {
  it('follows new output while at the bottom', () => {
    const { show } = setup()
    show(1)
    expect(top).toBe(600)
    contentHeight = 1200
    show(2)
    expect(top).toBe(800)
  })

  it('releases the tail on any small upward step', () => {
    const { show, scrollTo } = setup()
    show(1)
    // A few pixels up, well within the old tolerance band.
    scrollTo(595)
    contentHeight = 1200
    show(2)
    expect(top).toBe(595)
    // Further small steps keep working instead of snapping back.
    scrollTo(580)
    contentHeight = 1400
    show(3)
    expect(top).toBe(580)
  })

  it('re-pins once the user returns to the bottom', () => {
    const { show, scrollTo } = setup()
    show(1)
    scrollTo(300)
    scrollTo(600)
    contentHeight = 1200
    show(2)
    expect(top).toBe(800)
  })

  it('stays pinned when shrinking content clamps the position', () => {
    const { show, scrollTo } = setup()
    show(1)
    contentHeight = 900
    scrollTo(top)
    expect(top).toBe(500)
    contentHeight = 1100
    show(2)
    expect(top).toBe(700)
  })
})

describe('Timeline height floor', () => {
  afterEach(() => vi.restoreAllMocks())

  it('holds a live round at its tallest height, within limits, and releases it when the round ends', () => {
    let natural = 1000
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const bottom = this.matches('.timeline > :last-child') ? natural : 0
      return { top: 0, bottom, left: 0, right: 0, width: 0, height: bottom, x: 0, y: 0, toJSON: () => ({}) }
    })
    const props = { active: true, handle: createRef<TimelineHandle>(), onOpenFile: () => {} }
    const live = (count: number, operationId: string | null = 'op') => ({ ...viewWith(count), operationId })
    const { container, rerender } = render(<Timeline view={live(0)} {...props} />)
    geometry(container.querySelector<HTMLElement>('.timeline-scroller')!)
    const content = container.querySelector<HTMLElement>('.timeline')!

    rerender(<Timeline view={live(1)} {...props} />)
    expect(content.style.minHeight).toBe('')
    // A step folds: the lost height stays as room below.
    natural = 900
    rerender(<Timeline view={live(2)} {...props} />)
    expect(content.style.minHeight).toBe('1000px')
    // A big fold holds at most half the view (CLIENT / 2) of room.
    natural = 300
    rerender(<Timeline view={live(3)} {...props} />)
    expect(content.style.minHeight).toBe('500px')
    rerender(<Timeline view={live(3, null)} {...props} />)
    expect(content.style.minHeight).toBe('')
  })
})

describe('Timeline history', () => {
  const props = {
    active: true,
    handle: createRef<TimelineHandle>(),
    onOpenFile: () => {},
    onLoadOlder: () => {},
  }
  const order = (container: HTMLElement) =>
    [...container.querySelectorAll('.timeline > *')].map((node) =>
      (node as HTMLElement).dataset.key ?? (node.textContent?.includes('no longer retained') ? 'marker' : 'other'))

  it('keeps a folded run together across sequence buckets and preserves expansion on prepend and tail updates', () => {
    const user = (seq: number): TimelineItem => ({ kind: 'user', key: `u${seq}`, seq, ts: 0, text: 'go', source: 'web', steer: false })
    const tools = [255, 256, 257].map((seq): TimelineItem => ({
      kind: 'tool', key: `t${seq}`, seq, ts: 0, name: 'read_file', text: '', primary: '', qualifiers: [],
      result: { text: 'ok', success: true }, output: null, diffs: [],
    }))
    const items = [user(200), ...tools, user(300)]
    const view = { ...initialView(), items, operationId: 'run', detailFrom: 300 }
    const { container, rerender } = render(<Timeline view={view} {...props} />)
    expect(order(container)).toEqual(['u200', 'g-t255', 'marker', 'u300'])
    const group = container.querySelector('.activity .step-head')!
    expect(container.querySelector('.activity.live')).toBeNull()
    fireEvent.click(group)
    const older = user(1)
    const show = (text: string) => rerender(<Timeline {...props} view={{ ...view, items: [older, ...items,
      { kind: 'assistant', key: 's301', seq: 301, ts: 0, text, streaming: true },
    ] }} />)
    show('hello')
    show('hello world')
    expect(order(container)).toEqual(['u1', 'u200', 'g-t255', 'marker', 'u300', 's301'])
    expect(group).toHaveAttribute('aria-expanded', 'true')
    expect(container.querySelector('.activity .step-head')).toBe(group)
    expect(container.querySelector('.assistant')).toHaveTextContent('hello world')
  })

  it('keeps expanded activity mounted when subagent pagination starts mid-turn', () => {
    const tools = [241, 242, 243].map((seq): TimelineItem => ({
      kind: 'tool', key: `e${seq}`, seq, ts: 0, name: 'read_file', text: '', primary: '', qualifiers: [],
      result: { text: 'ok', success: true }, output: null, diffs: [],
    }))
    const show = (items: TimelineItem[]) => <Timeline {...props} pagedByTurn={false} view={{ ...initialView(), items }} />
    const { container, rerender } = render(show(tools))
    fireEvent.click(container.querySelector('.activity .step-head')!)
    rerender(show([message(10), ...tools]))
    expect(container.querySelector('.activity .step-head')).toHaveAttribute('aria-expanded', 'true')
  })

  it('marks where condensed history meets full detail', () => {
    const view = { ...viewWith(4), detailFrom: 3 }
    const { container } = render(<Timeline view={view} {...props} />)
    expect(order(container)).toEqual(['a1', 'a2', 'marker', 'a3', 'a4'])
  })

  it('waits for the condensed part before marking the boundary', () => {
    const view = { ...viewWith(2), detailFrom: 1, historyBefore: 1 }
    const { container } = render(<Timeline view={view} {...props} />)
    expect(order(container)).toEqual(['other', 'a1', 'a2'])
    expect(container.textContent).toContain('Loading earlier history')
  })
})

describe('turn actions', () => {
  const items: TimelineItem[] = [
    { kind: 'user', key: 'u1', seq: 1, ts: 0, at: 10, text: 'go', source: 'web', steer: false },
    { kind: 'assistant', key: 'a2', seq: 2, ts: 0, at: 12.5, text: 'done', streaming: false },
    { kind: 'assistant', key: 'a3', seq: 3, ts: 0, at: null, text: 'saved without a time', streaming: false },
    { kind: 'assistant', key: 'inherited', seq: 2, ts: 0, at: 11, text: 'from parent branch', streaming: false },
    { kind: 'assistant', key: 'interrupted', seq: 3, ts: 0, at: 13, text: 'interrupted', streaming: false, partial: true },
  ]
  const show = (operationId: string | null, onTurn = vi.fn()) => {
    const { container } = render(
      <Timeline
        view={{ ...initialView(), items: [...items,
          { kind: 'assistant', key: 'a4', seq: 5, ts: 0, at: 20, text: 'streaming', streaming: true },
          ...(operationId ? [{ kind: 'assistant' as const, key: 'a5', seq: 6, ts: 0, at: 21, text: 'round still open', streaming: false }] : []),
        ], operationId, roundStartSeq: 4 }}
        active
        handle={createRef<TimelineHandle>()}
        onOpenFile={() => {}}
        forkTimes={new Set([12.5])}
        onTurn={onTurn}
      />,
    )
    return { container, onTurn }
  }

  it('names the reply by its time', () => {
    const { container, onTurn } = show(null)
    const buttons = (label: string) => container.querySelectorAll<HTMLElement>(`[aria-label^="${label}"]`)
    expect(buttons('Retry')).toHaveLength(2)
    expect(buttons('Fork')).toHaveLength(1)
    buttons('Retry')[0].click()
    buttons('Rewind')[0].click()
    buttons('Fork')[0].click()
    expect(onTurn.mock.calls).toEqual([['retry', 12.5], ['rewind', 12.5], ['fork', 12.5]])
  })

  it('only offers fork, and only on a previous timestamped reply, while working', () => {
    const { container, onTurn } = show('op')
    expect(container.querySelectorAll('[aria-label^="Retry"], [aria-label^="Rewind"]')).toHaveLength(0)
    const buttons = container.querySelectorAll<HTMLButtonElement>('[aria-label^="Fork"]')
    expect(buttons).toHaveLength(1)
    buttons[0].click()
    expect(onTurn).toHaveBeenCalledExactlyOnceWith('fork', 12.5)
  })

  it('shows round statistics as text, not a button', () => {
    const round = {
      id: 'r1', index: 1, kind: 'user', model: 'm', prompt: 'go', started_at: 10, ended_at: 13, duration: 3,
      start_seq: 1, input_tokens: 100, output_tokens: 20, cached_tokens: 50, reasoning_tokens: 0,
      context_tokens: 0, context_limit: 0, tool_calls: 0, tool_failures: 0, edits: 0, cancelled: false,
      model_calls: 1, model_time: 3, tool_time: 0, ttft: null, tps: null,
    }
    const { container } = render(
      <Timeline
        view={{ ...initialView(), items: [...items.slice(0, 2), { kind: 'round', key: 'r', seq: 3, ts: 0, round }] }}
        active
        handle={createRef<TimelineHandle>()}
        onOpenFile={() => {}}
      />,
    )
    const stats = container.querySelector('.reply-foot .round-chip')!
    expect(stats.tagName).toBe('SPAN')
    expect(stats.textContent).toContain('50%')
    expect(stats.textContent).not.toContain('cached')
    expect(stats.querySelector('[data-tip^="Prompt cache hit: 50%"]')).not.toBeNull()
    expect(stats.querySelector('[data-tip^="Output split:"]')).toBeNull()
  })

  it('shows thinking and response token split in round statistics when present', () => {
    const round = {
      id: 'r2', index: 2, kind: 'user', model: 'm', prompt: 'solve', started_at: 10, ended_at: 15, duration: 5,
      start_seq: 1, input_tokens: 100, output_tokens: 250, cached_tokens: 50, reasoning_tokens: 200,
      context_tokens: 0, context_limit: 0, tool_calls: 0, tool_failures: 0, edits: 0, cancelled: false,
      model_calls: 1, model_time: 5, tool_time: 0, ttft: null, tps: null,
    }
    const { container } = render(
      <Timeline
        view={{ ...initialView(), items: [...items.slice(0, 2), { kind: 'round', key: 'r', seq: 3, ts: 0, round }] }}
        active
        handle={createRef<TimelineHandle>()}
        onOpenFile={() => {}}
      />,
    )
    const stats = container.querySelector('.reply-foot .round-chip')!
    const split = stats.querySelector('[data-tip^="Output split: 200 thinking, 50 response"]')
    expect(split).not.toBeNull()
    expect(split!.textContent).toBe('20050')
    expect(split!.querySelectorAll('svg')).toHaveLength(2)
  })
})

describe('message times', () => {
  it('shows a time only for messages that have one', () => {
    const items: TimelineItem[] = [
      { kind: 'user', key: 'u1', seq: 1, ts: 0, at: null, text: 'saved', source: 'replay', steer: false },
      { kind: 'assistant', key: 'a2', seq: 2, ts: 0, at: null, text: 'old reply', streaming: false },
      { kind: 'assistant', key: 'a3', seq: 3, ts: 0, at: Date.now() / 1000, text: 'new reply', streaming: false },
    ]
    const { container } = render(
      <Timeline
        view={{ ...initialView(), items }}
        active
        handle={createRef<TimelineHandle>()}
        onOpenFile={() => {}}
      />,
    )
    expect(container.querySelectorAll('.msg-time')).toHaveLength(0)
    expect(container.querySelectorAll('.reply-time')).toHaveLength(1)
  })
})

describe('conversation find', () => {
  const highlights = new Map<string, Set<Range> & { priority: number }>()
  beforeEach(() => {
    highlights.clear()
    vi.stubGlobal('CSS', { highlights })
    vi.stubGlobal('Highlight', class extends Set<Range> {
      priority = 0
      constructor(...ranges: Range[]) { super(ranges) }
    })
  })
  afterEach(() => vi.unstubAllGlobals())
  const items: TimelineItem[] = [
    { kind: 'user', key: 'u1', seq: 1, ts: 0, at: null, text: 'Fix the Parser', source: 'web', steer: false },
    { kind: 'thinking', key: 't2', seq: 2, ts: 0, text: 'parser thoughts', streaming: false },
    { kind: 'assistant', key: 'a3', seq: 3, ts: 0, at: null, text: 'The **parser** is fixed; parsers pass.', streaming: false },
  ]

  it('reuses stable ranges while replies stream and skips unrelated activity', async () => {
    vi.useFakeTimers()
    try {
      const props = { active: true, handle: createRef<TimelineHandle>(), find: /parser/gi }
      const view = { ...initialView(), items }
      const { rerender } = render(<Timeline {...props} view={view} />)
      const all = () => highlights.get('ene-chat-find')!
      const original = all()
      const first = [...original][0]
      const update = async (next: TimelineItem[]) => {
        await act(async () => rerender(<Timeline {...props} view={{ ...view, items: next }} />))
        await act(async () => { await vi.advanceTimersByTimeAsync(250) })
      }
      await update([...items, { kind: 'output', text: 'parser', key: 'out', seq: 4, ts: 0, ansi: null }])
      expect(all()).toBe(original)
      const reply: TimelineItem = { kind: 'assistant', key: 'a3', seq: 3, text: 'parser', ts: 0, streaming: true }
      await update([items[0], reply])
      expect(all().size).toBe(2)
      expect([...all()][0]).toBe(first)
      await update([items[0], { ...reply, text: 'parser parser' }])
      expect(all().size).toBe(3)
      await update([items[0], reply, { ...reply, key: 'a4', seq: 4 }])
      expect(all().size).toBe(3)
      await update([items[0]])
      expect([...all()]).toEqual([first])
    } finally {
      vi.useRealTimers()
    }
  })

  it('finds only messages and replies, and steps through matches', () => {
    const statuses: Array<{ index: number; count: number }> = []
    const props = {
      view: { ...initialView(), items },
      active: true,
      handle: createRef<TimelineHandle>(),
      onFindStatus: ({ index, count }: { index: number; count: number }) => statuses.push({ index, count }),
      onOpenFile: () => {},
    }
    const pattern = /parser/gi
    const { container, rerender } = render(<Timeline {...props} find={pattern} findStep={0} />)
    const texts = (name: string) => Array.from(highlights.get(name) ?? [], (range) => range.toString())
    expect(texts('ene-chat-find')).toEqual(['Parser', 'parser', 'parser'])
    expect(texts('ene-chat-find-current')).toEqual(['parser'])
    expect(highlights.get('ene-chat-find-current')?.priority).toBeGreaterThan(highlights.get('ene-chat-find')!.priority)
    // Newest first when nothing is in view (jsdom has no layout).
    expect(statuses.at(-1)).toEqual({ index: 2, count: 3 })
    expect(container.querySelector('.t-item.current')?.getAttribute('data-key')).toBe('a3')
    rerender(<Timeline {...props} find={pattern} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: 0, count: 3 })
    expect(texts('ene-chat-find-current')).toEqual(['Parser'])
    expect(container.querySelector('.t-item.current')?.getAttribute('data-key')).toBe('u1')
    rerender(<Timeline {...props} find={/\bparser\b/g} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: 0, count: 1 })
    rerender(<Timeline {...props} find={pattern} findScope={{ user: true, assistant: false }} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: 0, count: 1 })
    expect(texts('ene-chat-find')).toEqual(['Parser'])
    rerender(<Timeline {...props} find={pattern} findScope={{ user: false, assistant: true }} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: 1, count: 2 })
    expect(texts('ene-chat-find')).toEqual(['parser', 'parser'])
    rerender(<Timeline {...props} find={pattern} findScope={{ user: false, assistant: false }} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: -1, count: 0 })
    expect(highlights.size).toBe(0)
    rerender(<Timeline {...props} find={pattern} findStep={1} />)
    expect(texts('ene-chat-find')).toEqual(['Parser', 'parser', 'parser'])
    rerender(<Timeline {...props} find={null} findStep={1} />)
    expect(statuses.at(-1)).toEqual({ index: -1, count: 0 })
    expect(container.querySelector('.t-item.current')).toBeNull()
    expect(highlights.size).toBe(0)
  })
})

describe('reply translation toggle', () => {
  afterEach(() => {
    clearTranslationCache()
    vi.unstubAllGlobals()
  })

  it('translates an assistant reply in place, toggles back to original, and reuses the cache', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({ text: '已完成。', target: 'cn', model: 'fast', cached: false }),
    })
    vi.stubGlobal('fetch', fetchMock)

    const items: TimelineItem[] = [
      { kind: 'assistant', key: 'a1', seq: 1, ts: 0, at: 10, text: 'Done.', streaming: false },
    ]
    const { container } = render(
      <SessionIdContext.Provider value="s1">
        <Timeline
          view={{ ...initialView(), items }}
          active
          handle={createRef<TimelineHandle>()}
          onOpenFile={() => {}}
          canTranslate
        />
      </SessionIdContext.Provider>,
    )

    const button = container.querySelector<HTMLButtonElement>('.translate-btn')!
    expect(button).not.toBeNull()
    expect(button.getAttribute('aria-label')).toBe('Translate to Chinese')
    expect(container.querySelector('.markdown')?.textContent).toContain('Done.')

    fireEvent.click(button)
    await waitFor(() => {
      expect(container.querySelector('.markdown')?.textContent).toContain('已完成。')
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(button.getAttribute('aria-label')).toBe('Show original')
    expect(button.getAttribute('aria-pressed')).toBe('true')

    // Toggle back to original without a second network request.
    fireEvent.click(button)
    expect(container.querySelector('.markdown')?.textContent).toContain('Done.')
    expect(button.getAttribute('aria-pressed')).toBe('false')

    // Toggle back to translation from cache.
    fireEvent.click(button)
    expect(container.querySelector('.markdown')?.textContent).toContain('已完成。')
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('omits the translation button when disabled (read-only view)', () => {
    const items: TimelineItem[] = [
      { kind: 'assistant', key: 'a1', seq: 1, ts: 0, at: 10, text: 'Done.', streaming: false },
    ]
    const { container } = render(
      <SessionIdContext.Provider value="s1">
        <Timeline
          view={{ ...initialView(), items }}
          active
          handle={createRef<TimelineHandle>()}
          onOpenFile={() => {}}
        />
      </SessionIdContext.Provider>,
    )
    expect(container.querySelector('.translate-btn')).toBeNull()
  })
})
