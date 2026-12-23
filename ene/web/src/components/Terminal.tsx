import { FitAddon } from '@xterm/addon-fit'
import { Unicode11Addon } from '@xterm/addon-unicode11'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { WebglAddon } from '@xterm/addon-webgl'
import { Terminal as XTerm, type ITheme } from '@xterm/xterm'
import '@xterm/xterm/css/xterm.css'
import { Plus, RotateCcw, SquareTerminal, X } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { closeTerminal, createTerminal, errorMessage, listTerminals, terminalSocketUrl } from '../lib/api'
import type { TerminalInfo } from '../lib/protocol'
import { store } from '../lib/storage'
import { inTerminal, keySequence, osc52Text, TerminalSocket, type TerminalLinkStatus } from '../lib/terminalSocket'
import { toast } from '../lib/toast'
import { Empty, IconButton, Spinner } from './ui'

const REFRESH_INTERVAL = 5000
// Resize the shell once, after a panel drag ends or a window resize settles:
// every size change makes the running program redraw, and each redraw over
// re-wrapped lines can leave a stray copy behind.
const RESIZE_DEBOUNCE = 120

const dragging = () => document.documentElement.classList.contains('resizing')

/**
 * Fit the terminal to its host. Narrowing normally re-wraps every line, which
 * a shell prompt redraws over correctly. A program that repaints its own
 * region (a prompt with a toolbar, a TUI) erases by its old row count instead,
 * so while one runs, narrowed lines are clipped rather than re-wrapped; the
 * clipped text returns when the terminal widens again.
 */
export function fitTerminal(term: XTerm, fit: FitAddon, programRunning: boolean) {
  const size = fit.proposeDimensions()
  if (!size || !(size.cols > 0) || !(size.rows > 0)) return
  const clip = programRunning && size.cols < term.cols && term.buffer.active.type === 'normal'
  // windowsMode is xterm's switch for resizing without reflow.
  if (clip) term.options.windowsMode = true
  try {
    fit.fit()
  } finally {
    if (clip) term.options.windowsMode = false
  }
}

const LIGHT: ITheme = {
  background: '#fbfcfe',
  foreground: '#1d2330',
  cursor: '#0a7aff',
  cursorAccent: '#fbfcfe',
  selectionBackground: 'rgba(10, 122, 255, 0.22)',
  black: '#1d2330', red: '#c62f32', green: '#1f8a4c', yellow: '#a86a00',
  blue: '#0a63d1', magenta: '#8e44c9', cyan: '#0f8790', white: '#c8ccd4',
  brightBlack: '#6b7280', brightRed: '#e5383b', brightGreen: '#25a35a', brightYellow: '#c98a00',
  brightBlue: '#2f86ff', brightMagenta: '#a55ee0', brightCyan: '#16a3ad', brightWhite: '#f3f4f6',
}

const DARK: ITheme = {
  background: '#11141b',
  foreground: '#dfe3ec',
  cursor: '#5aa2ff',
  cursorAccent: '#11141b',
  selectionBackground: 'rgba(90, 162, 255, 0.3)',
  black: '#1b1f29', red: '#f0686a', green: '#4cc583', yellow: '#e5b45a',
  blue: '#5aa2ff', magenta: '#c08cf5', cyan: '#4ec6cf', white: '#c9ceda',
  brightBlack: '#6b7385', brightRed: '#ff8587', brightGreen: '#6fd99c', brightYellow: '#f2c874',
  brightBlue: '#7db6ff', brightMagenta: '#d2a8ff', brightCyan: '#72d8e0', brightWhite: '#ffffff',
}

const FLAT: ITheme = { ...LIGHT, background: '#ffffff', cursorAccent: '#ffffff' }

const PHOSPHOR: ITheme = {
  background: '#0a0c0a',
  foreground: '#cfd8cc',
  cursor: '#5af78e',
  cursorAccent: '#0a0c0a',
  selectionBackground: 'rgba(90, 247, 142, 0.25)',
  black: '#1a1f1a', red: '#ff5f56', green: '#5af78e', yellow: '#f3f99d',
  blue: '#57c7ff', magenta: '#ff6ac1', cyan: '#9aedfe', white: '#cfd8cc',
  brightBlack: '#5d6a5a', brightRed: '#ff7b72', brightGreen: '#7dffa8', brightYellow: '#ffffa5',
  brightBlue: '#80d6ff', brightMagenta: '#ff92d0', brightCyan: '#b8f4ff', brightWhite: '#f1f5ef',
}

