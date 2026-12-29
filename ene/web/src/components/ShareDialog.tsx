import { Clock3, Eye, Link2, Link2Off, List, ListX, MessageSquare, Plus, RotateCw, Search, Share2, ShieldCheck, Terminal, Users, X } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'

import { ApiError, createShare, errorMessage, listShares, revokeShare, type Share } from '../lib/api'
import { sessionTitle } from '../lib/format'
import type { SessionSummary } from '../lib/protocol'
import type { ShareMode } from '../lib/share'
import { CopyButton } from './Markdown'
import { IconButton, LoadingHint, Modal, Spinner } from './ui'

type Member = [id: string, epoch: string]
// A non-null read identifies the revalidation that must finish before showing these scopes.
type ShareList = { key: string; items: Share[]; urls: Map<string, string>; read: symbol | null; loadError?: string }

// Only creation supplies a URL. An authoritative snapshot can retain it, never recreate it.
function withActiveShares(list: ShareList, items: Share[]): ShareList {
  const now = Date.now()
  const active = items.filter((share) => share.expires_at * 1000 > now)
  const urls = new Map<string, string>()
  for (const { id } of active) {
    const url = list.urls.get(id)
    if (url) urls.set(id, url)
  }
  return { ...list, items: active, urls }
}

const MAX_SESSIONS = 16
const modes = {
  read: { label: 'Read-only', icon: Eye },
  collab: { label: 'Collaborator', icon: Users },
}
const expires = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })

function ShareEntry({ share, titles, url, pending, onRevoke }: {
  share: Share
  titles: Map<string, string>
  url?: string
  pending: string | null
  onRevoke: (id: string) => void
}) {
  const { icon: Icon, label } = modes[share.mode]
  const expiry = new Date(share.expires_at * 1000)
  return <li>
    <div className="share-entry">
      <Icon size={16} /><strong>{label}</strong><code title={share.id}>#{share.id.slice(0, 6)}</code>
      <span className="grow" /><IconButton icon={Link2Off} tone="danger" size="sm" label={`Revoke link ${share.id}`} data-tip="Revoke link" disabled={pending !== null} busy={pending === share.id} onClick={() => onRevoke(share.id)} />
    </div>
    <ul className="share-scope" aria-label="Shared sessions">
      {share.session_ids.map((id) => <li key={id} title={id}>{titles.get(id) ?? id}</li>)}
    </ul>
    <time className="share-expiry" dateTime={expiry.toISOString()} title={expiry.toLocaleString()}>Expires {expires.format(expiry)}</time>
    {url && <div className="field share-result">
      <label className="field-label" htmlFor={`created-link-${share.id}`}><Link2 size={13} />Copy before closing</label>
      <div className="input-row">
        <input id={`created-link-${share.id}`} aria-label="New share link" value={url} readOnly onFocus={(e) => e.target.select()} />
        <CopyButton label="Copy share link" text={url} />
      </div>
    </div>}
  </li>
}

