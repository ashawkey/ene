import {
  ArrowUp,
  AtSign,
  Brain,
  CircleAlert,
  Clock,
  CornerDownLeft,
  FileText,
  Folder,
  Hash,
  ListEnd,
  ListPlus,
  Paperclip,
  SquareSlash,
  Square,
  Undo2,
  Users,
  X,
} from 'lucide-react'
import type { ClipboardEvent, DragEvent, KeyboardEvent } from 'react'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { shareBase } from '../lib/share'
import { sessionOptions } from '../lib/api'
import { compactNumber, duration, latency, tokenRate } from '../lib/format'
import type { LiveIndicator } from '../lib/session'
import type { PendingMessage } from '../lib/protocol'
import type { OutboxEntry } from '../lib/useSession'
import { IconButton, LoadingHint, Spinner, useNow } from './ui'
import { NO_AUTOFILL } from '../lib/noAutofill'
import { caretRows, lineBounds } from '../lib/caret'
import { toast } from '../lib/toast'
import {
  MAX_ATTACHMENTS,
  MAX_UPLOAD_BYTES,
  type Transfer,
  dismissTransfer,
  droppedFiles,
  hasFiles,
  releaseTransfer,
  uploadAttachment,
  useTransfers,
} from '../lib/transfers'
import { ModelIcon } from './ModelIcon'
import { Select } from './Select'
import { ProgressBar, transferDetail } from './Transfers'
import { referenceSuffix, useComposerSuggestions, type Suggestion } from './useComposerSuggestions'

const coarsePointer = () =>
  typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(pointer: coarse)').matches

