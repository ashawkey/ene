import {
  ArrowDown,
  Bot,
  ChevronRight,
  ChevronsUp,
  CircleCheck,
  CircleX,
  ListFilter,
  MessagesSquare,
  RefreshCw,
  ScrollText,
  Square,
  SquareTerminal,
  WrapText,
  X,
} from 'lucide-react'
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { stripAnsi } from '../lib/ansi'
import { errorMessage, stopProcess } from '../lib/api'
import { bytes, compactNumber, duration } from '../lib/format'
import type { JsonToken } from '../lib/jsonLine'
import { jsonLineTokens } from '../lib/jsonLine'
import { NO_AUTOFILL } from '../lib/noAutofill'
import type { LogWindow, SubagentResult } from '../lib/processOutput'
import { logLines, logStart, logText, useProcessEvents, useProcessLog } from '../lib/processOutput'
import type { ProcessActivity } from '../lib/protocol'
import { tailStartIndex } from '../lib/timeline'
import { toast } from '../lib/toast'
import { CopyButton } from './Markdown'
import type { TimelineHandle } from './Timeline'
import { Timeline } from './Timeline'
import { AnsiText } from './TimelineItems'
import { Empty, IconButton, Modal, Spinner, useNow } from './ui'

type Mode = 'chat' | 'log'

const LINES_PER_BLOCK = 400
const PIN_DISTANCE = 80
// Top-level timeline nodes mounted initially and prepended per older-history page.
const CHAT_PAGE_NODES = 40

/**
 * Full output of one managed process. Subagents (processes that record agent
 * events) open as a read-only conversation, with the raw log one toggle away.
 */
