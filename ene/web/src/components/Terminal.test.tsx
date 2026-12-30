import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as notifications from '../lib/toast'
import { FakeSocket } from '../test-socket'

const api = vi.hoisted(() => ({
  listTerminals: vi.fn(),
  createTerminal: vi.fn(),
  closeTerminal: vi.fn(),
}))

vi.mock('../lib/api', () => ({
  ...api,
  terminalSocketUrl: (session: string, id: string) => `ws://hub/${session}/${id}`,
  errorMessage: (_exc: unknown, fallback: string) => fallback,
}))

const xterm = vi.hoisted(() => ({
  instances: [] as Array<{
    emit: (data: string) => void
    osc: (payload: string, id?: number) => void
    buffer: (type: string) => void
    key: (event: KeyboardEvent) => boolean
    paste: (text: string) => void
    select: (text: string) => void
    textarea: HTMLTextAreaElement
    resized: Array<[number, number]>
  }>,
  proposed: { cols: 120, rows: 40 },
}))

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80
    rows = 24
    private changed = () => {}
    buffer = {
      active: { type: 'normal' },
      onBufferChange: (handler: () => void) => {
        this.changed = handler
        return { dispose() {} }
      },
    }
    options = {}
    unicode = { activeVersion: '6' }
    private dataHandler = (_data: string) => {}
    private oscHandlers = new Map<number, (payload: string) => boolean>()
    private keyHandler = (_event: KeyboardEvent) => true
    private textarea = document.createElement('textarea')
    input(text: string) { this.dataHandler(text) }
    paste = vi.fn()
    private selection = ''
    getSelection() { return this.selection }
    clearSelection() { this.selection = '' }
    private resized: Array<[number, number]> = []
    parser = {
      registerOscHandler: (id: number, handler: (payload: string) => boolean) => {
        this.oscHandlers.set(id, handler)
        return { dispose() {} }
      },
    }
    constructor() {
      xterm.instances.push({
        emit: (data) => this.dataHandler(data),
        osc: (payload, id = 52) => act(() => { this.oscHandlers.get(id)?.(payload) }),
        buffer: (type) => act(() => {
          this.buffer.active.type = type
          this.changed()
        }),
        key: (event) => this.keyHandler(event),
        paste: this.paste,
        select: (text) => { this.selection = text },
        textarea: this.textarea,
        resized: this.resized,
      })
    }
    loadAddon() {}
    open(host: HTMLElement) { host.appendChild(this.textarea) }
    write(_data: unknown, callback?: () => void) { callback?.() }
    resize(cols: number, rows: number) {
      this.cols = cols
      this.rows = rows
      this.resized.push([cols, rows])
    }
    reset() {}
    focus() { this.textarea.focus() }
    dispose() {}
    onData(handler: (data: string) => void) {
      this.dataHandler = handler
      return { dispose() {} }
    }
    onBinary() { return { dispose() {} } }
    attachCustomKeyEventHandler(handler: (event: KeyboardEvent) => boolean) { this.keyHandler = handler }
  },
}))
vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class {
    proposeDimensions() { return xterm.proposed }
    fit() {}
  },
}))
vi.mock('@xterm/addon-unicode11', () => ({ Unicode11Addon: class {} }))
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }))
vi.mock('@xterm/addon-webgl', () => ({ WebglAddon: class { onContextLoss() {} dispose() {} } }))
vi.mock('@xterm/xterm/css/xterm.css', () => ({}))

import { applyTerminalSize, fitTerminal, TerminalPanel } from './Terminal'

const info = (id: string, extra = {}) => ({ id, title: `Terminal ${id}`, shell: 'bash', alive: true, exit_code: null, created: 0, ...extra })

beforeEach(() => {
  vi.stubGlobal('WebSocket', class { close() {} send() {} })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  api.closeTerminal.mockResolvedValue({ ok: true })
})

afterEach(() => {
  xterm.instances.length = 0
  FakeSocket.all = []
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  localStorage.clear()
})