export function Composer({
  sessionId,
  active,
  draft,
  onDraft,
  onSubmit,
  onCancel,
  onWithdraw,
  busy,
  connected,
  commands,
  history,
  pending,
  outbox,
  withdrawing,
  indicator,
  operationSince,
  runningProcesses,
  onProcesses,
  focusSignal,
  cwd,
  answering = false,
  model,
  modelDetail,
  onModel,
  effort,
  efforts,
  onEffort,
}: {
  sessionId: string
  active: boolean
  draft: string
  onDraft: (text: string) => void
  onSubmit: (text: string) => boolean
  onCancel: () => void
  onWithdraw: () => void
  busy: boolean
  connected: boolean
  commands: Record<string, string>
  history: string[]
  pending: PendingMessage | null
  outbox: OutboxEntry[]
  withdrawing: boolean
  indicator: LiveIndicator | null
  operationSince: number | null
  /** Background processes still running; shown until they all exit. */
  runningProcesses: number
  onProcesses: () => void
  focusSignal: number
  /** Session workspace, for listing configured models. */
  cwd: string
  /** An agent question takes typed answers: a sent message answers it. */
  answering?: boolean
  /** Current model alias. */
  model: string
  /** Resolved model name, shown after the alias when it differs. */
  modelDetail?: string
  /** Switch models; same as `/model <alias>`. */
  onModel: (alias: string) => void
  /** Current reasoning effort; absent when the model has no effort control. */
  effort?: string
  /** Supported reasoning efforts for the active model. */
  efforts?: string[]
  /** Set reasoning effort; same as `/effort <level>`. */
  onEffort: (level: string) => void
}) {
  const field = useRef<HTMLTextAreaElement>(null)
  const [cursor, setCursor] = useState(draft.length)
  const [editing, setEditing] = useState(false)
  const [selected, setSelected] = useState<string | null>(null)
  const selectedOption = useRef<HTMLButtonElement>(null)
  const [dismissed, setDismissed] = useState<number | null>(null)
  const historyIndex = useRef<number | null>(null)
  const stash = useRef('')
  const composing = useRef(false)
  const [options, reloadOptions] = useSessionOptions(cwd)
  // Message attachments: transfer ids, in the order they were added.
  const [attachments, setAttachments] = useState<number[]>([])
  const [dragging, setDragging] = useState(false)
  const filePicker = useRef<HTMLInputElement>(null)
  const transfers = useTransfers()
  const attached = attachments
    .map((id) => transfers.find((item) => item.id === id))
    .filter((item): item is Transfer => item !== undefined)
  const attaching = attached.some((item) => item.state === 'queued' || item.state === 'running')

  useEffect(() => {
    if (focusSignal) field.current?.focus()
  }, [focusSignal])

  // Grow with content up to the CSS max-height; only scroll beyond it.
  // scrollHeight is rounded to whole pixels while line boxes can be
  // fractional (15.5px × 1.5), so pad by a pixel to avoid a spurious overflow.
  const fitHeight = useCallback(() => {
    const element = field.current
    if (!element) return
    element.style.overflowY = 'hidden'
    element.style.height = 'auto'
    const needed = element.scrollHeight + 1
    const max = parseFloat(getComputedStyle(element).maxHeight)
    const limited = Number.isFinite(max) && needed > max
    element.style.height = `${limited ? max : needed}px`
    element.style.overflowY = limited ? 'auto' : 'hidden'
  }, [])

  useLayoutEffect(fitHeight, [draft, fitHeight])

  // Re-measure when the composer width changes and text re-wraps.
  useEffect(() => {
    const element = field.current
    if (!element || typeof ResizeObserver === 'undefined') return
    let width = element.clientWidth
    const observer = new ResizeObserver(() => {
      if (element.clientWidth === width) return
      width = element.clientWidth
      fitHeight()
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [fitHeight])

  const open = active && editing && dismissed !== cursor
  const pendingTab = useRef(false)
  const { query, suggestions, loading, note, peerUnanswered } = useComposerSuggestions(
    sessionId, draft, cursor, commands, open, connected,
  )
  const popup = suggestions.length > 0 || loading !== null || note !== null
  const listId = `suggest-${sessionId}`
  // Like PTK, the peer menu starts with no explicit selection: ↓ picks row 1.
  const initialIndex = query === '' || suggestions[0]?.kind === 'peer' ? -1 : 0
  const index = Math.max(initialIndex, suggestions.findIndex((s) => s.value === selected))
  useEffect(() => {
    pendingTab.current = false
    setSelected(null)
  }, [sessionId, draft, cursor, open, connected])
  useEffect(() => { selectedOption.current?.scrollIntoView({ block: 'nearest' }) }, [selected, index])

  const setText = useCallback((text: string, caret = text.length) => {
    onDraft(text)
    setCursor(caret)
    requestAnimationFrame(() => {
      if (field.current?.value === text) field.current.setSelectionRange(caret, caret)
    })
  }, [onDraft])

  const apply = (suggestion: Suggestion) => {
    if (suggestion.kind === 'command') {
      setText(`${suggestion.value} `)
      return
    }
    const start = cursor - (query?.length ?? 0) - 1
    const after = draft.slice(cursor)
    const tail = after.slice(referenceSuffix(query ?? '', after, suggestion))
    const folder = suggestion.kind === 'path' && suggestion.value.endsWith('/')
    const needsSpace = suggestion.kind === 'path' && !folder && (!tail || /^[\p{L}\p{M}\p{N}_]/u.test(tail))
    const insert = suggestion.value + (needsSpace ? ' ' : '')
    // Stay inside a directory path for the next lookup. For a finished
    // reference, reuse an existing space instead of inserting another.
    const caret = start + insert.length + Number(!folder && tail.startsWith(' '))
    setText(draft.slice(0, start) + insert + tail, caret)
  }

  // A fast Tab belongs to this lookup, not the browser's focus traversal.
  // Edits, moves and closing the picker clear the intent before a late reply.
  useEffect(() => {
    if (!pendingTab.current || loading) return
    pendingTab.current = false
    if (suggestions.length) apply(suggestions[0])
  })

  const send = () => {
    if (!connected) return
    if (attaching) {
      toast('Wait for the attachments to finish uploading.', 'info')
      return
    }
    const saved = attached.filter((item) => item.state === 'done' && item.path)
    if (!draft.trim() && !saved.length) return
    const refs = saved.map((item) => `@${item.path}`).join(' ')
    const text = saved.length ? `${draft.trimEnd()}${draft.trim() ? '\n\n' : ''}Attached: ${refs}` : draft
    if (onSubmit(text)) {
      historyIndex.current = null
      setText('')
      // Sent: the files stay for the agent; only failed chips are dropped.
      attached.forEach((item) => (item.state === 'done' ? releaseTransfer(item.id) : dismissTransfer(item.id)))
      setAttachments([])
    }
  }

  const attach = (files: File[]) => {
    if (!files.length) return
    const room = MAX_ATTACHMENTS - attachments.length
    if (files.length > room) toast(`Attach at most ${MAX_ATTACHMENTS} files to a message.`)
    const accepted: number[] = []
    for (const file of files.slice(0, Math.max(0, room))) {
      if (file.size > MAX_UPLOAD_BYTES) {
        toast(`${file.name} is over the ${MAX_UPLOAD_BYTES / 1024 / 1024} MB upload limit.`)
        continue
      }
      accepted.push(uploadAttachment(sessionId, file))
    }
    if (accepted.length) setAttachments((current) => [...current, ...accepted])
    field.current?.focus()
  }
  const detachFile = (id: number) => {
    dismissTransfer(id)
    setAttachments((current) => current.filter((item) => item !== id))
  }
  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = [...event.clipboardData.files]
    if (!files.length) return
    event.preventDefault()
    attach(files)
  }
  const dropProps = {
    onDragOver: (event: DragEvent) => {
      if (!hasFiles(event.dataTransfer)) return
      event.preventDefault()
      event.dataTransfer.dropEffect = 'copy'
      setDragging(true)
    },
    onDragLeave: (event: DragEvent) => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
    },
    onDrop: (event: DragEvent) => {
      if (!hasFiles(event.dataTransfer)) return
      event.preventDefault()
      setDragging(false)
      // Folders are flattened; attachments are single files.
      void droppedFiles(event.dataTransfer, MAX_ATTACHMENTS + 1).then((items) => attach(items.map((item) => item.file)))
    },
  }

  // Up/Down move through the text first; only on its first (or last) visual
  // row do they step through sent messages. A recalled entry opens with the
  // caret on its first line going up and at its end going down, so repeated
  // presses keep walking the history.
  const recall = (direction: -1 | 1) => {
    const element = field.current
    if (!element || !history.length) return false
    if (element.selectionStart !== element.selectionEnd) return false
    const rows = caretRows(element)
    if (direction < 0 ? !rows.first : !rows.last) return false
    let text: string
    if (historyIndex.current === null) {
      if (direction > 0) return false
      stash.current = draft
      historyIndex.current = history.length - 1
      text = history[historyIndex.current]
    } else {
      const next = historyIndex.current + direction
      if (next < 0) return false
      if (next >= history.length) {
        historyIndex.current = null
        text = stash.current
      } else {
        historyIndex.current = next
        text = history[next]
      }
    }
    setText(text, direction < 0 ? lineBounds(text, 0)[1] : text.length)
    return true
  }

  // Home/End go to the start/end of the current line, then of the whole text.
  const jumpLine = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    const element = event.currentTarget
    const { value, selectionStart: start, selectionEnd: end, selectionDirection } = element
    const backward = selectionDirection === 'backward'
    // Shift extends from the selection's anchor; otherwise collapse first.
    const anchor = backward ? end : start
    const focus = event.shiftKey ? (backward ? start : end) : (event.key === 'Home' ? start : end)
    const [lineStart, lineEnd] = lineBounds(value, focus)
    const target = event.key === 'Home'
      ? (focus === lineStart ? 0 : lineStart)
      : (focus === lineEnd ? value.length : lineEnd)
    event.preventDefault()
    if (event.shiftKey) {
      element.setSelectionRange(Math.min(anchor, target), Math.max(anchor, target), target < anchor ? 'backward' : 'forward')
    } else {
      element.setSelectionRange(target, target)
    }
    setCursor(element.selectionStart)
  }

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    // IME composition (Chinese/Japanese input) owns Enter and arrows.
    if (event.nativeEvent.isComposing || composing.current || event.keyCode === 229) return
    if (suggestions.length) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        const step = event.key === 'ArrowDown' ? 1 : -1
        const from = index < 0 && step < 0 ? 0 : index
        setSelected(suggestions[(from + step + suggestions.length) % suggestions.length].value)
        return
      }
      if (!event.shiftKey && (event.key === 'Tab' || (event.key === 'Enter' && (index >= 0 || query !== '')))) {
        event.preventDefault()
        apply(suggestions[Math.max(index, 0)])
        return
      }
    }
    if (loading && event.key === 'Tab' && !event.shiftKey) {
      event.preventDefault()
      pendingTab.current = true
      return
    }
    if ((peerUnanswered || (loading && query !== '')) && event.key === 'Enter' && !event.shiftKey && !coarsePointer()) {
      event.preventDefault()
      return
    }
    if (popup && event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      setDismissed(cursor)
      return
    }
    if (event.key === 'Escape' && busy) {
      event.preventDefault()
      onCancel()
      return
    }
    const plain = !event.altKey && !event.ctrlKey && !event.metaKey
    if (plain && !event.shiftKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
      if (recall(event.key === 'ArrowUp' ? -1 : 1)) event.preventDefault()
      return
    }
    if (plain && (event.key === 'Home' || event.key === 'End')) {
      jumpLine(event)
      return
    }
    if (event.key === 'Enter' && !event.shiftKey && !event.altKey && !coarsePointer()) {
      event.preventDefault()
      send()
    }
  }

  const insertToken = (token: string) => {
    const element = field.current
    const caret = element?.selectionStart ?? draft.length
    const head = draft.slice(0, caret)
    const spacer = head && !/\s$/.test(head) ? ' ' : ''
    if (token === '/' && draft.trim() === '') {
      setText('/')
    } else {
      const tail = draft.slice(element?.selectionEnd ?? caret)
      const next = `${head}${spacer}${token}${/^\S/.test(tail) ? ' ' : ''}${tail}`
      setText(next, caret + spacer.length + token.length)
    }
    setDismissed(null)
    field.current?.focus()
  }

  const hasText = draft.trim().length > 0 || attached.some((item) => item.state === 'done')
  const showStop = busy && !hasText
  const queue = busy && !/^\/fork(?:\s|$)/i.test(draft.trimStart())

  return (
    <div className="composer-dock">
      <StatusStrip
        indicator={indicator}
        busy={busy}
        since={operationSince}
        processes={runningProcesses}
        onProcesses={onProcesses}
      />
      {outbox.length || pending ? (
        <div className="queue">
          {outbox.map((entry) => (
            <div className="queue-chip sending" key={entry.actionId} data-tip={entry.attempts > 1 ? 'Re-sending after reconnect' : 'Sending'}>
              <Spinner size={12} />
              <span className="clamp">{entry.text}</span>
            </div>
          ))}
          {pending ? (
            <PendingChip
              pending={pending}
              withdrawing={withdrawing}
              canWithdraw={connected && !withdrawing && !hasText}
              onWithdraw={onWithdraw}
            />
          ) : null}
        </div>
      ) : null}
      <div className={`composer glass ${connected ? '' : 'offline'} ${dragging ? 'drop-target' : ''}`} {...dropProps}>
        {popup ? (
          <div className="suggestions">
            {suggestions.length > 0 && <div role="listbox" aria-label="Prompt completions" id={listId}>
              {suggestions.map((item, position) => (
                <button
                  type="button"
                  role="option"
                  id={`${listId}-${position}`}
                  tabIndex={-1}
                  ref={position === index ? selectedOption : undefined}
                  aria-selected={position === index}
                  className={position === index ? 'selected' : ''}
                  key={`${item.kind}:${item.value}`}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => apply(item)}
                  onMouseMove={() => setSelected(item.value)}
                >
                  {item.kind === 'peer' ? <>
                    <Users size={14} />
                    <span className="s-peer">
                      <span className="s-label clamp">{`#${item.label}`}</span>
                      <span className="s-detail clamp" title={item.peer.cwd}>{item.peer.cwd}</span>
                    </span>
                    <span className="s-meta">{item.peer.peer_id.slice(0, 8)} · {item.peer.state}</span>
                  </> : <>
                    {item.kind === 'command' ? <SquareSlash size={14} /> : item.detail === 'folder' ? <Folder size={14} /> : <FileText size={14} />}
                    <span className="s-label">{item.label}</span>
                    {item.kind === 'command' ? <span className="s-detail">{item.detail}</span> : null}
                  </>}
                  {position === index ? <CornerDownLeft size={12} className="s-enter" /> : null}
                </button>
              ))}
            </div>}
            {loading ? <LoadingHint>{loading}</LoadingHint> : note ? <div className="s-none" role="status">{note}</div> : null}
          </div>
        ) : null}
        {attached.length ? (
          <div className="attachments" aria-label="Attachments">
            {attached.map((item) => (
              <div className={`attachment ${item.state}`} key={item.id} data-tip={item.state === 'done' ? item.path : transferDetail(item)}>
                {item.state === 'failed' ? <CircleAlert size={13} className="fail" /> : <Paperclip size={13} />}
                <span className="clamp">{item.name}</span>
                {item.state === 'queued' || item.state === 'running'
                  ? <ProgressBar value={item.size ? Math.round((item.loaded / item.size) * 100) : 0} state={item.state} />
                  : null}
                <button type="button" aria-label={`Remove ${item.name}`} onClick={() => detachFile(item.id)}><X size={12} /></button>
              </div>
            ))}
          </div>
        ) : null}
        <textarea
          {...NO_AUTOFILL}
          ref={field}
          rows={1}
          value={draft}
          placeholder={
            !connected
              ? 'Reconnecting… your draft is kept'
              : answering
                ? 'Answer the question…'
                : (busy ? 'Queue a follow-up…' : `Message ene  ·  / commands  ·  @ files  ·  ${shareBase ? '' : '# peers  ·  '}! shell`)
          }
          aria-label="Message"
          aria-autocomplete="list"
          aria-haspopup="listbox"
          aria-controls={suggestions.length ? listId : undefined}
          aria-activedescendant={suggestions.length && index >= 0 ? `${listId}-${index}` : undefined}
          onFocus={() => setEditing(true)}
          onBlur={() => setEditing(false)}
          onChange={(event) => {
            setEditing(true)
            setDismissed(null)
            onDraft(event.target.value)
            setCursor(event.target.selectionStart ?? event.target.value.length)
            historyIndex.current = null
          }}
          onSelect={(event) => setCursor(event.currentTarget.selectionStart ?? 0)}
          onCompositionStart={() => { composing.current = true; pendingTab.current = false }}
          onCompositionEnd={() => { composing.current = false }}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
        />
        <input
          ref={filePicker}
          type="file"
          multiple
          hidden
          aria-hidden
          tabIndex={-1}
          onChange={(event) => {
            const files = [...(event.target.files ?? [])]
            event.target.value = ''
            attach(files)
          }}
        />
        <div className="composer-bar">
          <IconButton icon={SquareSlash} label="Commands" size="sm" onClick={() => insertToken('/')} />
          <IconButton icon={AtSign} label="Mention a file (@)" size="sm" onClick={() => insertToken('@')} />
          {!shareBase && <IconButton icon={Hash} label="Mention a peer (#)" size="sm" onClick={() => insertToken('#')} />}
          <IconButton icon={Paperclip} label="Attach files (or drop or paste them)" size="sm" disabled={!connected} onClick={() => filePicker.current?.click()} />
          <span className="grow" />
          {shareBase ? <span className="muted small clamp" data-tip="Use /model to change models">{model}</span> : <ModelPicker
            models={options.models}
            modelIds={options.model_ids}
            reload={reloadOptions}
            model={model}
            detail={modelDetail}
            disabled={!connected || busy}
            onModel={onModel}
          />}
          {effort ? (
            <EffortPicker
              efforts={efforts?.length ? efforts : options.reasoning_efforts}
              effort={effort}
              disabled={!connected}
              onEffort={onEffort}
            />
          ) : null}
          {showStop ? (
            <IconButton icon={Square} label="Stop (Esc)" tone="danger" className="send" disabled={!connected} onClick={onCancel} />
          ) : (
            <IconButton
              icon={queue ? ListPlus : ArrowUp}
              label={attaching ? 'Uploading attachments…' : queue ? 'Queue message' : 'Send (Enter)'}
              tone="accent"
              className="send"
              busy={attaching}
              disabled={!hasText || !connected || attaching}
              onClick={send}
            />
          )}
        </div>
      </div>
    </div>
  )
}