export const ProcessViewer = memo(function ProcessViewer({
  sessionId,
  workspace,
  process,
  receivedAt,
  connected,
  onClose,
  onOpenFile,
}: {
  sessionId: string
  workspace?: string
  process: ProcessActivity
  /** When *process* was last pushed, to keep a running timer ticking. */
  receivedAt: number
  connected: boolean
  onClose: () => void
  onOpenFile: (path: string) => void
}) {
  const agent = process.kind === 'agent'
  const running = process.status !== 'exited'
  const [mode, setMode] = useState<Mode>(agent ? 'chat' : 'log')
  const showChat = agent && mode === 'chat'
  const [wrap, setWrap] = useState(true)
  const [filter, setFilter] = useState('')
  const [armed, setArmed] = useState(false)
  const [stopping, setStopping] = useState(false)
  const now = useNow(running)
  const elapsed = process.elapsed_seconds + (running ? Math.max(0, (now - receivedAt) / 1000) : 0)

  const log = useProcessLog(sessionId, process.process_id, process.log_bytes ?? 0, connected && !showChat)
  const events = useProcessEvents(sessionId, process.process_id, process.events_bytes ?? 0, connected && showChat)

  // Each arm restarts the disarm delay; an earlier arm's timer must not cut it short.
  const disarm = useRef(0)
  useEffect(() => () => window.clearTimeout(disarm.current), [])
  const stop = async () => {
    if (!armed) {
      setArmed(true)
      window.clearTimeout(disarm.current)
      disarm.current = window.setTimeout(() => setArmed(false), 3000)
      return
    }
    setArmed(false)
    setStopping(true)
    try {
      await stopProcess(sessionId, process.process_id)
    } catch (exc) {
      toast(errorMessage(exc, 'Could not stop the process.'))
    } finally {
      setStopping(false)
    }
  }

  const status = running
    ? 'running'
    : process.exit_code === null || process.exit_code === undefined ? 'exited' : `exited (${process.exit_code})`
  const failed = !running && typeof process.exit_code === 'number' && process.exit_code !== 0
  const Icon = agent ? Bot : SquareTerminal

  return (
    <Modal onClose={onClose} className="viewer proc-viewer" label={`Process ${process.label}`}>
      <div className="viewer-head">
        <Icon size={16} />
        <div className="viewer-title">
          <span className="clamp">{process.label}</span>
          <span className="muted small">
            <span className={running ? 'ok' : failed ? 'fail' : ''}>{status}</span>
            {' · '}{duration(elapsed)}{' · '}#{process.process_id}
            {process.log_bytes ? ` · ${bytes(process.log_bytes)}` : ''}
          </span>
        </div>
        <span className="grow" />
        {agent ? (
          <div className="segmented" role="tablist" aria-label="View">
            <button type="button" role="tab" aria-selected={showChat} className={showChat ? 'on' : ''} onClick={() => setMode('chat')} data-tip="Conversation">
              <MessagesSquare size={14} />
            </button>
            <button type="button" role="tab" aria-selected={!showChat} className={!showChat ? 'on' : ''} onClick={() => setMode('log')} data-tip="Raw log">
              <ScrollText size={14} />
            </button>
          </div>
        ) : null}
        {!showChat ? (
          <>
            <label className="log-filter" data-tip="Show only matching lines">
              <ListFilter size={14} />
              <input {...NO_AUTOFILL} value={filter} placeholder="Filter" aria-label="Filter lines" onChange={(event) => setFilter(event.target.value)} />
            </label>
            <IconButton icon={WrapText} size="sm" label={wrap ? 'Disable line wrap' : 'Wrap lines'} active={wrap} onClick={() => setWrap(!wrap)} />
            <CopyButton text={() => stripAnsi(logText(log.log))} label="Copy loaded output" />
          </>
        ) : null}
        {running ? (
          <IconButton
            icon={Square}
            size="sm"
            tone="danger"
            active={armed}
            busy={stopping}
            disabled={!connected}
            label={armed ? 'Click again to stop' : 'Stop process'}
            onClick={stop}
          />
        ) : null}
        <IconButton icon={X} size="sm" label="Close" onClick={onClose} />
      </div>
      {process.command ? <ProcessCommand command={process.command} /> : null}
      <div className="proc-body">
        {showChat ? (
          <ChatView
            view={events.feed.view}
            workspace={workspace}
            result={events.feed.result}
            loaded={events.loaded}
            running={running}
            error={events.error}
            onRetry={events.retry}
            onOpenFile={onOpenFile}
          />
        ) : (
          <LogView
            log={log.log}
            total={process.log_bytes ?? 0}
            wrap={wrap}
            filter={filter}
            error={log.error}
            onRetry={log.retry}
            onLoadEarlier={log.loadEarlier}
            loadingEarlier={log.loadingEarlier}
          />
        )}
      </div>
    </Modal>
  )
})

/** The launching command: one clamped line that unfolds to the full text. */
export function ProcessCommand({ command }: { command: string }) {
  const [open, setOpen] = useState(false)
  return (
    <div className={`proc-command ${open ? 'open' : ''}`}>
      <button type="button" className="proc-command-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        <ChevronRight size={13} className="chev" />
        {open ? <span className="muted">Command</span> : <span className="mono clamp">$ {command.replace(/\s+/g, ' ')}</span>}
      </button>
      {open ? (
        <>
          <CopyButton text={command} label="Copy command" />
          <pre className="proc-command-full mono">$ {command}</pre>
        </>
      ) : null}
    </div>
  )
}

function ErrorBar({ error, onRetry }: { error: string; onRetry: () => void }) {
  return (
    <div className="proc-error">
      <span>{error}</span>
      <IconButton icon={RefreshCw} size="sm" label="Retry" onClick={onRetry} />
    </div>
  )
}

