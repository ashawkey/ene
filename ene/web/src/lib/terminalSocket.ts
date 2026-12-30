import { backoffDelay } from './socket'

export type TerminalLinkStatus = 'connecting' | 'open' | 'reconnecting' | 'closed'

export type TerminalSocketOptions = {
  url: string
  /** Raw shell output; each connection starts with the scrollback replay. */
  onData: (data: Uint8Array) => void
  /** Called before a reconnect replays the scrollback, so the view can reset. */
  onReconnect: () => void
  onExit: (code: number | null) => void
  /** Whether a program other than the shell currently owns the terminal. */
  onForeground?: (busy: boolean) => void
  /** The hub's negotiated PTY size (smallest across visible viewers). */
  onSize?: (cols: number, rows: number) => void
  /** The scrollback replay of this connection has been sent in full. */
  onReplayed?: () => void
  onStatus: (status: TerminalLinkStatus) => void
}

const endsOsc = (byte: number) => byte === 7 || byte === 0x18 || byte === 0x1a || byte === 0x1b

function partialReport(data: Uint8Array): number {
  const start = data.lastIndexOf(0x1b)
  if (start < 0 || data[start + 1] !== 0x5d || data.subarray(start + 2).some(endsOsc)) return -1
  const prefix = new TextDecoder().decode(data.subarray(start, start + 16))
  return ['\x1b]777;selection;', '\x1b]52;'].some((tag) => prefix.startsWith(tag) || tag.startsWith(prefix)) ? start : -1
}
const PING_INTERVAL = 15_000
// Large pastes go out in pieces the hub accepts (it drops frames over 64 KiB).
export const INPUT_CHUNK = 32 * 1024
// Closed for good: page origin refused (4400), login gone (4403), or the
// terminal no longer exists (4404).
const FATAL = new Set([4400, 4403, 4404])

export function chunkBytes(data: Uint8Array, size = INPUT_CHUNK): Uint8Array[] {
  const chunks: Uint8Array[] = []
  for (let start = 0; start < data.length; start += size) chunks.push(data.subarray(start, start + size))
  return chunks
}

/**
 * The binary relay to one hub terminal. Reconnects with backoff; every
 * connection starts with the hub replaying the terminal's scrollback.
 */
export class TerminalSocket {
  private ws: WebSocket | null = null
  private attempt = 0
  private everOpen = false
  private disposed = false
  private exited = false
  private retry?: number
  private ping?: number
  private size: { cols: number; rows: number } | null = null
  private encoder = new TextEncoder()

  constructor(private options: TerminalSocketOptions) {
    this.connect()
  }

  private connect = () => {
    if (this.disposed || this.exited) return
    this.options.onStatus(this.everOpen ? 'reconnecting' : 'connecting')
    let ws: WebSocket
    try {
      ws = new WebSocket(this.options.url)
    } catch {
      this.scheduleRetry()
      return
    }
    ws.binaryType = 'arraybuffer'
    this.ws = ws
    ws.onopen = () => {
      if (this.ws !== ws) return
      if (this.everOpen) this.options.onReconnect()
      this.everOpen = true
      this.attempt = 0
      this.options.onStatus('open')
      if (this.size) this.sendJson({ type: 'resize', ...this.size })
      this.ping = window.setInterval(() => this.sendJson({ type: 'ping' }), PING_INTERVAL)
    }
    // The hub sends one binary snapshot. Drop an unfinished OSC report and
    // its continuation rather than letting xterm dispatch it as a live copy.
    let replay = true
    let discardTail = false
    let trailingEscape = false
    ws.onmessage = (event) => {
      if (this.ws !== ws) return
      if (event.data instanceof ArrayBuffer) {
        let data = new Uint8Array(event.data)
        if (replay) {
          // A snapshot can cut between ESC and ]. Do not hand xterm an
          // incomplete OSC introducer that would finish outside replay.
          trailingEscape = data.at(-1) === 0x1b
          if (trailingEscape) data = data.subarray(0, -1)
          const start = partialReport(data)
          if (start >= 0) {
            data = data.subarray(0, start)
            discardTail = !trailingEscape
          }
        } else if (trailingEscape && data.length) {
          trailingEscape = false
          if (data[0] === 0x5d) discardTail = true
          else this.options.onData(new Uint8Array([0x1b]))
        }
        if (!replay && discardTail) {
          const end = data.findIndex(endsOsc)
          if (end < 0) return
          discardTail = false
          // An ESC can also introduce the next live control sequence.
          data = data.subarray(data[end] === 0x1b ? end : end + 1)
        }
        if (data.length) this.options.onData(data)
        return
      }
      let message: { type?: string; code?: number | null; busy?: boolean; cols?: number; rows?: number }
      try {
        message = JSON.parse(String(event.data))
      } catch {
        return
      }
      if (message?.type === 'replayed') {
        replay = false
        this.options.onReplayed?.()
      } else if (message?.type === 'foreground') {
        this.options.onForeground?.(message.busy === true)
      } else if (
        message?.type === 'size'
        && typeof message.cols === 'number'
        && typeof message.rows === 'number'
        && message.cols > 0
        && message.rows > 0
      ) {
        this.options.onSize?.(message.cols, message.rows)
      } else if (message?.type === 'exit') {
        this.exited = true
        this.options.onExit(typeof message.code === 'number' ? message.code : null)
      }
    }
    ws.onclose = (event) => {
      if (this.ws !== ws) return
      this.ws = null
      window.clearInterval(this.ping)
      if (this.exited || FATAL.has(event.code)) {
        this.options.onStatus('closed')
        return
      }
      this.scheduleRetry()
    }
  }

