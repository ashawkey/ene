import {
  AlertTriangle,
  ArrowDownToLine,
  ArrowUpDown,
  ArrowUpFromLine,
  AtSign,
  BookMarked,
  Bot,
  Cloud,
  CloudOff,
  Download,
  Eye,
  EyeOff,
  MessageSquarePlus,
  Play,
  RefreshCw,
  RotateCw,
  Search,
  Sparkles,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  ApiError,
  errorMessage,
  getLibrary,
  installLibraryItems,
  refreshLibrary,
  removeLibraryItems,
  updateLibraryItems,
  uploadLibraryItems,
} from '../lib/api'
import { relativeTime } from '../lib/format'
import { NO_AUTOFILL } from '../lib/noAutofill'
import type {
  LibraryActionOutcome,
  LibraryItem,
  LibraryKind,
  LibraryState,
  LibrarySyncStatus,
} from '../lib/protocol'
import { store } from '../lib/storage'
import { toast } from '../lib/toast'
import { Empty, IconButton, LoadingHint, Modal, Spinner } from './ui'

type LibraryFilter = 'installed' | 'available'

type ConfirmAction =
  | { kind: 'force-update'; item: LibraryItem }
  | { kind: 'force-upload'; item: LibraryItem }

const KIND_KEY = 'ene.library.kind'
const SHOW_BUNDLED_KEY = 'ene.library.bundled'

function loadKind(): LibraryKind {
  return store.get(KIND_KEY) === 'persona' ? 'persona' : 'skill'
}

const isPureBundled = (item: LibraryItem) =>
  item.effective_source === 'bundled' && !item.in_project && !item.in_remote

const isInstalled = (item: LibraryItem) =>
  item.in_project || item.effective_source !== null

const isAvailable = (item: LibraryItem) =>
  item.in_remote && !isInstalled(item)

function repoDisplayName(repo: string | null): string {
  if (!repo) return ''
  const cleaned = repo.replace(/\.git$/i, '').replace(/\/+$/, '')
  const parts = cleaned.split(/[/:]/).filter(Boolean)
  if (parts.length >= 2) return `${parts[parts.length - 2]}/${parts[parts.length - 1]}`
  return parts.at(-1) || repo
}

const SYNC_LABEL: Record<LibrarySyncStatus, { label: string; tone: 'ok' | 'accent' | 'warn' | 'danger' | 'muted' }> = {
  synced: { label: 'Synced', tone: 'ok' },
  local_ahead: { label: 'Local ahead', tone: 'accent' },
  remote_ahead: { label: 'Remote ahead', tone: 'accent' },
  conflict: { label: 'Conflict', tone: 'danger' },
  local_only: { label: 'Local only', tone: 'muted' },
  remote_removed: { label: 'Removed remotely', tone: 'warn' },
  not_installed: { label: 'Not installed', tone: 'muted' },
  invalid: { label: 'Invalid', tone: 'danger' },
}

const SOURCE_LABEL: Record<string, string> = {
  project: 'Project',
  personal: 'Personal',
  bundled: 'Bundled',
}

function matchesItem(item: LibraryItem, needle: string): boolean {
  if (!needle) return true
  return (
    item.name.toLowerCase().includes(needle)
    || item.description.toLowerCase().includes(needle)
    || (item.effective_source?.toLowerCase().includes(needle) ?? false)
  )
}

function summarizeBatchUpdate(results: LibraryActionOutcome[]): string {
  if (!results.length) return 'No project items to synchronize.'
  let pulled = 0
  let pushed = 0
  let current = 0
  let conflicts = 0
  let errors = 0
  for (const item of results) {
    if (item.status === 'pulled') pulled += 1
    else if (item.status === 'pushed') pushed += 1
    else if (item.status === 'current') current += 1
    else if (item.status === 'conflict') conflicts += 1
    else errors += 1
  }
  const parts: string[] = []
  if (pulled) parts.push(`${pulled} pulled`)
  if (pushed) parts.push(`${pushed} pushed`)
  if (current) parts.push(`${current} up to date`)
  if (conflicts) parts.push(`${conflicts} conflict${conflicts === 1 ? '' : 's'}`)
  if (errors) parts.push(`${errors} failed`)
  return `Sync complete: ${parts.join(', ')}.`
}

