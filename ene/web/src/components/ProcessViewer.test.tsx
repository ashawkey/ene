import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { readProcessOutput, stopProcess } from '../lib/api'
import type { ProcessActivity } from '../lib/protocol'
import { logSegments, ProcessCommand, ProcessViewer } from './ProcessViewer'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  stopProcess: vi.fn(async () => ({ ok: true })),
  readProcessOutput: vi.fn(async () => ({ start: 0, end: 0, size: 0, text: '' })),
}))

describe('ProcessCommand', () => {
  it('shows one line folded and the full command unfolded', () => {
    const command = `source env.sh; srun --mem=64G \\\n  python train.py ${'--flag '.repeat(80)}--last`
    const { container } = render(<ProcessCommand command={command} />)
    expect(container.querySelector('.proc-command-full')).toBeNull()
    expect(container.querySelector('.clamp')?.textContent).not.toContain('\n')

    fireEvent.click(screen.getByRole('button', { expanded: false }))
    expect(container.querySelector('.proc-command-full')?.textContent).toBe(`$ ${command}`)
    expect(screen.getByRole('button', { name: 'Copy command' })).toBeTruthy()
  })
})

describe('logSegments', () => {
  it('splits JSON records from plain runs and keeps the exact text', () => {
    const text = 'start\nmore\n{"a": 1}\n{"b": [true]}\nend'
    const segments = logSegments(text)
    expect(segments.map((segment) => segment.json)).toEqual([false, true, true, false])
    const joined = segments.map((segment) => segment.json ? segment.tokens.map((token) => token.text).join('') : segment.text).join('')
    expect(joined).toBe(text)
  })
})

