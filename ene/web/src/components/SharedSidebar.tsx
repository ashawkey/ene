import { Bell, BellOff, PanelLeftClose, PanelLeftOpen, Search, Settings, Users, X } from 'lucide-react'
import { useState, type RefObject } from 'react'

import { basename, sessionTitle } from '../lib/format'
import { MOD_KEY } from '../lib/platform'
import type { SessionSummary } from '../lib/protocol'
import type { LinkStatus } from '../lib/socket'
import { matchesSession, RAIL_LIMIT, SessionRow, SessionSearch, SidebarFooter } from './Sidebar'
import { IconButton, LinkDot, STATE_LABEL, StateIcon } from './ui'

/** No hub-wide navigation here. The scoped control channel supplies these rows. */
export function SharedSidebar({
  sessions,
  host,
  activeId,
  unread,
  onSelect,
  open,
  onClose,
  rail,
  onToggleRail,
  busy,
  actions,
  status,
  sound,
  onSound,
  onSettings,
  searchRef,
}: {
  sessions: SessionSummary[]
  /** Hub machine name shown in the sidebar header. */
  host: string
  activeId: string | null
  searchRef: RefObject<HTMLInputElement | null>
  unread: Set<string>
  onSelect: (id: string) => void
  busy: boolean
  actions?: { attach: (id: string) => void; detach: (id: string) => void; end: (id: string) => void }
  open: boolean
  onClose: () => void
  /** Collapsed to a narrow icon rail (wide screens only). */
  rail: boolean
  onToggleRail: () => void
  status: LinkStatus
  sound: boolean
  onSound: () => void
  onSettings: () => void
}) {
  const [filter, setFilter] = useState('')
  const needle = filter.trim().toLowerCase()
  const visible = sessions.filter((session) => matchesSession(session, needle))

  if (rail) {
    return (
      <nav className="sidebar rail glass" aria-label="Shared sessions">
        <IconButton icon={PanelLeftOpen} label={`Expand sidebar (${MOD_KEY}B)`} onClick={onToggleRail} />
        <IconButton
          icon={Search}
          label={`Search sessions (${MOD_KEY}K)`}
          onClick={() => {
            onToggleRail()
            window.setTimeout(() => searchRef.current?.focus(), 30)
          }}
        />
        <div className="rail-list">
          {sessions.slice(0, RAIL_LIMIT).map((session) => {
            const owned = session.attached_by === 'web'
            const terminal = session.attached_by === 'terminal'
            const canAttach = Boolean(actions) && !owned && !terminal
            const title = sessionTitle(session)
            return (
              <button
                key={session.id}
                type="button"
                className={`rail-item ${session.id === activeId ? 'active' : ''} ${owned ? 'owned' : ''}`}
                disabled={busy || (Boolean(actions) && terminal)}
                onClick={() => (canAttach ? actions!.attach(session.id) : onSelect(session.id))}
                data-tip={`${title}${session.cwd ? ` · ${basename(session.cwd)}` : ''} · ${STATE_LABEL[session.state] ?? session.state}${canAttach ? ' · click to attach' : terminal && actions ? ' · attached in a terminal' : ''}`}
                aria-label={title}
              >
                <span className="rail-initial">{title.slice(0, 2)}</span>
                <span className="rail-state"><StateIcon state={session.state} size={11} /></span>
                {unread.has(session.id) ? <span className="unread rail-unread" /> : null}
              </button>
            )
          })}
          {sessions.length > RAIL_LIMIT ? (
            <button type="button" className="rail-more" onClick={onToggleRail} data-tip="Show all sessions">
              +{sessions.length - RAIL_LIMIT}
            </button>
          ) : null}
        </div>
        <span className="grow" />
        <LinkDot status={status} />
        <IconButton icon={sound ? Bell : BellOff} size="sm" label={sound ? 'Sound: on' : 'Sound: off'} onClick={onSound} />
        <IconButton icon={Settings} size="sm" label="Settings" onClick={onSettings} />
      </nav>
    )
  }

  return <>
    <div className={`sidebar-scrim ${open ? 'open' : ''}`} onClick={onClose} />
    <nav className={`sidebar glass ${open ? 'open' : ''}`} aria-label="Shared sessions">
      <div className="sidebar-head">
        <img src="/favicon.svg" alt="Ene" className="logo" />
        <span className="brand" data-tip={host}>{host}</span>
        <span className="grow" />
        <IconButton icon={PanelLeftClose} label={`Collapse sidebar (${MOD_KEY}B)`} className="hide-narrow" onClick={onToggleRail} />
        <IconButton icon={X} className="show-narrow" label="Close sidebar" onClick={onClose} />
      </div>
      <SessionSearch searchRef={searchRef} value={filter} onChange={setFilter} onEnter={() => {
        const first = visible.find((s) => !actions || s.attached_by !== 'terminal')
        if (!first || busy) return
        if (actions && !first.attached_by) actions.attach(first.id)
        else onSelect(first.id)
      }} />
      <div className="session-groups">
        {needle && !visible.length && <div className="sidebar-empty compact">No matching shared sessions.</div>}
        {visible.map((session) => {
          if (actions) {
            return <SessionRow
              key={session.id} session={session} active={session.id === activeId} unread={unread.has(session.id)} busy={busy}
              onSelect={() => onSelect(session.id)} onAttach={() => actions.attach(session.id)}
              onDetach={() => actions.detach(session.id)} onEnd={() => actions.end(session.id)}
            />
          }
          const active = session.id === activeId
          const owned = session.attached_by === 'web'
          const viewers = owned ? (session.viewers ?? 0) : 0
          const others = Math.max(0, viewers - (active && document.visibilityState !== 'hidden' ? 1 : 0))
          const shared = others > 0
          return <div key={session.id} className={`session-row ${active ? 'active' : ''}`}>
            <button type="button" className="session-main" aria-current={active ? 'page' : undefined} onClick={() => onSelect(session.id)}>
              <StateIcon state={session.state} />
              <span className="session-text">
                <span className="session-title">
                  <span className="clamp">{sessionTitle(session)}</span>
                  {unread.has(session.id) && <span className="unread" aria-label="Finished" />}
                </span>
                {shared ? (
                  <span className="session-sub">
                    <span className="session-viewers" data-tip={`${viewers} ${viewers === 1 ? 'browser' : 'browsers'} viewing`}>
                      <Users size={11} aria-hidden="true" />{viewers}
                    </span>
                  </span>
                ) : null}
              </span>
            </button>
          </div>
        })}
      </div>
      <SidebarFooter status={status} sound={sound} onSound={onSound} onSettings={onSettings} />
    </nav>
  </>
}
