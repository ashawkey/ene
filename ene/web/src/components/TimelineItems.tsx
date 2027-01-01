import { diffLines } from 'diff'
import {
  Bell,
  Bot,
  Brain,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleX,
  Coins,
  Cpu,
  DatabaseZap,
  FileDiff,
  Gauge,
  GitFork,
  Hourglass,
  Info,
  Languages,
  Layers,
  MessageSquareText,
  Monitor,
  RotateCcw,
  ScrollText,
  Terminal,
  Timer,
  TriangleAlert,
  Undo2,
  Wrench,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import type { ReactNode } from 'react'
import { createContext, memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { parseAnsi } from '../lib/ansi'
import { errorMessage, rawFileUrl, translateReply } from '../lib/api'
import { compactNumber, duration, fullTime, latency, messageClock, tokenRate } from '../lib/format'
import { highlight, languageForPath, unwrapQuotedCommand } from '../lib/highlight'
import type { ShellLanguage } from '../lib/highlight'
import type { DiffData, InboxEventItem, TimelineItem, ToolImage } from '../lib/session'
import { messageTime, outputSplit } from '../lib/session'
import { summarize } from '../lib/timeline'
import { toast } from '../lib/toast'
import { detectTranslationTarget, getCachedTranslation, setCachedTranslation } from '../lib/translate'
import type { ProcessActivity, RoundStats } from '../lib/protocol'
import { CopyButton, Markdown, SessionIdContext } from './Markdown'
import { Spinner } from './ui'

type ItemOf<K extends TimelineItem['kind']> = Extract<TimelineItem, { kind: K }>

/** Bodies up to this many lines start open; longer ones start folded. */
export const AUTO_FOLD_LINES = 12

const lineCount = (text: string) => (text ? text.split('\n').length : 0)

/**
 * One row of agent activity: chevron, icon, label, then an indented body.
 * Thinking, tool calls, and printed output all share this layout so they
 * align and fold the same way. *autoOpen* applies until the reader toggles.
 * Folded, the label is a one-line summary; when the body shows that summary's
 * full text, *openLabel* replaces it so nothing is shown twice.
 */
function Step({
  icon,
  label,
  openLabel,
  children,
  autoOpen,
  preview,
  className = '',
}: {
  icon: ReactNode
  label: ReactNode
  /** Label while open; defaults to *label*. */
  openLabel?: ReactNode
  children?: ReactNode
  autoOpen: boolean
  /** Shown in place of the body while folded. */
  preview?: ReactNode
  className?: string
}) {
  const [manual, setManual] = useState<boolean | null>(null)
  const foldable = children !== undefined && children !== null && children !== false
  const open = foldable && (manual ?? autoOpen)
  const head = (
    <>
      <span className="step-chev">{foldable ? <ChevronRight size={14} className="chev" /> : null}</span>
      <span className="step-icon">{icon}</span>
      <span className="step-label">{open && openLabel !== undefined ? openLabel : label}</span>
    </>
  )
  return (
    <div className={`step ${open ? 'open' : ''} ${className}`}>
      {foldable
        ? <button type="button" className="step-head" aria-expanded={open} onClick={() => setManual(!open)}>{head}</button>
        : <div className="step-head">{head}</div>}
      {open ? <div className="step-body">{children}</div> : preview ? <div className="step-body">{preview}</div> : null}
    </div>
  )
}

/** A monospace block with a hover copy button; *follow* keeps the tail in view. */
function OutputBlock({
  text,
  ansi,
  html,
  follow = false,
  className = '',
  copyLabel = 'Copy output',
}: {
  text: string
  ansi?: string | null
  /** Pre-highlighted HTML from `highlight()`; ignored when *ansi* is set. */
  html?: string | null
  follow?: boolean
  className?: string
  copyLabel?: string
}) {
  const ref = useRef<HTMLPreElement>(null)
  useLayoutEffect(() => {
    if (follow && ref.current) ref.current.scrollTop = ref.current.scrollHeight
  }, [follow, text])
  return (
    <div className="output-wrap">
      <pre className={`output ansi ${className}`} ref={ref}>
        {ansi ? <AnsiText text={ansi} />
          : html !== null && html !== undefined ? <code className="hljs" dangerouslySetInnerHTML={{ __html: html }} />
          : text}
      </pre>
      <CopyButton text={text} label={copyLabel} />
    </div>
  )
}

const sourceIcon = (source: string) =>
  source === 'terminal' ? <Terminal size={12} /> : source === 'web' ? <Monitor size={12} /> : null

/** When a message was sent; nothing for messages saved without a time. */
function MessageTime({ item, className }: { item: { ts: number; at?: number | null }; className?: string }) {
  const at = messageTime(item)
  if (at === null) return null
  return <span className={className} data-tip={fullTime(at)}>{messageClock(at)}</span>
}

/** An inbox event's time of day, with the full stamp as a tooltip. */
function EventTime({ event }: { event: InboxEventItem }) {
  if (event.createdAt) return <span className="reply-time inbox-time" data-tip={fullTime(event.createdAt)}>{messageClock(event.createdAt)}</span>
  if (!event.time) return null
  return <span className="reply-time inbox-time" data-tip={event.time.replace('T', ' ')}>{event.time.replace(/^.*T/, '')}</span>
}

function InboxNotification({ item }: { item: ItemOf<'user'> }) {
  const payload = item.inbox
  const events = payload?.events ?? []
  const dropped = payload?.dropped ?? []
  const total = events.length + dropped.length
  const firstLine = item.text.split('\n', 1)[0] ?? ''
  const summary = total > 1
    ? `${total} notifications · ${firstLine}`
    : firstLine || 'Notification'
  // A lone event needs no per-event heading: its source titles the row.
  const single = total === 1 && events.length === 1 ? events[0] : null
  const title = single ? single.label || single.source : total > 1 ? `${total} notifications` : 'Notification'
  const time = <MessageTime item={item} className="reply-time inbox-time" />
  return (
    <Step
      className="inbox-note"
      icon={<Bell size={14} />}
      label={<><span className="clamp">{summary}</span>{time}</>}
      openLabel={<><span className="clamp inbox-source">{title}</span>{time}</>}
      autoOpen={false}
    >
      {single ? (
        <OutputBlock text={single.text} className="inbox-text" copyLabel="Copy notification" />
      ) : payload ? (
        <div className="inbox-events">
          {events.map((event, index) => (
            <div key={index} className="inbox-event">
              <div className="inbox-event-head">
                <span className="inbox-source">{event.label || event.source}</span>
                <EventTime event={event} />
              </div>
              <OutputBlock text={event.text} className="inbox-text" copyLabel="Copy notification" />
            </div>
          ))}
          {dropped.map((entry, index) => (
            <div key={`d-${index}`} className="step-note">
              {entry.label || entry.source} {entry.count} older event(s) dropped
            </div>
          ))}
        </div>
      ) : (
        <OutputBlock text={item.text} className="inbox-text" copyLabel="Copy notification" />
      )}
    </Step>
  )
}

export const UserMessage = memo(function UserMessage({ item }: { item: ItemOf<'user'> }) {
  if (item.source === 'inbox') {
    return <InboxNotification item={item} />
  }
  return (
    <div className="user-row">
      <div className="user-bubble">
        <div className="user-text">{item.text}</div>
      </div>
      {/* Outside the bubble, so the hover background is never clipped by its corner. */}
      <div className="bubble-meta">
        {sourceIcon(item.source)}
        {item.steer ? <span className="pill-mini">steer</span> : null}
        <MessageTime item={item} className="msg-time" />
        <CopyButton text={item.text} label="Copy message" />
      </div>
    </div>
  )
})

/** Conversation actions targeting a reply's timestamp. */
export type TurnAction = 'retry' | 'rewind' | 'fork'

const TURN_ACTIONS: Array<{ action: TurnAction; icon: LucideIcon; label: string }> = [
  { action: 'retry', icon: RotateCcw, label: 'Retry: drop this turn and send its prompt again (/retry)' },
  { action: 'rewind', icon: Undo2, label: 'Rewind to the prompt of this turn (/rewind)' },
  { action: 'fork', icon: GitFork, label: 'Fork the conversation through this turn (/fork)' },
]

export const AssistantMessage = memo(function AssistantMessage({
  item,
  round,
  forkOnly,
  canFork,
  canTranslate,
  onTurn,
}: {
  item: ItemOf<'assistant'>
  round?: RoundStats
  forkOnly?: boolean
  canFork?: boolean
  canTranslate?: boolean
  onTurn?: (action: TurnAction, at: number) => void
}) {
  const sessionId = useContext(SessionIdContext)
  // Replies saved without a time cannot be named to the agent.
  const at = item.partial ? null : item.at ?? null
  const target = useMemo(() => detectTranslationTarget(item.text), [item.text])
  const [translated, setTranslated] = useState<string | null>(null)
  const [showTranslated, setShowTranslated] = useState(false)
  const [translating, setTranslating] = useState(false)
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setTranslating(false)
    setShowTranslated(false)
    setTranslated(null)
  }, [sessionId, item.text, target])

  useEffect(() => () => { abortRef.current?.abort() }, [])

  const toggleTranslate = useCallback(() => {
    if (!sessionId || !item.text) return
    if (translating) {
      abortRef.current?.abort()
      abortRef.current = null
      setTranslating(false)
      return
    }
    if (showTranslated) {
      setShowTranslated(false)
      return
    }
    const existing = translated ?? getCachedTranslation(item.text, target) ?? null
    if (existing !== null) {
      setTranslated(existing)
      setShowTranslated(true)
      return
    }
    const controller = new AbortController()
    abortRef.current = controller
    setTranslating(true)
    translateReply(sessionId, item.text, target, controller.signal)
      .then((response) => {
        if (controller.signal.aborted) return
        setCachedTranslation(item.text, target, response.text)
        setTranslated(response.text)
        setShowTranslated(true)
      })
      .catch((exc) => {
        if (controller.signal.aborted || (exc as Error)?.name === 'AbortError') return
        toast(errorMessage(exc, 'Could not translate reply.'))
      })
      .finally(() => {
        if (abortRef.current === controller) {
          abortRef.current = null
          setTranslating(false)
        }
      })
  }, [sessionId, item.text, target, translating, showTranslated, translated])

  const shownText = !item.streaming && showTranslated && translated !== null ? translated : item.text
  const translateLabel = translating
    ? 'Translating… click to cancel'
    : showTranslated
      ? 'Show original'
      : target === 'cn'
        ? 'Translate to Chinese'
        : 'Translate to English'
  const showTranslateBtn = Boolean(canTranslate && sessionId && item.text.trim())

  return (
    <div className={`assistant ${item.streaming ? 'streaming' : ''}`}>
      <Markdown text={shownText} streaming={item.streaming} />
      {!item.streaming && (item.text || round) ? (
        <div className="reply-foot">
          {item.text ? <CopyButton text={shownText} label="Copy reply" /> : null}
          {showTranslateBtn ? (
            <button
              type="button"
              className={`copy-btn translate-btn ${showTranslated ? 'active' : ''}`}
              aria-label={translateLabel}
              aria-pressed={showTranslated}
              aria-busy={translating || undefined}
              data-tip={translateLabel}
              onClick={toggleTranslate}
            >
              {translating ? <Spinner size={13} /> : <Languages size={14} />}
            </button>
          ) : null}
          {onTurn && at !== null ? TURN_ACTIONS.filter(({ action }) => action === 'fork' ? canFork : !forkOnly).map(({ action, icon: Icon, label }) => (
            <button key={action} type="button" className="copy-btn" aria-label={label} data-tip={label} onClick={() => onTurn(action, at)}>
              <Icon size={14} />
            </button>
          )) : null}
          {item.text ? <MessageTime item={item} className="reply-time" /> : null}
          {round ? <RoundChip round={round} /> : null}
        </div>
      ) : null}
    </div>
  )
})