const PAPER: ITheme = {
  background: '#fafbf7',
  foreground: '#18211a',
  cursor: '#0c803e',
  cursorAccent: '#fafbf7',
  selectionBackground: 'rgba(12, 128, 62, 0.2)',
  black: '#18211a', red: '#c4322b', green: '#0c803e', yellow: '#8f5a00',
  blue: '#1f62b8', magenta: '#8545c2', cyan: '#0a7486', white: '#b9c2b6',
  brightBlack: '#69766a', brightRed: '#de4a40', brightGreen: '#17994f', brightYellow: '#b07400',
  brightBlue: '#2f7ad6', brightMagenta: '#9d5fd6', brightCyan: '#13909f', brightWhite: '#eef1e9',
}

const terminalTheme = () => {
  const root = document.documentElement
  const dark = getComputedStyle(root).colorScheme.includes('dark')
  if (root.dataset.style === 'flat') return FLAT
  if (root.dataset.style === 'terminal') return dark ? PHOSPHOR : PAPER
  return dark ? DARK : LIGHT
}

/** Re-run *apply* when the page theme (explicit choice or system) changes. */
function watchTheme(apply: () => void) {
  const observer = new MutationObserver(apply)
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-style'] })
  const media = window.matchMedia?.('(prefers-color-scheme: dark)')
  media?.addEventListener?.('change', apply)
  return () => {
    observer.disconnect()
    media?.removeEventListener?.('change', apply)
  }
}

const binaryString = (data: string) => Uint8Array.from(data, (char) => char.charCodeAt(0) & 0xff)

/**
 * One terminal, mounted for as long as its tab exists. Inactive views stay
 * connected but hidden, so switching tabs only shows them: no new socket, no
 * scrollback replay, and xterm pauses rendering while they are hidden.
 */
