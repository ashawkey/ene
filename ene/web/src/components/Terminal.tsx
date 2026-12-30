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
import { attachTerminalSelection } from '../lib/terminalSelection'
import { inTerminal, keySequence, osc52Text, TerminalSocket, type TerminalLinkStatus } from '../lib/terminalSocket'
import { toast } from '../lib/toast'
import { ContextMenu, useContextMenu } from './ContextMenu'
import { Empty, IconButton, Spinner } from './ui'

const REFRESH_INTERVAL = 5000
// Resize the shell once, after a panel drag ends or a window resize settles:
// every size change makes the running program redraw, and each redraw over
// re-wrapped lines can leave a stray copy behind.
const RESIZE_DEBOUNCE = 120

const dragging = () => document.documentElement.classList.contains('resizing')

/**
 * Resize xterm to *cols* × *rows*, clipping instead of re-wrapping narrowed
 * lines while a program other than the shell owns the main screen.
 */
export function applyTerminalSize(term: XTerm, cols: number, rows: number, programRunning: boolean) {
  if (!(cols > 0) || !(rows > 0)) return
  if (term.cols === cols && term.rows === rows) return
  const clip = programRunning && cols < term.cols && term.buffer.active.type === 'normal'
  // windowsMode is xterm's switch for resizing without reflow.
  if (clip) term.options.windowsMode = true
  try {
    term.resize(cols, rows)
  } finally {
    if (clip) term.options.windowsMode = false
  }
}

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
const FLAT_DARK: ITheme = { ...DARK, background: '#17191e', cursorAccent: '#17191e' }

