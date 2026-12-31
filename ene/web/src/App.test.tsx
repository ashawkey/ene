import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import App from './App'
import * as ui from './components/ui'
import { FakeSocket, control, session } from './test-socket'
import { gitBranch } from './lib/api'
import { playChime } from './lib/chime'

vi.mock('./lib/chime', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./lib/chime')>()),
  playChime: vi.fn(),
}))

vi.mock('./lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./lib/api')>()),
  sessionOptions: vi.fn(async () => ({ models: [], default_model: '', personas: [], reasoning_efforts: [] })),
  gitBranch: vi.fn(async () => ({ git: false, branch: '', detached: false })),
}))

let visibility: DocumentVisibilityState = 'visible'

function signIn(state = 'working') {
  render(<App />)
  act(() => {
    control().open()
    control().push({ type: 'sessions', csrf: 'c', host: 'box', sessions: [session(state)] })
  })
}

beforeEach(() => {
  FakeSocket.all = []
  visibility = 'visible'
  vi.stubGlobal('WebSocket', FakeSocket)
  HTMLElement.prototype.scrollTo = () => {}
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility)
  window.localStorage.clear()
  window.localStorage.setItem('ene.sound', 'off')
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.mocked(playChime).mockClear()
})

describe('App', () => {
  it('keeps find and star in the header with the inspector last, and sharing and lifecycle actions in the sidebar', async () => {
    const fetch = vi.fn(async (path: string, _init?: RequestInit) => Response.json({
      sessions: [{ ...session('idle'), starred: path === '/api/starred' }], starred: [],
    }))
    vi.stubGlobal('fetch', fetch)
    signIn('idle')
    const pane = screen.getByRole('region', { name: 'one' })
    expect(within(pane).queryByRole('button', { name: /share session|manage share links/i })).toBeNull()
    const header = pane.querySelector('header')!
    const toolbar = within(header.querySelector<HTMLElement>('.header-actions')!)
    expect(toolbar.getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual([
      expect.stringMatching(/^Find in conversation/), 'Star session', 'Files, terminal, library, statistics, tasks, info',
    ])
    expect(within(header).queryByRole('status')).toBeNull()
    expect(within(header).queryByRole('button', { name: /detach|end session/i })).toBeNull()

    const sidebar = within(screen.getByRole('navigation', { name: 'Sessions' }))
    expect(sidebar.getByRole('button', { name: 'Detach (keeps running)' })).toBeInTheDocument()
    expect(sidebar.getByRole('button', { name: 'End session' })).toBeInTheDocument()
    expect(sidebar.getByRole('button', { name: 'Share sessions' })).toBeVisible()
    expect(sidebar.queryByRole('button', { name: /star session|^share session$|manage share links/i })).toBeNull()
    await act(async () => fireEvent.click(toolbar.getByRole('button', { name: 'Star session' })))
    expect(fetch).toHaveBeenCalledWith('/api/starred', expect.objectContaining({ method: 'POST', body: '{"runtime_id":"s1"}' }))
    expect(sidebar.getByRole('img', { name: 'Starred' })).toBeInTheDocument()
    const unstar = toolbar.getByRole('button', { name: 'Unstar session' })
    expect(unstar).toHaveAttribute('aria-pressed', 'true')
    await act(async () => fireEvent.click(unstar))
    expect(fetch).toHaveBeenCalledWith('/api/starred/remove', expect.objectContaining({ method: 'POST', body: '{"runtime_id":"s1"}' }))
    expect(sidebar.queryByRole('img', { name: 'Starred' })).toBeNull()
  })

  it('manages global links for selected sessions, revealing the secret only at creation', async () => {
    const first = { ...session('idle'), share_epoch: 'epoch-one' }
    const second = { ...first, id: 's2', name: '', title: 'Second conversation', share_epoch: 'epoch-two' }
    const third = { ...first, id: 's3', name: 'Unselected', title: 'Older title', attached_by: '', share_epoch: 'epoch-three' }
    const existing = { id: 'previous', session_ids: [third.id], mode: 'read', expires_at: 2000000000 }
    const created = { ...existing, id: 'created', session_ids: [first.id, second.id], mode: 'collab', token: 'secret' }
    const fetch = vi.fn(async (path: string, init?: RequestInit) => Response.json(path === '/api/shares'
      ? init?.method === 'POST' ? created : { shares: [existing] }
      : {}))
    vi.stubGlobal('fetch', fetch)
    const copy = vi.spyOn(ui, 'copyText').mockResolvedValue(true)
    signIn('idle')
    act(() => control().push({ type: 'sessions', sessions: [first, second, third] }))
    const sidebar = within(screen.getByRole('navigation', { name: 'Sessions' }))
    fireEvent.click(sidebar.getByRole('button', { name: /Second conversation/ }))
    fireEvent.click(sidebar.getByRole('button', { name: 'Share sessions' }))
    const dialog = within(screen.getByRole('dialog', { name: 'Share sessions' }))
    await dialog.findByRole('button', { name: 'Revoke link previous' })
    const shareRequests = () => fetch.mock.calls.filter(([url]) => url === '/api/shares')
    expect(shareRequests().map(([, init]) => init?.method ?? 'GET')).toEqual(['GET'])
    expect(dialog.getByRole('region', { name: 'Active links' })).toHaveTextContent(third.name)
    const firstBox = dialog.getByRole('checkbox', { name: first.name })
    const secondBox = dialog.getByRole('checkbox', { name: second.title })
    expect(firstBox).not.toBeChecked()
    expect(secondBox).toBeChecked()
    expect(dialog.getByRole('checkbox', { name: third.name })).not.toBeChecked()
    const create = dialog.getByRole('button', { name: 'Create link' })
    fireEvent.click(secondBox)
    expect(create).toBeDisabled()
    fireEvent.click(firstBox)
    fireEvent.click(secondBox)
    expect(dialog.getByRole('radio', { name: 'Read-only' })).toBeChecked()
    expect(dialog.getByText('Expires in 24h')).toBeVisible()
    expect(dialog.queryByLabelText('New share link')).toBeNull()
    fireEvent.click(dialog.getByRole('radio', { name: 'Collaborator' }))
    expect(dialog.getByRole('note')).toHaveTextContent(/shell access/)
    fireEvent.click(create)
    const url = `${location.origin}/s/created/#secret`
    expect(await dialog.findByLabelText('New share link')).toHaveValue(url)
    const bodies = shareRequests().filter(([, init]) => init?.method === 'POST').map(([, init]) => JSON.parse(String(init?.body)))
    expect(bodies).toEqual([{
      session_ids: [first.id, second.id], mode: 'collab',
      expected_epochs: { [first.id]: first.share_epoch, [second.id]: second.share_epoch },
    }])
    fireEvent.click(dialog.getByRole('radio', { name: 'Read-only' }))
    const createdRow = within(dialog.getByLabelText('New share link').closest('li')!)
    expect(createdRow.getByText('Collaborator')).toBeVisible()
    expect(createdRow.getByText(first.name)).toBeVisible()
    expect(createdRow.getByText(second.title)).toBeVisible()
    await act(async () => fireEvent.click(createdRow.getByRole('button', { name: 'Copy share link' })))
    expect(copy).toHaveBeenCalledExactlyOnceWith(url)
    await act(async () => fireEvent.click(createdRow.getByRole('button', { name: 'Revoke link created' })))
    expect(fetch).toHaveBeenCalledWith('/api/shares/created/revoke', expect.objectContaining({ method: 'POST' }))
    expect(dialog.queryByLabelText('New share link')).toBeNull()
    expect(dialog.queryByRole('button', { name: 'Revoke link created' })).toBeNull()
    expect(dialog.getByRole('button', { name: 'Revoke link previous' })).toBeVisible()
  })

  it('gets peer choices for the active composer without attaching to or sending to a peer', async () => {
    const peer = { peer_id: '7'.repeat(32), name: 'Notes', cwd: '/other', state: 'ready' }
    const fetch = vi.fn(async (path: string, _init?: RequestInit) => Response.json(
      path.endsWith('/peers') ? { peers: [peer] } : { choices: [] },
    ))
    vi.stubGlobal('fetch', fetch)
    const sent = vi.spyOn(FakeSocket.prototype, 'send')
    signIn('idle')
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    await act(async () => { pane.open(); pane.push({ type: 'pong' }) })
    expect(fetch.mock.calls.some(([url]) => url.endsWith('/peers'))).toBe(false)
    fetch.mockClear()
    const field = screen.getByRole('textbox', { name: 'Message' })
    fireEvent.change(field, { target: { value: 'Ask #n' } })
    const row = await screen.findByRole('option', { name: /Notes/ })
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/sessions/s1/peers', expect.objectContaining({ credentials: 'same-origin' }))
    fireEvent.click(row)
    expect(field).toHaveValue(`Ask #${peer.peer_id}`)
    const actions = sent.mock.calls.map((args) => JSON.parse(String(args.at(0)))).filter((msg) => msg.type !== 'visibility')
    expect(actions).toEqual([])
    expect(FakeSocket.all.some((socket) => socket.url.includes(peer.peer_id))).toBe(false)
  })

  it.each([false, true])('forks from a busy composer choice (child listed before response: %s)', async (listedFirst) => {
    const fetch = vi.fn(async (path: string, _init?: RequestInit) => Response.json(
      path.endsWith('/fork-choices') ? { choices: [{ created_at: 12.5, label: 'First reply' }] }
        : path.endsWith('/fork') ? { runtime_id: 'child' } : {},
    ))
    vi.stubGlobal('fetch', fetch)
    const sent = vi.spyOn(FakeSocket.prototype, 'send')
    signIn('working')
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    act(() => {
      pane.open()
      pane.push({ type: 'pong' })
      pane.push({ type: 'operation_start', seq: 1, data: { id: 'op' } })
    })
    const showChild = () => control().push({ type: 'sessions', sessions: [session('working'),
      { ...session('idle'), id: 'child', name: 'New branch' },
    ] })
    fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: '/fork New branch' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send (Enter)' }))
    const option = await screen.findByRole('button', { name: 'First reply' })
    expect(fetch).toHaveBeenCalledWith('/api/sessions/s1/fork-choices', expect.anything())
    // Control list before or after the request completes: only the HTTP
    // response authorizes selecting the new pane in this browser.
    if (listedFirst) act(showChild)
    expect(document.title).toMatch(/^one ·/)
    await act(async () => { fireEvent.click(option) })
    expect(fetch).toHaveBeenCalledWith('/api/sessions/s1/fork', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ created_at: 12.5, name: 'New branch' }),
      headers: expect.objectContaining({ 'x-csrf-token': 'c' }),
    }))
    if (!listedFirst) await act(async () => { showChild() })
    expect(document.title).toMatch(/^New branch ·/)
    const actions = sent.mock.calls.map((args) => JSON.parse(String(args.at(0)))).filter((msg) => msg.type !== 'visibility')
    expect(actions).toEqual([])
  })

  it.each(['local', 'remote', 'cancelled'])('only follows the local idle prompt fork (%s)', async (origin) => {
    const sent = vi.spyOn(FakeSocket.prototype, 'send')
    signIn('idle')
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    await act(async () => { pane.open(); pane.push({ type: 'pong' }) })
    const text = '/fork Editable branch'
    fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: text } })
    fireEvent.click(screen.getByRole('button', { name: 'Send (Enter)' }))
    const submit = JSON.parse(String(sent.mock.calls.at(-1)?.at(0)))
    expect(submit).toMatchObject({ type: 'submit', text })
    await act(async () => {
      pane.push({ type: 'pending_set', seq: 1, data: { id: 'sub', action_id: origin === 'remote' ? 'other' : submit.action_id, text } })
      pane.push({ type: 'user_message', seq: 2, data: { text, source: 'web', submission_id: 'sub' } })
      if (origin === 'cancelled') pane.push({ type: 'prompt_resolved', seq: 3, data: { id: 'q', answer: null } })
      control().push({ type: 'sessions', sessions: [session('idle'), { ...session('idle'), id: 'child', name: 'Editable branch' }] })
      control().push({ type: 'focus', reason: 'fork', source: 's1', id: 'child' })
    })
    expect(document.title).toBe(`${origin === 'local' ? 'Editable branch' : 'one'} · box`)
  })

  it('looks up fork points once after replay, not on every historical operation', async () => {
    const fetch = vi.fn(async () => Response.json({ choices: [] }))
    vi.stubGlobal('fetch', fetch)
    signIn('idle')
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    let flush!: FrameRequestCallback
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => { flush = cb; return 1 })
    await act(async () => {
      pane.open()
      pane.push({ type: 'state', session: 's1', stream_id: 'x', latest_seq: 3, replay_from: 1, operation_id: null })
    })
    for (const seq of [1, 2]) {
      act(() => pane.push({ type: seq === 1 ? 'operation_start' : 'operation_end', seq, data: { id: 'op' } }))
      act(() => flush(0))
    }
    expect(fetch).not.toHaveBeenCalled()
    await act(async () => pane.push({ type: 'assistant_message', seq: 3, data: { text: 'done' } }))
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/sessions/s1/fork-choices', expect.anything())
  })

  it('ignores an older choices response after a round completes', async () => {
    const requests: Array<(response: Response) => void> = []
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { requests.push(resolve) })))
    signIn()
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    await act(async () => {
      pane.open()
      pane.push({ type: 'assistant_message', seq: 1, data: { text: 'inherited', created_at: 10 } })
      pane.push({ type: 'operation_start', seq: 2, data: { id: 'op' } })
      pane.push({ type: 'assistant_message', seq: 3, data: { text: 'committed', created_at: 20 } })
    })
    const button = () => screen.queryByRole('button', { name: /^Fork the conversation/ })
    expect(button()).toBeNull()
    act(() => pane.push({ type: 'operation_end', seq: 4, data: { id: 'op' } }))
    expect(requests).toHaveLength(2)
    await act(async () => { requests[1](Response.json({ choices: [{ created_at: 20, label: 'done' }] })) })
    await act(async () => { requests[0](Response.json({ choices: [{ created_at: 10, label: 'stale' }] })) })
    expect(button()?.closest('.assistant')).toHaveTextContent('committed')
  })

  it('does not steal focus if the requester switches sessions during a reply fork', async () => {
    let finish!: (response: Response) => void
    const fetch = vi.fn((path: string) => path.endsWith('/fork-choices')
      ? Promise.resolve(Response.json({ choices: [{ created_at: 12.5, label: 'done' }] }))
      : new Promise<Response>((resolve) => { finish = resolve }))
    vi.stubGlobal('fetch', fetch)
    signIn()
    const source = session('working')
    const other = { ...session('idle'), id: 'other', name: 'Other session' }
    const child = { ...session('idle'), id: 'child', name: 'Forked session' }
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    await act(async () => {
      control().push({ type: 'sessions', sessions: [source, other] })
      pane.open()
      pane.push({ type: 'assistant_message', seq: 1, data: { text: 'done', created_at: 12.5 } })
      pane.push({ type: 'operation_start', seq: 2, data: { id: 'op' } })
    })
    fireEvent.click(screen.getByRole('button', { name: /^Fork the conversation/ }))
    expect(fetch).toHaveBeenCalledWith('/api/sessions/s1/fork', expect.objectContaining({ body: '{"created_at":12.5}' }))
    fireEvent.click(screen.getByRole('button', { name: /Other session/ }))
    await act(async () => {
      finish(Response.json({ runtime_id: 'child' }))
      control().push({ type: 'sessions', sessions: [source, other, child] })
    })
    expect(document.title).toMatch(/^Other session ·/)
  })

  it('refreshes the branch chip on demand and keeps it available after a failed request', async () => {
    const branch = vi.mocked(gitBranch)
    branch.mockResolvedValueOnce({ git: true, branch: 'main', detached: false })
    signIn()
    expect(await screen.findByRole('button', { name: 'main' })).toBeInTheDocument()
    const refresh = screen.getByRole('button', { name: 'Refresh Git branch' })

    let fail!: (error: Error) => void
    branch.mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
    fireEvent.click(refresh)
    expect(refresh).toBeDisabled()
    await act(async () => { fail(new Error('Network error')) })
    expect(refresh).toBeEnabled()
    expect(screen.getByRole('button', { name: 'main' })).toBeInTheDocument()

    branch.mockResolvedValueOnce({ git: true, branch: 'feature', detached: false })
    fireEvent.click(refresh)
    expect(await screen.findByRole('button', { name: 'feature' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'main' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Files, terminal, library, statistics, tasks, info' })).toHaveAttribute('aria-pressed', 'false')
  })

  it('offers clickable conversation search options', async () => {
    signIn()
    fireEvent.click(screen.getByRole('button', { name: /^Find in conversation/ }))
    const find = within(screen.getByRole('search', { name: 'Conversation history' }))
    const input = find.getByRole('textbox', { name: 'Find in conversation' })
    expect(input).toHaveFocus()
    const optionsGroup = find.getByRole('group', { name: 'Search options' })
    expect(find.getByRole('status')).toBeEmptyDOMElement()
    const roles = find.getByRole('group', { name: 'Message types' })
    expect(optionsGroup.nextElementSibling).toBe(roles)
    expect(roles.nextElementSibling).toBe(find.getByRole('button', { name: 'Previous match (Shift+Enter)' }))
    for (const [name, letter] of [['Search user messages', 'U'], ['Search assistant replies', 'A']]) {
      const button = within(roles).getByRole('button', { name })
      expect(button).toHaveTextContent(letter)
      expect(button).toHaveAttribute('aria-pressed', 'true')
      fireEvent.click(button)
      expect(button).toHaveAttribute('aria-pressed', 'false')
    }
    const options = within(optionsGroup)
    for (const name of ['Match case (Alt+C)', 'Whole word (Alt+W)', 'Regex (Alt+R)']) {
      const button = options.getByRole('button', { name })
      expect(button.querySelector('svg')).toBeInTheDocument()
      expect(button.textContent).toBe('')
      expect(button).toHaveAttribute('aria-pressed', 'false')
      fireEvent.click(button)
      expect(button).toHaveAttribute('aria-pressed', 'true')
    }
    fireEvent.change(input, { target: { value: '(' } })
    expect(await find.findByText('Invalid')).toBeInTheDocument()
    fireEvent.click(options.getByRole('button', { name: 'Regex (Alt+R)' }))
    expect(find.queryByText('Invalid')).not.toBeInTheDocument()
  })
  it.each(['visible', 'hidden'] as const)('plays only the question chime in a %s tab and respects mute', async (tabState) => {
    window.localStorage.removeItem('ene.sound')
    signIn()
    visibility = tabState
    const pane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    const question = (seq: number) => ({
      type: 'prompt_open', seq,
      data: { id: `q${seq}`, kind: 'choice', message: 'Which?', choices: [], default: '', options: [{ label: 'A' }, { label: 'B' }] },
    })
    await act(async () => {
      pane.open()
      pane.push({ type: 'state', session: 's1', stream_id: 'x', latest_seq: 2, replay_from: 1, prompt: null })
      pane.push(question(1))
      pane.push({ type: 'prompt_resolved', seq: 2, data: { id: 'q1' } })
    })
    expect(playChime).not.toHaveBeenCalled()

    act(() => {
      control().push({ type: 'sessions', sessions: [session('input')] })
      pane.push(question(3))
      pane.push(question(3))
    })
    expect(playChime).toHaveBeenCalledExactlyOnceWith('question')

    fireEvent.click(screen.getByRole('button', { name: 'Sound: on' }))
    act(() => {
      pane.push({ type: 'prompt_resolved', seq: 4, data: { id: 'q3' } })
      pane.push(question(5))
    })
    expect(playChime).toHaveBeenCalledTimes(1)
  })

  it('marks the session in view read when the tab is shown again', () => {
    signIn('working')
    visibility = 'hidden'
    act(() => control().push({ type: 'sessions', sessions: [session('done')] }))
    expect(document.title).toMatch(/^\(1\) /)
    visibility = 'visible'
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(document.title).not.toMatch(/^\(1\) /)
  })

  it.each(['Settings', 'Share sessions'])('leaves page shortcuts alone while %s is open', async (name) => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ shares: [] })))
    signIn('idle')
    await act(async () => fireEvent.click(screen.getByRole('button', { name })))
    const dialog = screen.getByRole('dialog', { name })
    const target = within(dialog).getByRole('button', { name: 'Close' })
    target.focus()
    for (const [key, shiftKey] of [['f', false], ['p', false], ['f', true], ['k', false], ['b', false]] as const) {
      expect(fireEvent.keyDown(target, { key, shiftKey, ctrlKey: true })).toBe(true)
      expect(target).toHaveFocus()
    }
    expect(screen.queryByRole('search', { name: 'Conversation history' })).toBeNull()
    expect(screen.queryByRole('complementary')).toBeNull()
    fireEvent.keyDown(target, { key: 'Escape' })
    expect(dialog).not.toBeInTheDocument()
  })

  it('leaves Ctrl+letter text editing alone on macOS and uses Cmd', () => {
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
    signIn()
    const search = screen.getByPlaceholderText(/Search sessions/)
    // Ctrl+K deletes to the end of the line in macOS text fields.
    expect(fireEvent.keyDown(search, { key: 'k', ctrlKey: true })).toBe(true)
    expect(fireEvent.keyDown(search, { key: 'b', ctrlKey: true })).toBe(true)
    expect(fireEvent.keyDown(search, { key: 'b', metaKey: true })).toBe(false)
  })

  it('uses Ctrl elsewhere', () => {
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('Linux x86_64')
    signIn()
    const search = screen.getByPlaceholderText(/Search sessions/)
    expect(fireEvent.keyDown(search, { key: 'b', ctrlKey: true })).toBe(false)
  })

  it('maximizes and restores the inspector without replacing the selected tab or saved width', () => {
    window.localStorage.setItem('ene.inspector', 'info')
    window.localStorage.setItem('ene.inspector-w', '500')
    signIn()
    const panel = () => screen.getByRole('complementary', { name: /session info|processes/i })
    const maximize = () => within(panel()).getByRole('button', { name: 'Maximize panel width' })
    const close = () => within(panel()).getByRole('button', { name: 'Close panel' })

    expect(maximize().nextElementSibling).toBe(close())
    fireEvent.click(maximize())
    expect(panel().closest('.pane')).toHaveClass('inspector-maximized')
    expect(screen.queryByRole('separator', { name: 'Resize panel' })).not.toBeInTheDocument()
    fireEvent.click(within(panel()).getByRole('tab', { name: 'Processes' }))
    fireEvent.click(within(panel()).getByRole('button', { name: 'Restore panel width' }))
    expect(panel().closest('.pane')).not.toHaveClass('inspector-maximized')
    expect(screen.getByRole('separator', { name: 'Resize panel' })).toBeInTheDocument()
    expect(within(panel()).getByRole('tab', { name: 'Processes' })).toHaveAttribute('aria-selected', 'true')
    expect(window.localStorage.getItem('ene.inspector-w')).toBe('500')

    fireEvent.click(maximize())
    fireEvent.click(close())
    fireEvent.click(screen.getByRole('button', { name: 'Files, terminal, library, statistics, tasks, info' }))
    expect(maximize()).toBeInTheDocument()
  })

  it('explains a refused page origin instead of looping through sign-in', () => {
    render(<App />)
    act(() => {
      control().readyState = 3
      control().onclose?.({ code: 4400 })
    })
    expect(screen.getByRole('alert').textContent).toMatch(/Host header/)
    expect(screen.queryByPlaceholderText('Token')).toBeNull()
  })

  it('switches to a cleared replacement even when the old session closes before focus arrives', () => {
    const makeSession = (id: string, title: string) => ({
      ...session('done'), id, title, name: title,
    })
    window.localStorage.setItem('ene.active', 's1')
    render(<App />)
    act(() => {
      control().open()
      control().push({
        type: 'sessions', csrf: 'c', host: 'box',
        sessions: [makeSession('s0', 'zero'), makeSession('s1', 'one')],
      })
    })
    expect(screen.getByRole('region', { name: 'one' })).toHaveClass('active')

    // Old session closes with 4404 first, forcing a temporary fallback to s0.
    const oldPane = FakeSocket.all.find((socket) => socket.url.includes('session=s1'))!
    act(() => {
      oldPane.readyState = 3
      oldPane.onclose?.({ code: 4404 })
    })
    expect(screen.getByRole('region', { name: 'zero' })).toHaveClass('active')

    // Control socket then delivers the replacement list followed by focus.
    act(() => {
      control().push({
        type: 'sessions',
        sessions: [makeSession('s0', 'zero'), makeSession('s2', 'two')],
      })
    })
    act(() => {
      control().push({ type: 'focus', id: 's2', source: 's1' })
    })
    expect(screen.getByRole('region', { name: 'two' })).toHaveClass('active')
  })

  it('does not steal focus when the user switched away before a replacement focus arrives', () => {
    const makeSession = (id: string, title: string) => ({
      ...session('done'), id, title, name: title,
    })
    window.localStorage.setItem('ene.active', 's1')
    render(<App />)
    act(() => {
      control().open()
      control().push({
        type: 'sessions', csrf: 'c', host: 'box',
        sessions: [makeSession('s0', 'zero'), makeSession('s1', 'one')],
      })
    })
    fireEvent.click(screen.getByRole('button', { name: /zero/ }))
    expect(screen.getByRole('region', { name: 'zero' })).toHaveClass('active')

    act(() => {
      control().push({
        type: 'sessions',
        sessions: [makeSession('s0', 'zero'), makeSession('s2', 'two')],
      })
      control().push({ type: 'focus', id: 's2', source: 's1' })
    })
    expect(screen.getByRole('region', { name: 'zero' })).toHaveClass('active')
  })

  it('removes an unavailable star by saved conversation identity from owner Settings only', async () => {
    const missing = { workspace: '/old', conversation_id: 'abc', name: 'Lost history', available: false }
    const saved = { ...missing, workspace: '/saved', name: 'Kept history', available: true }
    const live = { ...session('done'), starred: true }
    const fetch = vi.fn(async () => Response.json({ sessions: [live], starred: [saved] }))
    vi.stubGlobal('fetch', fetch)
    signIn('idle')
    act(() => control().push({ type: 'sessions', sessions: [live], starred: [missing, saved] }))
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    const section = within(screen.getByRole('region', { name: 'Unavailable starred history' }))
    expect(section.getAllByRole('button')).toHaveLength(1)
    await act(async () => fireEvent.click(section.getByRole('button', { name: 'Remove star for Lost history' })))
    expect(fetch).toHaveBeenCalledWith('/api/starred/remove', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ workspace: '/old', conversation_id: 'abc' }),
    }))
    expect(screen.queryByRole('region', { name: 'Unavailable starred history' })).toBeNull()
    expect(screen.queryByText('Lost history')).toBeNull()
    expect(screen.getByText('Kept history')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Unstar session' })).toBeInTheDocument()
  })

  it('opens the settings dialog from the sidebar to update appearance and chime presets', () => {
    signIn('idle')
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    const dialog = screen.getByRole('dialog', { name: 'Settings' })

    expect(document.documentElement.dataset.style).toBe('flat')
    fireEvent.click(within(within(dialog).getByRole('radiogroup', { name: 'Style' })).getByRole('radio', { name: /Glass/ }))
    fireEvent.click(within(within(dialog).getByRole('radiogroup', { name: 'Theme' })).getByRole('radio', { name: 'Dark' }))
    expect(document.documentElement.hasAttribute('data-style')).toBe(false)
    expect(document.documentElement.dataset.theme).toBe('dark')

    fireEvent.click(within(within(dialog).getByRole('radiogroup', { name: 'New message sound' })).getByRole('radio', { name: /Glass Furin/ }))
    fireEvent.click(within(within(dialog).getByRole('radiogroup', { name: 'New question sound' })).getByRole('radio', { name: /Classic/ }))
    expect(window.localStorage.getItem('ene.sound.finished')).toBe('furin')
    expect(window.localStorage.getItem('ene.sound.question')).toBe('classic')
    expect(playChime).toHaveBeenCalledWith('finished', 'furin')
    expect(playChime).toHaveBeenCalledWith('question', 'classic')

    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog', { name: 'Settings' })).not.toBeInTheDocument()
  })
})
