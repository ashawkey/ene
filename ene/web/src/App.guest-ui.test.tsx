import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import App from './App'
import { playChime } from './lib/chime'
import { FakeSocket, control, session } from './test-socket'

vi.hoisted(() => window.history.replaceState(null, '', '/s/guest-ui/'))
vi.mock('./lib/chime', async (original) => ({
  ...(await original<typeof import('./lib/chime')>()), playChime: vi.fn(),
}))

beforeEach(() => {
  FakeSocket.all = []
  localStorage.clear()
  HTMLElement.prototype.scrollTo = () => {}
  vi.stubGlobal('WebSocket', FakeSocket)
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({})))
})
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); vi.restoreAllMocks() })

const list = (mode: 'read' | 'collab', ...sessions: ReturnType<typeof session>[]) => control().push({
  type: 'sessions', host: 'hub', share_mode: mode, sessions,
  starred: [{ workspace: '/owner', conversation_id: 'missing', available: false }],
})
async function mount(mode: 'read' | 'collab', ...sessions: ReturnType<typeof session>[]) {
  await act(async () => { render(<App />) })
  act(() => { control().open(); list(mode, ...sessions) })
}

it('chimes once per live read-only transition into input, never on a snapshot or while muted', async () => {
  await mount('read', session('input'))
  const added = { ...session('input'), id: 'new' }
  act(() => list('read', session('working'), added))
  expect(playChime).not.toHaveBeenCalled()
  act(() => {
    list('read', session('input'), added)
    list('read', session('input'), added)
  })
  expect(playChime).toHaveBeenCalledExactlyOnceWith('question')

  act(() => list('read', session('working')))
  const old = control()
  act(() => {
    old.close()
    old.onclose?.({ code: 1006 })
    window.dispatchEvent(new Event('online'))
    expect(control()).not.toBe(old)
    control().open()
    list('read', session('input'))
  })
  expect(playChime).toHaveBeenCalledTimes(1)

  fireEvent.click(screen.getByRole('button', { name: 'Sound: on' }))
  act(() => { list('read', session('idle')); list('read', session('input')) })
  expect(playChime).toHaveBeenCalledTimes(1)
})

it('chimes for a background read-only question instead of also playing a completion chime', async () => {
  const other = { ...session('working'), id: 'background', attached_by: '' }
  await mount('read', session('idle'), other)
  act(() => list('read', session('idle'), { ...other, state: 'input' }))
  expect(playChime).toHaveBeenCalledExactlyOnceWith('question')
})

it('lets the pane announce live collaborator prompts rather than duplicating them from summaries', async () => {
  await mount('collab', session('working'))
  const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
  act(() => {
    pane.open()
    pane.push({ type: 'state', session: 's1', stream_id: 'x', latest_seq: 0, operation_id: 'op' })
    list('collab', session('input'))
    pane.push({ type: 'prompt_open', seq: 1, data: { id: 'q', kind: 'choice', message: 'Which?', choices: [], default: '', options: [{ label: 'A' }] } })
  })
  expect(playChime).toHaveBeenCalledExactlyOnceWith('question')
})

it('shows a collaborator why Stop was denied and leaves the operation running until its end', async () => {
  await mount('collab', session('working'))
  const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
  const sent = vi.spyOn(pane, 'send')
  act(() => { pane.open(); pane.push({ type: 'operation_start', seq: 1, data: { id: 'op' } }) })
  const stop = screen.getByRole('button', { name: 'Stop (Esc)' })
  fireEvent.click(stop)
  expect(sent).toHaveBeenCalledWith(JSON.stringify({ type: 'cancel', operation_id: 'op' }))
  act(() => pane.push({ type: 'cancel_ack', ok: false, error: 'Only the owner can dismiss this prompt.' }))
  expect(screen.getByRole('alert')).toHaveTextContent('Only the owner can dismiss this prompt.')
  expect(stop).toBeEnabled()
  act(() => pane.push({ type: 'operation_end', seq: 2, data: { id: 'op' } }))
  expect(screen.queryByRole('button', { name: 'Stop (Esc)' })).toBeNull()
})

it('titles a selected detached read-only session and only handles Find with a visible pane', async () => {
  const detached = { ...session('idle'), id: 's2', name: 'Waiting session', attached_by: '' }
  await mount('read', session('done'), detached)
  const sidebar = within(screen.getByRole('navigation', { name: 'Shared sessions' }))
  fireEvent.click(sidebar.getByRole('button', { name: /Waiting session/ }))
  expect(document.title).toBe('Waiting session · hub')
  expect(screen.getByText('Waiting for the session to be attached.')).toBeVisible()
  expect(fireEvent.keyDown(window, { key: 'f', ctrlKey: true })).toBe(true)
  fireEvent.click(sidebar.getByRole('button', { name: /one/ }))
  expect(document.title).toBe('one · hub')
  expect(screen.queryByRole('search')).toBeNull()
  expect(fireEvent.keyDown(window, { key: 'f', ctrlKey: true })).toBe(false)
  expect(screen.getByRole('search', { name: 'Conversation history' })).toBeVisible()
})

it.each(['read', 'collab'] as const)('does not expose owner star cleanup in %s Settings', async (mode) => {
  await mount(mode, session('idle'))
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Settings' }))
  expect(dialog.queryByRole('heading', { name: 'Unavailable starred history' })).toBeNull()
  expect(dialog.queryByRole('button', { name: /remove star/i })).toBeNull()
})