describe('ProcessViewer', () => {
  beforeEach(() => {
    HTMLElement.prototype.scrollTo = () => {}
  })

  it('keeps the stop button armed again soon after for the full delay', async () => {
    vi.useFakeTimers()
    try {
      const process = {
        process_id: 'p1', label: 'npm run dev', command: '', elapsed_seconds: 5, last_line: '', watching: false,
        status: 'running', exit_code: null, log_bytes: 0, events_bytes: 0, kind: 'shell',
      } as ProcessActivity
      render(
        <ProcessViewer sessionId="s1" process={process} receivedAt={Date.now()} connected onClose={() => {}} onOpenFile={() => {}} />,
      )
      const stop = () => screen.getByRole('button', { name: /stop/i })
      fireEvent.click(stop())
      act(() => { vi.advanceTimersByTime(1000) })
      await act(async () => { fireEvent.click(stop()) })
      expect(stopProcess).toHaveBeenCalledTimes(1)
      // Still running; arm again 2 s after the first arm.
      act(() => { vi.advanceTimersByTime(1000) })
      fireEvent.click(stop())
      act(() => { vi.advanceTimersByTime(1500) })
      expect(stop()).toHaveAccessibleName('Click again to stop')
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows Working instead of a stale Completed footer while a resumed subagent is running', async () => {
    vi.mocked(readProcessOutput).mockResolvedValueOnce({
      start: 0,
      end: 100,
      size: 100,
      status: 'running',
      events: [
        { seq: 1, type: 'user_message', data: { text: 'turn 1', source: 'task' } },
        { seq: 2, type: 'assistant_message', data: { text: 'reply 1' } },
        { seq: 3, type: 'subagent_result', data: { success: true, outcome: 'completed', token_usage: { total: 500 } } },
      ],
    })
    const process = {
      process_id: 'a1', label: 'audit', command: 'subagent (explorer)', elapsed_seconds: 15, last_line: '',
      watching: true, status: 'running', exit_code: null, log_bytes: 0, events_bytes: 100, kind: 'agent',
    } as ProcessActivity
    render(
      <ProcessViewer sessionId="s1" process={process} receivedAt={Date.now()} connected onClose={() => {}} onOpenFile={() => {}} />,
    )
    expect(await screen.findByText('Working…')).toBeTruthy()
    expect(screen.queryByText('Completed')).toBeNull()
    expect(await screen.findByText('reply 1')).toBeTruthy()
  })

  it('waits until multi-page catch-up finishes before mounting the timeline and mounts only the tail page first', async () => {
    let resolveSecond!: (value: { start: number; end: number; size: number; status: 'exited'; events: Array<{ seq: number; type: string; data: Record<string, unknown> }> }) => void
    const secondPage = new Promise<{ start: number; end: number; size: number; status: 'exited'; events: Array<{ seq: number; type: string; data: Record<string, unknown> }> }>((resolve) => {
      resolveSecond = resolve
    })
    const firstEvents = Array.from({ length: 30 }, (_, i) => ({
      seq: i + 1,
      type: 'user_message',
      data: { text: `early-msg-${i + 1}`, source: 'task' },
    }))
    const secondEvents = Array.from({ length: 30 }, (_, i) => ({
      seq: i + 31,
      type: 'user_message',
      data: { text: `late-msg-${i + 31}`, source: 'task' },
    }))
    vi.mocked(readProcessOutput)
      .mockResolvedValueOnce({ start: 0, end: 100, size: 200, status: 'exited', events: firstEvents })
      .mockReturnValueOnce(secondPage)

    const process = {
      process_id: 'a2', label: 'long run', command: 'subagent (coder)', elapsed_seconds: 30, last_line: '',
      watching: false, status: 'exited', exit_code: 0, log_bytes: 0, events_bytes: 200, kind: 'agent',
    } as ProcessActivity
    const { container } = render(
      <ProcessViewer sessionId="s1" process={process} receivedAt={Date.now()} connected onClose={() => {}} onOpenFile={() => {}} />,
    )

    // After page 1 resolves, page 2 is still in flight: keep showing the spinner
    // instead of mounting the oldest messages and jumping page by page.
    await act(async () => { await Promise.resolve() })
    expect(container.querySelector('.proc-loading')).not.toBeNull()
    expect(screen.queryByText('early-msg-1')).toBeNull()

    await act(async () => {
      resolveSecond({ start: 100, end: 200, size: 200, status: 'exited', events: secondEvents })
      await secondPage
    })

    // Once caught up, the newest messages are mounted immediately while older
    // messages stay deferred behind the earlier-history sentinel.
    expect(await screen.findByText('late-msg-60')).toBeTruthy()
    expect(screen.queryByText('early-msg-1')).toBeNull()
    expect(screen.getByText('Loading earlier history…')).toBeTruthy()
  })

  it('reveals earlier pages when the timeline loads older history', async () => {
    let triggerIntersect: (() => void) | null = null
    class FakeIntersectionObserver {
      private cb: IntersectionObserverCallback
      constructor(cb: IntersectionObserverCallback) { this.cb = cb }
      observe(target: Element) {
        triggerIntersect = () => this.cb([{ isIntersecting: true, target } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
      disconnect() {}
      unobserve() {}
      takeRecords() { return [] }
      root = null
      rootMargin = ''
      thresholds = []
    }
    vi.stubGlobal('IntersectionObserver', FakeIntersectionObserver)
    try {
      const events = Array.from({ length: 60 }, (_, i) => ({
        seq: i + 1,
        type: 'user_message',
        data: { text: `turn-msg-${i + 1}`, source: 'task' },
      }))
      vi.mocked(readProcessOutput).mockResolvedValueOnce({
        start: 0, end: 200, size: 200, status: 'exited', events,
      })
      const process = {
        process_id: 'a3', label: 'paged', command: 'subagent (coder)', elapsed_seconds: 10, last_line: '',
        watching: false, status: 'exited', exit_code: 0, log_bytes: 0, events_bytes: 200, kind: 'agent',
      } as ProcessActivity
      render(
        <ProcessViewer sessionId="s1" process={process} receivedAt={Date.now()} connected onClose={() => {}} onOpenFile={() => {}} />,
      )
      expect(await screen.findByText('turn-msg-60')).toBeTruthy()
      expect(screen.queryByText('turn-msg-1')).toBeNull()
      expect(triggerIntersect).not.toBeNull()
      act(() => { triggerIntersect?.() })
      expect(await screen.findByText('turn-msg-1')).toBeTruthy()
      expect(screen.queryByText('Loading earlier history…')).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('keeps initial catch-up batching and tail pagination intact when retrying after a read error', async () => {
    const events = Array.from({ length: 60 }, (_, i) => ({
      seq: i + 1,
      type: 'user_message',
      data: { text: `retry-msg-${i + 1}`, source: 'task' },
    }))
    vi.mocked(readProcessOutput)
      .mockRejectedValueOnce(new Error('transient failure'))
      .mockResolvedValueOnce({ start: 0, end: 100, size: 200, status: 'exited', events: events.slice(0, 30) })
      .mockResolvedValueOnce({ start: 100, end: 200, size: 200, status: 'exited', events: events.slice(30) })

    const process = {
      process_id: 'a4', label: 'retry run', command: 'subagent (coder)', elapsed_seconds: 12, last_line: '',
      watching: false, status: 'exited', exit_code: 0, log_bytes: 0, events_bytes: 200, kind: 'agent',
    } as ProcessActivity
    render(
      <ProcessViewer sessionId="s1" process={process} receivedAt={Date.now()} connected onClose={() => {}} onOpenFile={() => {}} />,
    )

    expect(await screen.findByText('Could not read the conversation.')).toBeTruthy()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    })

    expect(await screen.findByText('retry-msg-60')).toBeTruthy()
    expect(screen.queryByText('retry-msg-1')).toBeNull()
    expect(screen.getByText('Loading earlier history…')).toBeTruthy()
  })
})