describe('terminal panel', () => {
  it('offers to open the first terminal and switches to it', async () => {
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [] })
    api.createTerminal.mockResolvedValue(info('1'))
    render(<TerminalPanel sessionId="s1" connected />)
    const open = await screen.findByRole('button', { name: /New terminal/ })
    await act(async () => fireEvent.click(open))
    expect(api.createTerminal).toHaveBeenCalledWith('s1', { cols: 80, rows: 24 }, undefined)
    expect(await screen.findByRole('tab', { name: 'Terminal 1' })).toHaveAttribute('aria-selected', 'true')
  })

  it('opens a terminal in a requested folder once', async () => {
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [] })
    api.createTerminal.mockResolvedValue(info('1'))
    const onOpened = vi.fn()
    const request = { path: 'src/pkg', id: 1 }
    const { rerender } = render(<TerminalPanel sessionId="s1" connected openAt={request} onOpened={onOpened} />)
    expect(await screen.findByRole('tab', { name: 'Terminal 1' })).toHaveAttribute('aria-selected', 'true')
    rerender(<TerminalPanel sessionId="s1" connected openAt={{ ...request }} onOpened={onOpened} />)
    await act(async () => {})
    expect(api.createTerminal).toHaveBeenCalledExactlyOnceWith('s1', { cols: 80, rows: 24 }, 'src/pkg')
    expect(onOpened).toHaveBeenCalledOnce()
  })

  it('closes a terminal and selects its neighbour', async () => {
    api.listTerminals.mockResolvedValueOnce({ supported: true, terminals: [info('1'), info('2')] })
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1')] })
    render(<TerminalPanel sessionId="s1" connected />)
    await screen.findByRole('tab', { name: 'Terminal 2' })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Close Terminal 2' })))
    expect(api.closeTerminal).toHaveBeenCalledWith('s1', '2')
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'Terminal 2' })).toBeNull())
    expect(screen.getByRole('tab', { name: 'Terminal 1' })).toHaveAttribute('aria-selected', 'true')
  })

  it('keeps every terminal connected and switches by showing it', async () => {
    const sockets: string[] = []
    vi.stubGlobal('WebSocket', class {
      constructor(url: string) { sockets.push(url) }
      close() {}
      send() {}
    })
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1'), info('2')] })
    render(<TerminalPanel sessionId="s1" connected />)
    await screen.findByRole('tab', { name: 'Terminal 2' })
    const panel = (name: string) =>
      screen.getAllByRole('tabpanel', { hidden: true }).find((item) => item.getAttribute('aria-label') === name)
    expect(panel('Terminal 1')).not.toBeVisible()
    expect(panel('Terminal 2')).toBeVisible()
    await act(async () => fireEvent.click(screen.getByRole('tab', { name: 'Terminal 1' })))
    expect(panel('Terminal 1')).toBeVisible()
    expect(panel('Terminal 2')).not.toBeVisible()
    expect(sockets.sort()).toEqual(['ws://hub/s1/1', 'ws://hub/s1/2'])
  })

  it('drops replies and clipboard writes generated while the scrollback replays', async () => {
    const sockets: Array<{ sent: unknown[]; onopen?: () => void; onmessage?: (event: { data: unknown }) => void; readyState: number }> = []
    vi.stubGlobal('WebSocket', Object.assign(class {
      sent: unknown[] = []
      readyState = 0
      constructor() { sockets.push(this as never) }
      close() {}
      send(data: unknown) { this.sent.push(data) }
    }, { OPEN: 1 }))
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1')] })
    render(<TerminalPanel sessionId="s1" connected />)
    await screen.findByRole('tab', { name: 'Terminal 1' })
    const ws = sockets[0]
    const term = xterm.instances[0]
    act(() => {
      ws.readyState = 1
      ws.onopen?.()
    })
    const copy = `c;${btoa('copied')}`
    term.emit('\x1b[24;1R') // xterm answering a replayed cursor query
    term.osc(copy)
    const input = () => ws.sent.filter((frame) => typeof frame !== 'string').map((frame) => Array.from(frame as Uint8Array))
    expect(input()).toEqual([])
    expect(writeText).not.toHaveBeenCalled()
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: 'replayed' }) }))
    term.emit('x')
    term.osc(copy)
    expect(input()).toEqual([[120]])
    expect(writeText).toHaveBeenCalledExactlyOnceWith('copied')
  })

  it('shows how a finished shell exited', async () => {
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1', { alive: false, exit_code: 3 })] })
    render(<TerminalPanel sessionId="s1" connected />)
    expect(await screen.findByText('Exited with code 3')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Restart/ })).toBeEnabled()
  })

  it('aligns xterm to a smaller negotiated size, shows a shared hint, and hides when switched away', async () => {
    const sockets: Array<{ sent: unknown[]; onopen?: () => void; onmessage?: (event: { data: unknown }) => void; readyState: number }> = []
    vi.stubGlobal('WebSocket', Object.assign(class {
      sent: unknown[] = []
      readyState = 0
      constructor() { sockets.push(this as never) }
      close() {}
      send(data: unknown) { this.sent.push(data) }
    }, { OPEN: 1 }))
    // jsdom leaves offsetParent null unless defined; make visible hosts non-null.
    Object.defineProperty(HTMLElement.prototype, 'offsetParent', {
      configurable: true,
      get() { return this.closest('[hidden]') ? null : document.body },
    })
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1'), info('2')] })
    render(<TerminalPanel sessionId="s1" connected />)
    await screen.findByRole('tab', { name: 'Terminal 2' })
    const second = sockets[1]
    const secondTerm = xterm.instances[1]
    act(() => {
      second.readyState = 1
      second.onopen?.()
    })
    expect(second.sent).toContain(JSON.stringify({ type: 'resize', cols: 120, rows: 40 }))
    act(() => second.onmessage?.({ data: JSON.stringify({ type: 'size', cols: 60, rows: 20 }) }))
    expect(secondTerm.resized.at(-1)).toEqual([60, 20])
    expect(screen.getByText('60×20 · shared')).toBeInTheDocument()

    act(() => second.onmessage?.({ data: JSON.stringify({ type: 'size', cols: 120, rows: 40 }) }))
    expect(secondTerm.resized.at(-1)).toEqual([120, 40])
    expect(screen.queryByText('60×20 · shared')).toBeNull()

    await act(async () => fireEvent.click(screen.getByRole('tab', { name: 'Terminal 1' })))
    expect(second.sent.at(-1)).toBe(JSON.stringify({ type: 'hidden' }))
    delete (HTMLElement.prototype as { offsetParent?: unknown }).offsetParent
  })

  it('explains an unsupported hub', async () => {
    api.listTerminals.mockResolvedValue({ supported: false, terminals: [] })
    render(<TerminalPanel sessionId="s1" connected />)
    expect(await screen.findByText(/not supported/)).toBeInTheDocument()
  })
})