/** The newest lines of a streaming thought, anchored to the bottom. */
function ThinkingTail({ text }: { text: string }) {
  return (
    <div className="thinking-live" aria-hidden="true">
      <div className="thinking-live-text">{text.slice(-THINKING_TAIL_CHARS)}</div>
    </div>
  )
}

const THINKING_TAIL_CHARS = 800

export const Thinking = memo(function Thinking({ item }: { item: ItemOf<'thinking'> }) {
  const firstLine = item.text.trim().split('\n', 1)[0] ?? ''
  // Folded by default; while streaming the folded row previews the newest
  // lines, and unfolding shows the whole thought so far.
  return (
    <Step
      className={`thinking ${item.streaming ? 'live' : ''}`}
      icon={<Brain size={14} />}
      label={item.streaming
        ? <span className="thinking-label">Thinking<span className="dots" aria-hidden="true" /></span>
        : <span className="clamp">{firstLine || 'Thought'}</span>}
      openLabel={item.streaming ? undefined : <span>Thought</span>}
      autoOpen={false}
      preview={item.streaming && item.text.trim() ? <ThinkingTail text={item.text} /> : null}
    >
      {item.text.trim()
        ? <div className="thinking-text"><Markdown text={item.text} streaming={item.streaming} /></div>
        : null}
    </Step>
  )
})

