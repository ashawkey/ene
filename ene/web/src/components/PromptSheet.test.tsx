import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { Prompt } from '../lib/protocol'
import { CHOICE_KEY_GRACE_MS, PromptSheet } from './PromptSheet'
import { Modal } from './ui'

const question: Prompt = { id: 'p1', kind: 'select', message: 'Proceed?', choices: ['yes', 'no'], default: '' }

function setup({ active = true, modal = false } = {}) {
  const onAnswer = vi.fn()
  const onCancel = vi.fn()
  const onClose = vi.fn()
  render(
    <>
      <PromptSheet prompt={question} active={active} connected onAnswer={onAnswer} onCancel={onCancel} />
      <div className="composer"><textarea aria-label="Message" defaultValue="" /></div>
      <input aria-label="Find in conversation" defaultValue="" />
      {modal ? <Modal onClose={onClose} label="File"><p>file</p></Modal> : null}
    </>,
  )
  return { onAnswer, onCancel, onClose }
}

describe('PromptSheet keys', () => {
  it('answers with a number key from the empty composer and dismisses with Escape', () => {
    const { onAnswer, onCancel } = setup()
    const composer = screen.getByLabelText('Message')
    fireEvent.keyDown(composer, { key: '2' })
    expect(onAnswer).toHaveBeenCalledWith('no')
    fireEvent.keyDown(composer, { key: 'Escape' })
    expect(onCancel).toHaveBeenCalledTimes(1)
  })

  it('ignores keys while its session is not in view', () => {
    // Another session's question must not take this pane's keys.
    const { onAnswer, onCancel } = setup({ active: false })
    const composer = screen.getByLabelText('Message')
    expect(fireEvent.keyDown(composer, { key: '2' })).toBe(true)
    expect(fireEvent.keyDown(composer, { key: 'Escape' })).toBe(true)
    expect(onAnswer).not.toHaveBeenCalled()
    expect(onCancel).not.toHaveBeenCalled()
  })

  it('leaves Escape and digits to an open dialog', () => {
    const { onAnswer, onCancel, onClose } = setup({ modal: true })
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(onCancel).not.toHaveBeenCalled()
    fireEvent.keyDown(document.body, { key: '1' })
    expect(onAnswer).not.toHaveBeenCalled()
  })

  it('can answer again when the link comes back with the question still open', () => {
    // An answer lost with a dropped link must not leave the sheet disabled.
    const onAnswer = vi.fn()
    const sheet = (connected: boolean) => (
      <PromptSheet prompt={question} active connected={connected} onAnswer={onAnswer} onCancel={() => undefined} />
    )
    const { rerender } = render(sheet(true))
    fireEvent.click(screen.getByText('yes'))
    expect(screen.getByText('yes').closest('button')).toBeDisabled()
    rerender(sheet(false))
    rerender(sheet(true))
    expect(screen.getByText('yes').closest('button')).toBeEnabled()
  })

  it('stays answerable when the answer is refused', () => {
    const onAnswer = vi.fn(() => false)
    render(<PromptSheet prompt={question} active connected onAnswer={onAnswer} onCancel={() => undefined} />)
    fireEvent.click(screen.getByText('no'))
    expect(onAnswer).toHaveBeenCalledWith('no')
    expect(screen.getByText('no').closest('button')).toBeEnabled()
  })

  it('keeps the scroll position on updates and resets it for the next question', () => {
    const choices = Array.from({ length: 100 }, (_, index) => `Round ${index + 1}`)
    const onAnswer = vi.fn()
    const sheet = (id: string, connected = true) => (
      <PromptSheet prompt={{ ...question, id, choices }} active connected={connected} onAnswer={onAnswer} onCancel={() => undefined} />
    )
    const { rerender } = render(sheet('fork'))
    const scrollArea = () => screen.getByText('Round 100').closest('.prompt-body')!
    scrollArea().scrollTop = 400
    rerender(sheet('fork', false))
    expect(scrollArea().scrollTop).toBe(400)
    rerender(sheet('rewind'))
    expect(scrollArea().scrollTop).toBe(0)
    fireEvent.click(screen.getByText('Round 100'))
    expect(onAnswer).toHaveBeenCalledWith('Round 100')
  })

  it('leaves other fields their own keys', () => {
    const { onAnswer, onCancel } = setup()
    const find = screen.getByLabelText('Find in conversation')
    expect(fireEvent.keyDown(find, { key: '1' })).toBe(true)
    expect(fireEvent.keyDown(find, { key: 'Escape' })).toBe(true)
    expect(onAnswer).not.toHaveBeenCalled()
    expect(onCancel).not.toHaveBeenCalled()
  })
})