const terminalTheme = () => {
  const root = document.documentElement
  const dark = getComputedStyle(root).colorScheme.includes('dark')
  if (root.dataset.style === 'flat') return dark ? FLAT_DARK : FLAT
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
  const selectionRef = useRef<ReturnType<typeof attachTerminalSelection> | null>(null)
  const { menu, open: openMenu, close: closeMenu } = useContextMenu()
  // Set while mounted: refit to the (possibly changed) panel size and focus,
  // or release this viewer's size constraint when hidden.
  const show = useRef<(() => void) | null>(null)
  const hide = useRef<(() => void) | null>(null)
  const activeRef = useRef(active)
  activeRef.current = active
  const aliveRef = useRef(terminal.alive)
  aliveRef.current = terminal.alive
  const [status, setStatus] = useState<TerminalLinkStatus>('connecting')
  const [exitCode, setExitCode] = useState<number | null | undefined>(terminal.alive ? undefined : terminal.exit_code)
  const [syncedSize, setSyncedSize] = useState<{ cols: number; rows: number } | null>(null)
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
    let disposed = false
    let negotiated: { cols: number; rows: number } | null = null
    let proposed: { cols: number; rows: number } | null = null
    const updateSyncedHint = () => {
      if (negotiated && proposed && (negotiated.cols < proposed.cols || negotiated.rows < proposed.rows)) {
        setSyncedSize({ cols: negotiated.cols, rows: negotiated.rows })
      } else {
        setSyncedSize(null)
      }
    }
    // While a connection's scrollback replays, xterm re-answers the terminal
    // queries in it (cursor position, device attributes) and re-runs its
    // clipboard writes. Those answers would reach the shell as typed input,
    // so input is dropped until the replay is parsed. A counter keeps a late
    // callback from an earlier connection from ending a newer replay.
    let replaying = true
    let connection = 0
    let online = false
    const selection = attachTerminalSelection(
      term,
      () => online && !replaying && aliveRef.current && !disposed,
      () => activeRef.current && element.isConnected && document.visibilityState !== 'hidden',
      closeMenu,
    )
    selectionRef.current = selection
    const socket = new TerminalSocket({
      url: terminalSocketUrl(sessionId, terminal.id),
      onData: (data) => term.write(data),
      onReconnect: () => {
        connection += 1
        replaying = true
        term.reset()
        // Discard any selection markers still queued from the old connection.
        term.write('', () => selection.reset())
      },
      onReplayed: () => {
        const current = connection
        term.write('', () => {
          if (current === connection) replaying = false
        })
      },
      onExit: (code) => {
        online = false
        selection.reset()
        setExitCode(code)
        term.write(`\r\n\x1b[2m[process exited${code === null ? '' : ` with code ${code}`}]\x1b[0m\r\n`)
        exitRef.current()
      },
      onForeground: (busy) => {
        programRunning = busy
      },
      onSize: (cols, rows) => {
        negotiated = { cols, rows }
        try {
          applyTerminalSize(term, cols, rows, programRunning)
        } catch {
          // ignore resize errors on a disposing terminal
        }
        updateSyncedHint()
      },
      onStatus: (nextStatus) => {
        setStatus(nextStatus)
        online = nextStatus === 'open'
        if (!online) {
          selection.reset()
          setSyncedSize(null)
        }
      },
    })
    let timer = 0
    const scheduleRefit = () => {
      if (disposed) return
      window.clearTimeout(timer)
      timer = window.setTimeout(refit, RESIZE_DEBOUNCE)
    }
    const refit = () => {
      if (disposed) return
      if (!activeRef.current || document.visibilityState === 'hidden' || !element.offsetParent) {
        socket.hide()
        return
      }
      if (dragging()) {
        scheduleRefit()
        return
      }
      let size: { cols: number; rows: number } | undefined
      try {
        size = fit.proposeDimensions()
      } catch {
        return
      }
      if (!size || !(size.cols > 0) || !(size.rows > 0)) return
      proposed = { cols: size.cols, rows: size.rows }
      socket.resize(size.cols, size.rows)
      // Align locally without expanding past a smaller peer's negotiated size;
      // the hub's authoritative `size` frame expands us (and updates the
      // shared-size badge) once it confirms the new negotiated size.
      try {
        if (negotiated === null) {
          fitTerminal(term, fit, programRunning)
        } else {
          const cols = Math.min(size.cols, negotiated.cols)
          const rows = Math.min(size.rows, negotiated.rows)
          if (cols < term.cols || rows < term.rows) {
            applyTerminalSize(term, cols, rows, programRunning)
          }
          if (negotiated.cols >= size.cols && negotiated.rows >= size.rows) {
            setSyncedSize(null)
          }
        }
      } catch {
        return
      }
    }
    const observer = new ResizeObserver(scheduleRefit)
    observer.observe(element)
    refit()
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        selection.hide()
        socket.hide()
      } else if (activeRef.current) {
        refit()
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    // Glyph metrics can change once the monospace font finishes loading.
    document.fonts?.ready.then(scheduleRefit).catch(() => {})
    term.attachCustomKeyEventHandler((event) => {
      if (selection.handleKey(event)) return false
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
      if (text !== null && !replaying && !selection.copyRequest(text)) {
        navigator.clipboard?.writeText(text).catch(() => {})
      }
      return true
    })
    const stopTheme = watchTheme(() => {
      term.options.theme = terminalTheme()
    })
    show.current = () => {
      refit()
      term.focus()
    }
    hide.current = () => {
      selection.hide()
      socket.hide()
    }
    if (activeRef.current) term.focus()
    return () => {
      disposed = true
      show.current = null
      hide.current = null
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibility)
      observer.disconnect()
      stopTheme()
      data.dispose()
      binary.dispose()
      clipboard.dispose()
      selectionRef.current = null
      selection.dispose()
      socket.dispose()
      term.dispose()
    }
  }, [sessionId, terminal.id, closeMenu])

  useEffect(() => {
    if (active) show.current?.()
    else hide.current?.()
  }, [active])

  return (
    <div className="term-view" hidden={!active} role="tabpanel" aria-label={terminal.title}>
      <div
        className="term-host"
        ref={host}
        onMouseDownCapture={(event) => selectionRef.current?.mouseDown(event)}
        onContextMenuCapture={(event) => selectionRef.current?.contextMenu(event, openMenu)}
      />
      {active && menu ? <ContextMenu menu={menu} onClose={closeMenu} /> : null}
      {syncedSize && exitCode === undefined ? (
        <div
          className="term-size-hint"
          data-tip="Matched to a smaller browser viewing this terminal"
        >
          {syncedSize.cols}×{syncedSize.rows} · shared
        </div>
      ) : null}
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
    // Other tabs may open or close terminals; keep the list roughly current
    // while this browser tab is visible.
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') refresh()
    }, REFRESH_INTERVAL)
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refresh()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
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
