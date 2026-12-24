import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { FloatingTip, TooltipLayer, placeTip } from './Tooltip'

const rect = (left: number, top: number, width: number, height: number) => ({
  left,
  top,
  right: left + width,
  bottom: top + height,
  width,
  height,
})

describe('placeTip', () => {
  it('places below and centered by default when space allows', () => {
    const place = placeTip(rect(200, 100, 40, 20), { width: 100, height: 30 }, { width: 800, height: 600 }, 'bottom')
    expect(place).toEqual({ left: 170, top: 126, side: 'bottom' })
  })

  it('flips from bottom to top when near the bottom edge', () => {
    const place = placeTip(rect(200, 560, 40, 24), { width: 100, height: 40 }, { width: 800, height: 600 }, 'bottom')
    expect(place).toEqual({ left: 170, top: 514, side: 'top' })
  })

  it('flips from top to bottom when near the top edge', () => {
    const place = placeTip(rect(200, 10, 40, 24), { width: 120, height: 60 }, { width: 800, height: 600 }, 'top')
    expect(place).toEqual({ left: 160, top: 40, side: 'bottom' })
  })

  it('clamps horizontally inside the viewport near left and right edges', () => {
    const nearRight = placeTip(rect(760, 200, 30, 20), { width: 200, height: 40 }, { width: 800, height: 600 }, 'top')
    expect(nearRight.left).toBe(592) // 800 - 8 - 200
    expect(nearRight.side).toBe('top')

    const nearLeft = placeTip(rect(4, 200, 20, 20), { width: 200, height: 40 }, { width: 800, height: 600 }, 'top')
    expect(nearLeft.left).toBe(8)
  })

  it('places to the right for rail items and flips left when right space is insufficient', () => {
    const right = placeTip(rect(10, 100, 36, 36), { width: 120, height: 28 }, { width: 800, height: 600 }, 'right', 10)
    expect(right).toEqual({ left: 56, top: 104, side: 'right' })

    const flipped = placeTip(rect(740, 100, 36, 36), { width: 120, height: 28 }, { width: 800, height: 600 }, 'right', 10)
    expect(flipped).toEqual({ left: 610, top: 104, side: 'left' })
  })
})

describe('TooltipLayer', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders [data-tip] content in a document.body portal after hover delay and hides on leave', () => {
    vi.useFakeTimers()
    const { container } = render(
      <>
        <div className="panel" style={{ overflow: 'hidden' }}>
          <button type="button" data-tip="Inspect details">Hover me</button>
        </div>
        <TooltipLayer />
      </>,
    )
    const button = screen.getByRole('button', { name: 'Hover me' })
    fireEvent.mouseOver(button)
    expect(screen.queryByRole('tooltip')).toBeNull()

    act(() => { vi.advanceTimersByTime(350) })
    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveTextContent('Inspect details')
    // Portal must be mounted on document.body, outside any clipping panel.
    expect(tooltip.parentElement).toBe(document.body)
    expect(container.contains(tooltip)).toBe(false)

    fireEvent.mouseOut(button, { relatedTarget: document.body })
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('updates live when data-tip changes while hovered and dismisses on scroll or pointerdown', async () => {
    vi.useFakeTimers()
    const { rerender } = render(
      <>
        <button type="button" data-tip="Copy">Copy</button>
        <TooltipLayer />
      </>,
    )
    const button = screen.getByRole('button', { name: 'Copy' })
    fireEvent.mouseOver(button)
    act(() => { vi.advanceTimersByTime(350) })
    expect(screen.getByRole('tooltip')).toHaveTextContent('Copy')

    rerender(
      <>
        <button type="button" data-tip="Copied">Copy</button>
        <TooltipLayer />
      </>,
    )
    await act(async () => { await Promise.resolve() })
    expect(screen.getByRole('tooltip')).toHaveTextContent('Copied')

    fireEvent.scroll(document)
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('uses right side placement inside the collapsed sidebar rail', () => {
    vi.useFakeTimers()
    render(
      <>
        <nav className="sidebar rail">
          <button type="button" data-tip="Expand sidebar">Expand</button>
        </nav>
        <TooltipLayer />
      </>,
    )
    const button = screen.getByRole('button', { name: 'Expand' })
    fireEvent.mouseOver(button)
    act(() => { vi.advanceTimersByTime(350) })
    expect(screen.getByRole('tooltip')).toHaveAttribute('data-side', 'right')
  })

  it('ignores mouseover while a mouse button is held (e.g. during drag) and dismisses on Escape', () => {
    vi.useFakeTimers()
    render(
      <>
        <button type="button" data-tip="Resize sidebar" data-tip-side="right">Handle</button>
        <TooltipLayer />
      </>,
    )
    const button = screen.getByRole('button', { name: 'Handle' })
    fireEvent.mouseOver(button, { buttons: 1 })
    act(() => { vi.advanceTimersByTime(500) })
    expect(screen.queryByRole('tooltip')).toBeNull()

    fireEvent.mouseOver(button, { buttons: 0 })
    act(() => { vi.advanceTimersByTime(350) })
    expect(screen.getByRole('tooltip')).toHaveAttribute('data-side', 'right')

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('clears the tooltip when an ancestor unmounts the hovered element', async () => {
    vi.useFakeTimers()
    const { rerender } = render(
      <>
        <div className="dialog">
          <div className="inner">
            <button type="button" data-tip="Inside dialog">Action</button>
          </div>
        </div>
        <TooltipLayer />
      </>,
    )
    fireEvent.mouseOver(screen.getByRole('button', { name: 'Action' }))
    act(() => { vi.advanceTimersByTime(350) })
    expect(screen.getByRole('tooltip')).toHaveTextContent('Inside dialog')

    rerender(<TooltipLayer />)
    await act(async () => { await Promise.resolve() })
    expect(screen.queryByRole('tooltip')).toBeNull()
  })
})

describe('FloatingTip', () => {
  it('renders rich content in a document.body portal with preferred placement', () => {
    const { container } = render(
      <div className="clipped">
        <FloatingTip anchor={rect(300, 300, 20, 80)} preferred="top" className="chart-tip">
          <div>Round 1</div>
        </FloatingTip>
      </div>,
    )
    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveClass('floating-tip', 'chart-tip')
    expect(tooltip).toHaveTextContent('Round 1')
    expect(tooltip.parentElement).toBe(document.body)
    expect(container.contains(tooltip)).toBe(false)
  })
})