/** Preview of an image a tool loaded, served read-only by the hub. */
function ToolImagePreview({ image, onOpenFile }: { image: ToolImage; onOpenFile?: (path: string) => void }) {
  const sessionId = useContext(SessionIdContext)
  const [failed, setFailed] = useState(false)
  if (!sessionId) return null
  if (failed) return <div className="step-note muted">Image preview unavailable (unreadable, too large, or unsupported).</div>
  const img = <img src={rawFileUrl(sessionId, image.path)} alt={image.path} loading="lazy" onError={() => setFailed(true)} />
  return onOpenFile ? (
    <button type="button" className="tool-image" onClick={() => onOpenFile(image.path)} data-tip="Open image">{img}</button>
  ) : <div className="tool-image">{img}</div>
}

// One shared ResizeObserver across all ToolCall headers avoids allocating a
// separate observer per mounted row.
const clipListeners = new WeakMap<Element, () => void>()
let clipObserverCtor: typeof ResizeObserver | null = null
let clipObserver: ResizeObserver | null = null

function observeClip(element: HTMLElement, listener: () => void) {
  if (typeof ResizeObserver === 'undefined') return
  if (clipObserver === null || clipObserverCtor !== ResizeObserver) {
    clipObserverCtor = ResizeObserver
    clipObserver = new ResizeObserver((entries) => {
      for (const entry of entries) clipListeners.get(entry.target)?.()
    })
  }
  clipListeners.set(element, listener)
  clipObserver.observe(element)
}

