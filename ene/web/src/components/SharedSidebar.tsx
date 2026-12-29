import { X } from 'lucide-react'
import { useState, type RefObject } from 'react'

import { sessionTitle } from '../lib/format'
import type { SessionSummary } from '../lib/protocol'
import type { LinkStatus } from '../lib/socket'
import { matchesSession, SessionRow, SessionSearch, SidebarFooter } from './Sidebar'
import { IconButton, StateIcon } from './ui'

/** No hub-wide navigation here. The scoped control channel supplies these rows. */
export function SharedSidebar({ sessions, activeId, unread, onSelect, open, onClose, busy, actions, status, sound, onSound, onSettings, searchRef }: {
  sessions: SessionSummary[]
  activeId: string | null
  searchRef: RefObject<HTMLInputElement | null>
  unread: Set<string>
  onSelect: (id: string) => void
  busy: boolean
  actions?: { attach: (id: string) => void; detach: (id: string) => void; end: (id: string) => void }
  open: boolean
  onClose: () => void
  status: LinkStatus
  sound: boolean
  onSound: () => void
  onSettings: () => void
}) {
  const [filter, setFilter] = useState('')
  const needle = filter.trim().toLowerCase()
  const visible = sessions.filter((session) => matchesSession(session, needle))
  return <>
    <div className={`sidebar-scrim ${open ? 'open' : ''}`} onClick={onClose} />
    <nav className={`sidebar glass ${open ? 'open' : ''}`} aria-label="Shared sessions">
      <div className="sidebar-head">
        <img src="/favicon.svg" alt="Ene" className="logo" />
        <span className="brand">Shared sessions</span><span className="grow" />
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
        {visible.map((session) => actions ? <SessionRow
          key={session.id} session={session} active={session.id === activeId} unread={unread.has(session.id)} busy={busy}
          onSelect={() => onSelect(session.id)} onAttach={() => actions.attach(session.id)}
          onDetach={() => actions.detach(session.id)} onEnd={() => actions.end(session.id)}
        /> : <div key={session.id} className={`session-row ${session.id === activeId ? 'active' : ''}`}>
          <button type="button" className="session-main" aria-current={session.id === activeId ? 'page' : undefined} onClick={() => onSelect(session.id)}>
            <StateIcon state={session.state} /><span className="session-title clamp">{sessionTitle(session)}</span>
            {unread.has(session.id) && <span className="unread" aria-label="Finished" />}
          </button>
        </div>)}
      </div>
      <SidebarFooter status={status} sound={sound} onSound={onSound} onSettings={onSettings} />
    </nav>
  </>
}