export function ShareDialog({ sessions, initialId, onClose }: {
  sessions: SessionSummary[]
  initialId: string | null
  onClose: () => void
}) {
  const titles = new Map(sessions.map((s) => [s.id, sessionTitle(s)]))
  const epochs = new Map(sessions.map((s) => [s.id, s.share_epoch ?? '']))
  const memberKey = JSON.stringify([...epochs].sort(([a], [b]) => a.localeCompare(b)))
  const [selected, setSelected] = useState<Member[]>(() => {
    const epoch = initialId && epochs.get(initialId)
    return initialId && epoch ? [[initialId, epoch]] : []
  })
  const [query, setQuery] = useState('')
  const [mode, setMode] = useState<ShareMode>('read')
  const [listing, setListing] = useState<ShareList>(() => ({ key: memberKey, items: [], urls: new Map(), read: Symbol() }))
  const [error, setError] = useState('')
  const [pending, setPending] = useState<string | null>(null)
  const busy = pending !== null

  // Only opening the dialog seeds a selection. A returning or replaced session needs a new check.
  const members = selected.filter(([id, epoch]) => epochs.get(id) === epoch)
  if (members.length !== selected.length) setSelected(members)
  const ids = members.map(([id]) => id)

  // A global listing contains IDs, not epochs. Invalidate it before rendering new session titles.
  if (listing.key !== memberKey) setListing({ ...listing, key: memberKey, read: Symbol(), loadError: undefined })
  const { read, loadError } = listing
  const shares = read ? null : listing.items
  const needle = query.trim().toLowerCase()
  const matches = [...titles].filter(([id, title]) => title.toLowerCase().includes(needle) || id.toLowerCase().includes(needle))

  const revalidate = useCallback(() => {
    setListing((list) => ({ ...withActiveShares(list, list.items), read: Symbol(), loadError: undefined }))
  }, [])
  useEffect(() => {
    const visible = () => { if (document.visibilityState === 'visible') revalidate() }
    window.addEventListener('focus', revalidate)
    document.addEventListener('visibilitychange', visible)
    return () => {
      window.removeEventListener('focus', revalidate)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [revalidate])
  useEffect(() => {
    const nextExpiry = Math.min(...listing.items.map((item) => item.expires_at * 1000))
    if (!Number.isFinite(nextExpiry)) return
    const delay = Math.min(Math.max(0, Math.ceil(nextExpiry - Date.now())), 2 ** 31 - 1)
    const timer = window.setTimeout(revalidate, delay)
    return () => window.clearTimeout(timer)
  }, [listing.items, revalidate])
  useEffect(() => {
    // Hide invalidated scopes immediately, but defer their read until any write settles.
    if (busy || !read || loadError !== undefined) return
    let current = true
    listShares().then(
      (items) => {
        if (current) setListing((list) => list.read === read ? { ...withActiveShares(list, items), read: null } : list)
      },
      (exc) => {
        if (current) setListing((list) => list.read === read ? { ...list, loadError: errorMessage(exc) } : list)
      },
    )
    return () => { current = false }
  }, [busy, read, loadError])

  const create = async () => {
    if (!ids.length || ids.length > MAX_SESSIONS || busy || shares === null) return
    setPending('create')
    setError('')
    try {
      const { token, ...share } = await createShare(ids, mode, Object.fromEntries(members))
      const url = `${location.origin}/s/${share.id}/#${token}`
      setListing((list) => withActiveShares({ ...list, urls: new Map(list.urls).set(share.id, url) }, [share, ...list.items]))
    } catch (exc) {
      setError(errorMessage(exc))
    } finally {
      setPending(null)
    }
  }
  const revoke = async (id: string) => {
    setPending(id)
    setError('')
    try {
      await revokeShare(id)
    } catch (exc) {
      if (!(exc instanceof ApiError && exc.status === 404)) {
        setError(errorMessage(exc))
        return
      }
      // Already gone (e.g. another tab revoked it). Check the other grants too.
      revalidate()
    } finally {
      setPending(null)
    }
    setListing((list) => withActiveShares(list, list.items.filter((item) => item.id !== id)))
  }

  // Don't reopen on an old list (or lose a new token) while a mutation is still on the wire.
  const close = () => { if (!busy) onClose() }
  return (
    <Modal label="Share sessions" onClose={close} className="share-modal">
      <div className="modal-head">
        <Share2 size={18} /><h2>Share sessions</h2><span className="grow" />
        <IconButton icon={X} size="sm" label="Close" disabled={busy} onClick={close} />
      </div>
      <div className="share-body">
        <section aria-label="Live sessions" className="share-picker">
          <div className="share-picker-head">
            <h3 className="field-label"><MessageSquare size={14} />Live sessions</h3>
            <span className="pill-mini" aria-live="polite">{ids.length}/{MAX_SESSIONS} selected</span>
            <span className="grow" /><IconButton icon={ListX} size="sm" label="Clear selection" disabled={busy || !ids.length} onClick={() => setSelected([])} />
          </div>
          <label className="filter"><Search size={14} />
            <input type="search" aria-label="Search sessions" placeholder="Search by name or ID" value={query} onChange={(e) => setQuery(e.target.value)} />
          </label>
          <div className="share-options">
            {matches.map(([id, title]) => {
              const checked = ids.includes(id)
              const epoch = epochs.get(id)
              const reasonId = epoch ? undefined : `share-unavailable-${id}`
              return <label key={id} className="share-option">
                <input type="checkbox" aria-label={title} aria-describedby={reasonId} checked={checked}
                  disabled={!epoch || busy || (!checked && ids.length >= MAX_SESSIONS)} onChange={() => {
                    if (checked) setSelected(members.filter(([sid]) => sid !== id))
                    else if (epoch) setSelected([...members, [id, epoch]])
                  }} />
                <span className="share-option-text">
                  <span className="clamp" title={title}>{title}</span>{id !== title && <code className="clamp" title={id}>{id}</code>}
                  {!epoch && <small id={reasonId} className="muted">Cannot share: session identity is unavailable.</small>}
                </span>
              </label>
            })}
            {!matches.length && <p className="share-empty">{sessions.length ? 'No matching sessions.' : 'No live sessions.'}</p>}
          </div>
        </section>
        <div className="share-manager">
          <fieldset className="share-access" disabled={busy} aria-describedby="share-access-note">
            <legend className="field-label"><ShieldCheck size={14} />Access</legend>
            <div className="settings-pills two">
              {(['read', 'collab'] as const).map((value) => {
                const { label, icon: Icon } = modes[value]
                return <label key={value} className={`settings-pill ${mode === value ? 'selected' : ''}`}>
                  <input type="radio" name="share-mode" checked={mode === value} onChange={() => setMode(value)} />
                  <Icon size={15} />{label}
                </label>
              })}
            </div>
            <p className={`share-note ${mode === 'collab' ? 'caution' : ''}`} id="share-access-note" role="note">
              {mode === 'collab' ? <><Terminal size={14} />Anyone with the link gets shell access. Trusted people only.</> : <><Link2 size={14} />Anyone with the link can read the chat and tool output.</>}
            </p>
          </fieldset>
          <div className="share-create">
            <span className="muted"><Clock3 size={14} />Expires in 24h</span>
            <button type="button" className="btn primary" disabled={!ids.length || busy || shares === null} onClick={create}>
              {pending === 'create' ? <Spinner size={15} /> : <Plus size={15} />}Create link
            </button>
          </div>
          {(loadError || error) && <p className="form-error" role="alert">{loadError || error}</p>}
          <section aria-label="Active links" className="share-links">
            <h3 className="field-label"><List size={14} />Active links{shares && <span className="pill-mini">{shares.length}</span>}</h3>
            {shares === null ? (loadError !== undefined ? <IconButton icon={RotateCw} size="sm" label="Retry loading links" onClick={revalidate} /> : <LoadingHint>Loading links…</LoadingHint>) : shares.length ? (
              <ul className="share-list">{shares.map((share) => <ShareEntry key={share.id} share={share} titles={titles} url={listing.urls.get(share.id)} pending={pending} onRevoke={revoke} />)}</ul>
            ) : <p className="share-empty">No active links.</p>}
          </section>
        </div>
      </div>
    </Modal>
  )
}
