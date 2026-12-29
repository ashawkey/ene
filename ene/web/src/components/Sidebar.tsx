import { Fragment, useEffect, useRef, useState } from 'react'
import { Activity, AlertTriangle, Bell, BellOff, LogOut, Monitor, PanelLeftClose, PanelLeftOpen, Plus, Power, Search, Settings, Share2, Star, Terminal, Unlink, Users, X } from 'lucide-react'
import type { HTMLAttributes, PointerEvent, RefObject } from 'react'

import { basename, sessionTitle } from '../lib/format'
import { MOD_KEY } from '../lib/platform'
import type { SessionSummary, StarredSession } from '../lib/protocol'
import { moveWithinGroup } from '../lib/sessionOrder'
import type { LinkStatus } from '../lib/socket'
import { toast } from '../lib/toast'
import { IconButton, LinkDot, Spinner, STATE_LABEL, StateIcon } from './ui'
import { NO_AUTOFILL } from '../lib/noAutofill'


// The rail does not scroll (it would clip tooltips); the rest is a click away.
export const RAIL_LIMIT = 10
// Pointer travel before a press on a row becomes a drag rather than a click.
const DRAG_THRESHOLD = 4

/** A row drag in progress: `gap` is the insertion point (0..rows) within the group. */
type Drag = { group: number; from: number; gap: number }

export const starredId = (item: Pick<StarredSession, 'workspace' | 'conversation_id'>) =>
  `starred:${item.workspace}\0${item.conversation_id}`

export function matchesSession(session: SessionSummary, needle: string) {
  if (!needle) return true
  return [session.id, session.name, session.title, session.preview, session.cwd, session.model]
    .some((value) => value?.toLowerCase().includes(needle))
}

function matchesStarred(item: StarredSession, needle: string) {
  if (!needle) return true
  return [item.name, item.conversation_id, item.workspace, item.model, item.preview]
    .some((value) => value?.toLowerCase().includes(needle))
}

export function SessionSearch({ searchRef, value, onChange, onEnter }: {
  searchRef: RefObject<HTMLInputElement | null>; value: string; onChange: (text: string) => void; onEnter: () => void
}) {
  return <label className="filter">
    <Search size={14} />
    <input {...NO_AUTOFILL} type="search" aria-label="Search sessions" placeholder={`Search sessions  ${MOD_KEY}K`}
      ref={searchRef} value={value} onChange={(event) => onChange(event.target.value)}
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing) return
        if (event.key === 'Enter') { event.stopPropagation(); onEnter() }
        if (event.key === 'Escape') { event.stopPropagation(); onChange(''); event.currentTarget.blur() }
      }} />
  </label>
}