  private scheduleRetry() {
    if (this.disposed) return
    this.options.onStatus('reconnecting')
    window.clearTimeout(this.retry)
    this.retry = window.setTimeout(this.connect, backoffDelay(this.attempt++))
  }

  private sendJson(message: unknown) {
    const ws = this.ws
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message))
  }

  /** Keyboard input or a paste; dropped while disconnected. */
  input(data: string | Uint8Array) {
    const ws = this.ws
    if (!ws || ws.readyState !== WebSocket.OPEN || this.exited) return
    const bytes = typeof data === 'string' ? this.encoder.encode(data) : data
    for (const chunk of chunkBytes(bytes)) ws.send(chunk)
  }

  resize(cols: number, rows: number) {
    if (this.size?.cols === cols && this.size?.rows === rows) return
    this.size = { cols, rows }
    this.sendJson({ type: 'resize', cols, rows })
  }

  /** Stop constraining the PTY size while this view is hidden. */
  hide() {
    if (this.size === null) return
    this.size = null
    this.sendJson({ type: 'hidden' })
  }

  dispose() {
    this.disposed = true
    window.clearTimeout(this.retry)
    window.clearInterval(this.ping)
    const ws = this.ws
    this.ws = null
    ws?.close()
  }
}

/** True for keyboard events aimed at a terminal, which must not trigger page shortcuts. */
export const inTerminal = (target: EventTarget | null) =>
  target instanceof Element && target.closest('.xterm') !== null

/**
 * Input for keys xterm.js does not distinguish: ⌘ line editing (below) and
 * Shift+Enter, which xterm.js sends as a plain Enter. Shift+Enter becomes a
 * line feed (Ctrl+J): a new line in Claude Code and Codex prompts, and the
 * same as Enter for a shell or most other programs.
 */
export function keySequence(event: Pick<KeyboardEvent, 'type' | 'key' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey'>) {
  if (isShiftEnter(event)) return event.type === 'keydown' ? '\n' : ''
  return lineEditSequence(event)
}

const isShiftEnter = (event: Pick<KeyboardEvent, 'key' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey'>) =>
  event.key === 'Enter' && event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey

/**
 * The text an OSC 52 sequence (`Pc;Pd`) asks to put on the clipboard, or null
 * for a read request, an empty payload, or malformed data. Reads are never answered: a program
 * in the terminal must not see what the browser has copied.
 */
export function osc52Text(data: string): string | null {
  const separator = data.indexOf(';')
  if (separator < 0) return null
  const payload = data.slice(separator + 1)
  if (payload === '?' || payload === '') return null
  try {
    const bytes = Uint8Array.from(atob(payload), (char) => char.charCodeAt(0))
    return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
  } catch {
    return null
  }
}

/**
 * Readline sequences for the ⌘ (Meta) line-editing shortcuts that macOS
 * editors honor but xterm.js passes over: ⌘← / ⌘→ jump to the line's start /
 * end and ⌘⌫ deletes to its start. Not gated on a platform check, which
 * browsers may spoof; elsewhere the OS usually claims these keys first. Null
 * leaves the key to xterm (and the browser, so ⌘C / ⌘V keep working).
 */
export function lineEditSequence(event: Pick<KeyboardEvent, 'type' | 'key' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey'>) {
  if (event.type !== 'keydown' || !event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return null
  switch (event.key) {
    case 'ArrowLeft': return '\x01'
    case 'ArrowRight': return '\x05'
    case 'Backspace': return '\x15'
    default: return null
  }
}
