import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { RoundStats } from '../lib/protocol'
import { StatsPanel } from './Stats'

// The panel reads the clock once per render: count renders through it.
const renders = vi.hoisted(() => ({ count: 0 }))
vi.mock('./ui', async (importOriginal) => {
  const ui = await importOriginal<typeof import('./ui')>()
  return { ...ui, useNow: (active: boolean) => { renders.count++; return ui.useNow(active) } }
})

const round = (index: number): RoundStats => ({
  id: `r${index}`, index, kind: 'user', model: 'fast', prompt: `task ${index}`, started_at: 0, ended_at: 2, duration: 2,
  start_seq: 0, input_tokens: 100, output_tokens: 10, cached_tokens: 50, reasoning_tokens: 0, context_tokens: 100,
  context_limit: 1000, tool_calls: 1, tool_failures: 0, edits: 0, cancelled: false, model_calls: 1, model_time: 1,
  tool_time: 0.5, ttft: 0.3, tps: 40,
})

describe('statistics panel', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })
  it('does not re-render for a streamed frame that changed none of its props', () => {
    const rounds = [round(1), round(2)]
    const onJump = vi.fn()
    const panel = (list: RoundStats[], live: RoundStats | null = null) => (
      <StatsPanel rounds={list} activeRound={live} active={false} context={null} operationSince={null} onJump={onJump} />
    )
    const { rerender } = render(panel(rounds))
    const initial = renders.count
    rerender(panel(rounds))
    expect(renders.count).toBe(initial)
    rerender(panel([...rounds, round(3)]))
    expect(renders.count).toBe(initial + 1)
    expect(screen.getByText('task 3')).toBeInTheDocument()
  })

  it('includes the running round in totals and the round table', () => {
    const live = { ...round(2), ended_at: null, duration: 60, tool_calls: 7 }
    render(<StatsPanel rounds={[round(1)]} activeRound={live} active={false} context={null} operationSince={null} onJump={vi.fn()} />)
    expect(screen.getByText('task 2').closest('button')).toHaveClass('live')
    expect(screen.getByText('8 calls')).toBeInTheDocument()
    // The average covers finished rounds only.
    expect(screen.getByText('avg 2.0s')).toBeInTheDocument()
  })

  it('renders chart hover details in a top-layer document.body portal outside the panel', () => {
    const { container } = render(
      <StatsPanel rounds={[round(1)]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />,
    )
    const hit = container.querySelector('.chart .hit')!
    fireEvent.mouseEnter(hit)
    const tip = screen.getByRole('tooltip')
    expect(tip).toHaveClass('floating-tip', 'chart-tip')
    expect(tip).toHaveTextContent('Round 1')
    expect(tip.parentElement).toBe(document.body)
    expect(container.contains(tip)).toBe(false)

    fireEvent.mouseLeave(container.querySelector('.chart')!)
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('keeps hovered chart details live as the active round updates and clears if removed', () => {
    const live = { ...round(1), ended_at: null, duration: 5 }
    const { container, rerender } = render(
      <StatsPanel rounds={[]} activeRound={live} active context={null} operationSince={null} onJump={vi.fn()} />,
    )
    fireEvent.mouseEnter(container.querySelector('.chart .hit')!)
    expect(screen.getByRole('tooltip')).toHaveTextContent('5.0s so far')

    rerender(
      <StatsPanel rounds={[]} activeRound={{ ...live, duration: 12 }} active context={null} operationSince={null} onJump={vi.fn()} />,
    )
    expect(screen.getByRole('tooltip')).toHaveTextContent('12s so far')

    rerender(
      <StatsPanel rounds={[]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />,
    )
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('splits thinking and response tokens in tiles, context card, and chart tooltips', () => {
    const thinkingRound = { ...round(1), output_tokens: 500, reasoning_tokens: 380 }
    const { container } = render(
      <StatsPanel
        rounds={[thinkingRound]}
        activeRound={null}
        active={false}
        context={{
          context_tokens: 200,
          context_limit: 1000,
          input_tokens: 100,
          output_tokens: 500,
          cached_tokens: 50,
          reasoning_tokens: 380,
        }}
        operationSince={null}
        onJump={vi.fn()}
      />,
    )
    expect(screen.getAllByText('380 thinking')).toHaveLength(2)
    expect(screen.getAllByText('120 response')).toHaveLength(2)
    expect(screen.getByText('Thinking')).toBeInTheDocument()
    expect(screen.getByText('Response')).toBeInTheDocument()

    fireEvent.mouseEnter(container.querySelector('.chart .hit')!)
    const tip = screen.getByRole('tooltip')
    expect(tip).toHaveTextContent('Thinking380')
    expect(tip).toHaveTextContent('Response120')
  })

  it('switches the token chart between total counts and per-round percentage share', () => {
    const sample = { ...round(1), input_tokens: 100, cached_tokens: 50, output_tokens: 10 }
    const { container, unmount } = render(
      <StatsPanel rounds={[sample]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />,
    )
    const tokenChart = screen.getByRole('img', { name: 'Tokens per round' })
    expect(tokenChart).not.toHaveTextContent('100%')

    fireEvent.click(screen.getByRole('button', { name: '%' }))
    expect(tokenChart).toHaveTextContent('100%')
    expect(tokenChart).toHaveTextContent('50%')

    fireEvent.mouseEnter(container.querySelector('.chart .hit')!)
    const tip = screen.getByRole('tooltip')
    expect(tip).toHaveTextContent('Input45% (50)')
    expect(tip).toHaveTextContent('Cached45% (50)')
    expect(tip).toHaveTextContent('Response9% (10)')

    // Choice persists across remounts.
    unmount()
    render(<StatsPanel rounds={[sample]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />)
    expect(screen.getByRole('button', { name: '%' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('filters token chart series via legend buttons and recomputes percentages', () => {
    const sample = { ...round(1), input_tokens: 100, cached_tokens: 50, output_tokens: 10 }
    const { container } = render(
      <StatsPanel rounds={[sample]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />,
    )
    const tokenChart = screen.getByRole('img', { name: 'Tokens per round' })
    expect(tokenChart.querySelector('.bar.s-cached')).not.toBeNull()

    const cachedBtn = screen.getByRole('button', { name: 'Cached' })
    fireEvent.click(cachedBtn)
    expect(cachedBtn).toHaveAttribute('aria-pressed', 'false')
    expect(tokenChart.querySelector('.bar.s-cached')).toBeNull()

    // Switching to % normalizes across the remaining active series (50 fresh + 10 response = 60).
    fireEvent.click(screen.getByRole('button', { name: '%' }))
    fireEvent.mouseEnter(container.querySelector('.chart .hit')!)
    const tip = screen.getByRole('tooltip')
    expect(tip).toHaveTextContent('Input83% (50)')
    expect(tip).toHaveTextContent('Response17% (10)')
    expect(tip).not.toHaveTextContent('Cached')

    // Hiding the last remaining visible series restores all series instead of leaving an empty chart.
    fireEvent.click(screen.getByRole('button', { name: 'Input' }))
    fireEvent.click(screen.getByRole('button', { name: 'Thinking' }))
    fireEvent.click(screen.getByRole('button', { name: 'Response' }))
    expect(cachedBtn).toHaveAttribute('aria-pressed', 'true')
  })

  it('adapts chart SVG viewBox width to container resize without stretching text', () => {
    const callbacks: Array<(entries: Array<{ contentRect: { width: number } }>) => void> = []
    class FakeResizeObserver {
      callback: (entries: Array<{ contentRect: { width: number } }>) => void
      constructor(cb: (entries: Array<{ contentRect: { width: number } }>) => void) {
        this.callback = cb
        callbacks.push(cb)
      }
      observe() {}
      disconnect() {}
    }
    vi.stubGlobal('ResizeObserver', FakeResizeObserver)

    render(
      <StatsPanel rounds={[round(1), round(2)]} activeRound={null} active={false} context={null} operationSince={null} onJump={vi.fn()} />,
    )
    const tokenChart = screen.getByRole('img', { name: 'Tokens per round' })
    expect(tokenChart).not.toHaveAttribute('preserveAspectRatio')
    expect(tokenChart).toHaveAttribute('viewBox', '0 0 320 116')

    act(() => {
      for (const cb of callbacks) cb([{ contentRect: { width: 560 } }])
    })
    expect(tokenChart).toHaveAttribute('viewBox', '0 0 560 116')
  })
})