describe('PromptSheet choice questions', () => {
  const choice: Prompt = {
    id: 'c1', kind: 'choice', message: 'Which approach?', choices: [], default: '',
    options: [{ label: 'Blocking', description: 'Reuse the prompt broker' }, { label: 'Ending' }],
    multiple: false, allow_other: true,
  }
  const decoded = (onAnswer: ReturnType<typeof vi.fn>) => JSON.parse(onAnswer.mock.calls[0][0] as string)

  it('answers a single choice with one click or digit, showing descriptions', () => {
    const onAnswer = vi.fn()
    const now = vi.spyOn(Date, 'now')
    now.mockReturnValue(1_000)
    render(<PromptSheet prompt={choice} active connected onAnswer={onAnswer} onCancel={() => undefined} />)
    expect(screen.getByText('Reuse the prompt broker')).toBeInTheDocument()
    // Keys typed just before the question appeared do not answer it.
    fireEvent.keyDown(document.body, { key: '2' })
    expect(onAnswer).not.toHaveBeenCalled()
    now.mockReturnValue(1_000 + CHOICE_KEY_GRACE_MS)
    fireEvent.keyDown(document.body, { key: '2' })
    expect(decoded(onAnswer)).toEqual({ selected: ['Ending'], other: null })
    now.mockRestore()
  })

  it('never takes digits typed into the composer', () => {
    const onAnswer = vi.fn()
    const now = vi.spyOn(Date, 'now').mockReturnValue(1_000)
    render(
      <>
        <PromptSheet prompt={choice} active connected onAnswer={onAnswer} onCancel={() => undefined} />
        <div className="composer"><textarea aria-label="Message" defaultValue="" /></div>
      </>,
    )
    now.mockReturnValue(10_000)
    expect(fireEvent.keyDown(screen.getByLabelText('Message'), { key: '1' })).toBe(true)
    expect(onAnswer).not.toHaveBeenCalled()
    now.mockRestore()
  })

  it('sends a typed answer instead of an option, and keeps digits as typed text', () => {
    const onAnswer = vi.fn()
    render(<PromptSheet prompt={choice} active connected onAnswer={onAnswer} onCancel={() => undefined} />)
    const other = screen.getByLabelText('Other answer')
    fireEvent.change(other, { target: { value: 'Option 3' } })
    expect(fireEvent.keyDown(other, { key: '1' })).toBe(true)
    fireEvent.keyDown(other, { key: 'Enter' })
    expect(decoded(onAnswer)).toEqual({ selected: [], other: 'Option 3' })
  })

  it('toggles several options and submits them together', () => {
    const onAnswer = vi.fn()
    const multiple = { ...choice, multiple: true, allow_other: false }
    render(<PromptSheet prompt={multiple} active connected onAnswer={onAnswer} onCancel={() => undefined} />)
    const submit = screen.getByRole('button', { name: 'Submit selection' })
    expect(submit).toBeDisabled()
    fireEvent.click(screen.getByText('Ending'))
    fireEvent.click(screen.getByText('Blocking'))
    expect(screen.getByText('Blocking').closest('button')).toHaveAttribute('aria-pressed', 'true')
    expect(onAnswer).not.toHaveBeenCalled()
    fireEvent.click(submit)
    expect(decoded(onAnswer)).toEqual({ selected: ['Ending', 'Blocking'], other: null })
    expect(screen.queryByLabelText('Other answer')).toBeNull()
  })
})