function TerminalView({
  sessionId,
  terminal,
  active,
  onExit,
}: {
  sessionId: string
  terminal: TerminalInfo
  active: boolean
  onExit: () => void
}) {
  const host = useRef<HTMLDivElement>(null)
  // Set while mounted: refit to the (possibly changed) panel size and focus.
  const show = useRef<(() => void) | null>(null)
  const activeRef = useRef(active)
  activeRef.current = active
  const [status, setStatus] = useState<TerminalLinkStatus>('connecting')
  const [exitCode, setExitCode] = useState<number | null | undefined>(terminal.alive ? undefined : terminal.exit_code)
  const exitRef = useRef(onExit)
  exitRef.current = onExit

  useEffect(() => {
    const element = host.current
    if (!element) return
    const term = new XTerm({
      // The Unicode 11 width table is a proposed API.
      allowProposedApi: true,
      convertEol: false,
      cursorBlink: true,
      fontFamily: getComputedStyle(document.documentElement).getPropertyValue('--mono').trim() || 'monospace',
      fontSize: 12.5,
      lineHeight: 1.15,
      scrollback: 5000,
      theme: terminalTheme(),
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    // Emoji and other wide characters take the widths current programs
    // assume; the default Unicode 6 table misplaces the cursor after them.
    term.loadAddon(new Unicode11Addon())
    term.unicode.activeVersion = '11'
    term.loadAddon(new WebLinksAddon())
    term.open(element)
    // GPU rendering keeps typing and output responsive; xterm falls back to
    // its DOM renderer when WebGL is unavailable or its context is lost.
    try {
      const webgl = new WebglAddon()
      webgl.onContextLoss(() => webgl.dispose())
      term.loadAddon(webgl)
    } catch {
      // keep the DOM renderer
    }
    let programRunning = false
    // While a connection's scrollback replays, xterm re-answers the terminal
    // queries in it (cursor position, device attributes) and re-runs its
    // clipboard writes. Those answers would reach the shell as typed input,
    // so input is dropped until the replay is parsed. A counter keeps a late
    // callback from an earlier connection from ending a newer replay.
    let replaying = true
    let connection = 0
    const socket = new TerminalSocket({
      url: terminalSocketUrl(sessionId, terminal.id),
      onData: (data) => term.write(data),
      onReconnect: () => {
        connection += 1
        replaying = true
        term.reset()
      },
      onReplayed: () => {
        const current = connection
        term.write('', () => {
          if (current === connection) replaying = false
        })
      },
      onExit: (code) => {
        setExitCode(code)
        term.write(`\r\n\x1b[2m[process exited${code === null ? '' : ` with code ${code}`}]\x1b[0m\r\n`)
        exitRef.current()
      },
      onForeground: (busy) => {
        programRunning = busy
      },
      onStatus: setStatus,
    })
    let timer = 0
    const scheduleRefit = () => {
      window.clearTimeout(timer)
      timer = window.setTimeout(refit, RESIZE_DEBOUNCE)
    }
    const refit = () => {
      if (!element.offsetParent) return // hidden: keep the last size
      if (dragging()) {
        scheduleRefit()
        return
      }
      try {
        fitTerminal(term, fit, programRunning)
      } catch {
        return
      }
      socket.resize(term.cols, term.rows)
    }
    const observer = new ResizeObserver(scheduleRefit)
    observer.observe(element)
    refit()
    // Glyph metrics can change once the monospace font finishes loading.
    document.fonts?.ready.then(scheduleRefit).catch(() => {})
    term.attachCustomKeyEventHandler((event) => {
      const sequence = keySequence(event)
      if (sequence === null) return true
      event.preventDefault()
      if (sequence && !replaying) socket.input(sequence)
      return false
    })
    const data = term.onData((input) => {
      if (!replaying) socket.input(input)
    })
    const binary = term.onBinary((input) => {
      if (!replaying) socket.input(binaryString(input))
    })
    // OSC 52: programs (tmux, editors) copy to the browser clipboard. Reads
    // are swallowed unanswered. Browsers may refuse writes without focus.
    const clipboard = term.parser.registerOscHandler(52, (payload) => {
      const text = osc52Text(payload)
      if (text !== null && !replaying) navigator.clipboard?.writeText(text).catch(() => {})
      return true
    })
    const stopTheme = watchTheme(() => {
      term.options.theme = terminalTheme()
    })
    show.current = () => {
      refit()
      term.focus()
    }
    if (activeRef.current) term.focus()
    return () => {
      show.current = null
      window.clearTimeout(timer)
      observer.disconnect()
      stopTheme()
      data.dispose()
      binary.dispose()
      clipboard.dispose()
      socket.dispose()
      term.dispose()
    }
  }, [sessionId, terminal.id])

  useEffect(() => {
    if (active) show.current?.()
  }, [active])

  return (
    <div className="term-view" hidden={!active} role="tabpanel" aria-label={terminal.title}>
      <div className="term-host" ref={host} />
      {status === 'reconnecting' && exitCode === undefined ? (
        <div className="term-status"><Spinner size={12} /> Reconnecting…</div>
      ) : null}
    </div>
  )
}

export function TerminalPanel({
  sessionId,
  connected,
  openAt = null,
  onOpened,
}: {
  sessionId: string
  connected: boolean
  /** A workspace folder ('' for the root) to open a new terminal in, once per id. */
  openAt?: { path: string; id: number } | null
  onOpened?: () => void
}) {
  const activeKey = `ene.terminal.${sessionId}`
  const [terminals, setTerminals] = useState<TerminalInfo[] | null>(null)
  const [supported, setSupported] = useState(true)
  const [activeId, setActiveState] = useState<string | null>(() => store.get(activeKey))
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState('')

  const setActive = useCallback((id: string | null) => {
    setActiveState(id)
    store.set(activeKey, id)
  }, [activeKey])

  const refresh = useCallback(() => {
    listTerminals(sessionId).then(
      (listing) => {
        setSupported(listing.supported)
        setTerminals(listing.terminals)
        setError('')
      },
      (exc) => setError(errorMessage(exc, 'Could not list terminals.')),
    )
  }, [sessionId])

  useEffect(() => {
    // Browsers keep Ctrl+W (delete a word in a shell) and Ctrl+T/N for
    // themselves; ask before closing the page from inside a terminal.
    const guard = (event: BeforeUnloadEvent) => {
      if (!inTerminal(document.activeElement)) return
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [])

  useEffect(() => {
    refresh()
    // Other tabs may open or close terminals; keep the list roughly current.
    const timer = window.setInterval(refresh, REFRESH_INTERVAL)
    return () => window.clearInterval(timer)
  }, [refresh])

  const create = (path?: string) => {
    if (creating) return
    setCreating(true)
    createTerminal(sessionId, { cols: 80, rows: 24 }, path)
      .then((terminal) => {
        setTerminals((current) => [...(current ?? []), terminal])
        setActive(terminal.id)
      })
      .catch((exc) => toast(errorMessage(exc, 'Could not open a terminal.')))
      .finally(() => setCreating(false))
  }

  const latestCreate = useRef(create)
  latestCreate.current = create
  const handled = useRef<number | null>(null)
  useEffect(() => {
    if (openAt === null || handled.current === openAt.id) return
    handled.current = openAt.id
    onOpened?.()
    latestCreate.current(openAt.path)
  }, [openAt, onOpened])

  const close = (terminal: TerminalInfo) => {
    const list = terminals ?? []
    const index = list.findIndex((item) => item.id === terminal.id)
    const rest = list.filter((item) => item.id !== terminal.id)
    setTerminals(rest)
    if (activeId === terminal.id) setActive(rest[Math.min(index, rest.length - 1)]?.id ?? null)
    closeTerminal(sessionId, terminal.id)
      .catch((exc) => toast(errorMessage(exc, 'Could not close the terminal.')))
      .finally(refresh)
  }

  if (!supported) {
    return <Empty icon={SquareTerminal}>Terminals are not supported on this hub's platform.</Empty>
  }
  const list = terminals ?? []
  const active = list.find((item) => item.id === activeId) ?? list.at(-1) ?? null
  return (
    <div className="terminals">
      <div className="term-tabs" role="tablist" aria-label="Terminals">
        {list.map((terminal) => (
          <div
            key={terminal.id}
            className={`term-tab ${terminal.id === active?.id ? 'active' : ''} ${terminal.alive ? '' : 'exited'}`}
          >
            <button
              type="button"
              role="tab"
              aria-selected={terminal.id === active?.id}
              onClick={() => setActive(terminal.id)}
              data-tip={terminal.alive ? terminal.shell : `Exited${terminal.exit_code === null ? '' : ` with code ${terminal.exit_code}`}`}
            >
              {terminal.title}
            </button>
            <IconButton icon={X} size="sm" label={`Close ${terminal.title}`} onClick={() => close(terminal)} />
          </div>
        ))}
        <IconButton icon={Plus} size="sm" label="New terminal" busy={creating} disabled={!connected} onClick={() => create()} />
      </div>
      {error ? <div className="panel-error">{error}</div> : null}
      {terminals === null && !error ? (
        <div className="empty"><Spinner /></div>
      ) : active ? (
        <>
          {list.map((terminal) => (
            <TerminalView
              key={terminal.id}
              sessionId={sessionId}
              terminal={terminal}
              active={terminal.id === active.id}
              onExit={refresh}
            />
          ))}
          {active.alive ? null : (
            <div className="term-exited">
              <span className="muted small">
                Exited{active.exit_code === null ? '' : ` with code ${active.exit_code}`}
              </span>
              <button type="button" className="btn" disabled={!connected || creating} onClick={() => { close(active); create() }}>
                <RotateCcw size={13} /> Restart
              </button>
            </div>
          )}
        </>
      ) : (
        <div className="empty">
          <SquareTerminal size={28} strokeWidth={1.4} />
          <div>A shell in the session workspace.</div>
          <button type="button" className="btn" disabled={!connected || creating} onClick={() => create()}>
            <Plus size={13} /> New terminal
          </button>
        </div>
      )}
    </div>
  )
}
