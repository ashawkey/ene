import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it } from 'vitest'

import type { PlanStep } from '../lib/protocol'
import { PlanCard, planProgress } from './PlanCard'

const plan: PlanStep[] = [
  { step: 'Read the code', status: 'completed' },
  { step: 'Write the fix', status: 'in_progress' },
  { step: 'Run the tests', status: 'pending' },
]

describe('PlanCard', () => {
  beforeEach(() => localStorage.clear())

  it('shows progress and the current step, and folds the list', () => {
    render(<PlanCard plan={plan} />)
    expect(screen.getByText('1/3')).toBeInTheDocument()
    expect(screen.getAllByRole('listitem')).toHaveLength(3)
    expect(screen.getAllByText('Write the fix')).toHaveLength(2)
    fireEvent.click(screen.getByRole('button', { expanded: true }))
    expect(screen.queryByText('Run the tests')).toBeNull()
    expect(screen.getByText('Write the fix')).toBeInTheDocument()
  })

  it('remembers the folded state', () => {
    const { unmount } = render(<PlanCard plan={plan} />)
    fireEvent.click(screen.getByRole('button', { expanded: true }))
    unmount()
    render(<PlanCard plan={plan} />)
    expect(screen.getByRole('button', { expanded: false })).toBeInTheDocument()
  })

  it('hides once every step is done or there is no plan', () => {
    const done = plan.map((item) => ({ ...item, status: 'completed' as const }))
    const { container, rerender } = render(<PlanCard plan={done} />)
    expect(container).toBeEmptyDOMElement()
    rerender(<PlanCard plan={[]} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('folds while a question is open, then restores the saved choice', () => {
    const { rerender } = render(<PlanCard plan={plan} collapsed />)
    expect(screen.queryByRole('list')).toBeNull()
    expect(screen.getByRole('button', { expanded: false })).toBeDisabled()
    rerender(<PlanCard plan={plan} />)
    expect(screen.getAllByRole('listitem')).toHaveLength(3)
  })

  it('falls back to the next pending step as current', () => {
    expect(planProgress([{ step: 'A', status: 'completed' }, { step: 'B', status: 'pending' }]).current?.step).toBe('B')
  })
})