function unobserveClip(element: HTMLElement) {
  clipListeners.delete(element)
  clipObserver?.unobserve(element)
}

/**
 * Whether a single-line header element is cut off by its ellipsis. Returns a
 * ref callback so mounting never forces a second React render; the last
 * measurement holds while the element is unmounted (an open step's header
 * omits the preview it measures).
 */
function useClipped(text: string): [boolean, (node: HTMLElement | null) => void] {
  const [clipped, setClipped] = useState(false)
  const elementRef = useRef<HTMLElement | null>(null)
  const measure = useCallback(() => {
    const element = elementRef.current
    if (!element) return
    const next = element.scrollWidth > element.clientWidth + 1
    setClipped((prev) => (prev === next ? prev : next))
  }, [])

  const ref = useCallback((node: HTMLElement | null) => {
    const previous = elementRef.current
    if (previous === node) return
    if (previous) unobserveClip(previous)
    elementRef.current = node
    if (node) {
      observeClip(node, measure)
      measure()
    }
  }, [measure])

  useLayoutEffect(() => {
    measure()
  }, [text, measure])

  return [clipped, ref]
}

export type ProcessLinks = {
  find: (processId: string) => ProcessActivity | null
  open: (processId: string) => void
}
/** Lets a `start_process` card open that process's output viewer. */
export const OpenProcessContext = createContext<ProcessLinks | null>(null)