function ChatView({
  view,
  workspace,
  result,
  loaded,
  running,
  error,
  onRetry,
  onOpenFile,
}: {
  view: ReturnType<typeof useProcessEvents>['feed']['view']
  workspace?: string
  result: SubagentResult | null
  loaded: boolean
  running: boolean
  error: string
  onRetry: () => void
  onOpenFile: (path: string) => void
}) {
  const handle = useRef<TimelineHandle | null>(null)
  // Mount only the newest page of nodes on open and reveal earlier history as
  // the reader scrolls upward, keeping long subagent runs responsive.
  const [startState, setStartState] = useState<{ resetSeq: number; index: number } | null>(null)
  const itemsRef = useRef(view.items)
  itemsRef.current = view.items
  const runningRef = useRef(running)
  runningRef.current = running
  const resetSeqRef = useRef(view.timelineResetSeq)
  resetSeqRef.current = view.timelineResetSeq

  const effectiveStart = useMemo(() => {
    if (startState && startState.resetSeq === view.timelineResetSeq) {
      return Math.min(startState.index, view.items.length)
    }
    return loaded ? tailStartIndex(view.items, CHAT_PAGE_NODES, running) : 0
  }, [startState, view.timelineResetSeq, view.items, loaded, running])
  const effectiveStartRef = useRef(effectiveStart)
  effectiveStartRef.current = effectiveStart

  // Lock in the initial tail start once loaded so new streamed items never
  // push the top of the rendered slice forward while the reader is scrolled up.
  useEffect(() => {
    if (!loaded) return
    setStartState((prev) =>
      prev && prev.resetSeq === view.timelineResetSeq
        ? prev
        : { resetSeq: view.timelineResetSeq, index: tailStartIndex(itemsRef.current, CHAT_PAGE_NODES, runningRef.current) },
    )
  }, [loaded, view.timelineResetSeq])

  const loadOlder = useCallback(() => {
    const current = effectiveStartRef.current
    if (current <= 0) return
    const next = tailStartIndex(itemsRef.current.slice(0, current), CHAT_PAGE_NODES, false)
    setStartState({ resetSeq: resetSeqRef.current, index: next })
  }, [])

  // Read-only: the run is live exactly while its process is.
  const shown = useMemo(() => {
    const items = effectiveStart > 0 ? view.items.slice(effectiveStart) : view.items
    const historyBefore = effectiveStart > 0 ? (items[0]?.seq || effectiveStart) : null
    return {
      ...view,
      items,
      historyBefore,
      indicator: null,
      operationId: running ? 'subagent' : null,
      prompt: null,
      pending: null,
    }
  }, [view, running, effectiveStart])
  return (
    <>
      {error ? <ErrorBar error={error} onRetry={onRetry} /> : null}
      {!loaded && !error ? (
        <div className="proc-loading"><Spinner /></div>
      ) : (
        <Timeline
          view={shown}
          active
          workspace={workspace}
          handle={handle}
          onOpenFile={onOpenFile}
          onLoadOlder={loadOlder}
          pagedByTurn={false}
        />
      )}
      {running ? (
        <div className="proc-result live"><Spinner size={13} /><span className="muted">Working…</span></div>
      ) : result ? (
        <div className={`proc-result ${result.success ? 'ok' : 'fail'}`}>
          {result.success ? <CircleCheck size={14} /> : <CircleX size={14} />}
          <span>{result.success ? 'Completed' : result.outcome.replace(/_/g, ' ') || 'Failed'}</span>
          {result.tokens ? <span className="muted">· {compactNumber(result.tokens)} tokens</span> : null}
          {!result.success && result.error ? <span className="clamp muted">· {result.error}</span> : null}
        </div>
      ) : null}
    </>
  )
}

const JSON_CLASSES: Record<JsonToken['kind'], string> = {
  key: 'hljs-attr', string: 'hljs-string', number: 'hljs-number', literal: 'hljs-literal', punct: 'json-punct', plain: '',
}

function JsonLine({ tokens }: { tokens: JsonToken[] }) {
  return (
    <>
      {tokens.map((token, index) =>
        JSON_CLASSES[token.kind] ? <span className={JSON_CLASSES[token.kind]} key={index}>{token.text}</span> : token.text,
      )}
    </>
  )
}

type LogSegment = { json: false; text: string } | { json: true; tokens: JsonToken[] }

