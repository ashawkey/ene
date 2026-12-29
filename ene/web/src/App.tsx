import { PanelLeft } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { Login } from './components/Login'
import { NewSessionDialog } from './components/NewSession'
import { ResizeHandle } from './components/ResizeHandle'
import type { InspectorTab } from './components/Inspector'
import { isInspectorTab, rememberInspectorTab } from './components/Inspector'
import { SessionPane } from './components/SessionPane'
import { ShareDialog } from './components/ShareDialog'
import { SharedSidebar } from './components/SharedSidebar'
import { SettingsDialog } from './components/Settings'
import { Sidebar, starredId } from './components/Sidebar'
import { TooltipLayer } from './components/Tooltip'
import { IconButton, LinkBanner, Spinner, Toasts, modalOpen, useMedia } from './components/ui'
import type { ChimeKind, ChimePreset } from './lib/chime'
import { armChime, loadChimeSelection, loadSound, playChime, saveChimePreset, saveSound } from './lib/chime'
import { attachSession, detachSession, endSession, errorMessage, listSessions, logout, reorderSessions, resumeStarred, setCsrf, starSession, unstarSession } from './lib/api'
import { sessionTitle } from './lib/format'
import { hasShortcutModifier } from './lib/platform'
import type { SessionSummary, StarredSession } from './lib/protocol'
import { requestFilesFocus } from './lib/search'
import { sortByOrder } from './lib/sessionOrder'
import { exchangeShare, shareBase, ShareRejected, type ShareMode } from './lib/share'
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
  // null: connecting; false: invalid share or owner login required.
  const [auth, setAuth] = useState<boolean | null>(null)
  const [exchangeState, setExchangeState] = useState<'pending' | 'ready' | 'retry'>(shareBase ? 'pending' : 'ready')
  const exchanged = exchangeState === 'ready'
  const [shareMode, setShareMode] = useState<ShareMode | null>(null)
  const [sharing, setSharing] = useState(false)
  const exchange = useRef<Promise<void> | null>(null)
  useEffect(() => {
    if (!shareBase) return
    // Reopening the original link can be a same-document navigation. Boot a new
    // guest document so neither an old exchange result nor old sockets survive.
    const reopen = () => { if (location.hash.length > 1) location.reload() }
    window.addEventListener('hashchange', reopen)
    return () => window.removeEventListener('hashchange', reopen)
  }, [])
  useEffect(() => {
    if (exchangeState !== 'pending') return
    let current = true
    // StrictMode can re-run this effect after the fragment has been removed.
    exchange.current ??= exchangeShare()
    exchange.current.then(() => { if (current) setExchangeState('ready') }, (error) => {
      if (!current) return
      if (error instanceof ShareRejected) setAuth(false)
      else {
        exchange.current = null
        setExchangeState('retry')
      }
    })
    return () => { current = false }
  }, [exchangeState])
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
  const [selectedInspector, setInspectorState] = useState<InspectorTab | null>(loadInspector)
  const readOnly = !!shareBase && shareMode !== 'collab'
  const inspector = readOnly ? null : selectedInspector
  const [inspectorMaximized, setInspectorMaximized] = useState(false)
  const toggleInspectorWidth = useCallback(() => setInspectorMaximized((value) => !value), [])
  const [findOpen, setFindOpen] = useState(false)
  const [creating, setCreating] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const openSettings = () => { setSettingsOpen(true); setSidebarOpen(false) }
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
  const initialSummary = useRef(true)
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
    enabled: exchanged && auth !== false,
    url: () => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${shareBase}/api/ws`,
    // 4400: the hub refused this page's origin, so signing in cannot help.
    fatalCodes: shareBase ? [4400, 4401, 4403, 4404] : [4400, 4403],
    onFatal: (code) => (code === 4400 ? setOriginRefused(true) : setAuth(false)),
    onOpen: () => { initialSummary.current = true },
    onMessage: (message) => {
      if (message.type === 'focus') {
        if (shareBase) return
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
      if (shareBase) {
        if ((message.share_mode !== 'read' && message.share_mode !== 'collab') || !Array.isArray(message.sessions)) {
          setAuth(false)
          return
        }
        setShareMode(message.share_mode)
      }
      if (typeof message.csrf === 'string') setCsrf(message.csrf)
      if (typeof message.host === 'string' && message.host) setHost(message.host)
      setAuth(true)
      const received = Array.isArray(message.sessions) ? (message.sessions as SessionSummary[]) : []
      const list = pendingOrder.current ? sortByOrder(received, pendingOrder.current) : received
      // A session that finishes while not in view gets an unread marker.
      const finished: string[] = []
      let chime = false
      let question = false
      const readSummary = !!shareBase && message.share_mode === 'read'
      for (const session of list) {
        const before = previousStates.current.get(session.id)
        // Read-only streams omit prompts. Use a live transition, not a newly
        // listed session or the first snapshot after a reconnect.
        if (readSummary && !initialSummary.current && before !== undefined && before !== 'input' && session.state === 'input') question = true
        if (before === 'working' && session.state !== 'working' &&
          (session.id !== activeRef.current || document.visibilityState === 'hidden')) {
          finished.push(session.id)
          // Interactive web panes chime on the live question itself.
          if (session.state !== 'input' || (!readSummary && session.attached_by !== 'web')) chime = true
        }
      }
      initialSummary.current = false
      previousStates.current = new Map(list.map((session) => [session.id, session.state]))
      // One chime per update, however many sessions finished together.
      if (question) onQuestion()
      else if (chime && soundRef.current) playChime()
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
      if (!shareBase && Array.isArray(message.starred)) {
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
    // A read-only guest can select a detached row to see its waiting state,
    // but must never attach it just by navigating.
    const selectable = shareBase && readOnly ? sessions : attached
    if (activeId && selectable.some((session) => session.id === activeId)) return
    const fallback = attached[0]?.id ?? (shareBase && readOnly ? sessions[0]?.id : null) ?? null
    if (fallback !== activeId) {
      if (activeId) fallbackFrom.current = activeId
      activeRef.current = fallback
      setActiveId(fallback)
      store.set('ene.active', fallback)
      if (fallback) markRead(fallback)
    }
  }, [attached, sessions, activeId, auth, markRead, readOnly])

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
      : shareBase ? current : [...current, session])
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

  const removeUnavailableStar = (item: StarredSession) => run(starredId(item), async () => {
    const result = await unstarSession({ workspace: item.workspace, conversation_id: item.conversation_id })
    updateStarred(result.starred)
    updateSessions(result.sessions)
  })

  const resumeStarredItem = useCallback((item: StarredSession) => run(starredId(item), async () => {
    const session = await resumeStarred(item.workspace, item.conversation_id)
    markOwned(session)
    updateStarred((current) => current.filter(
      (entry) => !(entry.workspace === item.workspace && entry.conversation_id === item.conversation_id),
    ))
    select(session.id)
  }), [markOwned, run, select, updateStarred])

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

  const selectedSession = sessions.find((session) => session.id === activeId)
  const hasTranscript = selectedSession?.attached_by === 'web'
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // Leave modal and terminal shortcuts to their local handlers.
      if (auth !== true || originRefused || event.defaultPrevented || modalOpen() || inTerminal(event.target)) return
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
          if (modalOpen()) return
          searchRef.current?.focus()
          searchRef.current?.select()
        }, 30)
      } else if (!readOnly && mod && !event.altKey && hasTranscript && ((key === 'p' && !event.shiftKey) || (key === 'f' && event.shiftKey))) {
        // Cmd/Ctrl+P finds files; Cmd/Ctrl+Shift+F searches their contents.
        event.preventDefault()
        setInspector('files')
        requestFilesFocus(key === 'p' ? 'find' : 'search')
      } else if (mod && key === 'f' && !event.shiftKey && hasTranscript) {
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
  }, [auth, originRefused, toggleRail, setInspector, readOnly, hasTranscript])

  const reviewCount = unread.size
  useEffect(() => {
    const name = selectedSession ? sessionTitle(selectedSession) : ''
    document.title = `${reviewCount ? `(${reviewCount}) ` : ''}${name ? `${name} · ` : ''}${host}`
  }, [reviewCount, selectedSession, host])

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
  if (exchangeState === 'retry') return (
    <main className="boot">
      <p className="boot-error" role="alert">Could not connect to the hub to open this share. Retry here after checking your connection. If you reload or close this tab, reopen the original share link.</p>
      <button type="button" className="btn" onClick={() => setExchangeState('pending')}>Retry</button>
    </main>
  )
  if (auth === false && shareBase) return (
    <main className="boot"><p className="boot-error" role="alert">This share is unavailable. Reopen the original share link. If it is invalid, expired or revoked, ask the owner for a new link.</p></main>
  )
  if (auth === false) return <><Login onSuccess={() => setAuth(null)} /><Toasts /><TooltipLayer /></>
  if (auth === null) {
    return (
      <main className="boot">
        <Spinner size={22} />
        {exchanged ? <LinkBanner status={control.status} onRetry={control.retry} /> : <span>Opening shared session…</span>}
      </main>
    )
  }

  return (
    <div className={`app ${inspector ? 'with-inspector' : ''} ${rail ? 'rail-mode' : ''}`}>
      {shareBase ? <SharedSidebar
        sessions={sessions} host={host} activeId={activeId} unread={unread} onSelect={select} searchRef={searchRef}
        open={sidebarOpen} onClose={() => setSidebarOpen(false)}
        rail={rail} onToggleRail={toggleRail}
        busy={busyId !== null} actions={shareMode === 'collab' ? { attach, detach, end } : undefined}
        status={control.status} sound={sound} onSound={() => setSoundEnabled(!sound)} onSettings={openSettings}
      /> : <Sidebar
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
        onResumeStarred={resumeStarredItem}
        onShare={() => { setSharing(true); setSidebarOpen(false) }}
        onNew={() => {
          setCreating(true)
          setSidebarOpen(false)
        }}
        sound={sound}
        onSound={() => setSoundEnabled(!sound)}
        onSettings={openSettings}
        onLogout={signOut}
      />}
      <main className="workspace">
        {rail ? null : <ResizeHandle panel="sidebar" />}
        {attached.map((session) => (
          <SessionPane
            key={`${session.id}:${shareMode}`}
            summary={session}
            mode={shareMode}
            active={session.id === activeId}
            inspector={inspector}
            onInspector={setInspector}
            inspectorMaximized={inspectorMaximized}
            onToggleInspectorWidth={toggleInspectorWidth}
            onToggleStar={shareBase ? undefined : () => toggleStar(session)}
            onGone={() => updateSessions((current) => current.map((item) => (item.id === session.id ? { ...item, attached_by: '' } : item)))}
            onForked={onForked}
            onLegacyFork={onLegacyFork}
            onQuestion={onQuestion}
            onMenu={() => setSidebarOpen(true)}
            findOpen={findOpen}
            onFindOpen={setFindOpen}
          />
        ))}
        {(shareBase ? !hasTranscript : attached.length === 0) ? (
          <div className="welcome">
            {shareBase ? <>
              <IconButton icon={PanelLeft} label="Shared sessions" className="menu-btn floating" onClick={() => setSidebarOpen(true)} />
              <strong>{selectedSession ? sessionTitle(selectedSession) : 'Shared sessions'}</strong>
              <p className="welcome-hint">{!sessions.length ? 'No shared sessions available.'
                : selectedSession?.attached_by === 'terminal' ? 'This session is attached in a terminal.'
                : shareMode === 'collab' ? 'Select an available session in the sidebar to attach.' : 'Waiting for the session to be attached.'}</p>
            </> : <>
              <IconButton icon={PanelLeft} label="Sessions" className="menu-btn floating" onClick={() => setSidebarOpen(true)} />
              <img src="/favicon.svg" alt="" className="welcome-logo" />
              <p className="welcome-hint">Start or attach a session from the sidebar.</p>
            </>}
          </div>
        ) : null}
      </main>
      {attached.length === 0 ? (
        <div className="global-banner"><LinkBanner status={control.status} onRetry={() => control.retry()} /></div>
      ) : null}
      {sharing && !shareBase && <ShareDialog sessions={sessions} initialId={activeId} onClose={() => setSharing(false)} />}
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
          unavailableStars={shareBase ? undefined : {
            items: starred.filter((item) => !item.available), busy: busyId !== null, remove: removeUnavailableStar,
          }}
          onClose={() => setSettingsOpen(false)}
        />
      ) : null}
      <Toasts />
      <TooltipLayer />
    </div>
  )
}