/** The process or subagent a tool card launched, if it is still listed. */
function useLaunchedProcess(item: ItemOf<'tool'>): ProcessActivity | null {
  const links = useContext(OpenProcessContext)
  if (!links || !item.result?.success) return null
  if (item.name === 'subagent') {
    const match = /^(\S+) · /.exec(item.result.text)
    const process = match ? links.find(match[1]) : null
    return process && process.kind === 'agent' ? process : null
  }
  if (item.name !== 'start_process') return null
  // The result summary starts with "<id> · <status> · pid …".
  const match = /^(\S+) · (?:running|exited)/.exec(item.result.text)
  const process = match ? links.find(match[1]) : null
  // IDs restart with each worker; require the label to match too.
  return process && item.primary.includes(process.label.slice(0, 24)) ? process : null
}

export const ToolCall = memo(function ToolCall({
  item,
  live,
  shell = 'bash',
  onOpenFile,
}: {
  item: ItemOf<'tool'>
  live: boolean
  /** Shell grammar used to highlight `exec_command` calls. */
  shell?: ShellLanguage
  onOpenFile?: (path: string) => void
}) {
  const running = item.result === null && live
  const failed = item.result?.success === false
  const icon = item.result === null
    ? (live ? <Spinner size={14} /> : <Wrench size={14} />)
    : failed
      ? <CircleX size={14} className="fail" />
      : <CircleCheck size={14} className="ok" />
  const command = item.name === 'exec_command' ? unwrapQuotedCommand(item.primary) : ''
  const commandPreview = command ? command.replace(/\s+/g, ' ') : ''
  const commandHtml = useMemo(() => (command ? highlight(command, shell) : null), [command, shell])
  const commandPreviewHtml = useMemo(
    () => (commandPreview ? (commandPreview === command ? commandHtml : highlight(commandPreview, shell)) : null),
    [command, commandPreview, commandHtml, shell],
  )
  const [clipped, primaryRef] = useClipped(command ? '' : item.primary)
  const name = <span className="tool-name">{item.name || 'tool'}</span>
  const qualifiers = item.qualifiers.map((qualifier) => <span className="tool-qual" key={qualifier}>{qualifier}</span>)
  const label = (
    <span className="tool-head">
      {name}
      {command ? (
        commandPreviewHtml !== null
          ? <span className="tool-primary hljs" dangerouslySetInnerHTML={{ __html: commandPreviewHtml }} />
          : <span className="tool-primary">{commandPreview}</span>
      ) : item.primary ? (
        <span className="tool-primary" ref={primaryRef}>{item.primary}</span>
      ) : null}
      {!item.name && item.text ? <span className="tool-primary">{item.text}</span> : null}
      {!command ? qualifiers : null}
    </span>
  )
  // Open, the body shows the full command or argument; the header keeps
  // only the name and qualifiers.
  const openLabel = command || clipped ? <span className="tool-head">{name}{qualifiers}</span> : undefined
  const output = item.output?.text.trim() ? item.output : null
  const result = item.result?.text.trim() ?? ''
  const launched = useLaunchedProcess(item)
  const links = useContext(OpenProcessContext)
  const image = item.result?.image ?? null
  const empty = !command && !clipped && !output && !result && !image && item.diffs.length === 0
  // Show live output and failures; fold command-only history and long results.
  const lines = lineCount(output?.text ?? '') + lineCount(result)
  const commandOnly = command && !lines && !image
  const autoOpen = failed || (item.diffs.length === 0 && (running || (!commandOnly && lines <= AUTO_FOLD_LINES)))
  return (
    <Step
      className={`tool ${failed ? 'failed' : ''}`}
      icon={icon}
      label={label}
      openLabel={openLabel}
      autoOpen={autoOpen}
    >
      {empty ? null : (
        <>
          {/* Commands stay expandable even before the tool has produced output. */}
          {/* The command and its output read as one terminal panel. */}
          {command || output ? (
            <div className="tool-io">
              {command ? <OutputBlock text={command} html={commandHtml} className="tool-command" copyLabel="Copy command" /> : null}
              {output ? <TrimmedNote lines={output.trimmed} /> : null}
              {output ? <OutputBlock text={output.text} ansi={output.ansi} follow={running} /> : null}
            </div>
          ) : null}
          {!command && clipped ? <OutputBlock text={item.primary} className="tool-full" copyLabel="Copy full text" /> : null}
          {item.diffs.map((diff, index) => <DiffCard diff={diff} key={index} onOpenFile={onOpenFile} />)}
          {/* With output shown, the result is only its summary line. */}
          {result && output && !result.includes('\n') ? <div className="step-note">{result}</div>
            : result ? <OutputBlock text={result} /> : null}
          {image ? <ToolImagePreview image={image} onOpenFile={onOpenFile} /> : null}
          {launched && links ? (
            <button type="button" className="link proc-link" onClick={() => links.open(launched.process_id)}>
              {launched.kind === 'agent' ? <><Bot size={14} />Open subagent conversation</> : <><ScrollText size={14} />View full output</>}
            </button>
          ) : null}
        </>
      )}
    </Step>
  )
})

