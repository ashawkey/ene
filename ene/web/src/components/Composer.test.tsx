import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import type { ComponentProps } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, deleteAttachment, pathCompletions, sessionOptions, sessionPeers, uploadRaw } from '../lib/api'
import { resetTransfers } from '../lib/transfers'
import { Composer } from './Composer'
import { PromptSheet } from './PromptSheet'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  pathCompletions: vi.fn(),
  sessionPeers: vi.fn(),
  sessionOptions: vi.fn(),
  uploadRaw: vi.fn(),
  deleteAttachment: vi.fn(async () => ({ ok: true })),
}))

function Input(props: Partial<ComponentProps<typeof Composer>>) {
  const [draft, setDraft] = useState('')
  return (
    <Composer
      sessionId="s1"
      active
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
  vi.mocked(sessionPeers).mockResolvedValue([])
  vi.mocked(pathCompletions).mockResolvedValue(['@ene/'])
  // Model choices load only in the picker tests, so other updates stay inside act().
  vi.mocked(sessionOptions).mockRejectedValue(new Error('No model choices'))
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

describe('composer peer mentions', () => {
  const first = { peer_id: 'a'.repeat(32), name: 'Reviewer', cwd: '/work/web', state: 'working' }
  const other = { peer_id: 'b'.repeat(32), name: '', cwd: '/elsewhere/tools', state: 'input' }
  const message = () => screen.getByRole('textbox', { name: 'Message' }) as HTMLTextAreaElement
  const type = (value: string, caret = value.length) => fireEvent.change(message(), { target: { value, selectionStart: caret, selectionEnd: caret } })
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(50) })

  it('keeps files at @ and filters one peer snapshot at # by name, cwd or ID', async () => {
    vi.mocked(sessionPeers).mockResolvedValue([{ ...first, peer_id: 'c'.repeat(32), name: 'Self' }, first, other])
    const onSubmit = vi.fn(() => true)
    render(<Input sessionId={'c'.repeat(32)} onSubmit={onSubmit} />)
    type('mail me@example.org')
    expect(sessionPeers).not.toHaveBeenCalled()
    type('@')
    await settle()
    expect(screen.getByRole('option', { name: 'ene/' })).toBeVisible()
    expect(sessionPeers).not.toHaveBeenCalled()
    type('#')
    await settle()
    expect(screen.queryByRole('option', { name: /Self/ })).toBeNull()
    expect(screen.getByRole('option', { name: '#Reviewer /work/web aaaaaaaa · working' })).toBeVisible()
    expect(screen.getByRole('option', { name: '#tools /elsewhere/tools bbbbbbbb · input' })).toBeVisible()
    expect(screen.queryByRole('option', { name: 'ene/' })).toBeNull()
    type('#/elsewhere')
    expect(screen.getAllByRole('option')).toHaveLength(1)
    type('#REVIEW')
    expect(screen.getByRole('option', { name: /Reviewer/ })).toBeVisible()
    expect(screen.queryByRole('option', { name: /tools/ })).toBeNull()
    type('#bbbb')
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(screen.getAllByRole('option')).toHaveLength(1)
    expect(sessionPeers).toHaveBeenCalledExactlyOnceWith('c'.repeat(32))
    expect(pathCompletions).toHaveBeenCalledExactlyOnceWith('c'.repeat(32), '')
    fireEvent.click(screen.getByRole('option', { name: /tools/ }))
    expect(message()).toHaveValue(`#${other.peer_id}`)
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('selects by keyboard at the caret without consuming IME keys, sending, or losing the rest of the draft', async () => {
    vi.mocked(sessionPeers).mockResolvedValue([first, { ...other, name: first.name }])
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    const prefix = 'ask #rev'
    type(`${prefix}iew about it`, prefix.length)
    await settle()
    expect(pathCompletions).not.toHaveBeenCalled()
    const row = screen.getByRole('option', { name: /aaaaaaaa/ })
    expect(message()).not.toHaveAttribute('aria-activedescendant')
    expect(message()).toHaveAttribute('aria-controls', screen.getByRole('listbox').id)
    fireEvent.compositionStart(message())
    for (const key of ['Escape', 'ArrowDown', 'Tab', 'Enter']) expect(fireEvent.keyDown(message(), { key })).toBe(true)
    expect(message()).toHaveValue(`${prefix}iew about it`)
    fireEvent.compositionEnd(message())
    fireEvent.keyDown(message(), { key: 'ArrowDown' })
    expect(message()).toHaveAttribute('aria-activedescendant', row.id)
    expect(row).toHaveAttribute('aria-selected', 'true')
    fireEvent.keyDown(message(), { key: 'Enter' })
    await settle()
    expect(message()).toHaveValue(`ask #${first.peer_id} about it`)
    expect(message().selectionStart).toBe(`ask #${first.peer_id} `.length)
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it.each([
    ['问 #rev|iew，明天再回复。', '问 #{id}，明天再回复。'],
    ['ask #rev|iew,then reply!', 'ask #{id},then reply!'],
    ['ask #rev|iewXYZ, then reply!', 'ask #{id}iewXYZ, then reply!'],
    ['ask #/work/we|b, later', 'ask #{id}, later'],
    ['#aa|aa later', '#{id} later'],
    [`ask #AA|${'b'.repeat(30)}, then reply`, 'ask #{id}, then reply'],
    [`ask #|${'b'.repeat(32)}，明天`, 'ask #{id}，明天'],
    [`ask #aa|${'b'.repeat(31)} later`, `ask #{id}${'b'.repeat(31)} later`],
    ['read @dir/fi|le.txt,', 'read @dir/file.txt,'],
  ])('replaces only the confirmed suffix in %s', async (marked, expected) => {
    vi.mocked(sessionPeers).mockResolvedValue([first])
    vi.mocked(pathCompletions).mockResolvedValue(['@dir/file.txt'])
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    type(marked.replace('|', ''), marked.indexOf('|'))
    await settle()
    fireEvent.keyDown(message(), { key: 'Tab' })
    expect(message()).toHaveValue(expected.replace('{id}', first.peer_id))
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it.each([
    ['@src/', 'read @sr| later', 'read @src/| later'],
    ['@README.md', 'read @rea| later', 'read @README.md |later'],
    ['@README.md', 'read @rea|明天', 'read @README.md |明天'],
    ['@README.md', 'read @rea|, later', 'read @README.md|, later'],
  ])('completes %s in %s with the caret at the insertion point', async (row, before, after) => {
    vi.mocked(pathCompletions).mockResolvedValue([row])
    render(<Input sessionId="path-caret" />)
    type(before.replace('|', ''), before.indexOf('|'))
    await settle()
    fireEvent.keyDown(message(), { key: 'Tab' })
    await settle()
    expect(message()).toHaveValue(after.replace('|', ''))
    expect(message().selectionStart).toBe(after.indexOf('|'))
    if (row.endsWith('/')) expect(pathCompletions).toHaveBeenLastCalledWith('path-caret', 'src/')
  })

  it.each([
    ['#', `#${first.peer_id}`], ['#re', `#${first.peer_id}`], ['@read', '@README.md '],
  ])('keeps focus and honors a fast Tab during lookup for %s', async (draft, expected) => {
    vi.mocked(sessionPeers).mockResolvedValue([first])
    vi.mocked(pathCompletions).mockResolvedValue(['@README.md'])
    render(<Input />)
    act(() => message().focus())
    type(draft)
    expect(screen.getByRole('status')).toBeVisible()
    expect(fireEvent.keyDown(message(), { key: 'Tab', shiftKey: true })).toBe(true)
    expect(fireEvent.keyDown(message(), { key: 'Tab' })).toBe(false)
    await settle()
    expect(message()).toHaveFocus()
    expect(message()).toHaveValue(expected)
  })

  it.each(['edit', 'Escape', 'blur', 'composition'])('cancels a pending Tab on %s', async (action) => {
    let reply!: (peers: typeof first[]) => void
    vi.mocked(sessionPeers).mockReturnValue(new Promise((resolve) => { reply = resolve }))
    render(<Input />)
    type('#re')
    expect(fireEvent.keyDown(message(), { key: 'Tab' })).toBe(false)
    if (action === 'edit') type('#rev')
    if (action === 'Escape') fireEvent.keyDown(message(), { key: 'Escape' })
    if (action === 'blur') fireEvent.blur(message())
    if (action === 'composition') fireEvent.compositionStart(message())
    await act(async () => reply([first]))
    expect(message()).toHaveValue(action === 'edit' ? '#rev' : '#re')
  })

  it('submits literal hashes when the worker definitively does not support peer lookup', async () => {
    vi.mocked(sessionPeers).mockRejectedValue(new ApiError('Worker does not support peer mentions.', 409))
    const onSubmit = vi.fn(() => true)
    const { rerender } = render(<Input onSubmit={onSubmit} />)
    type('see #issue')
    await settle()
    expect(screen.getByRole('status')).toHaveTextContent('does not support peer mentions')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenCalledWith('see #issue')
    type('also #other')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenLastCalledWith('also #other')
    expect(sessionPeers).toHaveBeenCalledTimes(1)

    rerender(<Input connected={false} onSubmit={onSubmit} />)
    vi.mocked(sessionPeers).mockResolvedValue([first])
    rerender(<Input onSubmit={onSubmit} />)
    type('#rev')
    await settle()
    expect(screen.getByRole('option', { name: /Reviewer/ })).toBeVisible()
  })

  it.each([0, 503])('does not submit a peer query before lookup or after a transient failure (%i)', async (status) => {
    let fail!: () => void
    vi.mocked(sessionPeers).mockReturnValue(new Promise((_, reject) => { fail = () => reject(new ApiError('Peer list unavailable.', status)) }))
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    type('#rev')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(message()).toHaveValue('#rev')
    await act(async () => fail())
    expect(screen.getByRole('status')).toHaveTextContent('Peer list unavailable.')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).not.toHaveBeenCalled()
    fireEvent.keyDown(message(), { key: 'Escape' })
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenCalledWith('#rev')
  })

  it('does not use old requests across sessions, and refreshes only when reopened', async () => {
    let reply!: (peers: typeof first[]) => void
    vi.mocked(sessionPeers).mockReturnValueOnce(new Promise((resolve) => { reply = resolve })).mockResolvedValue([other])
    const { rerender } = render(<Input sessionId="one" active={false} />)
    type('#')
    expect(sessionPeers).not.toHaveBeenCalled()
    rerender(<Input sessionId="one" />)
    expect(screen.getByRole('status')).toHaveTextContent('Looking for peers…')
    rerender(<Input sessionId="two" />)
    await act(async () => reply([first]))
    expect(screen.queryByRole('option', { name: /Reviewer/ })).toBeNull()
    expect(screen.getByRole('option', { name: /tools/ })).toBeVisible()
    fireEvent.keyDown(message(), { key: 'Escape' })
    expect(message()).toHaveValue('#')
    expect(screen.queryByRole('listbox')).toBeNull()
    vi.mocked(sessionPeers).mockRejectedValueOnce(new Error('unavailable'))
    type('#r')
    await settle()
    expect(screen.getByRole('status')).toHaveTextContent('Peer list unavailable.')
    expect(sessionPeers).toHaveBeenCalledTimes(3)
    expect(pathCompletions).not.toHaveBeenCalled()
  })

  it('reopens a bare peer picker without the previous explicit selection', async () => {
    vi.mocked(sessionPeers).mockResolvedValue([first, other])
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    type('#')
    await settle()
    fireEvent.keyDown(message(), { key: 'ArrowUp' })
    expect(screen.getByRole('option', { selected: true })).toHaveTextContent('#tools')
    fireEvent.blur(message())
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.focus(message())
    await settle()
    expect(screen.getAllByRole('option')).toHaveLength(2)
    expect(screen.queryByRole('option', { selected: true })).toBeNull()
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenCalledWith('#')
  })

  it('leaves literal mentions and complete addresses alone', async () => {
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    vi.mocked(sessionPeers).mockResolvedValue([first])
    type('ask #Reviewer')
    await settle()
    fireEvent.keyDown(message(), { key: 'Escape' })
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenCalledWith('ask #Reviewer')
    type(`ask #${first.peer_id}`)
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenLastCalledWith(`ask #${first.peer_id}`)
    expect(sessionPeers).toHaveBeenCalledTimes(1)
  })
})

describe('composer reference picker edge cases', () => {
  const peer = { peer_id: '1'.repeat(32), name: 'Notes', cwd: '/tmp', state: 'ready' }
  const message = () => screen.getByRole('textbox', { name: 'Message' })
  const type = (value: string) => fireEvent.change(message(), { target: { value } })
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(50) })

  it('does not treat Markdown headings or mid-word hashes as queries', () => {
    const onSubmit = vi.fn(() => true)
    render(<Input onSubmit={onSubmit} />)
    for (const text of ['# Heading', '##', 'line\n### title', 'a#b', 'issue #123 ', `#${peer.peer_id}`]) {
      type(text)
      fireEvent.keyDown(message(), { key: 'Enter' })
      expect(onSubmit).toHaveBeenLastCalledWith(text)
    }
    expect(sessionPeers).not.toHaveBeenCalled()
  })

  it('submits a bare # while loading or showing rows, but Tab explicitly picks one', async () => {
    const onSubmit = vi.fn(() => true)
    vi.mocked(sessionPeers).mockResolvedValue([peer])
    render(<Input onSubmit={onSubmit} />)
    type('#')
    expect(screen.getByRole('status')).toHaveTextContent('Looking for peers')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenCalledWith('#')
    type('literal #')
    await settle()
    expect(screen.getByRole('option')).toHaveAttribute('aria-selected', 'false')
    fireEvent.keyDown(message(), { key: 'Enter' })
    expect(onSubmit).toHaveBeenLastCalledWith('literal #')
    type('#')
    await settle()
    fireEvent.keyDown(message(), { key: 'Tab' })
    expect(message()).toHaveValue(`#${peer.peer_id}`)
    expect(onSubmit).toHaveBeenCalledTimes(2)
  })

  it('bounds rows after filtering, not the searchable directory', async () => {
    const peers = Array.from({ length: 80 }, (_, i) => ({ ...peer, peer_id: i.toString(16).padStart(32, '0'), name: `person ${i}` }))
    vi.mocked(sessionPeers).mockResolvedValue(peers)
    render(<Input />)
    type('#')
    await settle()
    expect(screen.getAllByRole('option')).toHaveLength(50)
    type('#79')
    expect(screen.getByRole('option', { name: /person 79/ })).toBeVisible()
    type('#missing')
    expect(screen.getByRole('status')).toHaveTextContent('No matching peers.')
  })

  it('closes the popup before dismissing a question or stopping a busy round', async () => {
    const dismiss = vi.fn()
    const cancel = vi.fn()
    vi.mocked(sessionPeers).mockResolvedValue([peer])
    render(<>
      <PromptSheet prompt={{ id: 'p', kind: 'text', message: 'Question?', choices: [], default: '' }} active connected onAnswer={() => {}} onCancel={dismiss} />
      <Input busy onCancel={cancel} />
    </>)
    type('#n')
    await settle()
    fireEvent.keyDown(message(), { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(message()).toHaveValue('#n')
    expect(dismiss).not.toHaveBeenCalled()
    expect(cancel).not.toHaveBeenCalled()
    fireEvent.keyDown(message(), { key: 'Escape' })
    expect(dismiss).toHaveBeenCalledTimes(1)
    expect(cancel).not.toHaveBeenCalled()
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
    expect(screen.getByRole('status')).toHaveTextContent('No matching files.')
    fireEvent.keyDown(field, { key: 'Escape' })
    expect(screen.queryByRole('status')).toBeNull()
  })
})

describe('composer file-only namespace', () => {
  it('reports lookup errors and treats @peer: as an ordinary filename query', async () => {
    vi.mocked(pathCompletions).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(['@peer:123'])
    render(<Input />)
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: '@peer' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(screen.getByRole('status')).toHaveTextContent('File list unavailable.')
    fireEvent.change(field, { target: { value: '@peer:' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(pathCompletions).toHaveBeenLastCalledWith('s1', 'peer:')
    fireEvent.click(screen.getByRole('option', { name: 'peer:123' }))
    expect(field).toHaveValue('@peer:123 ')
    expect(sessionPeers).not.toHaveBeenCalled()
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

  it('shares only in-flight loads for the same workspace', async () => {
    render(<><Input effort="high" /><Input sessionId="s2" effort="high" /><Input sessionId="s3" cwd="/other" /></>)
    expect(vi.mocked(sessionOptions).mock.calls).toEqual([['/work'], ['/other']])
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    for (const picker of screen.getAllByRole('combobox', { name: 'Reasoning effort' })) {
      expect(picker).toBeEnabled()
    }
    await act(async () => { render(<Input sessionId="s4" />) })
    expect(sessionOptions).toHaveBeenCalledTimes(3)
  })

  it('refreshes on open even while the initial load is pending', async () => {
    vi.mocked(sessionOptions).mockResolvedValueOnce({
      models: ['fast'], default_model: 'fast', personas: [], default_persona: 'coder', reasoning_efforts: [], default_reasoning_efforts: {},
    })
    render(<Input />)
    expect(await choicesOf(screen.getByRole('combobox', { name: 'Model' }))).toEqual(['fast', 'smart'])
    expect(sessionOptions).toHaveBeenCalledTimes(2)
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
    vi.mocked(sessionOptions).mockResolvedValue({
      models: ['fast', 'smart'],
      default_model: 'fast',
      model_ids: { fast: 'openai/gpt-fast', smart: 'anthropic/claude-opus' },
      personas: [],
      default_persona: 'coder',
      reasoning_efforts: ['low', 'high'],
      default_reasoning_efforts: {},
    })
    const onModel = vi.fn()
    render(<Input onModel={onModel} modelDetail="gpt-fast" />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const select = screen.getByRole('combobox', { name: 'Model' })
    expect(select).toHaveTextContent('fast (gpt-fast)')
    expect(select.querySelector('svg.model-icon')).toHaveAttribute('data-brand', 'openai')
    expect(await choicesOf(select)).toEqual(['fast', 'smart'])
    expect(screen.getByRole('option', { name: 'fast' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('option', { name: 'smart' }).querySelector('svg.model-icon')).toHaveAttribute('data-brand', 'claude')
    fireEvent.click(screen.getByRole('option', { name: 'smart' }))
    expect(onModel).toHaveBeenCalledWith('smart')
  })

  it('keeps an unlisted current model and locks during a round', async () => {
    const { rerender } = render(<Input model="custom" />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const select = screen.getByRole('combobox', { name: 'Model' })
    expect(select.querySelector('svg.model-icon')).toHaveAttribute('data-brand', 'custom')
    expect(await choicesOf(select)).toEqual(['custom', 'fast', 'smart'])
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