export function LibraryPanel({
  sessionId,
  connected,
  refreshKey,
  onOpenFile,
  onAsk,
  onCommand,
}: {
  sessionId: string
  connected: boolean
  refreshKey: number
  onOpenFile: (path: string) => void
  onAsk: (text: string) => void
  onCommand: (command: string) => boolean
}) {
  const [kind, setKindState] = useState<LibraryKind>(loadKind)
  const [state, setState] = useState<LibraryState | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [syncingAll, setSyncingAll] = useState(false)
  const [busyItems, setBusyItems] = useState<Set<string>>(() => new Set())
  const [error, setError] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<LibraryFilter>('installed')
  const [showBundled, setShowBundled] = useState(() => store.get(SHOW_BUNDLED_KEY) === '1')
  const [needsReload, setNeedsReload] = useState<Record<LibraryKind, boolean>>({
    skill: false,
    persona: false,
  })
  const [confirm, setConfirm] = useState<ConfirmAction | null>(null)
  const [armed, setArmed] = useState<string | null>(null)
  // Same two-click arming timer as TasksPanel / Sidebar's End session.
  const disarm = useRef(0)
  useEffect(() => () => window.clearTimeout(disarm.current), [])

  const armOrRun = useCallback((key: string, action: () => void) => {
    if (armed === key) {
      window.clearTimeout(disarm.current)
      setArmed(null)
      action()
    } else {
      setArmed(key)
      window.clearTimeout(disarm.current)
      disarm.current = window.setTimeout(() => setArmed(null), 3000)
    }
  }, [armed])

  // Track the active (sessionId, kind) so in-flight requests started before a
  // tab or session switch never overwrite the newly selected view.
  const activeContext = useRef({ sessionId, kind })
  activeContext.current = { sessionId, kind }
  const loadToken = useRef(0)

  const setKind = useCallback((next: LibraryKind) => {
    setKindState(next)
    store.set(KIND_KEY, next)
    setError(null)
    setConfirm(null)
    setArmed(null)
  }, [])

  const reloadOffline = useCallback((targetSession: string, targetKind: LibraryKind) => {
    const token = ++loadToken.current
    getLibrary(targetSession, targetKind).then(
      (data) => {
        if (
          token !== loadToken.current
          || activeContext.current.sessionId !== targetSession
          || activeContext.current.kind !== targetKind
        ) return
        setState(data)
        setLoading(false)
      },
      (exc) => {
        if (
          token !== loadToken.current
          || activeContext.current.sessionId !== targetSession
          || activeContext.current.kind !== targetKind
        ) return
        setError(errorMessage(exc, 'Could not load library state.'))
        setLoading(false)
      },
    )
  }, [])

  // Reset panel-local UI state when switching sessions or resource kinds,
  // but keep any open confirmation dialog intact during background refreshKey ticks.
  useEffect(() => {
    setError(null)
    setConfirm(null)
    setArmed(null)
    setState(null)
  }, [sessionId, kind])

  // Offline load only: reads local discovery + cached ~/.ene/library without
  // touching the network.
  useEffect(() => {
    const token = ++loadToken.current
    let cancelled = false
    setLoading(true)
    setError(null)
    getLibrary(sessionId, kind).then(
      (data) => {
        if (cancelled || token !== loadToken.current) return
        setState(data)
        setLoading(false)
      },
      (exc) => {
        if (cancelled || token !== loadToken.current) return
        setError(errorMessage(exc, 'Could not load library state.'))
        setLoading(false)
      },
    )
    return () => {
      cancelled = true
    }
  }, [sessionId, kind, refreshKey])

  const busyKey = (targetSession: string, targetKind: LibraryKind, name: string) =>
    `${targetSession}:${targetKind}:${name}`

  const markBusy = useCallback((key: string, active: boolean) => {
    setBusyItems((current) => {
      const next = new Set(current)
      if (active) next.add(key)
      else next.delete(key)
      return next
    })
  }, [])

  const isCurrentContext = (targetSession: string, targetKind: LibraryKind) =>
    activeContext.current.sessionId === targetSession && activeContext.current.kind === targetKind

  const handleRefreshRemote = useCallback(async () => {
    if (refreshing) return
    const targetSession = sessionId
    const targetKind = kind
    setRefreshing(true)
    setError(null)
    try {
      const next = await refreshLibrary(targetSession, targetKind)
      if (isCurrentContext(targetSession, targetKind)) {
        setState(next)
      }
      toast(`Synced remote ${targetKind} library.`, 'success', 2500)
    } catch (exc) {
      const message = errorMessage(exc, 'Could not refresh remote library.')
      if (isCurrentContext(targetSession, targetKind)) {
        setError(message)
      }
      toast(message)
    } finally {
      setRefreshing(false)
    }
  }, [kind, refreshing, sessionId])

  const handleSyncAll = useCallback(async () => {
    if (syncingAll) return
    const targetSession = sessionId
    const targetKind = kind
    setSyncingAll(true)
    setError(null)
    try {
      const response = await updateLibraryItems(targetSession, targetKind)
      if (isCurrentContext(targetSession, targetKind)) {
        setState(response.state)
      }
      const hasPull = response.results.some((entry) => entry.status === 'pulled')
      if (hasPull && activeContext.current.sessionId === targetSession) {
        setNeedsReload((prev) => ({ ...prev, [targetKind]: true }))
      }
      const hasProblem = response.results.some((entry) => entry.status === 'conflict' || entry.status === 'error')
      toast(summarizeBatchUpdate(response.results), hasProblem ? 'error' : 'success', 4000)
    } catch (exc) {
      const message = errorMessage(exc, 'Could not synchronize project items.')
      if (isCurrentContext(targetSession, targetKind)) {
        setError(message)
      }
      toast(message)
    } finally {
      setSyncingAll(false)
    }
  }, [kind, sessionId, syncingAll])

  const runItemAction = useCallback(
    async (
      item: LibraryItem,
      work: () => Promise<{ results: LibraryActionOutcome[]; state: LibraryState }>,
      onDone: (results: LibraryActionOutcome[]) => void,
      conflictAction: 'force-update' | 'force-upload' | null = null,
    ) => {
      const targetSession = sessionId
      const key = busyKey(targetSession, item.kind, item.name)
      markBusy(key, true)
      setError(null)
      try {
        const response = await work()
        if (isCurrentContext(targetSession, item.kind)) {
          setState(response.state)
        }
        onDone(response.results)
      } catch (exc) {
        if (exc instanceof ApiError && exc.status === 409) {
          if (isCurrentContext(targetSession, item.kind)) {
            if (conflictAction) {
              setConfirm({ kind: conflictAction, item })
            }
            // Refresh from the cache the server just fetched so conflict/sync
            // badges update immediately.
            reloadOffline(targetSession, item.kind)
          }
          toast(exc.message)
        } else {
          toast(errorMessage(exc))
        }
      } finally {
        markBusy(key, false)
      }
    },
    [markBusy, reloadOffline, sessionId],
  )

  const handleInstall = useCallback(
    (item: LibraryItem) =>
      runItemAction(
        item,
        () => installLibraryItems(sessionId, item.kind, [item.name]),
        () => {
          setNeedsReload((prev) => ({ ...prev, [item.kind]: true }))
          toast(`Installed ${item.name} into project.`, 'success', 2800)
        },
        null,
      ),
    [runItemAction, sessionId],
  )

  const handleUpdate = useCallback(
    (item: LibraryItem, force = false) =>
      runItemAction(
        item,
        () => updateLibraryItems(sessionId, item.kind, [item.name], force),
        (results) => {
          const status = results[0]?.status
          if (status === 'pulled') {
            setNeedsReload((prev) => ({ ...prev, [item.kind]: true }))
            toast(`Updated local ${item.name} from library.`, 'success', 2800)
          } else if (status === 'pushed') {
            toast(`Pushed local ${item.name} to library.`, 'success', 2800)
          } else {
            toast(`${item.name} is already up to date.`, 'info', 2500)
          }
        },
        force ? null : 'force-update',
      ),
    [runItemAction, sessionId],
  )

  const handleUpload = useCallback(
    (item: LibraryItem, force = false) =>
      runItemAction(
        item,
        () => uploadLibraryItems(sessionId, item.kind, [item.name], force),
        (results) => {
          const status = results[0]?.status
          toast(
            status === 'current'
              ? `${item.name} is already up to date in library.`
              : `Uploaded ${item.name} to library.`,
            status === 'current' ? 'info' : 'success',
            2800,
          )
        },
        force ? null : 'force-upload',
      ),
    [runItemAction, sessionId],
  )

  const handleRemove = useCallback(
    (item: LibraryItem, scope: 'local' | 'remote') =>
      runItemAction(
        item,
        () => removeLibraryItems(sessionId, item.kind, [item.name], scope),
        () => {
          if (scope === 'local') {
            setNeedsReload((prev) => ({ ...prev, [item.kind]: true }))
            toast(`Removed local ${item.name}.`, 'success', 2800)
          } else {
            toast(`Deleted ${item.name} from remote library.`, 'success', 2800)
          }
        },
        null,
      ),
    [runItemAction, sessionId],
  )

  const handleOpen = useCallback(
    (item: LibraryItem) => {
      const openPath = item.project_path ?? item.local_path ?? item.remote_path
      if (openPath) onOpenFile(openPath)
    },
    [onOpenFile],
  )

  const handleReloadSession = useCallback(() => {
    const command = kind === 'skill' ? '/skills reload' : '/persona reload'
    if (onCommand(command)) {
      setNeedsReload((prev) => ({ ...prev, [kind]: false }))
      toast(`Sent ${command}.`, 'info', 2200)
    }
  }, [kind, onCommand])

  const handleUseInSession = useCallback(
    (item: LibraryItem) => {
      const command = item.kind === 'skill' ? `/skills ${item.name}` : `/persona ${item.name}`
      if (onCommand(command)) {
        toast(
          item.kind === 'skill' ? `Loaded skill '${item.name}'.` : `Switched persona to '${item.name}'.`,
          'info',
          2200,
        )
      }
    },
    [onCommand],
  )

  const handleAskMerge = useCallback(
    (item: LibraryItem) => {
      const kindFlag = item.kind === 'persona' ? ' --kind persona' : ''
      onAsk(
        `The ${item.kind} "${item.name}" has conflicting local and remote library changes. `
        + `Inspect both copies, merge the intended changes into the project ${item.kind}, validate it, `
        + `and ask before running \`ene lib update ${item.name} --force${kindFlag}\`.`,
      )
    },
    [onAsk],
  )

  const confirmAction = useCallback(async () => {
    if (!confirm) return
    const action = confirm
    setConfirm(null)
    if (action.kind === 'force-update') await handleUpdate(action.item, true)
    else if (action.kind === 'force-upload') await handleUpload(action.item, true)
  }, [confirm, handleUpdate, handleUpload])

  const items = state?.items ?? []

  const visibleItems = useMemo(
    () => (showBundled ? items : items.filter((item) => !isPureBundled(item))),
    [items, showBundled],
  )

  const counts = useMemo(() => {
    let installed = 0
    let available = 0
    let project = 0
    for (const item of visibleItems) {
      if (item.in_project) project += 1
      if (isInstalled(item)) installed += 1
      else if (isAvailable(item)) available += 1
    }
    return { installed, available, project }
  }, [visibleItems])

  const needle = query.trim().toLowerCase()
  const filtered = useMemo(() => {
    return visibleItems.filter((item) => {
      if (filter === 'installed' && !isInstalled(item)) return false
      if (filter === 'available' && !isAvailable(item)) return false
      return matchesItem(item, needle)
    })
  }, [filter, visibleItems, needle])

  const projectCount = counts.project
  const totalIssues = (state?.issues.local_errors.length ?? 0) + (state?.issues.remote_errors.length ?? 0)
  const reloadCommand = kind === 'skill' ? '/skills reload' : '/persona reload'

  return (
    <div className="library">
      <div className="panel-toolbar library-toolbar">
        <div className="files-tabs" role="tablist" aria-label="Resource type">
          <button
            type="button"
            role="tab"
            aria-selected={kind === 'skill'}
            aria-label="Skills"
            data-tip="Skills"
            className={kind === 'skill' ? 'on' : ''}
            onClick={() => setKind('skill')}
          >
            <Sparkles size={13} />
            <span className="tab-label">Skills</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={kind === 'persona'}
            aria-label="Personas"
            data-tip="Personas"
            className={kind === 'persona' ? 'on' : ''}
            onClick={() => setKind('persona')}
          >
            <Bot size={13} />
            <span className="tab-label">Personas</span>
          </button>
        </div>
        <span className="grow" />
        <IconButton
          icon={showBundled ? Eye : EyeOff}
          size="sm"
          label={showBundled ? `Hide bundled ${kind}s` : `Show bundled ${kind}s`}
          active={showBundled}
          onClick={() => {
            store.set(SHOW_BUNDLED_KEY, showBundled ? null : '1')
            setShowBundled(!showBundled)
          }}
        />
        {state?.configured && projectCount > 0 ? (
          <IconButton
            icon={ArrowUpDown}
            size="sm"
            label={`Sync all project ${kind}s with library`}
            busy={syncingAll}
            disabled={syncingAll || refreshing}
            onClick={handleSyncAll}
          />
        ) : null}
        {state?.configured ? (
          <IconButton
            icon={RefreshCw}
            size="sm"
            label="Fetch remote library"
            busy={refreshing}
            disabled={refreshing || syncingAll}
            onClick={handleRefreshRemote}
          />
        ) : null}
        <IconButton
          icon={RotateCw}
          size="sm"
          label={`Reload session (${reloadCommand})`}
          disabled={!connected}
          active={needsReload[kind]}
          onClick={handleReloadSession}
        />
      </div>

      {/* Remote library status strip */}
      {state ? (
        <div className={`library-status ${!state.configured ? 'unconfigured' : !state.cached ? 'uncached' : ''}`}>
          {!state.configured ? (
            <>
              <CloudOff size={13} className="muted" />
              <span className="clamp muted small">
                Remote library not configured — set <code>ene_lib</code> in <code>~/.ene.yaml</code>
              </span>
            </>
          ) : !state.cached ? (
            <>
              <Cloud size={13} className="muted" />
              <span className="clamp muted small" data-tip={state.repo ?? undefined}>
                {repoDisplayName(state.repo)} · not fetched yet
              </span>
              <span className="grow" />
              <button
                type="button"
                className="link-btn"
                disabled={refreshing}
                onClick={handleRefreshRemote}
              >
                {refreshing ? 'Fetching…' : 'Fetch remote'}
              </button>
            </>
          ) : (
            <>
              <Cloud size={13} className="ok" />
              <span className="clamp muted small" data-tip={state.repo ?? undefined}>
                {repoDisplayName(state.repo)}
                {state.fetched_at ? ` · cached ${relativeTime(state.fetched_at)}` : ' · cached'}
              </span>
            </>
          )}
        </div>
      ) : null}

      {needsReload[kind] ? (
        <div className="library-banner accent" role="status">
          <span className="small">
            Project {kind}s changed. Reload the session to apply them.
          </span>
          <button
            type="button"
            className="btn library-banner-btn"
            disabled={!connected}
            onClick={handleReloadSession}
          >
            Reload
          </button>
        </div>
      ) : null}

      {state?.remote_error ? (
        <div className="notice warning library-notice" role="alert">
          <AlertTriangle size={14} />
          <span className="notice-text small">{state.remote_error}</span>
        </div>
      ) : null}

      {error ? (
        <div className="panel-error" role="alert">{error}</div>
      ) : null}

      {/* Search & quick filters */}
      <label className="filter">
        <Search size={14} />
        <input
          {...NO_AUTOFILL}
          value={query}
          placeholder={`Search ${kind}s`}
          aria-label={`Search ${kind}s`}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              setQuery('')
              event.currentTarget.blur()
            }
          }}
        />
        {query ? <button type="button" aria-label="Clear search" onClick={() => setQuery('')}><X size={13} /></button> : null}
      </label>
      <div className="library-filters" role="group" aria-label="Filter resources">
        {([
          ['installed', 'Installed', counts.installed],
          ['available', 'Available', counts.available],
        ] as Array<[LibraryFilter, string, number]>).map(([id, label, count]) => (
          <button
            key={id}
            type="button"
            className={`chip library-filter ${filter === id ? 'selected' : ''}`}
            aria-pressed={filter === id}
            onClick={() => setFilter(id)}
          >
            <span>{label}</span>
            {count > 0 ? <span className="library-filter-count">{count}</span> : null}
          </button>
        ))}
      </div>

      {/* Resource list */}
      <div className="library-list">
        {loading && !state ? (
          <LoadingHint>Loading {kind}s…</LoadingHint>
        ) : filtered.length === 0 ? (
          <Empty icon={BookMarked}>
            {needle
              ? `No matching ${kind}s.`
              : filter === 'available'
                ? !state?.configured
                  ? 'Remote library not configured.'
                  : !state.cached
                    ? `Fetch the remote library to browse available ${kind}s.`
                    : `No uninstalled ${kind}s in the library.`
                : `No installed ${kind}s yet.`}
          </Empty>
        ) : (
          filtered.map((item) => {
            const busy = busyItems.has(busyKey(sessionId, item.kind, item.name)) || syncingAll
            const syncMeta = item.sync_status ? SYNC_LABEL[item.sync_status] : null
            const canSync =
              item.in_project
              && Boolean(state?.configured)
              && (item.sync_status === 'local_ahead' || item.sync_status === 'remote_ahead' || item.sync_status === null)
            const canUpload =
              item.in_project
              && Boolean(state?.configured)
              && (item.sync_status === 'local_only' || item.sync_status === 'remote_removed')
            const canInstall = !item.in_project && item.in_remote && Boolean(state?.configured)
            const isConflict = item.in_project && item.sync_status === 'conflict' && Boolean(state?.configured)
            const openPath = item.project_path ?? item.local_path ?? item.remote_path

            return (
              <div className="library-card glass-soft" key={item.name}>
                <div className="library-card-head">
                  <button
                    type="button"
                    className="library-name clamp"
                    disabled={!openPath}
                    onClick={() => handleOpen(item)}
                  >
                    {item.name}
                  </button>
                  <div className="library-badges">
                    {item.effective_source ? (
                      <span className={`lib-badge source-${item.effective_source}`}>
                        {SOURCE_LABEL[item.effective_source] ?? item.effective_source}
                      </span>
                    ) : item.in_remote ? (
                      <span className="lib-badge source-remote">Remote</span>
                    ) : null}
                    {item.in_project && item.effective_source !== 'project' ? (
                      <span
                        className="lib-badge warn"
                        data-tip={item.shadowed_by ? `Shadowed by ${item.shadowed_by}` : 'Shadowed by a higher-precedence copy'}
                      >
                        Shadowed
                      </span>
                    ) : null}
                    {syncMeta && (item.in_project || item.sync_status === 'invalid') ? (
                      <span className={`lib-badge ${syncMeta.tone}`}>{syncMeta.label}</span>
                    ) : null}
                    {item.warnings.length > 0 ? (
                      <span className="lib-warn-icon" data-tip={item.warnings.join('; ')}>
                        <AlertTriangle size={13} />
                      </span>
                    ) : null}
                  </div>
                </div>

                {item.description ? (
                  <p className="library-desc clamp-2">{item.description}</p>
                ) : null}

                <div className="library-actions">
                  {connected && item.effective_source ? (
                    <button
                      type="button"
                      className="lib-action"
                      disabled={busy}
                      data-tip={item.kind === 'skill' ? `Load into context (/skills ${item.name})` : `Switch persona (/persona ${item.name})`}
                      onClick={() => handleUseInSession(item)}
                    >
                      <Play size={12} />
                      <span>{item.kind === 'skill' ? 'Load' : 'Use'}</span>
                    </button>
                  ) : null}

                  {canInstall ? (
                    <button
                      type="button"
                      className="lib-action primary"
                      disabled={busy}
                      data-tip={`Install into project (.ene/${item.kind}s/)`}
                      onClick={() => handleInstall(item)}
                    >
                      {busy ? <Spinner size={12} /> : <Download size={12} />}
                      <span>Install</span>
                    </button>
                  ) : null}

                  {canSync ? (
                    <button
                      type="button"
                      className={`lib-action ${item.sync_status === 'local_ahead' || item.sync_status === 'remote_ahead' ? 'primary' : ''}`}
                      disabled={busy}
                      data-tip={
                        item.sync_status === 'local_ahead'
                          ? 'Push local changes to library'
                          : item.sync_status === 'remote_ahead'
                            ? 'Pull remote changes into project'
                            : 'Sync with library'
                      }
                      onClick={() => handleUpdate(item, false)}
                    >
                      {busy ? (
                        <Spinner size={12} />
                      ) : item.sync_status === 'local_ahead' ? (
                        <ArrowUpFromLine size={12} />
                      ) : item.sync_status === 'remote_ahead' ? (
                        <ArrowDownToLine size={12} />
                      ) : (
                        <ArrowUpDown size={12} />
                      )}
                      <span>
                        {item.sync_status === 'local_ahead'
                          ? 'Push'
                          : item.sync_status === 'remote_ahead'
                            ? 'Pull'
                            : 'Sync'}
                      </span>
                    </button>
                  ) : null}

                  {canUpload ? (
                    <button
                      type="button"
                      className="lib-action primary"
                      disabled={busy}
                      data-tip="Upload project copy to library"
                      onClick={() => handleUpload(item, false)}
                    >
                      {busy ? <Spinner size={12} /> : <Upload size={12} />}
                      <span>Upload</span>
                    </button>
                  ) : null}

                  {isConflict ? (
                    <>
                      <button
                        type="button"
                        className="lib-action primary"
                        disabled={busy}
                        data-tip="Ask the agent to inspect and merge both copies"
                        onClick={() => handleAskMerge(item)}
                      >
                        <MessageSquarePlus size={12} />
                        <span>Ask agent</span>
                      </button>
                      <button
                        type="button"
                        className="lib-action danger"
                        disabled={busy}
                        data-tip="Replace remote library copy with local tree"
                        onClick={() => setConfirm({ kind: 'force-update', item })}
                      >
                        <ArrowUpFromLine size={12} />
                        <span>Force push</span>
                      </button>
                    </>
                  ) : null}

                  <span className="grow" />

                  <IconButton
                    icon={AtSign}
                    size="sm"
                    label={`Mention ${item.name} in message`}
                    data-tip="Mention in message"
                    onClick={() => onAsk(`${item.name} `)}
                  />

                  {item.in_project ? (() => {
                    const key = `local:${item.kind}:${item.name}`
                    const isArmed = armed === key
                    return (
                      <IconButton
                        icon={Trash2}
                        size="sm"
                        tone="danger"
                        active={isArmed}
                        label={isArmed ? 'Click again to remove local copy' : 'Remove local copy'}
                        disabled={busy}
                        onClick={() => armOrRun(key, () => { void handleRemove(item, 'local') })}
                      />
                    )
                  })() : null}

                  {item.in_remote && state?.configured ? (() => {
                    const key = `remote:${item.kind}:${item.name}`
                    const isArmed = armed === key
                    return (
                      <IconButton
                        icon={CloudOff}
                        size="sm"
                        tone="danger"
                        active={isArmed}
                        label={isArmed ? 'Click again to delete from remote library' : 'Delete from remote library'}
                        disabled={busy}
                        onClick={() => armOrRun(key, () => { void handleRemove(item, 'remote') })}
                      />
                    )
                  })() : null}
                </div>
              </div>
            )
          })
        )}

        {totalIssues > 0 && state ? (
          <details className="library-issues">
            <summary className="small muted">
              <AlertTriangle size={13} />
              <span>{totalIssues} malformed {kind} {totalIssues === 1 ? 'entry' : 'entries'}</span>
            </summary>
            <ul>
              {state.issues.local_errors.map((issue) => (
                <li key={`local:${issue.name}`} className="small">
                  <code>{issue.name}</code> (local): {issue.reason}
                </li>
              ))}
              {state.issues.remote_errors.map((issue) => (
                <li key={`remote:${issue.name}`} className="small">
                  <code>{issue.name}</code> (remote): {issue.reason}
                </li>
              ))}
            </ul>
          </details>
        ) : null}
      </div>

      {/* Confirmation dialog for force-overwrite operations */}
      {confirm ? (
        <Modal
          label={
            confirm.kind === 'force-update'
              ? `Force push ${confirm.item.kind}`
              : `Overwrite remote ${confirm.item.kind}`
          }
          onClose={() => setConfirm(null)}
        >
          <div className="modal-head">
            <h2>
              {confirm.kind === 'force-update' && `Force push '${confirm.item.name}'?`}
              {confirm.kind === 'force-upload' && `Overwrite '${confirm.item.name}' in library?`}
            </h2>
            <span className="grow" />
            <IconButton icon={X} size="sm" label="Close" onClick={() => setConfirm(null)} />
          </div>
          <div className="conflict-body">
            {confirm.kind === 'force-update' ? (
              <p>
                Both the project copy and the remote library copy changed (or lack sync history). Force pushing replaces
                the remote copy with your local tree and discards unmerged remote changes.
              </p>
            ) : (
              <p>
                <code>{confirm.item.name}</code> already exists in the remote library with different contents.
                Uploading with force will overwrite the remote copy.
              </p>
            )}
          </div>
          <div className="modal-foot conflict-foot">
            <button type="button" className="btn" onClick={() => setConfirm(null)}>
              Cancel
            </button>
            <button
              type="button"
              className="btn danger"
              onClick={confirmAction}
            >
              {confirm.kind === 'force-update' && 'Force push'}
              {confirm.kind === 'force-upload' && 'Overwrite remote'}
            </button>
          </div>
        </Modal>
      ) : null}
    </div>
  )
}