describe('terminal application selection', () => {
  const cmd = { metaKey: true }
  const ctrl = { ctrlKey: true }
  const ctrlShift = { ...ctrl, shiftKey: true }

  async function setup(replaying = false) {
    vi.stubGlobal('WebSocket', FakeSocket)
    const send = vi.spyOn(FakeSocket.prototype, 'send')
    const toast = vi.spyOn(notifications, 'toast').mockImplementation(() => {})
    const writeText = vi.fn().mockResolvedValue(undefined)
    const readText = vi.fn().mockResolvedValue('one\ntwo')
    vi.stubGlobal('navigator', { clipboard: { writeText, readText } })
    api.listTerminals.mockResolvedValue({ supported: true, terminals: [info('1'), info('2')] })
    render(<TerminalPanel sessionId="s1" connected />)
    await screen.findByRole('tab', { name: 'Terminal 2' })
    // The tab renders before TerminalView's effect installs the socket and keyboard handler.
    await waitFor(() => expect(FakeSocket.all).toHaveLength(2))
    const term = xterm.instances[1]
    const ws = FakeSocket.all[1]
    act(() => {
      ws.open()
      if (!replaying) ws.push({ type: 'replayed' })
    })
    const osc = (payload: string) => term.osc(`selection;${payload}`, 777)
    const key = (key: string, modifiers: KeyboardEventInit = cmd, type = 'keydown') => {
      const event = new KeyboardEvent(type, { key, ...modifiers, cancelable: true })
      return { xterm: term.key(event), prevented: event.defaultPrevented }
    }
    const menu = () => fireEvent.contextMenu(term.textarea)
    const click = (name: string) => fireEvent.click(screen.getByRole('menuitem', { name }))
    send.mockClear()
    return { term, ws, send, toast, writeText, readText, osc, key, menu, click }
  }

  it('delegates only explicitly requested menus to application mouse tracking', async () => {
    const { term, osc, menu, writeText, readText } = await setup()
    term.buffer('alternate')
    osc('app-menu')
    expect(menu()).toBe(true)
    osc('begin')
    osc('app-menu')
    expect(fireEvent.mouseDown(term.textarea, { button: 2 })).toBe(true)
    expect(menu()).toBe(false)
    expect(screen.queryByRole('menu')).toBeNull()
    expect(term.textarea).toHaveFocus()
    term.osc(`c;${btoa('no local click')}`)
    expect(writeText).not.toHaveBeenCalled()
    fireEvent.mouseDown(term.textarea, { button: 0 })
    fireEvent.mouseUp(document.body)
    term.osc(`c;${btoa('original')}`)
    expect(writeText).toHaveBeenCalledExactlyOnceWith('original')
    expect(readText).not.toHaveBeenCalled()
    osc('begin')
    menu()
    expect(screen.getByRole('menu')).toBeInTheDocument()
    osc('end')
    expect(menu()).toBe(true)
  })

  it.each([cmd, ctrlShift])('orders copy after selection changes, not stale snapshots (%j)', async (modifiers) => {
    const { term, osc, key, writeText, send } = await setup()
    term.buffer('alternate')
    osc('begin;edit-keys')
    osc('copy-key')
    osc('set;YQ==')
    fireEvent.mouseDown(term.textarea, { button: 0 })
    fireEvent.mouseUp(document.body)
    term.emit('\x1b[<0;10;4m')
    key('a', cmd)
    term.select('stale rendered text')
    expect(key('c', modifiers)).toEqual({ xterm: false, prevented: true })
    expect(send.mock.calls.map(args => new TextDecoder().decode(args.at(0))))
      .toEqual(['\x1b[<0;10;4m', '\x01', '\x1b[99;6u'])
    osc('set;Yg==')
    osc('set;Yw==')
    expect(writeText).not.toHaveBeenCalled()
    term.osc('c;Yw==')
    term.osc('c;ZA==')
    expect(writeText).toHaveBeenCalledExactlyOnceWith('c')
  })

  it.each(['edit', 'drag', 'blur', 'timeout', 'end', 'switch'])('cancels an early copy on %s', async (cause) => {
    const { term, osc, key, writeText } = await setup()
    vi.useFakeTimers()
    term.buffer('alternate')
    osc('begin;edit-keys')
    osc('copy-key')
    fireEvent.mouseDown(term.textarea, { button: 0 })
    fireEvent.mouseUp(document.body)
    term.emit('\x1b[<0;10;4m')
    key('c')
    if (cause === 'edit') key('ArrowRight', {})
    if (cause === 'drag') {
      fireEvent.mouseDown(term.textarea, { button: 0 })
      fireEvent.mouseUp(document.body)
    }
    if (cause === 'blur') fireEvent.blur(window)
    if (cause === 'timeout') vi.advanceTimersByTime(2000)
    if (cause === 'end') osc('end')
    if (cause === 'switch') fireEvent.click(screen.getByRole('tab', { name: 'Terminal 1' }))
    osc('set;Yg==')
    if (cause !== 'end') term.osc('c;Yg==')
    expect(writeText).not.toHaveBeenCalled()
  })

  it('leaves unrelated applications and invalid profiles alone', async () => {
    const { term, osc, key, menu, send, readText, writeText } = await setup()
    term.buffer('alternate')
    term.osc('notify;begin;edit-keys', 777)
    term.osc('selection;begin;edit-keys', 778)
    for (const payload of ['begin;', 'begin;other', 'begin;edit-keys;extra', 'set;YQ==', 'paste']) {
      osc(payload)
      expect(key('c')).toEqual({ xterm: true, prevented: false })
      expect(key('v')).toEqual({ xterm: true, prevented: false })
      expect(key('s')).toEqual({ xterm: true, prevented: false })
      expect(menu()).toBe(true)
    }
    expect(fireEvent.mouseDown(term.textarea, { button: 2 })).toBe(true)
    expect(send).not.toHaveBeenCalled()
    expect(readText).not.toHaveBeenCalled()
    expect(writeText).not.toHaveBeenCalled()
  })

  it('requires begin on the alternate screen and forgets it on end, buffer leave, or exit', async () => {
    const { term, ws, osc, key, menu, writeText } = await setup()
    const ordinary = { xterm: true, prevented: false }
    osc('begin')
    expect(key('c')).toEqual(ordinary)
    term.buffer('alternate')
    osc('set;YQ==')
    expect(key('c')).toEqual(ordinary)
    expect(menu()).toBe(true)
    osc('begin')
    expect(menu()).toBe(false)
    expect(screen.getByRole('menu', { name: 'Terminal selection' })).toBeInTheDocument()
    osc('end')
    expect(screen.queryByRole('menu')).toBeNull()
    expect(key('s')).toEqual(ordinary)
    osc('begin')
    term.buffer('normal')
    term.buffer('alternate')
    expect(key('c')).toEqual(ordinary)
    osc('begin')
    act(() => ws.push({ type: 'exit', code: 0 }))
    expect(menu()).toBe(true)
    expect(key('c')).toEqual(ordinary)
    expect(writeText).not.toHaveBeenCalled()
  })

  it('only adds clipboard gestures in the base profile, even after switching from edit-keys', async () => {
    const { term, osc, key, menu, click, send, readText, writeText } = await setup()
    term.buffer('alternate')
    osc('begin;edit-keys')
    osc('begin')
    osc('set;YQ==')
    osc('begin;edit-keys;extra')
    osc('input;YQ==')
    osc('paste')
    osc('copy')
    for (const modifiers of [ctrl, cmd]) {
      for (const letter of 'qsafzy') {
        expect(key(letter, modifiers)).toEqual({ xterm: true, prevented: false })
      }
      expect(key('Z', { ...modifiers, shiftKey: true })).toEqual({ xterm: true, prevented: false })
    }
    expect(key('c', ctrl)).toEqual({ xterm: true, prevented: false })
    expect(send).not.toHaveBeenCalled()
    expect(writeText).not.toHaveBeenCalled()
    menu()
    expect(screen.getAllByRole('menuitem')).toHaveLength(2)
    expect(screen.queryByRole('menuitem', { name: 'Select All' })).toBeNull()
    click('Copy')
    expect(writeText).toHaveBeenCalledExactlyOnceWith('a')
    expect(key('v')).toEqual({ xterm: false, prevented: false })
    expect(key('V', ctrlShift)).toEqual({ xterm: false, prevented: false })
    expect(readText).not.toHaveBeenCalled()
    menu()
    click('Paste')
    await waitFor(() => expect(term.paste).toHaveBeenCalledExactlyOnceWith('one\ntwo'))
    expect(readText).toHaveBeenCalledOnce()
    // The terminal's ordinary line navigation, not the edit-keys Home/End sequences.
    key('ArrowLeft')
    key('ArrowRight')
    expect(send.mock.calls.map((args) => new TextDecoder().decode(args.at(0)))).toEqual(['\x01', '\x05'])
  })

  it('restores the profile, not clipboard contents, from replay and resets on reconnect', async () => {
    const { term, ws, key, menu, osc, writeText, readText, send } = await setup(true)
    term.buffer('alternate')
    osc('begin;edit-keys')
    osc('set;YQ==')
    expect(menu()).toBe(true)
    expect(key('s').prevented).toBe(false)
    act(() => ws.push({ type: 'replayed' }))
    menu()
    expect(screen.getByRole('menuitem', { name: 'Select All' })).toBeInTheDocument()
    expect(key('c').prevented).toBe(true)
    osc('set;Yg==')
    vi.useFakeTimers()
    act(() => ws.onclose?.({ code: 1006 }))
    expect(menu()).toBe(true)
    act(() => vi.advanceTimersByTime(1000))
    const next = FakeSocket.all.at(-1)!
    expect(next).not.toBe(ws)
    act(() => next.open())
    osc('begin')
    osc('end')
    act(() => next.push({ type: 'replayed' }))
    expect(key('c').prevented).toBe(false)
    expect(writeText).not.toHaveBeenCalled()
    expect(readText).not.toHaveBeenCalled()
    expect(send).not.toHaveBeenCalled()
  })

  it.each(['begin', 'begin;edit-keys'])('copies only valid, current selections on request (%s)', async (begin) => {
    const { term, key, osc, menu, click, toast, writeText, readText, send } = await setup()
    term.buffer('alternate')
    osc(begin)
    const selected = `set;${btoa(String.fromCharCode(...new TextEncoder().encode('猫\n✓')))}`
    osc(selected)
    fireEvent.mouseDown(term.textarea, { button: 0 })
    fireEvent.mouseUp(document.body)
    key('c')
    expect(toast).toHaveBeenLastCalledWith(expect.stringContaining('syncing'), 'info')
    osc(selected)
    expect(writeText).not.toHaveBeenCalled()
    expect(key('c')).toEqual({ xterm: false, prevented: true })
    key('c', cmd, 'keyup')
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Copied selection.', 'success'))
    expect(writeText).toHaveBeenCalledExactlyOnceWith('猫\n✓')
    writeText.mockClear()
    fireEvent.mouseDown(term.textarea, { button: 0 })
    fireEvent.mouseMove(document.body, { buttons: 1, clientX: 20 })
    osc(selected) // stale update during a new drag
    key('c')
    fireEvent.mouseUp(document.body)
    key('C', ctrlShift)
    expect(toast).toHaveBeenLastCalledWith(expect.stringMatching(/syncing.*try copying again/i), 'info')
    osc('clear')
    key('c')
    expect(toast).toHaveBeenLastCalledWith('No selection to copy.', 'info')
    osc(selected)
    expect(key('ArrowRight', { shiftKey: true }).xterm).toBe(true)
    key('c')
    // Only the edit profile defines which keys can alter a selection.
    expect(writeText).toHaveBeenCalledTimes(begin === 'begin' ? 1 : 0)
    writeText.mockClear()
    const oversized = 'A'.repeat(4 * Math.ceil(1024 * 1024 / 3)) // no padding: two bytes over
    for (const update of ['clear', 'set;', 'set;!', 'set;/w==', 'large', `set;${oversized}`]) {
      osc(selected)
      osc(update)
      key('c')
    }
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('1 MiB'))
    expect(writeText).not.toHaveBeenCalled()
    osc(selected)
    expect(fireEvent.mouseDown(term.textarea, { button: 2 })).toBe(false)
    menu()
    click('Copy')
    expect(writeText).toHaveBeenCalledExactlyOnceWith('猫\n✓')
    expect(readText).not.toHaveBeenCalled()
    expect(send).not.toHaveBeenCalled()
  })

  it('prefers the xterm Shift-drag selection for both keyboard and menu copy', async () => {
    const { term, key, osc, menu, click, writeText } = await setup()
    term.buffer('alternate')
    osc('begin')
    osc('set;YQ==')
    fireEvent.mouseDown(term.textarea, { button: 0, shiftKey: true })
    term.select('screen text')
    fireEvent.mouseUp(document.body, { shiftKey: true })
    key('C', ctrlShift)
    menu()
    click('Copy')
    term.select('')
    key('c')
    expect(writeText.mock.calls).toEqual([['screen text'], ['screen text'], ['a']])
  })

  it('waits for a fresh application selection after Shift+click on macOS', async () => {
    const { term, osc, key, writeText } = await setup()
    Object.defineProperty(navigator, 'platform', { value: 'MacIntel' })
    term.buffer('alternate')
    osc('begin')
    osc('set;YQ==')
    fireEvent.mouseDown(term.textarea, { button: 0, shiftKey: true })
    fireEvent.mouseUp(document.body)
    key('c')
    expect(writeText).not.toHaveBeenCalled()
    osc('set;Yg==')
    key('c')
    expect(writeText).toHaveBeenCalledExactlyOnceWith('b')
  })

  it('sends Ctrl+C and Ctrl+Q only on distinct presses, never on auto-repeat', async () => {
    const { term, key, osc, send } = await setup()
    term.buffer('alternate')
    osc('begin;edit-keys')
    for (const letter of ['c', 'q']) {
      key(letter, ctrl)
      expect(key(letter, { ...ctrl, repeat: true })).toEqual({ xterm: false, prevented: true })
      key(letter, ctrl, 'keyup')
      key(letter, ctrl)
    }
    expect(key('q', cmd)).toEqual({ xterm: true, prevented: false })
    expect(send.mock.calls.map((args) => new TextDecoder().decode(args.at(0)))).toEqual(['\x03', '\x03', '\x11', '\x11'])
  })

  it('uses the HTTP fallback, restores focus and reports actual copy failure', async () => {
    const { term, key, osc, toast, menu, click } = await setup()
    vi.stubGlobal('navigator', {})
    const exec = vi.fn(() => false)
    Object.defineProperty(document, 'execCommand', { configurable: true, value: exec })
    try {
      term.buffer('alternate')
      osc('begin')
      osc('set;YQ==')
      key('C', ctrlShift)
      expect(exec).toHaveBeenCalledExactlyOnceWith('copy')
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Could not copy selection.'))
      expect(term.textarea).toHaveFocus()
      menu()
      click('Paste')
      expect(toast).toHaveBeenCalledWith(expect.stringContaining('Ctrl+Shift+V'), 'info')
      expect(term.paste).not.toHaveBeenCalled()
    } finally {
      delete (document as Partial<Document>).execCommand
    }
  })

  it('maps edit-keys once, leaves paste to the browser, and pastes menu reads via xterm', async () => {
    const { term, key, osc, readText, menu, click, send } = await setup()
    term.buffer('alternate')
    osc('begin;edit-keys')
    for (const modifiers of [ctrl, cmd]) {
      for (const letter of 'safzy') {
        for (const type of ['keydown', 'keypress', 'keyup']) {
          expect(key(letter, modifiers, type)).toEqual({ xterm: false, prevented: true })
        }
      }
      key('Z', { ...modifiers, shiftKey: true })
    }
    key('c', ctrl)
    key('ArrowLeft')
    key('ArrowRight')
    expect(key('v')).toEqual({ xterm: false, prevented: false })
    expect(key('V', ctrlShift)).toEqual({ xterm: false, prevented: false })
    menu()
    click('Select All')
    menu()
    expect(readText).not.toHaveBeenCalled()
    click('Paste')
    await waitFor(() => expect(term.paste).toHaveBeenCalledExactlyOnceWith('one\ntwo'))
    expect(readText).toHaveBeenCalledOnce()
    const keys = '\x13\x01\x06\x1a\x19\x19'
    expect(send.mock.calls.map((args) => new TextDecoder().decode(args.at(0))).join(''))
      .toBe(keys + keys + '\x03\x1b[H\x1b[F\x01')
  })

  it.each(['application', 'tab', 'tab with updates'])('discards a pending menu paste across a round trip to another %s', async (change) => {
    const { term, key, osc, readText, writeText, menu, click } = await setup()
    term.buffer('alternate')
    osc('begin')
    osc('set;YQ==')
    let resolve!: (text: string) => void
    readText.mockReturnValue(new Promise<string>((done) => { resolve = done }))
    menu()
    click('Paste')
    if (change === 'application') {
      osc('end')
      osc('begin')
    } else {
      fireEvent.click(screen.getByRole('tab', { name: 'Terminal 1' }))
      if (change === 'tab with updates') osc('set;Yg==')
      expect(key('c').prevented).toBe(false)
      fireEvent.click(screen.getByRole('tab', { name: 'Terminal 2' }))
    }
    await act(async () => resolve('private'))
    expect(term.paste).not.toHaveBeenCalled()
    expect(writeText).not.toHaveBeenCalled()
    expect(key('c').prevented).toBe(true)
    if (change === 'application') expect(writeText).not.toHaveBeenCalled()
    else expect(writeText).toHaveBeenCalledExactlyOnceWith(change === 'tab' ? 'a' : 'b')
  })
})