export function SessionRow({
  session,
  active,
  unread,
  busy,
  onSelect,
  onAttach,
  onDetach,
  onEnd,
  onMove,
  rowClass = '',
  rowProps,
}: {
  session: SessionSummary
  active: boolean
  unread: boolean
  busy: boolean
  onSelect: () => void
  onAttach: () => void
  onDetach: () => void
  onEnd: () => void
  /** Move the row one place up (-1) or down (1) in its group; absent when it cannot move. */
  onMove?: (delta: number) => void
  rowClass?: string
  rowProps?: HTMLAttributes<HTMLDivElement>
}) {
  const [armed, setArmed] = useState<'detach' | 'end' | null>(null)
  // Each arm restarts the disarm delay; an earlier arm's timer must not cut it short.
  const disarm = useRef(0)
  useEffect(() => () => window.clearTimeout(disarm.current), [])
  const arm = (action: 'detach' | 'end') => {
    setArmed(action)
    window.clearTimeout(disarm.current)
    disarm.current = window.setTimeout(() => setArmed(null), 3000)
  }
  const owned = session.attached_by === 'web'
  const terminal = session.attached_by === 'terminal'
  const title = sessionTitle(session)
  const tasks = (session.watchers ?? 0) + (session.background ?? 0)
  const viewers = owned ? (session.viewers ?? 0) : 0
  const others = Math.max(0, viewers - (active && document.visibilityState !== 'hidden' ? 1 : 0))
  const shared = others > 0
  return (
    <div {...rowProps} className={`session-row ${active ? 'active' : ''} ${owned ? 'owned' : ''} ${terminal ? 'locked' : ''} ${rowClass}`}>
      <button
        type="button"
        className="session-main"
        disabled={busy || terminal}
        onClick={owned ? onSelect : onAttach}
        aria-keyshortcuts={onMove ? 'Alt+ArrowUp Alt+ArrowDown' : undefined}
        onKeyDown={(event) => {
          if (!onMove || !event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
          if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
          event.preventDefault()
          onMove(event.key === 'ArrowUp' ? -1 : 1)
        }}
        data-tip={terminal ? 'Attached in a terminal — detach there first' : `${title}${session.cwd ? ` · ${session.cwd}` : ''}${owned ? '' : ' · click to attach'}`}
      >
        <StateIcon state={session.state} />
        <span className="session-text">
          <span className="session-title">
            <span className="clamp">{title}</span>
            {session.starred ? <Star size={11} className="starred-mark" role="img" aria-label="Starred" /> : null}
            {unread ? <span className="unread" aria-label="Finished" /> : null}
          </span>
          {session.cwd || tasks || shared ? (
            <span className="session-sub">
              {session.cwd ? <span className="clamp">{basename(session.cwd)}</span> : null}
              {shared ? (
                <span className="session-viewers" data-tip={`${viewers} ${viewers === 1 ? 'browser' : 'browsers'} viewing`}>
                  <Users size={11} aria-hidden="true" />{viewers}
                </span>
              ) : null}
              {tasks ? (
                <span className="session-tasks" data-tip="Background processes">
                  <Activity size={11} strokeWidth={2.2} aria-hidden="true" />{tasks}
                </span>
              ) : null}
            </span>
          ) : null}
        </span>
        {busy ? <Spinner size={13} /> : terminal ? <Terminal size={13} className="session-meta" aria-hidden="true" /> : null}
      </button>
      {/* Floats over the row's end on hover instead of reserving width. */}
      <span className={`row-actions ${armed ? 'armed' : ''}`}>
        {owned ? (
          <IconButton
            icon={Unlink}
            size="sm"
            tone={armed === 'detach' ? 'danger' : undefined}
            className={`row-action ${armed === 'detach' ? 'armed' : ''}`}
            label={armed === 'detach' ? `Click again to detach (${viewers} viewing)` : 'Detach (keeps running)'}
            active={armed === 'detach'}
            disabled={busy}
            onClick={() => {
              if (!shared || armed === 'detach') {
                setArmed(null)
                window.clearTimeout(disarm.current)
                onDetach()
              } else {
                arm('detach')
                toast(
                  `${others === 1 ? 'Another browser is' : `${others} other browsers are`} viewing this session — click Detach again to confirm.`,
                  'info',
                )
              }
            }}
          />
        ) : null}
        {!terminal ? (
          <IconButton
            icon={Power}
            size="sm"
            tone="danger"
            className={`row-action ${armed === 'end' ? 'armed' : ''}`}
            label={armed === 'end' ? (shared ? `Click again to end session (${viewers} viewing)` : 'Click again to end session') : 'End session'}
            active={armed === 'end'}
            disabled={busy}
            onClick={() => {
              if (armed === 'end') {
                setArmed(null)
                window.clearTimeout(disarm.current)
                onEnd()
              } else {
                arm('end')
                if (shared) {
                  toast(
                    `${others === 1 ? 'Another browser is' : `${others} other browsers are`} viewing this session — click End again to confirm.`,
                    'info',
                  )
                }
              }
            }}
          />
        ) : null}
      </span>
    </div>
  )
}

function StarredRow({
  item,
  busy,
  onResume,
}: {
  item: StarredSession
  busy: boolean
  onResume: () => void
}) {
  const title = item.name || item.conversation_id.slice(0, 12)
  const tip = item.available
    ? `${item.workspace}${item.preview ? ` · ${item.preview}` : ''} · Click to resume`
    : `Saved history not found in ${item.workspace}`
  return (
    <div className={`session-row starred-stopped ${item.available ? '' : 'unavailable'}`}>
      <button
        type="button"
        className="session-main"
        disabled={busy || !item.available}
        onClick={onResume}
        data-tip={tip}
      >
        {item.available ? (
          <Star size={14} className="starred-icon" aria-hidden="true" />
        ) : (
          <AlertTriangle size={14} className="state-icon unavailable-icon" aria-hidden="true" />
        )}
        <span className="session-text">
          <span className="session-title">
            <span className="clamp">{title}</span>
          </span>
          {item.workspace ? <span className="session-sub"><span className="clamp">{basename(item.workspace)}</span></span> : null}
        </span>
        {busy ? <Spinner size={13} /> : null}
      </button>
    </div>
  )
}

export function SidebarFooter({ status, sound, onSound, onSettings, onLogout }: {
  status: LinkStatus; sound: boolean; onSound: () => void; onSettings: () => void; onLogout?: () => void
}) {
  return <div className="sidebar-foot">
    <LinkDot status={status} /><span className="grow" />
    <IconButton icon={sound ? Bell : BellOff} size="sm" label={sound ? 'Sound: on' : 'Sound: off'} onClick={onSound} />
    <IconButton icon={Settings} size="sm" label="Settings" onClick={onSettings} />
    {onLogout && <IconButton icon={LogOut} size="sm" label="Sign out" onClick={onLogout} />}
  </div>
}

export function Sidebar({
  sessions,
  starred = [],
  host,
  activeId,
  unread,
  busyId,
  open,
  status,
  searchRef,
  rail,
  onToggleRail,
  onClose,
  onSelect,
  onAttach,
  onDetach,
  onEnd,
  onReorder,
  onResumeStarred,
  onNew,
  onShare,
  sound,
  onSound,
  onSettings,
  onLogout,
}: {
  sessions: SessionSummary[]
  starred?: StarredSession[]
  /** Hub machine name shown in place of the product name. */
  host: string
  activeId: string | null
  unread: Set<string>
  busyId: string | null
  open: boolean
  status: LinkStatus
  searchRef: RefObject<HTMLInputElement | null>
  /** Collapsed to a narrow icon rail (wide screens only). */
  rail: boolean
  onToggleRail: () => void
  onClose: () => void
  onSelect: (id: string) => void
  onAttach: (id: string) => void
  onDetach: (id: string) => void
  onEnd: (id: string) => void
  /** The full new session order (every id) after a row was moved. */
  onReorder: (ids: string[]) => void
  onResumeStarred?: (item: StarredSession) => void
  onNew: () => void
  onShare: () => void
  /** Play notification sounds for completed work and new questions. */
  sound: boolean
  onSound: () => void
  onSettings: () => void
  onLogout: () => void
}) {
  const [filter, setFilter] = useState('')
  const needle = filter.trim().toLowerCase()
  const visible = sessions.filter((session) => matchesSession(session, needle))
  const visibleStarred = starred.filter((item) => matchesStarred(item, needle))
  const groups: Array<[string, SessionSummary[]]> = [
    ['Open here', visible.filter((session) => session.attached_by === 'web')],
    ['Available', visible.filter((session) => !session.attached_by)],
    ['In a terminal', visible.filter((session) => session.attached_by && session.attached_by !== 'web')],
  ]
  const [drag, setDrag] = useState<Drag | null>(null)
  // The press that may become a drag; `active` once it has moved far enough,
  // `cancelled` after Escape (the release then only swallows the click).
  const press = useRef<{ group: number; from: number; x: number; y: number; gap: number; active: boolean; cancelled: boolean } | null>(null)
  // A drag ends with a click on the row, which must not attach or select.
  const swallowClick = useRef(false)
  const sections = useRef<Array<HTMLElement | null>>([])
  // The row moved from the keyboard, refocused once it re-renders in place.
  const refocus = useRef<string | null>(null)
  useEffect(() => {
    const id = refocus.current
    if (!id) return
    refocus.current = null
    sections.current
      .map((section) => section?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"] .session-main`))
      .find(Boolean)
      ?.focus()
  }, [sessions])
  // Groups are rearranged whole: not while filtered or busy, and never in a terminal.
  const movable = (group: number) => group < 2 && !needle && busyId === null && groups[group][1].length > 1
  const move = (group: number, from: number, to: number) => {
    if (from === to) return
    const items = groups[group][1].map((session) => session.id)
    onReorder(moveWithinGroup(sessions.map((session) => session.id), items, from, to))
  }
  useEffect(() => {
    if (!drag) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || !press.current) return
      event.preventDefault()
      event.stopPropagation()
      press.current.cancelled = true
      setDrag(null)
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [drag])
  const dragRow = (group: number, index: number) => {
    const count = groups[group][1].length
    // No marker where the drop would leave the row in place.
    const marked = drag && drag.group === group && drag.gap !== drag.from && drag.gap !== drag.from + 1
    const rowClass = [
      drag && drag.group === group && drag.from === index ? 'dragging' : '',
      marked && drag.gap === index ? 'drop-before' : '',
      marked && drag.gap === count && index === count - 1 ? 'drop-after' : '',
    ].join(' ')
    const rowProps: HTMLAttributes<HTMLDivElement> & { 'data-id': string } = {
      'data-id': groups[group][1][index].id,
      onPointerDown: (event: PointerEvent<HTMLDivElement>) => {
        if (event.pointerType !== 'mouse' || event.button !== 0 || !movable(group)) return
        if ((event.target as Element).closest('.row-action')) return
        press.current = { group, from: index, x: event.clientX, y: event.clientY, gap: index, active: false, cancelled: false }
      },
      onPointerMove: (event: PointerEvent<HTMLDivElement>) => {
        const current = press.current
        if (!current || current.cancelled || current.group !== group) return
        // Released outside the rows before the drag started.
        if (!(event.buttons & 1)) {
          press.current = null
          return
        }
        if (!current.active) {
          if (Math.hypot(event.clientX - current.x, event.clientY - current.y) < DRAG_THRESHOLD) return
          current.active = true
          event.currentTarget.setPointerCapture?.(event.pointerId)
        }
        const rows = [...(sections.current[group]?.querySelectorAll('.session-row') ?? [])]
        let gap = rows.length
        for (const [i, row] of rows.entries()) {
          const rect = row.getBoundingClientRect()
          if (event.clientY < rect.top + rect.height / 2) {
            gap = i
            break
          }
        }
        current.gap = gap
        setDrag((value) => (value?.gap === gap ? value : { group, from: current.from, gap }))
      },
      onPointerUp: () => {
        const current = press.current
        press.current = null
        setDrag(null)
        if (!current?.active) return
        swallowClick.current = true
        // A release that produces no click must not swallow a later one.
        window.setTimeout(() => { swallowClick.current = false }, 0)
        if (!current.cancelled) move(group, current.from, current.gap > current.from ? current.gap - 1 : current.gap)
      },
      onPointerCancel: () => {
        press.current = null
        setDrag(null)
      },
      onClickCapture: (event) => {
        if (!swallowClick.current) return
        swallowClick.current = false
        event.preventDefault()
        event.stopPropagation()
      },
    }
    return { rowClass, rowProps }
  }
  if (rail) {
    const listed = [
      ...sessions.filter((session) => session.attached_by === 'web'),
      ...sessions.filter((session) => !session.attached_by),
    ]
    return (
      <nav className="sidebar rail glass" aria-label="Sessions">
        <IconButton icon={PanelLeftOpen} label={`Expand sidebar (${MOD_KEY}B)`} onClick={onToggleRail} />
        <IconButton icon={Plus} label="New session" onClick={onNew} />
        <IconButton icon={Share2} label="Share sessions" onClick={onShare} />
        <IconButton
          icon={Search}
          label={`Search sessions (${MOD_KEY}K)`}
          onClick={() => {
            onToggleRail()
            window.setTimeout(() => searchRef.current?.focus(), 30)
          }}
        />
        <div className="rail-list">
          {listed.slice(0, RAIL_LIMIT).map((session, index) => {
            const owned = session.attached_by === 'web'
            const title = sessionTitle(session)
            // Divide sessions open here from detached ones.
            const divider = !owned && index > 0 && listed[index - 1].attached_by === 'web'
            return (
              <Fragment key={session.id}>
              {divider ? <span className="rail-divider" role="separator" aria-label="Detached sessions" /> : null}
              <button
                type="button"
                className={`rail-item ${session.id === activeId ? 'active' : ''} ${owned ? 'owned' : ''}`}
                disabled={busyId !== null}
                onClick={() => (owned ? onSelect(session.id) : onAttach(session.id))}
                data-tip={`${title}${session.cwd ? ` · ${basename(session.cwd)}` : ''} · ${STATE_LABEL[session.state] ?? session.state}${owned ? '' : ' · click to attach'}`}
                aria-label={title}
              >
                <span className="rail-initial">{title.slice(0, 2)}</span>
                <span className="rail-state"><StateIcon state={session.state} size={11} /></span>
                {unread.has(session.id) ? <span className="unread rail-unread" /> : null}
              </button>
              </Fragment>
            )
          })}
          {listed.length > RAIL_LIMIT ? (
            <button type="button" className="rail-more" onClick={onToggleRail} data-tip="Show all sessions">
              +{listed.length - RAIL_LIMIT}
            </button>
          ) : null}
        </div>
        <span className="grow" />
        <LinkDot status={status} />
        <IconButton icon={sound ? Bell : BellOff} size="sm" label={sound ? 'Sound: on' : 'Sound: off'} onClick={onSound} />
        <IconButton icon={Settings} size="sm" label="Settings" onClick={onSettings} />
        <IconButton icon={LogOut} size="sm" label="Sign out" onClick={onLogout} />
      </nav>
    )
  }
  return (
    <>
      <div className={`sidebar-scrim ${open ? 'open' : ''}`} onClick={onClose} />
      <nav className={`sidebar glass ${open ? 'open' : ''}`} aria-label="Sessions">
        <div className="sidebar-head">
          <img src="/favicon.svg" alt="" className="logo" />
          <span className="brand" data-tip={host}>{host}</span>
          <span className="grow" />
          <IconButton icon={Plus} label="New session" onClick={onNew} />
          <IconButton icon={Share2} label="Share sessions" onClick={onShare} />
          <IconButton icon={PanelLeftClose} label={`Collapse sidebar (${MOD_KEY}B)`} className="hide-narrow" onClick={onToggleRail} />
          <IconButton icon={X} label="Close" className="show-narrow" onClick={onClose} />
        </div>
        <SessionSearch searchRef={searchRef} value={filter} onChange={setFilter} onEnter={() => {
          const [first] = [...groups[0][1], ...groups[1][1]]
          if (first?.attached_by === 'web') onSelect(first.id)
          else if (first) onAttach(first.id)
          else {
            const firstStarred = visibleStarred.find((item) => item.available)
            if (firstStarred && onResumeStarred) onResumeStarred(firstStarred)
          }
        }} />
        <div className={`session-groups ${drag ? 'reordering' : ''}`}>
          {sessions.length === 0 ? (
            <div className={`sidebar-empty ${visibleStarred.length ? 'compact' : ''}`}>
              <Monitor size={22} strokeWidth={1.4} />
              <span>No live sessions</span>
              <button type="button" className="btn primary" onClick={onNew}><Plus size={15} />New session</button>
            </div>
          ) : null}
          {groups.map(([label, items], group) => items.length ? (
            <section key={label} ref={(node) => { sections.current[group] = node }}>
              <h3>{label}<span>{items.length}</span></h3>
              {items.map((session, index) => (
                <SessionRow
                  {...dragRow(group, index)}
                  onMove={movable(group) ? (delta) => {
                    refocus.current = session.id
                    move(group, index, Math.max(0, Math.min(items.length - 1, index + delta)))
                  } : undefined}
                  key={session.id}
                  session={session}
                  active={session.id === activeId}
                  unread={unread.has(session.id)}
                  busy={busyId === session.id}
                  onSelect={() => onSelect(session.id)}
                  onAttach={() => onAttach(session.id)}
                  onDetach={() => onDetach(session.id)}
                  onEnd={() => onEnd(session.id)}
                />
              ))}
            </section>
          ) : null)}
          {visibleStarred.length ? (
            <section key="Starred">
              <h3>Starred<span>{visibleStarred.length}</span></h3>
              {visibleStarred.map((item) => {
                const key = starredId(item)
                return (
                  <StarredRow
                    key={key}
                    item={item}
                    busy={busyId === key}
                    onResume={() => onResumeStarred?.(item)}
                  />
                )
              })}
            </section>
          ) : null}
        </div>
        <SidebarFooter status={status} sound={sound} onSound={onSound} onSettings={onSettings} onLogout={onLogout} />
      </nav>
    </>
  )
}