function StatusStrip({
  indicator,
  busy,
  since,
  processes,
  onProcesses,
}: {
  indicator: LiveIndicator | null
  busy: boolean
  since: number | null
  processes: number
  onProcesses: () => void
}) {
  const now = useNow(busy)
  if (!busy && !processes) return null
  const started = indicator?.started_at ?? since
  const elapsed = started ? now / 1000 - started : 0
  const countdown = indicator?.countdown
  const label = indicator?.label || 'Working'
  // A multi-line suffix (batch progress) is a summary plus one row per
  // running item; the rows go below the strip instead of one run-on line.
  const [summary, ...details] = indicator && !indicator.input_tokens ? (indicator.suffix ?? '').split('\n') : []
  return (
    <div className="status-strip">
      {busy ? (
        <span className="status-live">
          <span className="pulse" />
          <span className="status-label">{label}</span>
          <span className="muted">
            {countdown ? duration(Math.max(0, countdown - (now - indicator!.receivedAt) / 1000)) : duration(elapsed)}
          </span>
          {indicator && indicator.input_tokens ? (
            <span className="muted">↑{compactNumber(indicator.input_tokens)} ↓{compactNumber(indicator.output_tokens ?? 0)}</span>
          ) : summary ? <span className="muted clamp">{summary}</span> : null}
          {typeof indicator?.ttft === 'number' ? (
            <span className="muted" data-tip="Time to first token of the streaming response">TTFT {latency(indicator.ttft)}</span>
          ) : null}
          {indicator?.tps ? (
            <span className="muted" data-tip="Estimated output speed of the streaming response">~{tokenRate(indicator.tps)}</span>
          ) : null}
          <span className="muted kbd">esc</span>
        </span>
      ) : null}
      {busy && details.length ? (
        <ul className="status-details">
          {details.map((line, index) => (
            <li key={index} className="clamp">{line.replace(/^[├└│]\s*/, '')}</li>
          ))}
        </ul>
      ) : null}
      {processes ? (
        <button type="button" className="status-procs" onClick={onProcesses} data-tip="Background processes">
          <span className="proc-dot" />{processes} running
        </button>
      ) : null}
    </div>
  )
}

