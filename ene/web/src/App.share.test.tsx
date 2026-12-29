import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { StrictMode } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import App from './App'
import { exchangeShare, ShareRejected } from './lib/share'
import { store } from './lib/storage'
import { FakeSocket, control, session } from './test-socket'

vi.hoisted(() => window.history.replaceState(null, '', '/s/grant/'))
vi.mock('./lib/share', async (original) => ({
  ...(await original<typeof import('./lib/share')>()),
  exchangeShare: vi.fn(),
}))

const target = session('idle')
const list = (mode: string, sessions = [target]) => ({
  type: 'sessions', csrf: 'guest', share_mode: mode, sessions,
  starred: [{ name: 'Owner-only conversation' }],
})
const sid = '/s/grant/api/sessions/s1'
const fetch = vi.fn(async (path: string, _init?: RequestInit) => Response.json(
  path === `${sid}/attach` ? { session: target }
    : path === `${sid}/changes` ? { git: true, changes: [] }
    : path.startsWith(`${sid}/files?`) ? { path: '', entries: [] }
    : { ok: true },
))
beforeEach(() => {
  FakeSocket.all = []
  window.localStorage.clear()
  vi.mocked(exchangeShare).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('WebSocket', FakeSocket)
  vi.stubGlobal('fetch', fetch.mockClear())
  HTMLElement.prototype.scrollTo = () => {}
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

async function mount() {
  await act(async () => { render(<App />) })
  expect(control().url).toBe(`ws://${location.host}/s/grant/api/ws`)
  act(() => control().open())
}
function openPane(id: string) {
  const pane = FakeSocket.all.find((s) => new URL(s.url).searchParams.get('session') === id)!
  expect(new URL(pane.url).pathname).toBe('/s/grant/api/ws')
  act(() => { pane.open(); pane.push({ type: 'pong' }) })
  return pane
}
function connect(mode: string, sharedSession = target) {
  act(() => control().push(list(mode, [sharedSession])))
  return openPane(sharedSession.id)
}

it('awaits fragment exchange before opening any socket, including on StrictMode remount', async () => {
  let finish!: () => void
  vi.mocked(exchangeShare).mockReturnValue(new Promise((resolve) => { finish = resolve }))
  render(<StrictMode><App /></StrictMode>)
  expect(FakeSocket.all).toEqual([])
  await act(async () => finish())
  expect(exchangeShare).toHaveBeenCalledTimes(1)
  expect(FakeSocket.all.map((s) => s.url)).toEqual([`ws://${location.host}/s/grant/api/ws`])
})

it('lets the guest retry a transient exchange failure before opening a scoped socket', async () => {
  vi.mocked(exchangeShare).mockRejectedValueOnce(new TypeError('Network error'))
  render(<StrictMode><App /></StrictMode>)
  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent(/reopen the original share link/)
  expect(alert).not.toHaveTextContent(/invalid|expired|revoked/)
  expect(exchangeShare).toHaveBeenCalledTimes(1)
  expect(FakeSocket.all).toEqual([])
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Retry' })))
  expect(exchangeShare).toHaveBeenCalledTimes(2)
  expect(FakeSocket.all.map((s) => s.url)).toEqual([`ws://${location.host}/s/grant/api/ws`])
})

it('does not retry, open a socket or show owner login after a rejected exchange', async () => {
  vi.mocked(exchangeShare).mockRejectedValue(new ShareRejected('Denied'))
  render(<App />)
  expect(await screen.findByRole('alert')).toHaveTextContent(/expired or revoked/)
  expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull()
  expect(FakeSocket.all).toEqual([])
  expect(screen.queryByRole('textbox')).toBeNull()
})

it('rejects a listing with no share mode instead of mounting an owner pane', async () => {
  await mount()
  act(() => control().push({ type: 'sessions', sessions: [target] }))
  expect(screen.getByRole('alert')).toHaveTextContent('unavailable')
  expect(FakeSocket.all).toHaveLength(1)
})

it.each(['read', 'collab'])('switches between shared sessions in %s mode and falls back when the selected one disappears', async (mode) => {
  const second = { ...target, id: 's2', name: 'Second conversation' }
  await mount()
  await act(async () => control().push(list(mode, [target, second])))
  const sidebar = within(screen.getByRole('navigation', { name: 'Shared sessions' }))
  expect(sidebar.getByRole('button', { name: /one/ })).toBeVisible()
  expect(sidebar.queryByText('Owner-only conversation')).toBeNull()
  expect(screen.getByRole('region', { name: target.name })).toBeVisible()
  const firstSocket = openPane(target.id)
  const firstSend = vi.spyOn(firstSocket, 'send')
  const search = sidebar.getByRole('searchbox', { name: 'Search sessions' })
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
  await vi.waitFor(() => expect(search).toHaveFocus())
  fireEvent.change(search, { target: { value: 'Owner-only' } })
  expect(sidebar.getByText('No matching shared sessions.')).toBeVisible()
  fireEvent.change(search, { target: { value: 'S2' } })
  expect(sidebar.queryByRole('button', { name: /one/ })).toBeNull()
  expect(sidebar.getByRole('button', { name: /Second conversation/ })).toBeVisible()
  await act(async () => fireEvent.keyDown(search, { key: 'Enter' }))
  fireEvent.keyDown(search, { key: 'Escape' })
  expect(search).toHaveValue('')
  const pane = within(screen.getByRole('region', { name: second.name }))
  expect(screen.queryByRole('region', { name: target.name })).toBeNull()
  const socket = openPane(second.id)
  act(() => socket.push({ type: 'assistant_message', seq: 1, data: { text: 'Reply in session two', created_at: 1 } }))
  expect(pane.getByText('Reply in session two')).toBeVisible()
  if (mode === 'collab') {
    const sent = vi.spyOn(socket, 'send')
    fireEvent.change(pane.getByRole('textbox', { name: 'Message' }), { target: { value: 'Follow up' } })
    fireEvent.click(pane.getByRole('button', { name: 'Send (Enter)' }))
    expect(JSON.parse(String(sent.mock.calls.at(-1)?.at(0)))).toMatchObject({ type: 'submit', text: 'Follow up' })
    expect(firstSend).not.toHaveBeenCalledWith(expect.stringContaining('Follow up'))
  } else {
    expect(pane.queryByRole('textbox', { name: 'Message' })).toBeNull()
    expect(sidebar.queryByRole('button', { name: /attach session|detach|end session/i })).toBeNull()
  }

  await act(async () => control().push(list(mode, [target])))
  expect(sidebar.queryByRole('button', { name: /Second conversation/ })).toBeNull()
  expect(screen.getByRole('region', { name: target.name })).toBeVisible()
  expect(screen.queryByText('Reply in session two')).toBeNull()
  expect(socket.readyState).toBe(3)
  // Switching an already attached session must not issue a lifecycle request.
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toEqual([])
})

it.each(['read', 'collab'])('exposes connection status and local preferences, not owner controls, in the %s guest footer', async (mode) => {
  localStorage.setItem('ene.theme', 'light')
  await mount()
  connect(mode)
  const nav = screen.getByRole('navigation', { name: 'Shared sessions' })
  expect(within(nav).getByRole('img', { name: 'Ene' })).toHaveAttribute('src', '/favicon.svg')
  const footer = within(nav.querySelector<HTMLElement>('.sidebar-foot')!)
  expect(footer.getByRole('status', { name: 'Connected' })).toBeVisible()
  expect(screen.queryByRole('button', { name: /sign out|log out|new session|create session|^share sessions?$|manage share links/i })).toBeNull()
  fetch.mockClear()
  const sent = vi.spyOn(FakeSocket.prototype, 'send')
  await act(async () => fireEvent.click(footer.getByRole('button', { name: 'Sound: on' })))
  expect(footer.getByRole('button', { name: 'Sound: off' })).toBeVisible()
  expect(store.get('ene.sound')).toBe('off')
  fireEvent.click(footer.getByRole('button', { name: 'Settings' }))
  const settings = within(screen.getByRole('dialog', { name: 'Settings' }))
  fireEvent.click(settings.getByRole('radio', { name: 'Dark' }))
  expect(store.get('ene.theme')).toBe('dark')
  expect(localStorage.getItem('ene.theme')).toBe('light')
  fireEvent.click(settings.getByRole('button', { name: 'Close' }))
  expect(fetch).not.toHaveBeenCalled()
  expect(sent).not.toHaveBeenCalled()
})

it('keeps transcript detail and older history, with no file requests, actions or prompt shortcuts in read mode', async () => {
  store.set('ene.inspector', 'files')
  await mount()
  const pane = connect('read')
  const sent = vi.spyOn(pane, 'send')
  act(() => {
    pane.push({ type: 'state', session: 's1', stream_id: 'x', latest_seq: 6, replay_from: 5, history_before: 5 })
    pane.push({ type: 'assistant_message', seq: 5, data: { text: 'Look at `test.ts` and ![plot](pic.png)', created_at: 5 } })
    pane.push({ type: 'diff', seq: 6, data: { path: 'test.ts', old_text: 'old', new_text: 'updated', success: true } })
    pane.push({ type: 'prompt_open', seq: 7, data: { id: 'q', kind: 'choice', message: 'Choose?', choices: [], default: '', options: [{ label: 'Yes' }] } })
  })
  expect(screen.getByText('updated')).toBeVisible()
  expect(screen.getByText('[plot]')).toBeVisible()
  expect(screen.getByRole('main').querySelector('img')).toBeNull()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByRole('navigation', { name: 'Shared sessions' })).toHaveTextContent(target.title)
  expect(screen.queryByText('Owner-only conversation')).toBeNull()
  expect(screen.queryByRole('textbox')).toBeNull()
  expect(screen.getByRole('button', { name: /^Find in conversation/ })).toBeVisible()
  expect(screen.queryByRole('button', { name: /files|panel|share session|manage share links|star session|new session|end session|attach session|detach|retry|rewind|fork|test\.ts/i })).toBeNull()
  for (const [key, options] of [['p', { ctrlKey: true }], ['f', { ctrlKey: true, shiftKey: true }], ['Escape', {}], ['1', {}]] as const) {
    expect(fireEvent.keyDown(window, { key, ...options })).toBe(true)
  }
  expect(screen.queryByRole('tablist')).toBeNull()
  fireEvent.keyDown(window, { key: 'f', ctrlKey: true })
  fireEvent.click(screen.getByRole('button', { name: 'Load earlier history to search it' }))
  expect(sent.mock.calls.map((args) => JSON.parse(String(args.at(0))))).toEqual([{ type: 'history', before: 5 }])
  await act(async () => pane.push({ type: 'history', before: 5, session: 's1', stream_id: 'x', events: [{ type: 'user_message', seq: 1, data: { text: 'Earlier message' } }] }))
  expect(screen.getByText('Earlier message')).toBeVisible()
  expect(fetch).not.toHaveBeenCalled()
})

it('allows collaboration on the target, not peer/fork/library/admin controls, and closes on revocation', async () => {
  store.set('ene.inspector', 'library')
  store.set('ene.inspector.last', 'library')
  await mount()
  const pane = connect('collab')
  const sent = vi.spyOn(pane, 'send')
  expect(screen.queryByRole('tablist')).toBeNull()
  expect(screen.getByRole('navigation', { name: 'Shared sessions' })).toHaveTextContent(target.title)
  expect(screen.queryByText('Owner-only conversation')).toBeNull()
  expect(screen.queryByRole('button', { name: /mention a peer|share session|manage share links|star session|sign out|new session/i })).toBeNull()
  const field = screen.getByRole('textbox', { name: 'Message' })
  fireEvent.change(field, { target: { value: '/fork Not allowed' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send (Enter)' }))
  expect(sent).not.toHaveBeenCalled()
  fireEvent.change(field, { target: { value: 'Ask #notes' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send (Enter)' }))
  expect(JSON.parse(String(sent.mock.calls.at(-1)?.at(0)))).toMatchObject({ type: 'submit', text: 'Ask #notes' })
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Files, terminal, statistics, tasks, info' })))
  expect(screen.getByRole('complementary', { name: 'Files' })).toBeVisible()
  expect(screen.getByRole('tab', { name: 'Terminal' })).toBeVisible()
  expect(screen.queryByRole('tab', { name: 'Library' })).toBeNull()
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([`${sid}/branch`, `${sid}/files?path=`, `${sid}/changes`])
  act(() => control().onclose?.({ code: 4403 }))
  expect(screen.getByRole('alert')).toHaveTextContent(/expired or revoked/)
  expect(screen.queryByRole('textbox')).toBeNull()
  expect(pane.readyState).toBe(3)
})

it('confirms detach and end in the shared sidebar row and reattaches by clicking the detached row', async () => {
  await mount()
  const shared = { ...target, viewers: 2 }
  connect('collab', shared)
  const sidebar = within(screen.getByRole('navigation', { name: 'Shared sessions' }))
  const row = () => within(sidebar.getByText(target.title).closest<HTMLElement>('.session-row')!)
  const workspace = within(screen.getByRole('main'))
  const posts = () => fetch.mock.calls.filter(([, init]) => init?.method === 'POST').map(([url]) => url)
  expect(workspace.queryByRole('button', { name: /detach|end session/i })).toBeNull()
  fireEvent.click(row().getByRole('button', { name: 'Detach (keeps running)' }))
  expect(posts()).toEqual([])
  await act(async () => fireEvent.click(row().getByRole('button', { name: 'Click again to detach (2 viewing)' })))
  expect(posts()).toEqual([`${sid}/detach`])
  expect(workspace.queryByRole('textbox', { name: 'Message' })).toBeNull()
  expect(workspace.queryByRole('button', { name: /attach session|end session/i })).toBeNull()
  expect(row().queryByRole('button', { name: /detach/i })).toBeNull()
  expect(row().getByRole('button', { name: 'End session' })).toBeEnabled()
  await act(async () => fireEvent.click(row().getByRole('button', { name: /one/ })))
  expect(workspace.getByRole('textbox', { name: 'Message' })).toBeVisible()
  fireEvent.click(row().getByRole('button', { name: 'End session' }))
  expect(posts()).toEqual([`${sid}/detach`, `${sid}/attach`])
  await act(async () => fireEvent.click(row().getByRole('button', { name: /^Click again to end session/ })))
  expect(posts()).toEqual([`${sid}/detach`, `${sid}/attach`, `${sid}/end`])
  expect(screen.queryByRole('textbox')).toBeNull()
  expect(sidebar.queryByText(target.title)).toBeNull()
})

it.each([['read', ''], ['collab', 'terminal']])('does not let a %s guest take over a row attached_by=%s', async (mode, attached_by) => {
  await mount()
  act(() => control().push(list(mode, [{ ...target, attached_by }])))
  const sidebar = within(screen.getByRole('navigation', { name: 'Shared sessions' }))
  await act(async () => fireEvent.click(sidebar.getByText(target.title)))
  expect(screen.queryByRole('button', { name: /attach session|detach|end session/i })).toBeNull()
  expect(screen.queryByRole('textbox', { name: 'Message' })).toBeNull()
  expect(fetch).not.toHaveBeenCalled()
})

it.each(['read', 'collab'])('shows the hub hostname and collapses the %s shared sidebar to an icon rail', async (mode) => {
  const second = { ...target, id: 's2', name: 'Second conversation' }
  const detached = { ...target, id: 's3', name: 'Detached session', attached_by: '' }
  await mount()
  act(() => control().push({ ...list(mode, [target, second, detached]), host: 'gpu-node-01' }))
  openPane(target.id)
  const nav = () => screen.getByRole('navigation', { name: 'Shared sessions' })
  expect(within(nav()).getByText('gpu-node-01')).toHaveAttribute('data-tip', 'gpu-node-01')
  expect(within(nav()).queryByText('Shared sessions')).toBeNull()
  expect(screen.getByRole('separator', { name: 'Resize sidebar' })).toBeVisible()

  // Collapse via header button and keep preference scoped to the share.
  fireEvent.click(within(nav()).getByRole('button', { name: /^Collapse sidebar/ }))
  expect(nav()).toHaveClass('rail')
  expect(store.get('ene.sidebar')).toBe('rail')
  expect(localStorage.getItem('ene.sidebar')).toBeNull()
  expect(screen.queryByRole('separator', { name: 'Resize sidebar' })).toBeNull()
  expect(within(nav()).queryByRole('button', { name: /new session|share sessions|sign out/i })).toBeNull()

  // Switch active session from the collapsed rail.
  fireEvent.click(within(nav()).getByRole('button', { name: 'Second conversation' }))
  expect(screen.getByRole('region', { name: 'Second conversation' })).toBeVisible()

  // Expand via Ctrl+K and focus search, then toggle via Ctrl+B.
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
  expect(nav()).not.toHaveClass('rail')
  await vi.waitFor(() => expect(within(nav()).getByRole('searchbox', { name: 'Search sessions' })).toHaveFocus())
  fireEvent.keyDown(window, { key: 'b', ctrlKey: true })
  expect(nav()).toHaveClass('rail')
  fireEvent.click(within(nav()).getByRole('button', { name: /^Expand sidebar/ }))
  expect(nav()).not.toHaveClass('rail')
})

it('shows viewer counts in both the header and sidebar for read-only shares', async () => {
  const other = { ...target, id: 's2', name: 'Second conversation', viewers: 1 }
  await mount()
  act(() => control().push(list('read', [{ ...target, viewers: 1 }, other])))
  openPane(target.id)
  const sidebar = within(screen.getByRole('navigation', { name: 'Shared sessions' }))
  const pane = within(screen.getByRole('region', { name: target.name }))
  // Active row with 1 viewer (self) hides viewer badges; inactive row with 1 viewer shows it.
  expect(pane.queryByLabelText(/viewers$/)).toBeNull()
  expect(within(sidebar.getByText(target.title).closest<HTMLElement>('.session-row')!).queryByText('1')).toBeNull()
  expect(within(sidebar.getByText(other.name).closest<HTMLElement>('.session-row')!).getByText('1')).toBeVisible()

  // When a second viewer joins the active session, both header chip and sidebar row show 2.
  act(() => control().push(list('read', [{ ...target, viewers: 2 }, other])))
  expect(pane.getByLabelText('2 viewers')).toHaveTextContent('2')
  expect(within(sidebar.getByText(target.title).closest<HTMLElement>('.session-row')!).getByText('2')).toBeVisible()
})