/** Group a block's lines into runs of plain (ANSI) text and single JSON records. */
export function logSegments(text: string): LogSegment[] {
  const segments: LogSegment[] = []
  let plain: string[] = []
  const flush = (more: boolean) => {
    if (plain.length) segments.push({ json: false, text: plain.join('\n') + (more ? '\n' : '') })
    plain = []
  }
  const lines = text.split('\n')
  lines.forEach((line, index) => {
    const tokens = jsonLineTokens(line)
    const more = index < lines.length - 1
    if (!tokens) {
      plain.push(line)
      return
    }
    flush(true)
    segments.push({ json: true, tokens: more ? [...tokens, { kind: 'plain', text: '\n' }] : tokens })
  })
  flush(false)
  return segments
}

const LogBlock = memo(function LogBlock({ text }: { text: string }) {
  const segments = useMemo(() => logSegments(text), [text])
  return (
    <pre className="log-block ansi">
      {segments.map((segment, index) =>
        segment.json ? <JsonLine tokens={segment.tokens} key={index} /> : <AnsiText text={segment.text} key={index} />,
      )}
    </pre>
  )
})

function LogView({
  log,
  total,
  wrap,
  filter,
  error,
  onRetry,
  onLoadEarlier,
  loadingEarlier,
}: {
  log: LogWindow
  total: number
  wrap: boolean
  filter: string
  error: string
  onRetry: () => void
  onLoadEarlier: () => void
  loadingEarlier: boolean
}) {
  const scroller = useRef<HTMLDivElement>(null)
  const pinned = useRef(true)
  const [away, setAway] = useState(false)
  const lines = useMemo(() => logLines(logText(log)), [log])
  const needle = filter.trim().toLowerCase()
  const shown = useMemo(
    () => (needle ? lines.filter((line) => stripAnsi(line.text).toLowerCase().includes(needle)) : lines),
    [lines, needle],
  )
  const blocks = useMemo(() => {
    const result: Array<{ key: number; text: string }> = []
    for (let index = 0; index < shown.length; index += LINES_PER_BLOCK) {
      const slice = shown.slice(index, index + LINES_PER_BLOCK)
      result.push({ key: slice[0].index, text: slice.map((line) => line.text).join('\n') })
    }
    return result
  }, [shown])
  const start = logStart(log)

  // Follow the tail while pinned; keep the reading position when earlier
  // output is inserted above it.
  const previous = useRef<{ start: number | null; height: number }>({ start: null, height: 0 })
  useLayoutEffect(() => {
    const element = scroller.current
    if (!element) return
    const before = previous.current
    if (before.start !== null && start !== null && start < before.start && !pinned.current) {
      element.scrollTop += element.scrollHeight - before.height
    } else if (pinned.current) {
      element.scrollTop = element.scrollHeight
    }
    previous.current = { start, height: element.scrollHeight }
  }, [blocks, start])

  const onScroll = useCallback(() => {
    const element = scroller.current
    if (!element) return
    const distance = element.scrollHeight - element.clientHeight - element.scrollTop
    pinned.current = distance < PIN_DISTANCE
    setAway(distance > 400)
  }, [])

  const toBottom = () => {
    const element = scroller.current
    if (!element) return
    pinned.current = true
    element.scrollTo({ top: element.scrollHeight, behavior: 'smooth' })
  }

  return (
    <>
      {error ? <ErrorBar error={error} onRetry={onRetry} /> : null}
      <div className={`log-scroller ${wrap ? 'wrap' : ''}`} ref={scroller} onScroll={onScroll}>
        {start ? (
          <button type="button" className="log-earlier" disabled={loadingEarlier} onClick={onLoadEarlier}>
            {loadingEarlier ? <Spinner size={13} /> : <ChevronsUp size={14} />}
            Load earlier output <span className="muted">({bytes(start)} above)</span>
          </button>
        ) : null}
        {blocks.length ? blocks.map((block) => <LogBlock key={block.key} text={block.text} />) : (
          !error ? (
            <Empty icon={ScrollText}>
              {needle && lines.length ? 'No matching lines.' : total > 0 && log.chunks.length === 0 ? 'Loading…' : 'No output yet.'}
            </Empty>
          ) : null
        )}
      </div>
      {away ? (
        <button type="button" className="jump-latest glass" onClick={toBottom} aria-label="Jump to latest">
          <ArrowDown size={16} />
        </button>
      ) : null}
    </>
  )
}