/**
 * The queued message. A plain message (clock) joins the running round at its
 * next step; a `/wait` message (list-end) waits for the round to finish, plus
 * any remaining delay, shown in parentheses.
 */
function PendingChip({
  pending,
  withdrawing,
  canWithdraw,
  onWithdraw,
}: {
  pending: PendingMessage
  withdrawing: boolean
  canWithdraw: boolean
  onWithdraw: () => void
}) {
  const waits = pending.steer === false
  const readyAt = pending.ready_at ?? null
  const now = useNow(readyAt !== null)
  const remaining = readyAt === null ? 0 : readyAt - now / 1000
  const delay = remaining > 0 ? duration(Math.ceil(remaining)) : null
  const tip = waits
    ? delay
      ? `Waiting — runs after the current round, in ${delay} at the earliest`
      : 'Waiting — runs after the current round'
    : 'Queued — joins the current round at its next step'
  return (
    <div className={`queue-chip ${waits ? 'waiting' : 'steering'}`}>
      {waits ? <ListEnd size={13} aria-label="Waits for the round" /> : <Clock size={13} aria-label="Joins the round" />}
      <span className="clamp" data-tip={tip}>{pending.text}</span>
      {delay ? <span className="queue-delay">({delay})</span> : null}
      <IconButton
        icon={Undo2}
        size="sm"
        label="Edit queued message"
        busy={withdrawing}
        disabled={!canWithdraw}
        onClick={onWithdraw}
      />
    </div>
  )
}