describe('fitting the terminal', () => {
  const setup = (cols: number, proposed: number, buffer = 'normal') => {
    const modes: Array<boolean | undefined> = []
    const term = { cols, buffer: { active: { type: buffer } }, options: {} as { windowsMode?: boolean } }
    const fit = {
      proposeDimensions: () => ({ cols: proposed, rows: 24 }),
      fit: () => modes.push(term.options.windowsMode),
    }
    return { term, fit, modes }
  }
  const run = (s: ReturnType<typeof setup>, running: boolean) =>
    fitTerminal(s.term as never, s.fit as never, running)

  it('clips instead of re-wrapping when a running program narrows', () => {
    const s = setup(80, 60)
    run(s, true)
    expect(s.modes).toEqual([true])
    expect(s.term.options.windowsMode).toBe(false)
  })

  it('re-wraps at a shell prompt, when widening, and on the alternate screen', () => {
    for (const [s, running] of [[setup(80, 60), false], [setup(60, 80), true], [setup(80, 60, 'alternate'), true]] as const) {
      run(s, running)
      expect(s.modes).toEqual([undefined])
    }
  })

  it('clips negotiated resizes while a program owns the main screen', () => {
    const modes: Array<boolean | undefined> = []
    const term = {
      cols: 120,
      rows: 40,
      buffer: { active: { type: 'normal' } },
      options: {} as { windowsMode?: boolean },
      resize: () => modes.push(term.options.windowsMode),
    }
    applyTerminalSize(term as never, 60, 20, true)
    expect(modes).toEqual([true])
    expect(term.options.windowsMode).toBe(false)
  })
})
