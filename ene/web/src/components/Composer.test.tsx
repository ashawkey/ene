import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import type { ComponentProps } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { deleteAttachment, pathCompletions, sessionOptions, uploadRaw } from '../lib/api'
import { resetTransfers } from '../lib/transfers'
import { Composer } from './Composer'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  pathCompletions: vi.fn(),
  sessionOptions: vi.fn(),
  uploadRaw: vi.fn(),
  deleteAttachment: vi.fn(async () => ({ ok: true })),
}))

function Input(props: Partial<ComponentProps<typeof Composer>>) {
  const [draft, setDraft] = useState('')
  return (
    <Composer
      sessionId="s1"
      draft={draft}
      onDraft={setDraft}
      onSubmit={() => true}
      onCancel={() => {}}
      onWithdraw={() => {}}
      busy={false}
      connected
      commands={{ help: 'Help' }}
      history={[]}
      pending={null}
      outbox={[]}
      withdrawing={false}
      indicator={null}
      operationSince={null}
      runningProcesses={0}
      onProcesses={() => {}}
      focusSignal={0}
      cwd="/work"
      model="fast"
      onModel={() => {}}
      onEffort={() => {}}
      {...props}
    />
  )
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.mocked(pathCompletions).mockResolvedValue(['@ene/'])
  // Model choices load only in the picker tests, so other updates stay inside act().
  vi.mocked(sessionOptions).mockReturnValue(new Promise(() => {}))
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('composer completion', () => {
  it('shows commands immediately and requests files after 50 ms', async () => {
    render(<Input />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: '/' } })
    expect(screen.getByRole('option', { name: '/help Help' })).toBeInTheDocument()
    expect(pathCompletions).not.toHaveBeenCalled()

    fireEvent.change(field, { target: { value: '@' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(49) })
    expect(pathCompletions).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(pathCompletions).toHaveBeenCalledWith('s1', '')
    expect(screen.getByRole('option', { name: 'ene/' })).toBeInTheDocument()
  })

  it('debounces file lookup while typing', async () => {
    render(<Input />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: '@' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(25) })
    fireEvent.change(field, { target: { value: '@e' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(49) })
    expect(pathCompletions).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(pathCompletions).toHaveBeenCalledExactlyOnceWith('s1', 'e')
  })
})