type DiffRow = { sign: ' ' | '+' | '-'; text: string; oldNo: number | null; newNo: number | null }

function diffRows(oldText: string, newText: string, start: number): DiffRow[] {
  const rows: DiffRow[] = []
  let oldNo = start
  let newNo = start
  for (const part of diffLines(oldText, newText)) {
    const lines = part.value.replace(/\n$/, '').split('\n')
    for (const text of lines) {
      if (part.added) rows.push({ sign: '+', text, oldNo: null, newNo: newNo++ })
      else if (part.removed) rows.push({ sign: '-', text, oldNo: oldNo++, newNo: null })
      else rows.push({ sign: ' ', text, oldNo: oldNo++, newNo: newNo++ })
    }
  }
  return rows
}

export const DiffCard = memo(function DiffCard({ diff: item, onOpenFile }: { diff: DiffData; onOpenFile?: (path: string) => void }) {
  const rows = useMemo(() => diffRows(item.oldText, item.newText, item.line ?? 1), [item.oldText, item.newText, item.line])
  const language = languageForPath(item.path)
  const added = rows.filter((row) => row.sign === '+').length
  const removed = rows.filter((row) => row.sign === '-').length
  const [expanded, setExpanded] = useState(rows.length <= 40)
  const shown = expanded ? rows : rows.slice(0, 24)
  // Highlight only the rows shown, once each; expanding reuses earlier work.
  const html = useMemo(
    () => (expanded ? rows : rows.slice(0, 24)).map((row) => highlight(row.text, language)),
    [rows, expanded, language],
  )
  return (
    <div className={`diff glass-soft ${item.success ? '' : 'failed'}`}>
      <div className="diff-head">
        <FileDiff size={14} />
        {onOpenFile ? <button type="button" className="link mono clamp" onClick={() => onOpenFile(item.path)} data-tip="Open file">
          {item.path}
        </button> : <span className="mono clamp">{item.path}</span>}
        {item.line !== null ? <span className="muted">:{item.line}</span> : null}
        {item.count > 1 ? <span className="pill-mini">×{item.count}</span> : null}
        <span className="grow" />
        <span className="diff-stat add">+{added}</span>
        <span className="diff-stat del">−{removed}</span>
        {!item.success ? <CircleX size={14} className="fail" /> : null}
      </div>
      {item.success ? (
        <div className="diff-body">
          {shown.map((row, index) => {
            const rowHtml = html[index] ?? null
            return (
              <div className={`diff-line ${row.sign === '+' ? 'add' : row.sign === '-' ? 'del' : ''}`} key={index}>
                <span className="ln">{row.oldNo ?? ''}</span>
                <span className="ln">{row.newNo ?? ''}</span>
                <span className="sign">{row.sign}</span>
                {rowHtml !== null
                  ? <code className="hljs" dangerouslySetInnerHTML={{ __html: rowHtml || ' ' }} />
                  : <code>{row.text || ' '}</code>}
              </div>
            )
          })}
          {!expanded ? (
            <button type="button" className="diff-more" onClick={() => setExpanded(true)}>
              Show {rows.length - shown.length} more lines
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
})

const ANSI_CLASSES = ['k', 'r', 'g', 'y', 'b', 'm', 'c', 'w', 'K', 'R', 'G', 'Y', 'B', 'M', 'C', 'W']

export function AnsiText({ text }: { text: string }) {
  const spans = useMemo(() => parseAnsi(text), [text])
  return (
    <>
      {spans.map((span, index) => {
        const classes = [
          span.fg !== undefined ? `fg-${ANSI_CLASSES[span.fg]}` : '',
          span.bg !== undefined ? `bg-${ANSI_CLASSES[span.bg]}` : '',
          span.bold ? 'b' : '',
          span.dim ? 'd' : '',
          span.italic ? 'i' : '',
          span.underline ? 'u' : '',
        ].filter(Boolean).join(' ')
        return classes ? <span className={classes} key={index}>{span.text}</span> : span.text
      })}
    </>
  )
}

/** Says how much of a long output was dropped from the start of its block. */
function TrimmedNote({ lines }: { lines?: number }) {
  return lines ? <div className="step-note muted">{lines.toLocaleString('en-US')} earlier lines not shown</div> : null
}

export const Output = memo(function Output({ item }: { item: ItemOf<'output'> }) {
  const lines = lineCount(item.text) + (item.trimmed ?? 0)
  return (
    <Step
      className="output-step"
      icon={<Terminal size={14} />}
      label={<span className="muted">{lines === 1 ? 'Output' : `Output · ${lines} lines`}</span>}
      autoOpen={lines <= AUTO_FOLD_LINES}
    >
      <TrimmedNote lines={item.trimmed} />
      <OutputBlock text={item.text} ansi={item.ansi} />
    </Step>
  )
})

/**
 * A slash command's answer: shown in full like a reply, never folded. Markdown
 * answers (/tr) render as Markdown; listings keep their monospace columns.
 */
export const CommandOutput = memo(function CommandOutput({ item }: { item: ItemOf<'command'> }) {
  if (!item.markdown) {
    return (
      <div className="command-output">
        <TrimmedNote lines={item.trimmed} />
        <OutputBlock text={item.text} ansi={item.ansi} className="command-text" />
      </div>
    )
  }
  return (
    <div className="assistant command-output">
      <TrimmedNote lines={item.trimmed} />
      <Markdown text={item.text} />
      <div className="reply-foot">
        <CopyButton text={item.text} label="Copy" />
      </div>
    </div>
  )
})

export const Notice = memo(function Notice({ item }: { item: ItemOf<'notice'> }) {
  const Icon = item.level === 'error' ? CircleAlert : item.level === 'warning' ? TriangleAlert : Info
  return (
    <div className={`notice ${item.level}`}>
      <Icon size={14} />
      <span className="notice-text">{item.text}</span>
    </div>
  )
})

export function roundTokens(round: RoundStats) {
  return round.input_tokens + round.output_tokens
}

/** A round's statistics, shown as compact icon + value items with hover tooltips. */
export const RoundChip = memo(function RoundChip({ round }: { round: RoundStats }) {
  const hitPct = round.input_tokens > 0 ? Math.round((round.cached_tokens / round.input_tokens) * 100) : 0
  const split = outputSplit(round.output_tokens, round.reasoning_tokens)
  const totalTip = `Total duration: ${duration(round.duration)}`
  const modelTip = `Model time: ${duration(round.model_time)} (${round.model_calls} ${round.model_calls === 1 ? 'call' : 'calls'})`
  const toolTip = `Tools: ${round.tool_calls} ${round.tool_calls === 1 ? 'call' : 'calls'} in ${duration(round.tool_time)}${
    round.tool_failures ? ` (${round.tool_failures} failed)` : ''
  }`
  const ttftTip = round.ttft !== null ? `Time to first token: ${latency(round.ttft)}` : ''
  const tpsTip = round.tps !== null ? `Output speed: ${tokenRate(round.tps)}` : ''
  const tokenTip = `Tokens: ${round.input_tokens.toLocaleString('en-US')} input, ${round.output_tokens.toLocaleString('en-US')} output`
  const splitTip = `Output split: ${split.thinking.toLocaleString('en-US')} thinking, ${split.response.toLocaleString('en-US')} response`
  const cacheTip = `Prompt cache hit: ${hitPct}% (${round.cached_tokens.toLocaleString('en-US')} / ${round.input_tokens.toLocaleString('en-US')})`
  return (
    <span className="round-chip">
      <span data-tip={totalTip}><Timer size={12} />{duration(round.duration)}</span>
      {round.model_calls ? <span data-tip={modelTip}><Cpu size={12} />{duration(round.model_time)}</span> : null}
      {round.tool_calls ? (
        <span data-tip={toolTip}>
          <Wrench size={12} />{round.tool_calls} · {duration(round.tool_time)}
          {round.tool_failures ? <em className="fail"> ·{round.tool_failures}✕</em> : null}
        </span>
      ) : null}
      {round.ttft !== null ? <span data-tip={ttftTip}><Hourglass size={12} />{latency(round.ttft)}</span> : null}
      {round.tps !== null ? <span data-tip={tpsTip}><Gauge size={12} />{tokenRate(round.tps)}</span> : null}
      <span data-tip={tokenTip}><Coins size={12} />↑{compactNumber(round.input_tokens)} ↓{compactNumber(round.output_tokens)}</span>
      {split.thinking > 0 ? (
        <span data-tip={splitTip}>
          <Brain size={12} />{compactNumber(split.thinking)}
          <MessageSquareText size={12} className="round-sub-icon" />{compactNumber(split.response)}
        </span>
      ) : null}
      {round.input_tokens > 0 ? (
        <span className="muted" data-tip={cacheTip}><DatabaseZap size={12} />{hitPct}%</span>
      ) : null}
      {round.cancelled ? <span className="fail" data-tip="Round stopped early">stopped</span> : null}
    </span>
  )
})

type GroupProps = {
  items: TimelineItem[]
  live: boolean
  render: (item: TimelineItem, live: boolean) => ReactNode
}

// Grouping rebuilds each run's array on every update; compare the items
// themselves so settled groups skip re-rendering while the reply streams.
const sameGroup = (a: GroupProps, b: GroupProps) =>
  a.live === b.live &&
  a.render === b.render &&
  a.items.length === b.items.length &&
  a.items.every((item, index) => item === b.items[index])

export const ActivityGroup = memo(function ActivityGroup({ items, live, render }: GroupProps) {
  const [open, setOpen] = useState(false)
  const summary = useMemo(() => summarize(items), [items])
  const tail = live && !open ? items.slice(-2) : []
  const shown = open ? items : tail
  return (
    <div className={`step activity ${open ? 'open' : ''} ${live ? 'live' : ''}`}>
      <button type="button" className="step-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="step-chev"><ChevronRight size={14} className="chev" /></span>
        <span className="step-icon">{live ? <Spinner size={14} /> : <Layers size={14} />}</span>
        <span className="step-label activity-label">
          <span className="activity-count">{summary.tools} tool calls</span>
          <span className="activity-names">
            {summary.names.slice(0, 4).map(([name, count]) => (
              <span key={name} className="pill-mini">{name}{count > 1 ? ` ×${count}` : ''}</span>
            ))}
          </span>
          {summary.failed ? <span className="fail pill-mini">{summary.failed} failed</span> : null}
        </span>
      </button>
      {shown.length
        ? (
          <div className={`step-body activity-body ${open ? '' : 'tail'}`}>
            {shown.map((item) => <div key={item.key} data-key={item.key}>{render(item, live)}</div>)}
          </div>
        )
        : null}
    </div>
  )
}, sameGroup)