const pendingOptions = new Map<string, ReturnType<typeof sessionOptions>>()

function initialOptions(cwd: string) {
  const pending = pendingOptions.get(cwd)
  if (pending) return pending
  const request = sessionOptions(cwd)
  pendingOptions.set(cwd, request)
  const clear = () => pendingOptions.delete(cwd)
  request.then(clear, clear)
  return request
}

/** Configured models and reasoning efforts; `reload` refetches after config edits. */
function useSessionOptions(cwd: string): [{ models: string[]; model_ids: Record<string, string>; reasoning_efforts: string[] }, () => void] {
  const [options, setOptions] = useState<{ models: string[]; model_ids: Record<string, string>; reasoning_efforts: string[] }>({
    models: [],
    model_ids: {},
    reasoning_efforts: [],
  })
  const reload = useCallback((initial = false) => {
    if (shareBase) return // The configured model directory is a hub endpoint.
    const request = initial ? initialOptions(cwd) : sessionOptions(cwd)
    request.then(
      (data) => setOptions({ models: data.models, model_ids: data.model_ids ?? {}, reasoning_efforts: data.reasoning_efforts }),
      () => {},
    )
  }, [cwd])
  useEffect(() => reload(true), [reload])
  return [options, reload]
}

/**
 * The session's model, as a compact select. Choosing another configured
 * model sends `/model <alias>`; switching is unavailable mid-round.
 */
