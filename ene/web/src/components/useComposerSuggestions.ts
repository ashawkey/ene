import { useEffect, useState } from 'react'

import { ApiError, pathCompletions, sessionPeers } from '../lib/api'
import { basename } from '../lib/format'
import type { SessionPeer } from '../lib/protocol'
import { shareBase } from '../lib/share'
import { QueryCache, narrowMatches } from '../lib/search'

type Base = { value: string; label: string }
export type Suggestion = Base & (
  | { kind: 'path' | 'command'; detail: string }
  | { kind: 'peer'; peer: SessionPeer }
)

// For partial references, only remove whole word parts confirmed by the row. This keeps
// internal filename punctuation (le.txt) distinct from punctuation in prose.
// Match the terminal's _reference_suffix at the original caret, not at EOL.
export function referenceSuffix(query: string, tail: string, row: Suggestion): number {
  if (!tail || /^\s/.test(tail)) return 0
  if (row.kind === 'peer') {
    // The original address may belong to a different (even offline) peer.
    const address = /^[a-f0-9]{32}(?![\p{L}\p{N}_])/iu.exec(query + tail)
    if (address && query.length < address[0].length) return address[0].length - query.length
  }
  if (!query) return 0
  if (row.kind === 'path') {
    query = query.replaceAll('\\', '/')
    tail = tail.replaceAll('\\', '/')
  }
  const fields = (row.kind === 'peer' ? [row.label, row.peer.cwd] : [row.value.slice(1)]).map((s) => s.toLowerCase())
  if (row.kind === 'peer' && row.peer.peer_id.startsWith(query.toLowerCase())) fields.push(row.peer.peer_id)
  const part = /[^\s\p{L}\p{N}_]*[\p{L}\p{N}_]+/uy
  let end = 0
  while (part.exec(tail) && fields.some((field) => field.includes((query + tail.slice(0, part.lastIndex)).toLowerCase()))) {
    end = part.lastIndex
  }
  if (tail[end] === '/' && fields.some((field) => field.endsWith((query + tail.slice(0, end + 1)).toLowerCase()))) end++
  return end
}

type PeerResult = SessionPeer[] | 'unsupported' | 'unavailable'

const pathCache = new QueryCache<string[]>()
const runtimeId = /^[0-9a-f]{32}$/
const limit = 50

export function useComposerSuggestions(
  sessionId: string, draft: string, cursor: number, commands: Record<string, string>, open: boolean, connected: boolean,
) {
  const head = open ? draft.slice(0, cursor) : ''
  const pathQuery = head.match(/(?:^|\s)@([^\s@]*)$/)?.[1] ?? null
  const hash = shareBase ? null : head.match(/(?:^|\s)#([^\s#]*)$/)?.[1] ?? null
  // Once a full address has been inserted, Enter submits the draft normally.
  const peerQuery = hash !== null && !runtimeId.test(hash.toLowerCase()) ? hash.toLowerCase() : null
  const lookupPeers = connected && peerQuery !== null
  const [directory, setDirectory] = useState<{ session: string; result: PeerResult } | null>(null)
  const [paths, setPaths] = useState<{ session: string; query: string; items: string[] | null } | null>(null)

  // A 409 describes this worker, not a failed lookup. Keep literal Enter
  // available on subsequent opens; recheck on reconnect or session change.
  const unsupported = directory?.session === sessionId && directory.result === 'unsupported'
  // Otherwise take one fresh directory per open picker and filter locally.
  useEffect(() => {
    if (connected && unsupported) return
    setDirectory(null)
    if (!lookupPeers) return
    let current = true
    sessionPeers(sessionId).then(
      (peers) => { if (current) setDirectory({ session: sessionId, result: peers }) },
      (error) => {
        const result = error instanceof ApiError && error.status === 409 ? 'unsupported' : 'unavailable'
        if (current) setDirectory({ session: sessionId, result })
      },
    )
    return () => { current = false }
  }, [lookupPeers, sessionId, connected, unsupported])

  useEffect(() => {
    if (pathQuery === null) return
    const key = `${sessionId}\u0000${pathQuery}`
    const cached = pathCache.get(key)
    if (cached) {
      setPaths({ session: sessionId, query: pathQuery, items: cached })
      return
    }
    let cancelled = false
    const timer = window.setTimeout(() => {
      pathCompletions(sessionId, pathQuery)
        .then((items) => {
          pathCache.set(key, items)
          if (!cancelled) setPaths({ session: sessionId, query: pathQuery, items })
        })
        .catch(() => !cancelled && setPaths({ session: sessionId, query: pathQuery, items: null }))
    }, 50)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [pathQuery, sessionId])

  let suggestions: Suggestion[] = []
  let loading: string | null = null
  let note: string | null = null
  let peerUnanswered = false
  if (peerQuery !== null) {
    const result = directory?.session === sessionId ? directory.result : undefined
    if (!connected || result === 'unavailable') note = 'Peer list unavailable.'
    else if (result === undefined) loading = 'Looking for peers…'
    else if (result === 'unsupported') note = 'This worker does not support peer mentions.'
    else {
      for (const peer of result) {
        if (peer.peer_id === sessionId || !runtimeId.test(peer.peer_id)) continue
        const label = peer.name.trim() || basename(peer.cwd) || 'Unnamed session'
        if (!label.toLowerCase().includes(peerQuery) && !peer.cwd.toLowerCase().includes(peerQuery) && !peer.peer_id.startsWith(peerQuery)) continue
        suggestions.push({ kind: 'peer', label, peer, value: `#${peer.peer_id}` })
        if (suggestions.length === limit) break
      }
      if (!suggestions.length) note = 'No matching peers.'
    }
    peerUnanswered = !!peerQuery && (!connected || result === undefined || result === 'unavailable')
  } else if (pathQuery !== null) {
    const answer = paths?.session === sessionId ? paths : null
    if (answer?.query !== pathQuery) loading = 'Searching files…'
    else if (!answer.items) note = 'File list unavailable.'
    else if (!answer.items.length) note = 'No matching files.'
    // While waiting for a refined query, show matching rows from its prefix.
    const items = answer?.items && narrowMatches(answer.items, (item) => item.slice(1), answer.query, pathQuery)
    if (items && !(items.length === 1 && items[0] === `@${pathQuery}`)) {
      suggestions = items.slice(0, limit).map((value) => ({
        value, label: value.slice(1), detail: value.endsWith('/') ? 'folder' : 'file', kind: 'path',
      }))
    }
  } else if (open && /^\/[\w:-]*$/.test(draft)) {
    const query = draft.slice(1).toLowerCase()
    const list = Object.entries(commands)
      .filter(([name]) => name.toLowerCase().includes(query))
      .sort(([a], [b]) => Number(!a.toLowerCase().startsWith(query)) - Number(!b.toLowerCase().startsWith(query)) || a.localeCompare(b))
    if (!(list.length === 1 && `/${list[0][0]}` === draft)) {
      suggestions = list.slice(0, limit).map(([name, detail]) => ({ value: `/${name}`, label: `/${name}`, detail, kind: 'command' }))
    }
  }
  return { query: pathQuery ?? hash, suggestions, loading, note, peerUnanswered }
}
