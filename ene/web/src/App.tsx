import { PanelLeft } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { Login } from './components/Login'
import { NewSessionDialog } from './components/NewSession'
import { ResizeHandle } from './components/ResizeHandle'
import type { InspectorTab } from './components/Inspector'
import { isInspectorTab, rememberInspectorTab } from './components/Inspector'
import { SessionPane } from './components/SessionPane'
import { SettingsDialog } from './components/Settings'
import { Sidebar, starredId } from './components/Sidebar'
import { TooltipLayer } from './components/Tooltip'
import { IconButton, LinkBanner, Spinner, Toasts, useMedia } from './components/ui'
import type { ChimeKind, ChimePreset } from './lib/chime'
import { armChime, loadChimeSelection, loadSound, playChime, saveChimePreset, saveSound } from './lib/chime'
import { attachSession, detachSession, endSession, errorMessage, listSessions, logout, reorderSessions, resumeStarred, setCsrf, starSession, unstarSession } from './lib/api'
import { sessionTitle } from './lib/format'
import { hasShortcutModifier } from './lib/platform'
import type { SessionSummary, StarredSession } from './lib/protocol'
import { requestFilesFocus } from './lib/search'
import { sortByOrder } from './lib/sessionOrder'
import { useSocket } from './lib/socket'
import { store } from './lib/storage'
import type { StyleChoice, ThemeChoice } from './lib/theme'
import { applyAppearance, loadStyle, loadTheme } from './lib/theme'
import { inTerminal } from './lib/terminalSocket'
import { toast } from './lib/toast'

const narrow = () => window.matchMedia?.('(max-width: 1100px)').matches ?? false

function loadInspector(): InspectorTab | null {
  if (narrow()) return null
  const value = store.get('ene.inspector')
  return isInspectorTab(value) ? value : null
}