describe('composer file lookup notes', () => {
  it('opens the popup with a note while files are searched, then lists them', async () => {
    let resolve: (items: string[]) => void = () => {}
    vi.mocked(pathCompletions).mockReturnValue(new Promise<string[]>((done) => { resolve = done }))
    render(<Input />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    // A query no earlier test cached.
    fireEvent.change(field, { target: { value: '@en' } })
    expect(screen.getByRole('status')).toHaveTextContent('Searching files…')
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    await act(async () => resolve(['@ene/']))
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.getByRole('option', { name: 'ene/' })).toBeInTheDocument()
  })

  it('says when nothing matches, and Escape closes the note', async () => {
    vi.mocked(pathCompletions).mockResolvedValue([])
    render(<Input />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: '@zzz' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(screen.getByText('No matching files.')).toBeInTheDocument()
    fireEvent.keyDown(field, { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
  })
})

describe('composer status strip', () => {
  it('shows running background processes while idle', () => {
    const onProcesses = vi.fn()
    render(<Input runningProcesses={2} onProcesses={onProcesses} />)
    fireEvent.click(screen.getByText('2 running'))
    expect(onProcesses).toHaveBeenCalled()
  })

  it('hides when idle without processes', () => {
    const { container } = render(<Input />)
    expect(container.querySelector('.status-strip')).toBeNull()
  })

  it('shows the live output rate while streaming', () => {
    const indicator = { label: 'Working', input_tokens: 10, output_tokens: 2, tps: 42.5, receivedAt: Date.now() }
    render(<Input busy indicator={indicator} operationSince={Date.now() / 1000} />)
    expect(screen.getByText('~42.5 tok/s')).toBeTruthy()
  })

  it('lists multi-line progress rows below the strip', () => {
    const suffix = '1/5 completed · 1 succeeded · 0 failed\n├ 2 · first item\n└ 3 · second item'
    const indicator = { label: 'Batch', suffix, receivedAt: Date.now() }
    const { container } = render(<Input busy indicator={indicator} operationSince={Date.now() / 1000} />)
    expect(container.querySelector('.status-live')).toHaveTextContent('1/5 completed · 1 succeeded · 0 failed')
    const rows = [...container.querySelectorAll('.status-details li')].map((row) => row.textContent)
    expect(rows).toEqual(['2 · first item', '3 · second item'])
  })
})

describe('queued message chip', () => {
  it('marks a plain queued message as joining the round', () => {
    const { container } = render(<Input pending={{ id: 'p', text: 'hi', source: 'web', steer: true }} />)
    expect(container.querySelector('.queue-chip.steering')).not.toBeNull()
    expect(container.querySelector('.queue-delay')).toBeNull()
  })

  it('marks a /wait message and shows its remaining delay', () => {
    vi.setSystemTime(new Date(1_000_000))
    const { container, rerender } = render(
      <Input pending={{ id: 'p', text: 'later', source: 'web', steer: false, ready_at: 1000 + 90 }} />,
    )
    expect(container.querySelector('.queue-chip.waiting')).not.toBeNull()
    expect(screen.getByText('(1m 30s)')).toBeTruthy()
    rerender(<Input pending={{ id: 'p', text: 'later', source: 'web', steer: false, ready_at: null }} />)
    expect(container.querySelector('.queue-chip.waiting')).not.toBeNull()
    expect(container.querySelector('.queue-delay')).toBeNull()
  })
})

/** Open *select* (the model picker reloads its choices) and list its option labels. */
async function choicesOf(select: HTMLElement) {
  await act(async () => {
    fireEvent.click(select)
    await vi.advanceTimersByTimeAsync(0)
  })
  return screen.getAllByRole('option').map((option) => option.textContent)
}

describe('model picker', () => {
  beforeEach(() => {
    vi.mocked(sessionOptions).mockResolvedValue({ models: ['fast', 'smart'], default_model: 'fast', personas: [], default_persona: 'coder', reasoning_efforts: ['low', 'high'], default_reasoning_efforts: {} })
  })

  it('sets reasoning effort through its select, even mid-round', async () => {
    const onEffort = vi.fn()
    render(<Input effort="high" onEffort={onEffort} busy />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const select = screen.getByRole('combobox', { name: 'Reasoning effort' })
    expect(select).toHaveTextContent('high')
    expect(select).toBeEnabled()
    expect(await choicesOf(select)).toEqual(['low', 'high'])
    fireEvent.click(screen.getByRole('option', { name: 'low' }))
    expect(onEffort).toHaveBeenCalledWith('low')
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('hides the effort picker when the model has no effort control', async () => {
    render(<Input />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.queryByRole('combobox', { name: 'Reasoning effort' })).toBeNull()
  })

  it('prefers the active model effort list over global defaults and locks fixed effort', async () => {
    const onEffort = vi.fn()
    const { rerender } = render(
      <Input effort="high" efforts={['low', 'medium', 'high', 'ultra']} onEffort={onEffort} />,
    )
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const select = screen.getByRole('combobox', { name: 'Reasoning effort' })
    expect(select).toBeEnabled()
    expect(await choicesOf(select)).toEqual(['low', 'medium', 'high', 'ultra'])
    fireEvent.click(screen.getByRole('option', { name: 'ultra' }))
    expect(onEffort).toHaveBeenCalledWith('ultra')

    rerender(<Input effort="max" efforts={['max']} onEffort={onEffort} />)
    const fixed = screen.getByRole('combobox', { name: 'Reasoning effort' })
    expect(fixed).toHaveTextContent('max')
    expect(fixed).toBeDisabled()
  })

  it('switches models through the select', async () => {
    const onModel = vi.fn()
    render(<Input onModel={onModel} modelDetail="gpt-fast" />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const select = screen.getByRole('combobox', { name: 'Model' })
    expect(select).toHaveTextContent('fast (gpt-fast)')
    expect(await choicesOf(select)).toEqual(['fast', 'smart'])
    expect(screen.getByRole('option', { name: 'fast' })).toHaveAttribute('aria-selected', 'true')
    fireEvent.click(screen.getByRole('option', { name: 'smart' }))
    expect(onModel).toHaveBeenCalledWith('smart')
  })

  it('keeps an unlisted current model and locks during a round', async () => {
    const { rerender } = render(<Input model="custom" />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(await choicesOf(screen.getByRole('combobox', { name: 'Model' }))).toEqual(['custom', 'fast', 'smart'])
    rerender(<Input model="custom" busy />)
    expect(screen.getByRole('combobox', { name: 'Model' })).toBeDisabled()
    expect(screen.queryByRole('listbox')).toBeNull()
  })
})

describe('composer keyboard navigation', () => {
  const setup = (history: string[], text = '') => {
    render(<Input history={history} />)
    const field = screen.getByRole('textbox', { name: 'Message' }) as HTMLTextAreaElement
    if (text) fireEvent.change(field, { target: { value: text } })
    return field
  }
  const place = (field: HTMLTextAreaElement, start: number, end = start) => field.setSelectionRange(start, end)
  const flush = () => act(() => { vi.runOnlyPendingTimers() })

  it('moves within a multi-line draft before recalling history', () => {
    const field = setup(['older', 'newest'], 'one\ntwo')
    place(field, 6)
    expect(fireEvent.keyDown(field, { key: 'ArrowUp' })).toBe(true)
    expect(field.value).toBe('one\ntwo')

    place(field, 2)
    expect(fireEvent.keyDown(field, { key: 'ArrowUp' })).toBe(false)
    expect(field.value).toBe('newest')
  })

  it('walks history with the caret on the top line going up and restores the draft', () => {
    const field = setup(['a\nb', 'newest'], 'draft')
    place(field, 5)
    fireEvent.keyDown(field, { key: 'ArrowUp' })
    flush()
    fireEvent.keyDown(field, { key: 'ArrowUp' })
    flush()
    expect(field.value).toBe('a\nb')
    expect(field.selectionStart).toBe(1)

    // Down from the first line moves within the entry, then from its end.
    expect(fireEvent.keyDown(field, { key: 'ArrowDown' })).toBe(true)
    place(field, 3)
    fireEvent.keyDown(field, { key: 'ArrowDown' })
    flush()
    expect(field.value).toBe('newest')
    fireEvent.keyDown(field, { key: 'ArrowDown' })
    expect(field.value).toBe('draft')
  })

  it('leaves Down alone when not browsing history', () => {
    const field = setup(['newest'], 'draft')
    place(field, 5)
    expect(fireEvent.keyDown(field, { key: 'ArrowDown' })).toBe(true)
    expect(field.value).toBe('draft')
  })

  it('sends Home and End to the line edges, then the text edges', () => {
    const field = setup([], 'one\ntwo\nthree')
    place(field, 6)
    fireEvent.keyDown(field, { key: 'Home' })
    expect(field.selectionStart).toBe(4)
    fireEvent.keyDown(field, { key: 'Home' })
    expect(field.selectionStart).toBe(0)

    place(field, 5)
    fireEvent.keyDown(field, { key: 'End' })
    expect(field.selectionStart).toBe(7)
    fireEvent.keyDown(field, { key: 'End' })
    expect(field.selectionStart).toBe(13)
  })

  it('extends the selection with Shift+Home and Shift+End', () => {
    const field = setup([], 'one\ntwo')
    place(field, 6)
    fireEvent.keyDown(field, { key: 'Home', shiftKey: true })
    expect([field.selectionStart, field.selectionEnd, field.selectionDirection]).toEqual([4, 6, 'backward'])
    fireEvent.keyDown(field, { key: 'End', shiftKey: true })
    expect([field.selectionStart, field.selectionEnd]).toEqual([6, 7])
  })
})

describe('message attachments', () => {
  afterEach(() => act(() => resetTransfers()))

  it('uploads pasted files, waits for them, and sends their paths', async () => {
    let finish: (value: unknown) => void = () => {}
    vi.mocked(uploadRaw).mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: 'What is this?' } })
    fireEvent.paste(field, { clipboardData: { files: [new File(['png'], 'shot.png')] } })
    expect(screen.getByText('shot.png')).toBeInTheDocument()
    const send = screen.getByRole('button', { name: 'Uploading attachments…' })
    expect(send).toBeDisabled()
    await act(async () => finish({ path: '.ene/uploads/c/t/shot.png' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send (Enter)' }))
    expect(onSubmit).toHaveBeenCalledWith('What is this?\n\nAttached: @.ene/uploads/c/t/shot.png')
    expect(screen.queryByText('shot.png')).toBeNull()
    expect(deleteAttachment).not.toHaveBeenCalled()
  })

  it('deletes an attachment removed before sending', async () => {
    vi.mocked(uploadRaw).mockResolvedValue({ path: '.ene/uploads/c/t/notes.txt' })
    render(<Input />)
    fireEvent.paste(screen.getByRole('textbox', { name: 'Message' }), { clipboardData: { files: [new File(['n'], 'notes.txt')] } })
    await act(async () => {})
    fireEvent.click(screen.getByRole('button', { name: 'Remove notes.txt' }))
    expect(deleteAttachment).toHaveBeenCalledWith('s1', '.ene/uploads/c/t/notes.txt')
    expect(screen.queryByText('notes.txt')).toBeNull()
  })
})