function ModelPicker({
  models,
  modelIds,
  reload,
  model,
  detail,
  disabled,
  onModel,
}: {
  models: string[]
  modelIds: Record<string, string>
  reload: () => void
  model: string
  detail?: string
  disabled: boolean
  onModel: (alias: string) => void
}) {
  const choices = model && !models.includes(model) ? [model, ...models] : models
  if (!choices.length) return null
  const label = detail && model && detail !== model ? `${model} (${detail})` : model || detail || 'model'
  const currentId = detail || modelIds[model]
  return (
    <Select
      className="model-picker"
      label="Model"
      tip={disabled ? 'Switch models between rounds' : 'Switch model (/model)'}
      value={model}
      options={choices.map((item) => ({
        value: item,
        icon: <ModelIcon model={item === model ? currentId : modelIds[item]} alias={item} size={14} />,
      }))}
      disabled={disabled}
      onOpen={reload}
      onChange={onModel}
    >
      <ModelIcon model={currentId} alias={model} size={14} />
      <span className="clamp">{label}</span>
    </Select>
  )
}

/**
 * The session's reasoning effort, as a compact select. Choosing a level sends
 * `/effort <level>`, which applies from the next model request, so it stays
 * available mid-round.
 */
function EffortPicker({
  efforts,
  effort,
  disabled,
  onEffort,
}: {
  efforts: string[]
  effort: string
  disabled: boolean
  onEffort: (level: string) => void
}) {
  const choices = efforts.includes(effort) ? efforts : [effort, ...efforts]
  const fixed = choices.length <= 1
  return (
    <Select
      className="model-picker"
      label="Reasoning effort"
      tip={fixed ? 'Fixed reasoning effort' : 'Reasoning effort (/effort)'}
      value={effort}
      options={choices.map((item) => ({ value: item }))}
      disabled={disabled || fixed}
      caret={!fixed}
      onChange={onEffort}
    >
      <Brain size={13} />
      <span className="clamp">{effort}</span>
    </Select>
  )
}