export default function App() {
  // null: unknown (connecting), false: needs login, true: signed in.
  const [auth, setAuth] = useState<boolean | null>(null)
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [starred, setStarred] = useState<StarredSession[]>([])
  // The hub's machine name, used to tell several hubs apart; falls back to
  // the address in the URL until the hub reports it.
  const [host, setHost] = useState(() => location.hostname || 'ene')
  const [activeId, setActiveId] = useState<string | null>(() => store.get('ene.active'))
  const [pendingFork, setPendingFork] = useState<{ source: string; child: string } | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [unread, setUnread] = useState<Set<string>>(new Set())
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [collapsed, setCollapsed] = useState(() => store.get('ene.sidebar') === 'rail')
  const isNarrow = useMedia('(max-width: 820px)')
  const rail = collapsed && !isNarrow
  const narrowRef = useRef(isNarrow)
  narrowRef.current = isNarrow
  const toggleRail = useCallback(() => {
    setCollapsed((value) => {
      store.set('ene.sidebar', value ? null : 'rail')
      return !value
    })
  }, [])
  const [inspector, setInspectorState] = useState<InspectorTab | null>(loadInspector)
  const [inspectorMaximized, setInspectorMaximized] = useState(false)
  const toggleInspectorWidth = useCallback(() => setInspectorMaximized((value) => !value), [])
  const [findOpen, setFindOpen] = useState(false)
  const [creating, setCreating] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [originRefused, setOriginRefused] = useState(false)
  const [theme, setTheme] = useState<ThemeChoice>(loadTheme)
  const [style, setStyle] = useState<StyleChoice>(loadStyle)
  const [sound, setSound] = useState(loadSound)
  const [chimes, setChimes] = useState(loadChimeSelection)
  const soundRef = useRef(sound)
  soundRef.current = sound
  const setSoundEnabled = useCallback((enabled: boolean) => {
    saveSound(enabled)
    setSound(enabled)
    // Turning it on doubles as a preview (and a user gesture to unlock audio).
    if (enabled) playChime()
  }, [])
  const setChimePreset = useCallback((kind: ChimeKind, preset: ChimePreset) => {
    saveChimePreset(kind, preset)
    setChimes((current) => (current[kind] === preset ? current : { ...current, [kind]: preset }))
  }, [])
  const onQuestion = useCallback(() => {
    if (soundRef.current) playChime('question')
  }, [])
  const searchRef = useRef<HTMLInputElement>(null)
  const previousStates = useRef(new Map<string, string>())
  const listSignature = useRef('')
  const starredSignature = useRef('')
  // An order sent to the hub but not yet confirmed; lists that predate it
  // must not snap the sidebar back.
  const pendingOrder = useRef<string[] | null>(null)
  // Local edits diverge from the last list the hub sent; forget it so the
  // hub's next list is always applied.
  const updateSessions = useCallback((update: SessionSummary[] | ((current: SessionSummary[]) => SessionSummary[])) => {
    listSignature.current = ''
    setSessions(update)
  }, [])
  const updateStarred = useCallback((update: StarredSession[] | ((current: StarredSession[]) => StarredSession[])) => {
    starredSignature.current = ''
    setStarred(update)
  }, [])
  const legacyForkSource = useRef<string | null>(null)
  const onLegacyFork = useCallback((source: string, local: boolean) => {
    if (local) legacyForkSource.current = source
    else if (legacyForkSource.current === source) legacyForkSource.current = null
  }, [])
  const activeRef = useRef(activeId)
  activeRef.current = activeId
  // If the active session disappears (e.g. closed by /clear) right before its
  // replacement's focus frame arrives, remember it so focus still switches.
  const fallbackFrom = useRef<string | null>(null)

  useEffect(() => applyAppearance(theme, style), [theme, style])
  useEffect(() => armChime(), [])

  const setInspector = useCallback((tab: InspectorTab | null) => {
    setInspectorState(tab)
    if (tab) rememberInspectorTab(tab)
    else setInspectorMaximized(false)
    if (!narrow()) store.set('ene.inspector', tab)
  }, [])

  const markRead = useCallback((id: string) => {
    setUnread((current) => {
      if (!current.has(id)) return current
      const next = new Set(current)
      next.delete(id)
      return next
    })
  }, [])

  const select = useCallback((id: string | null) => {
    fallbackFrom.current = null
    legacyForkSource.current = null
    setPendingFork(null)
    activeRef.current = id
    setActiveId(id)
    store.set('ene.active', id)
    setSidebarOpen(false)
    if (id) markRead(id)
  }, [markRead])

  // The session in view finished while the tab was hidden: it is read once
  // the tab is shown again.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible' && activeRef.current) markRead(activeRef.current)
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [markRead])

  const onForked = useCallback((source: string, child: string) => {
    if (activeRef.current === source) setPendingFork({ source, child })
  }, [])

  const control = useSocket({
    enabled: auth !== false,
    url: () => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws`,
    // 4400: the hub refused this page's origin, so signing in cannot help.
    fatalCodes: [4400, 4403],
    onFatal: (code) => (code === 4400 ? setOriginRefused(true) : setAuth(false)),
    onMessage: (message) => {
      if (message.type === 'focus') {
        if (message.reason === 'fork') {
          if (typeof message.id === 'string' && typeof message.source === 'string' && message.source === legacyForkSource.current) {
            legacyForkSource.current = null
            onForked(message.source, message.id)
          }
          return
        }
        // Clear replaces the source for everyone viewing it.
        if (
          typeof message.id === 'string'
          && typeof message.source === 'string'
          && (message.source === activeRef.current || message.source === fallbackFrom.current)
        ) {
          select(message.id)
        }
        return
      }
      if (message.type !== 'sessions') return
      if (typeof message.csrf === 'string') setCsrf(message.csrf)
      if (typeof message.host === 'string' && message.host) setHost(message.host)
      setAuth(true)
      const received = Array.isArray(message.sessions) ? (message.sessions as SessionSummary[]) : []
      const list = pendingOrder.current ? sortByOrder(received, pendingOrder.current) : received
      // A session that finishes while not in view gets an unread marker.
      const finished: string[] = []
      let chime = false
      for (const session of list) {
        const before = previousStates.current.get(session.id)
        if (before === 'working' && session.state !== 'working' &&
          (session.id !== activeRef.current || document.visibilityState === 'hidden')) {
          finished.push(session.id)
          // Web panes chime on the live question itself, not this summary.
          if (session.state !== 'input' || session.attached_by !== 'web') chime = true
        }
      }
      previousStates.current = new Map(list.map((session) => [session.id, session.state]))
      // One chime per update, however many sessions finished together.
      if (chime && soundRef.current) playChime()
      setUnread((current) => {
        const alive = new Set(list.map((session) => session.id))
        const next = new Set([...current, ...finished].filter((id) => alive.has(id)))
        return next.size === current.size && [...next].every((id) => current.has(id)) ? current : next
      })
      // The hub re-sends the list on every change to any session; an
      // identical list must not re-render every pane.
      const signature = JSON.stringify(list)
      if (signature !== listSignature.current) {
        listSignature.current = signature
        setSessions(list)
      }
      if (Array.isArray(message.starred)) {
        const nextStarred = message.starred as StarredSession[]
        const nextStarredSig = JSON.stringify(nextStarred)
        if (nextStarredSig !== starredSignature.current) {
          starredSignature.current = nextStarredSig
          setStarred(nextStarred)
        }
      }
    },
  })

  const attached = sessions.filter((session) => session.attached_by === 'web')

  // The HTTP response and control-channel list can arrive in either order.
  useEffect(() => {
    if (pendingFork && pendingFork.source === activeId && attached.some((s) => s.id === pendingFork.child)) {
      select(pendingFork.child)
    }
  }, [activeId, attached, pendingFork, select])

  // Keep the active pane valid as sessions come and go.
  useEffect(() => {
    if (auth !== true) return
    if (activeId && attached.some((session) => session.id === activeId)) return
    const fallback = attached[0]?.id ?? null
    if (fallback !== activeId) {
      if (activeId) fallbackFrom.current = activeId
      activeRef.current = fallback
      setActiveId(fallback)
      store.set('ene.active', fallback)
      if (fallback) markRead(fallback)
    }
  }, [attached, activeId, auth, markRead])

  const run = useCallback(async (id: string, action: () => Promise<void>) => {
    if (busyId) return
    setBusyId(id)
    try {
      await action()
    } catch (exc) {
      toast(errorMessage(exc))
    } finally {
      setBusyId(null)
    }
  }, [busyId])

  const markOwned = useCallback((session: SessionSummary) => {
    updateSessions((current) => current.some((item) => item.id === session.id)
      ? current.map((item) => (item.id === session.id ? { ...item, ...session } : item))
      : [...current, session])
  }, [updateSessions])

  const attach = useCallback((id: string) => run(id, async () => {
    const session = await attachSession(id)
    markOwned(session)
    select(id)
  }), [markOwned, run, select])

  const detach = useCallback((id: string) => run(id, async () => {
    await detachSession(id)
    updateSessions((current) => current.map((item) => (item.id === id ? { ...item, attached_by: '' } : item)))
    store.set(`ene.draft.${id}`, null)
  }), [run, updateSessions])

  const end = useCallback((id: string) => run(id, async () => {
    await endSession(id)
    updateSessions((current) => current.filter((item) => item.id !== id))
    store.set(`ene.draft.${id}`, null)
    toast('Session ended.', 'success', 2500)
  }), [run, updateSessions])

  const toggleStar = useCallback(async (session: SessionSummary) => {
    try {
      const result = session.starred
        ? await unstarSession({ runtime_id: session.id })
        : await starSession({ runtime_id: session.id })
      updateSessions(result.sessions)
      updateStarred(result.starred)
    } catch (exc) {
      toast(errorMessage(exc))
    }
  }, [updateSessions, updateStarred])

  const resumeStarredItem = useCallback((item: StarredSession) => run(starredId(item), async () => {
    const session = await resumeStarred(item.workspace, item.conversation_id)
    markOwned(session)
    updateStarred((current) => current.filter(
      (entry) => !(entry.workspace === item.workspace && entry.conversation_id === item.conversation_id),
    ))
    select(session.id)
  }), [markOwned, run, select, updateStarred])

  const unstarItem = useCallback(async (item: StarredSession) => {
    try {
      const result = await unstarSession({
        workspace: item.workspace,
        conversation_id: item.conversation_id,
      })
      updateSessions(result.sessions)
      updateStarred(result.starred)
      toast('Removed from starred.', 'success', 2500)
    } catch (exc) {
      toast(errorMessage(exc))
    }
  }, [updateSessions, updateStarred])

  const reorder = useCallback(async (ids: string[]) => {
    pendingOrder.current = ids
    updateSessions((current) => sortByOrder(current, ids))
    try {
      const list = await reorderSessions(ids)
      // A later move owns the sidebar now.
      if (pendingOrder.current !== ids) return
      updateSessions(list)
    } catch (exc) {
      if (pendingOrder.current !== ids) return
      toast(errorMessage(exc))
      pendingOrder.current = null
      // Show the order the hub actually kept.
      listSessions().then((list) => {
        if (!pendingOrder.current) updateSessions(list)
      }, () => undefined)
    } finally {
      if (pendingOrder.current === ids) pendingOrder.current = null
    }
  }, [updateSessions])

  const signOut = useCallback(async () => {
    try {
      await logout()
    } catch {
      // Local sign-out proceeds regardless.
    }
    updateSessions([])
    updateStarred([])
    setAuth(false)
  }, [updateSessions, updateStarred])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // A focused terminal gets every key (Ctrl+B, Ctrl+F, … mean something there).
      if (inTerminal(event.target)) return
      // Cmd on macOS, where Ctrl+B/F/K/P move the caret or delete in text fields.
      const mod = hasShortcutModifier(event)
      const key = event.key.toLowerCase()
      if (mod && key === 'k' && !event.shiftKey) {
        event.preventDefault()
        setSidebarOpen(true)
        if (!narrowRef.current) {
          setCollapsed(false)
          store.set('ene.sidebar', null)
        }
        window.setTimeout(() => {
          searchRef.current?.focus()
          searchRef.current?.select()
        }, 30)
      } else if (mod && !event.altKey && activeRef.current && ((key === 'p' && !event.shiftKey) || (key === 'f' && event.shiftKey))) {
        // Cmd/Ctrl+P finds files; Cmd/Ctrl+Shift+F searches their contents.
        event.preventDefault()
        setInspector('files')
        requestFilesFocus(key === 'p' ? 'find' : 'search')
      } else if (mod && key === 'f' && !event.shiftKey && activeRef.current && !event.defaultPrevented) {
        // A dialog that handled Cmd/Ctrl+F itself (the file viewer's find) keeps it.
        event.preventDefault()
        setFindOpen(true)
      } else if (mod && key === 'b' && !event.shiftKey) {
        event.preventDefault()
        if (narrowRef.current) setSidebarOpen((open) => !open)
        else toggleRail()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [toggleRail, setInspector])

  const reviewCount = unread.size
  const activeSession = attached.find((session) => session.id === activeId)
  useEffect(() => {
    const name = activeSession ? sessionTitle(activeSession) : ''
    document.title = `${reviewCount ? `(${reviewCount}) ` : ''}${name ? `${name} · ` : ''}${host}`
  }, [reviewCount, activeSession, host])

  if (originRefused) {
    return (
      <main className="boot">
        <p className="form-error boot-error" role="alert">
          The hub refused this page&apos;s address: its origin does not match the host the hub sees. Behind a
          reverse proxy, forward the original Host header. The hub&apos;s log shows both values.
        </p>
      </main>
    )
  }
  if (auth === false) return <><Login onSuccess={() => setAuth(null)} /><Toasts /><TooltipLayer /></>
  if (auth === null) {
    return (
      <main className="boot">
        <Spinner size={22} />
        <LinkBanner status={control.status} onRetry={() => control.retry()} />
      </main>
    )
  }

  return (
    <div className={`app ${inspector ? 'with-inspector' : ''} ${rail ? 'rail-mode' : ''}`}>
      <Sidebar
        sessions={sessions}
        starred={starred}
        host={host}
        activeId={activeId}
        unread={unread}
        busyId={busyId}
        open={sidebarOpen}
        status={control.status}
        searchRef={searchRef}
        rail={rail}
        onToggleRail={toggleRail}
        onClose={() => setSidebarOpen(false)}
        onSelect={select}
        onAttach={attach}
        onDetach={detach}
        onEnd={end}
        onReorder={reorder}
        onToggleStar={toggleStar}
        onResumeStarred={resumeStarredItem}
        onUnstar={unstarItem}
        onNew={() => {
          setCreating(true)
          setSidebarOpen(false)
        }}
        sound={sound}
        onSound={() => setSoundEnabled(!sound)}
        onSettings={() => {
          setSettingsOpen(true)
          setSidebarOpen(false)
        }}
        onLogout={signOut}
      />
      <main className="workspace">
        {rail ? null : <ResizeHandle panel="sidebar" />}
        {attached.map((session) => (
          <SessionPane
            key={session.id}
            summary={session}
            active={session.id === activeId}
            inspector={inspector}
            onInspector={setInspector}
            inspectorMaximized={inspectorMaximized}
            onToggleInspectorWidth={toggleInspectorWidth}
            onDetach={() => detach(session.id)}
            onToggleStar={() => toggleStar(session)}
            detaching={busyId === session.id}
            onGone={() => updateSessions((current) => current.map((item) => (item.id === session.id ? { ...item, attached_by: '' } : item)))}
            onForked={onForked}
            onLegacyFork={onLegacyFork}
            onQuestion={onQuestion}
            onMenu={() => setSidebarOpen(true)}
            findOpen={findOpen}
            onFindOpen={setFindOpen}
          />
        ))}
        {attached.length === 0 ? (
          <div className="welcome">
            <IconButton icon={PanelLeft} label="Sessions" className="menu-btn floating" onClick={() => setSidebarOpen(true)} />
            <img src="/favicon.svg" alt="" className="welcome-logo" />
            <p className="welcome-hint">Start or attach a session from the sidebar.</p>
          </div>
        ) : null}
      </main>
      {attached.length === 0 ? (
        <div className="global-banner"><LinkBanner status={control.status} onRetry={() => control.retry()} /></div>
      ) : null}
      {creating ? (
        <NewSessionDialog
          onClose={() => setCreating(false)}
          onCreated={(session) => {
            markOwned(session)
            setCreating(false)
            select(session.id)
          }}
        />
      ) : null}
      {settingsOpen ? (
        <SettingsDialog
          theme={theme}
          style={style}
          sound={sound}
          chimes={chimes}
          onTheme={setTheme}
          onStyle={setStyle}
          onSound={setSoundEnabled}
          onChime={setChimePreset}
          onClose={() => setSettingsOpen(false)}
        />
      ) : null}
      <Toasts />
      <TooltipLayer />
    </div>
  )
}
