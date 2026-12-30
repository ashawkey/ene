import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { chunkBytes, inTerminal, keySequence, lineEditSequence, osc52Text, TerminalSocket } from './terminalSocket'

class FakeSocket {
  static instances: FakeSocket[] = []
  static OPEN = 1
  readyState = 0
  binaryType = ''
  sent: unknown[] = []
  onopen?: () => void
  onmessage?: (event: { data: unknown }) => void
  onclose?: (event: { code: number }) => void
  constructor(public url: string) {
    FakeSocket.instances.push(this)
  }
  send(data: unknown) {
    this.sent.push(data)
  }
  close() {
    this.readyState = 3
  }
  open() {
    this.readyState = 1
    this.onopen?.()
  }
}

beforeEach(() => {
  FakeSocket.instances = []
  vi.useFakeTimers()
  vi.stubGlobal('WebSocket', FakeSocket)
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function connect() {
  const events = {
    data: [] as Uint8Array[],
    exits: [] as Array<number | null>,
    statuses: [] as string[],
    foreground: [] as boolean[],
    sizes: [] as Array<[number, number]>,
    resets: 0,
    replayed: 0,
  }
  const socket = new TerminalSocket({
    url: 'ws://hub/t',
    onData: (data) => events.data.push(data),
    onReconnect: () => { events.resets += 1 },
    onExit: (code) => events.exits.push(code),
    onForeground: (busy) => events.foreground.push(busy),
    onSize: (cols, rows) => events.sizes.push([cols, rows]),
    onReplayed: () => { events.replayed += 1 },
    onStatus: (status) => events.statuses.push(status),
  })
  return { socket, events, ws: () => FakeSocket.instances.at(-1)! }
}

describe('terminal socket', () => {
  it('relays binary output, input, and the latest size', () => {
    const { socket, events, ws } = connect()
    socket.resize(100, 30)
    ws().open()
    expect(ws().binaryType).toBe('arraybuffer')
    expect(ws().sent).toEqual([JSON.stringify({ type: 'resize', cols: 100, rows: 30 })])
    ws().onmessage?.({ data: new Uint8Array([104, 105]).buffer })
    expect(Array.from(events.data[0])).toEqual([104, 105])
    socket.input('ls\r')
    expect(Array.from(ws().sent.at(-1) as Uint8Array)).toEqual([108, 115, 13])
    expect(events.statuses).toEqual(['connecting', 'open'])
  })

  it('reconnects after a drop and resets the view before the replay', () => {
    const { events, ws } = connect()
    ws().open()
    ws().onclose?.({ code: 1006 })
    expect(events.statuses.at(-1)).toBe('reconnecting')
    vi.advanceTimersByTime(1000)
    expect(FakeSocket.instances).toHaveLength(2)
    ws().open()
    expect(events.resets).toBe(1)
  })

  it('stops after the shell exits or the terminal is gone', () => {
    const { events, ws } = connect()
    ws().open()
    ws().onmessage?.({ data: JSON.stringify({ type: 'exit', code: 2 }) })
    ws().onclose?.({ code: 1000 })
    vi.advanceTimersByTime(20_000)
    expect(events.exits).toEqual([2])
    expect(FakeSocket.instances).toHaveLength(1)
    expect(events.statuses.at(-1)).toBe('closed')

    const second = connect()
    second.ws().onclose?.({ code: 4404 })
    vi.advanceTimersByTime(20_000)
    expect(FakeSocket.instances).toHaveLength(2)
  })

  it('reports the end of each replay', () => {
    const { events, ws } = connect()
    ws().open()
    ws().onmessage?.({ data: JSON.stringify({ type: 'replayed' }) })
    expect(events.replayed).toBe(1)
  })

  it.each(['\x1b]777;selection;set;', '\x1b]52;c;'])('drops a %s report split across replay and live data', (prefix) => {
    const { events, ws } = connect()
    ws().open()
    const write = (text: string) => {
      const data = Uint8Array.from(text, (c) => c.charCodeAt(0)).buffer
      ws().onmessage?.({ data })
    }
    const live = `${prefix}Yg==\x07`
    write(`before${prefix}Y`)
    ws().onmessage?.({ data: JSON.stringify({ type: 'replayed' }) })
    write('Q==')
    write(`\x07after${live}`)
    expect(events.data.map((data) => new TextDecoder().decode(data))).toEqual(['before', `after${live}`])
    expect(events.replayed).toBe(1)
  })

  it.each([['\x1b]52;c;YQ==\x07', ''], ['\x1b]777;selection;set;YQ==\x07', ''], ['\x1b[2J', '\x1b[2J']])('handles a split right after ESC in %j', (sequence, expected) => {
    const { events, ws } = connect()
    ws().open()
    const write = (s: string) => ws().onmessage?.({ data: Uint8Array.from(s, c => c.charCodeAt(0)).buffer })
    write('before\x1b')
    ws().onmessage?.({ data: JSON.stringify({ type: 'replayed' }) })
    write(sequence[1])
    write(sequence.slice(2) + 'after')
    expect(events.data.map(data => new TextDecoder().decode(data)).join('')).toBe(`before${expected}after`)
  })

  it('reports which program owns the terminal', () => {
    const { events, ws } = connect()
    ws().open()
    ws().onmessage?.({ data: JSON.stringify({ type: 'foreground', busy: true }) })
    ws().onmessage?.({ data: JSON.stringify({ type: 'foreground', busy: false }) })
    expect(events.foreground).toEqual([true, false])
  })

  it('relays negotiated size frames and suppresses resize on reconnect while hidden', () => {
    const { socket, events, ws } = connect()
    socket.resize(120, 40)
    ws().open()
    ws().onmessage?.({ data: JSON.stringify({ type: 'size', cols: 70, rows: 20 }) })
    expect(events.sizes).toEqual([[70, 20]])

    socket.hide()
    expect(ws().sent.at(-1)).toBe(JSON.stringify({ type: 'hidden' }))

    ws().onclose?.({ code: 1006 })
    vi.advanceTimersByTime(1000)
    ws().open()
    expect(ws().sent).toEqual([])
  })

  it('splits large pastes into frames the hub accepts', () => {
    const chunks = chunkBytes(new Uint8Array(70_000))
    expect(chunks.map((chunk) => chunk.length)).toEqual([32768, 32768, 4464])
  })

  it('recognizes events aimed at a terminal', () => {
    document.body.innerHTML = '<div class="xterm"><textarea></textarea></div><input />'
    expect(inTerminal(document.querySelector('textarea'))).toBe(true)
    expect(inTerminal(document.querySelector('input'))).toBe(false)
    expect(inTerminal(null)).toBe(false)
  })
})

describe('mac line editing', () => {
  const key = (key: string, extra: Partial<KeyboardEvent> = {}) =>
    ({ type: 'keydown', key, metaKey: true, ctrlKey: false, altKey: false, shiftKey: false, ...extra })

  it('maps command arrows and backspace to readline sequences', () => {
    expect(lineEditSequence(key('ArrowLeft'))).toBe('\x01')
    expect(lineEditSequence(key('ArrowRight'))).toBe('\x05')
    expect(lineEditSequence(key('Backspace'))).toBe('\x15')
  })

  it('leaves other keys to xterm and the browser', () => {
    expect(lineEditSequence(key('c'))).toBeNull()
    expect(lineEditSequence(key('ArrowLeft', { metaKey: false }))).toBeNull()
    expect(lineEditSequence(key('ArrowLeft', { shiftKey: true }))).toBeNull()
    expect(lineEditSequence(key('ArrowLeft', { type: 'keyup' }))).toBeNull()
  })
})

describe('keys xterm does not distinguish', () => {
  const key = (key: string, extra: Partial<KeyboardEvent> = {}) =>
    ({ type: 'keydown', key, metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, ...extra })

  it('sends Shift+Enter as a line feed and swallows its other events', () => {
    expect(keySequence(key('Enter', { shiftKey: true }))).toBe('\n')
    expect(keySequence(key('Enter', { shiftKey: true, type: 'keypress' }))).toBe('')
    expect(keySequence(key('Enter', { shiftKey: true, type: 'keyup' }))).toBe('')
  })

  it('leaves plain and other modified Enter to xterm', () => {
    expect(keySequence(key('Enter'))).toBeNull()
    expect(keySequence(key('Enter', { shiftKey: true, ctrlKey: true }))).toBeNull()
    expect(keySequence(key('Enter', { shiftKey: true, altKey: true }))).toBeNull()
    expect(keySequence(key('ArrowLeft', { metaKey: true }))).toBe('\x01')
  })
})

describe('OSC 52 clipboard', () => {
  const encode = (text: string) => btoa(String.fromCharCode(...new TextEncoder().encode(text)))

  it('decodes text to copy, including UTF-8', () => {
    expect(osc52Text(`c;${encode('hello')}`)).toBe('hello')
    expect(osc52Text(`;${encode('终端 ✓')}`)).toBe('终端 ✓')
    expect(osc52Text(`c;${encode('\ufeff猫\t\n')}`)).toBe('\ufeff猫\t\n')
  })

  it('never answers reads and ignores empty or malformed data', () => {
    expect(osc52Text('c;?')).toBeNull()
    expect(osc52Text('c;')).toBeNull()
    expect(osc52Text('c;not base64!')).toBeNull()
    expect(osc52Text(`c;${btoa('\xff\xfe')}`)).toBeNull()
    expect(osc52Text('nosemicolon')).toBeNull()
  })
})
