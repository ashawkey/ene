import { ArrowUpFromLine, CaseSensitive, ChevronDown, ChevronUp, Folder, GitBranch, History, PanelLeft, Pencil, PanelRightClose, PanelRightOpen, RefreshCw, Regex, Search, Star, Users, WholeWord, X } from 'lucide-react'
import { useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react'

import { errorMessage, forkChoices, forkSession, gitBranch } from '../lib/api'
import { toast } from '../lib/toast'
import { ForkPicker } from './ForkPicker'
import { basename, sessionTitle, compactNumber, percent } from '../lib/format'
import type { GitBranch as GitBranchInfo, ProcessActivity, RoundStats, SessionSummary } from '../lib/protocol'
import { encodeChoiceAnswer } from '../lib/protocol'
import { type FindOptions, compileFind } from '../lib/codeFind'
import { contextFraction, roundsVersion } from '../lib/session'
import type { ShareMode } from '../lib/share'
import { store } from '../lib/storage'
import { ALL_FIND_ROLES, type FindScope, type FindStatus } from '../lib/useConversationFind'
import { useSession } from '../lib/useSession'
import { CommitPushDialog } from './CommitPushDialog'
import { Composer } from './Composer'
import { FileViewer, type FileView } from './Files'
import type { InspectorTab } from './Inspector'
import { Inspector, lastInspectorTab } from './Inspector'
import { ProcessViewer } from './ProcessViewer'
import { PromptSheet } from './PromptSheet'
import { PlanCard } from './PlanCard'
import type { TimelineHandle } from './Timeline'
import type { TurnAction } from './TimelineItems'
import { ResizeHandle } from './ResizeHandle'
import { Timeline } from './Timeline'
import { SessionIdContext } from './Markdown'
import { OpenProcessContext } from './TimelineItems'
import { ContextRing, IconButton, LinkBanner, LoadingHint, StateIcon } from './ui'
import { NO_AUTOFILL } from '../lib/noAutofill'
import { MOD_KEY } from '../lib/platform'

const FIND_OPTIONS_KEY = 'ene.find'
// The hub also rejects these owner-only commands on the scoped session socket.
const ownerCommands = new Set(['fork', 'clear', 'resume', 'star', 'agents', 'auth', 'login', 'logout'])

/** Find toggles, shared by every session and kept across reloads. */
function loadFindOptions(): FindOptions {
  const options: FindOptions = { caseSensitive: false, wholeWord: false, regex: false }
  try {
    const saved = JSON.parse(store.get(FIND_OPTIONS_KEY) ?? '{}')
    for (const key of Object.keys(options) as Array<keyof FindOptions>) options[key] = saved?.[key] === true
  } catch {
    // A corrupt entry just resets the toggles.
  }
  return options
}

export function SessionPane({
  summary,
  mode,
  active,
  inspector,
  onInspector,
  inspectorMaximized,
  onToggleInspectorWidth,
  onToggleStar,
  onGone,
  onForked,
  onLegacyFork,
  onQuestion,
  onMenu,
  findOpen,
  onFindOpen,
}: {
  summary: SessionSummary
  mode: ShareMode | null
  active: boolean
  inspector: InspectorTab | null
  onInspector: (tab: InspectorTab | null) => void
  inspectorMaximized: boolean
  onToggleInspectorWidth: () => void
  onToggleStar?: () => void
  onGone: () => void
  onForked: (source: string, child: string) => void
  onLegacyFork: (source: string, local: boolean) => void
  onQuestion: () => void
  onMenu: () => void
  findOpen: boolean
  onFindOpen: (open: boolean) => void
}) {
  const readOnly = mode === 'read'
  const session = useSession(summary.id, onGone, active, readOnly ? undefined : onQuestion, mode ? undefined : onLegacyFork)
  const { view } = session
  const commands = useMemo(() => mode
    ? Object.fromEntries(Object.entries(view.commands).filter(([name]) => !ownerCommands.has(name)))
    : view.commands, [mode, view.commands])
  const connected = session.status === 'open'
  const timeline = useRef<TimelineHandle | null>(null)
  const [viewing, setViewing] = useState<{ path: string; changed?: boolean; line?: number; view?: FileView } | null>(null)
  const [commitOpen, setCommitOpen] = useState(false)
  const [gitRefresh, setGitRefresh] = useState(0)
  const openFile = useCallback(
    (path: string, changed?: boolean, line?: number, view?: FileView) => setViewing({ path, changed, line, view }),
    [],
  )
  const closeFile = useCallback(() => setViewing(null), [])
  const [processId, setProcessId] = useState<string | null>(null)
  const closeProcess = useCallback(() => setProcessId(null), [])
  // Timeline tool cards link to a process only while this session lists it.
  // Read through a ref: snapshots arrive every half second while processes
  // run, and must not re-render every tool card.
  const knownProcesses = useRef(view.processes.processes)
  knownProcesses.current = view.processes.processes
  const openProcess = useMemo(() => ({
    find: (id: string) => knownProcesses.current.find((item) => item.process_id === id) ?? null,
    open: setProcessId,
  }), [])
  // Keep showing the last pushed state of a process that ages out of the
  // snapshot, so an open viewer does not vanish.
  const lastProcess = useRef<ProcessActivity | null>(null)
  const viewedProcess = processId === null
    ? null
    : view.processes.processes.find((item) => item.process_id === processId)
      ?? (lastProcess.current?.process_id === processId ? lastProcess.current : null)
  lastProcess.current = viewedProcess
  const [query, setQuery] = useState('')
  const [findOptions, setFindOptions] = useState(loadFindOptions)
  const [findScope, setFindScope] = useState(ALL_FIND_ROLES)
  const toggleFindRole = (role: keyof FindScope) => setFindScope((scope) => ({ ...scope, [role]: !scope[role] }))
  const [findStep, setFindStep] = useState(0)
  const [findStatus, setFindStatus] = useState<FindStatus>({ index: -1, count: 0, truncated: false })
  // Only the visible pane searches: highlights are page-wide.
  const deferredQuery = useDeferredValue(findOpen && active ? query : '')
  const compiled = useMemo(() => compileFind(deferredQuery, findOptions), [deferredQuery, findOptions])
  const findPattern = compiled && 'pattern' in compiled ? compiled.pattern : null
  const findError = compiled && 'error' in compiled ? compiled.error : ''
  const toggleFind = (key: keyof FindOptions) => setFindOptions((value) => {
    const next = { ...value, [key]: !value[key] }
    store.set(FIND_OPTIONS_KEY, JSON.stringify(next))
    return next
  })
  const [focusSignal, setFocusSignal] = useState(0)
  const findInput = useRef<HTMLInputElement>(null)
  const busy = view.operationId !== null
  // An open agent question that accepts typed answers takes the composer's
  // message as its answer; commands still go to the session.
  const answering = view.prompt?.kind === 'choice' && view.prompt.allow_other === true
  // Reply forks bypass the worker's queue, even during a round.
  const [forkName, setForkName] = useState<string | null>(null)
  const [forking, setForking] = useState(false)
  const fork = useCallback((at: number, name?: string) => {
    if (forking) return false
    setForking(true)
    setForkName(null)
    forkSession(summary.id, at, name || undefined)
      .then((child) => onForked(summary.id, child))
      .catch((exc) => toast(errorMessage(exc)))
      .finally(() => setForking(false))
    return true
  }, [summary.id, onForked, forking])
  const submit = useCallback((text: string): boolean => {
    const trimmed = text.trim()
    if (mode && ownerCommands.has(trimmed.match(/^\/(\S+)/)?.[1].toLowerCase() ?? '')) {
      toast('This command is not available in a shared session.', 'info')
      return false
    }
    const match = /^\/fork(?:\s+([\s\S]+))?$/i.exec(trimmed)
    if (match) {
      const args = match[1] ?? ''
      if (/^--reply(?:\s|$)/.test(args)) {
        const target = /^--reply\s+(\S+)(?:\s+([\s\S]+))?$/.exec(args)
        if (!target || !Number.isFinite(Number(target[1]))) {
          toast('Usage: /fork [--reply <time>] [name]')
          return false
        }
        return fork(Number(target[1]), target[2])
      }
      if (!busy) return session.submit(text) // Keep the worker's editable prompt-boundary fork.
      if (forking) return false
      setForkName(args)
      return true
    }
    if (answering && trimmed && !trimmed.startsWith('/') && !trimmed.startsWith('!')) {
      return session.answer(encodeChoiceAnswer([], trimmed))
    }
    return session.submit(text)
  }, [mode, answering, busy, fork, forking, session.answer, session.submit])
  const fraction = contextFraction(view.context)

  useEffect(() => {
    if (active) setFocusSignal((value) => value + 1)
  }, [active])

  useEffect(() => {
    if (active && findOpen) {
      findInput.current?.focus()
      findInput.current?.select()
    }
    if (!findOpen) setQuery('')
  }, [active, findOpen])

  // Refresh the file browser whenever a round finishes (the agent may have
  // written files).
  const filesRefresh = roundsVersion(view.rounds)

  // The transcript can include inherited, interim or failed replies. Only the
  // worker knows which timestamps correspond to committed branch revisions.
  // Only the unfiltered owner stream can use the snapshot cursor to skip
  // redundant lookups while historical operations toggle busy on and off.
  const replaying = view.replayThrough !== null && view.lastSeq < view.replayThrough
  const [forkTimes, setForkTimes] = useState<Set<number>>()
  useEffect(() => {
    setForkTimes(undefined)
    if (mode || !active || !connected || replaying) return
    let current = true
    forkChoices(summary.id).then((choices) => {
      if (current) setForkTimes(new Set(choices.map((choice) => choice.created_at)))
    }).catch(() => { /* No verified fork points on a failed lookup. */ })
    return () => { current = false }
  }, [mode, active, connected, replaying, summary.id, summary.conversation_id, summary.state, view.streamKey, view.timelineResetSeq, filesRefresh, busy])

  // The agent may switch branches, so re-check after each round as well.
  const [branch, setBranch] = useState<GitBranchInfo | null>(null)
  const [branchRefresh, setBranchRefresh] = useState(0)
  const [completedBranchRefresh, setCompletedBranchRefresh] = useState(0)
  const branchLoading = branchRefresh !== completedBranchRefresh
  useEffect(() => {
    if (readOnly || !active) return
    let cancelled = false
    gitBranch(summary.id).then(
      (info) => { if (!cancelled) setBranch(info.git && info.branch ? info : null) },
      () => { /* Keep the last branch visible so the user can retry. */ },
    ).finally(() => { if (!cancelled) setCompletedBranchRefresh(branchRefresh) })
    return () => { cancelled = true }
  }, [readOnly, active, summary.id, summary.cwd, filesRefresh, branchRefresh])

  const openStats = useCallback(() => onInspector('stats'), [onInspector])
  const { command } = session
  const runTurn = useCallback((action: TurnAction, at: number) => {
    if (action === 'fork') fork(at)
    else command(`/${action} --reply ${at}`)
  }, [command, fork])
  const jumpRound = useCallback((round: RoundStats) => {
    timeline.current?.scrollToRound(round)
    if (window.matchMedia?.('(max-width: 1100px)').matches) onInspector(null)
  }, [onInspector])

  // Read the draft through a ref so this callback stays stable and the
  // memoized file viewer does not re-render on every streamed update.
  const draftRef = useRef(session.draft)
  draftRef.current = session.draft
  const { setDraft } = session
  const insert = useCallback((token: string) => {
    const draft = draftRef.current
    setDraft(draft && !/\s$/.test(draft) ? `${draft} ${token}` : `${draft}${token}`)
    setViewing(null)
    setFocusSignal((value) => value + 1)
  }, [setDraft])
  const mention = useCallback((path: string) => insert(`@${path} `), [insert])

  // On narrow screens the panel covers the composer, so close it first.
  const fromPanel = useCallback((text: string) => {
    if (window.matchMedia?.('(max-width: 1100px)').matches) onInspector(null)
    insert(text)
  }, [insert, onInspector])
  const mentionFromPanel = useCallback((path: string) => fromPanel(`@${path} `), [fromPanel])

  const contextTip = useMemo(() => {
    const context = view.context
    if (!context) return 'Context'
    const limit = context.context_limit ? ` / ${compactNumber(context.context_limit)}` : ''
    return `Context ${compactNumber(context.context_tokens)}${limit}`
  }, [view.context])

  const viewers = summary.viewers ?? 0
  const title = sessionTitle(summary)

  return (
    <SessionIdContext.Provider value={readOnly ? null : summary.id}>
    <section className={`pane ${active ? 'active' : ''} ${inspector && inspectorMaximized ? 'inspector-maximized' : ''}`} hidden={!active} aria-label={title}>
      <div className="pane-main">
        {active && inspector && !inspectorMaximized ? <ResizeHandle panel="inspector" /> : null}
        <header className="pane-header glass">
          <IconButton icon={PanelLeft} label="Sessions" className="menu-btn" onClick={onMenu} />
          <div className="pane-title">
            <StateIcon state={busy ? 'working' : summary.state} />
            {readOnly ? <span className="clamp">{title}</span> : <SessionName
              name={summary.name}
              fallback={title}
              disabled={!connected}
              onRename={(name) => session.command(`/name ${name}`)}
            />}
            {mode && <span className={`share-badge ${readOnly ? 'readonly' : ''}`}>{readOnly ? 'Read-only' : 'Collaborator'}</span>}
            {(!readOnly || viewers > 1) && <div className="pane-chips">
              {!readOnly && <>
                <button type="button" className="chip" onClick={() => onInspector('files')} data-tip={summary.cwd}>
                  <Folder size={12} /><span className="clamp">{basename(summary.cwd)}</span>
                </button>
                {branch ? (
                  <>
                    <button type="button" className="chip chip-branch" onClick={() => onInspector('files')} data-tip={branch.detached ? 'Detached HEAD' : 'Git branch'}>
                      <GitBranch size={12} /><span className="clamp">{branch.branch}</span>
                    </button>
                    <IconButton
                      icon={RefreshCw}
                      size="sm"
                      className="branch-refresh"
                      label="Refresh Git branch"
                      busy={branchLoading}
                      disabled={branchLoading}
                      onClick={() => setBranchRefresh((value) => value + 1)}
                    />
                    {!mode ? (
                      <IconButton
                        icon={ArrowUpFromLine}
                        size="sm"
                        className="branch-commit"
                        label="Commit & Push"
                        onClick={() => setCommitOpen(true)}
                      />
                    ) : null}
                  </>
                ) : null}
              </>}
              {viewers > 1 ? (
                <span
                  className="chip chip-viewers"
                  data-tip={`${viewers} browsers are viewing this session`}
                  aria-label={`${viewers} viewers`}
                >
                  <Users size={12} aria-hidden="true" />
                  <span>{viewers}</span>
                </span>
              ) : null}
            </div>}
          </div>
          <span className="grow" />
          {!readOnly && <button type="button" className="context-btn" onClick={openStats} data-tip={contextTip} aria-label={contextTip}>
            <ContextRing fraction={fraction} />
            <span>{fraction !== null ? percent(fraction) : view.context ? compactNumber(view.context.context_tokens) : '—'}</span>
          </button>}
          <div className="header-actions">
            <IconButton icon={Search} label={`Find in conversation (${MOD_KEY}F)`} active={findOpen} onClick={() => onFindOpen(!findOpen)} />
            {onToggleStar && summary.conversation_id ? (
              <IconButton
                icon={Star}
                className={`star-btn ${summary.starred ? 'starred' : ''}`}
                label={summary.starred ? 'Unstar session' : 'Star session'}
                active={Boolean(summary.starred)}
                onClick={onToggleStar}
              />
            ) : null}
            {!readOnly && <IconButton
              icon={inspector ? PanelRightClose : PanelRightOpen}
              label={inspector ? 'Close panel' : mode ? 'Files, terminal, statistics, tasks, info' : 'Files, terminal, library, statistics, tasks, info'}
              active={inspector !== null}
              onClick={() => onInspector(inspector ? null : lastInspectorTab())}
            />}
          </div>
        </header>

        {findOpen && active ? (
          <div role="search" aria-label="Conversation history" className={`find-bar glass ${findError ? 'invalid' : ''}`}>
            <div className="find-row">
              <Search size={14} />
              <input
                {...NO_AUTOFILL}
                ref={findInput}
                value={query}
                placeholder="Find in messages"
                aria-label="Find in conversation"
                aria-invalid={findError ? true : undefined}
                data-tip={findError || undefined}
                onChange={(event) => setQuery(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    setFindStep((value) => value + (event.shiftKey ? -1 : 1))
                  } else if (event.key === 'Escape') {
                    event.preventDefault()
                    onFindOpen(false)
                  } else if (event.altKey && !event.metaKey && !event.ctrlKey) {
                    // VS Code's Alt+C / Alt+W / Alt+R toggles.
                    const key = ({ KeyC: 'caseSensitive', KeyW: 'wholeWord', KeyR: 'regex' } as const)[event.code]
                    if (key) {
                      event.preventDefault()
                      toggleFind(key)
                    }
                  }
                }}
              />
              <span className="find-count muted small" role="status">
                {findError ? 'Invalid' : deferredQuery
                  ? findStatus.count ? `${findStatus.index + 1}/${findStatus.count}${findStatus.truncated ? '+' : ''}` : 'No results'
                  : ''}
              </span>
              <div className="find-options" role="group" aria-label="Search options">
                <IconButton icon={CaseSensitive} size="sm" label="Match case (Alt+C)" active={findOptions.caseSensitive} onClick={() => toggleFind('caseSensitive')} />
                <IconButton icon={WholeWord} size="sm" label="Whole word (Alt+W)" active={findOptions.wholeWord} onClick={() => toggleFind('wholeWord')} />
                <IconButton icon={Regex} size="sm" label="Regex (Alt+R)" active={findOptions.regex} onClick={() => toggleFind('regex')} />
              </div>
              <div className="find-options" role="group" aria-label="Message types">
                <button type="button" className={`icon-btn sm find-role ${findScope.user ? 'active' : ''}`} aria-label="Search user messages" aria-pressed={findScope.user} data-tip="Search user messages" onClick={() => toggleFindRole('user')}>U</button>
                <button type="button" className={`icon-btn sm find-role ${findScope.assistant ? 'active' : ''}`} aria-label="Search assistant replies" aria-pressed={findScope.assistant} data-tip="Search assistant replies" onClick={() => toggleFindRole('assistant')}>A</button>
              </div>
              <IconButton icon={ChevronUp} size="sm" label="Previous match (Shift+Enter)" disabled={!findStatus.count} onClick={() => setFindStep((value) => value - 1)} />
              <IconButton icon={ChevronDown} size="sm" label="Next match (Enter)" disabled={!findStatus.count} onClick={() => setFindStep((value) => value + 1)} />
              {view.historyBefore !== null ? (
                <IconButton icon={History} size="sm" label="Load earlier history to search it" onClick={() => timeline.current?.loadOlder()} />
              ) : null}
              <IconButton icon={X} size="sm" label="Close (Escape)" onClick={() => onFindOpen(false)} />
            </div>
          </div>
        ) : null}

        <OpenProcessContext.Provider value={readOnly ? null : openProcess}>
        <Timeline
          view={view}
          active={active}
          handle={timeline}
          memoryKey={summary.id}
          workspace={summary.cwd}
          find={findPattern}
          findScope={findScope}
          findStep={findStep}
          onFindStatus={setFindStatus}
          onOpenFile={readOnly ? undefined : openFile}
          forkTimes={active && connected ? forkTimes : undefined}
          canTranslate={!readOnly}
          onTurn={!readOnly && connected ? runTurn : undefined}
          onLoadOlder={session.loadOlder}
        />
        </OpenProcessContext.Provider>

        {active && forkName !== null && (
          <ForkPicker sessionId={summary.id} onPick={(at) => fork(at, forkName)} onClose={() => setForkName(null)} />
        )}
        <div className="dock">
          {active ? <LinkBanner status={session.status} onRetry={() => session.retry()} /> : null}
          {!readOnly && <>
          {forking && <LoadingHint>Starting forked session…</LoadingHint>}
          <PlanCard plan={view.plan} collapsed={view.prompt !== null} />
          {view.prompt ? (
            <PromptSheet prompt={view.prompt} active={active} connected={connected} onAnswer={session.answer} onCancel={session.dismissPrompt} />
          ) : null}
          <Composer
            sessionId={summary.id}
            active={active}
            draft={session.draft}
            onDraft={session.setDraft}
            onSubmit={submit}
            onCancel={session.cancel}
            onWithdraw={session.withdraw}
            busy={busy}
            connected={connected}
            commands={commands}
            history={view.history}
            pending={view.pending}
            outbox={session.outbox}
            withdrawing={session.withdrawing}
            indicator={view.indicator}
            operationSince={view.operationSince}
            runningProcesses={view.processes.running}
            onProcesses={() => onInspector('tasks')}
            focusSignal={focusSignal}
            cwd={summary.cwd}
            answering={answering}
            model={summary.model}
            modelDetail={view.context?.model}
            onModel={(alias) => session.command(`/model ${alias}`)}
            effort={view.context?.reasoning_effort}
            efforts={view.context?.reasoning_efforts}
            onEffort={(level) => session.command(`/effort ${level}`)}
          />
          </>}
        </div>
      </div>

      {active && inspector ? (
        <>
          <div className="inspector-scrim" onClick={() => onInspector(null)} />
          <Inspector
            tab={inspector}
            onTab={onInspector}
            onClose={() => onInspector(null)}
            maximized={inspectorMaximized}
            onToggleWidth={onToggleInspectorWidth}
            sessionId={summary.id}
            summary={summary}
            rounds={view.rounds}
            activeRound={view.activeRound}
            busy={busy}
            context={view.context}
            operationSince={view.operationSince}
            processes={view.processes}
            info={view.info}
            connected={connected}
            filesRefresh={filesRefresh + gitRefresh}
            onOpenFile={openFile}
            onMention={mentionFromPanel}
            onAsk={fromPanel}
            onCommand={command}
            onJumpRound={jumpRound}
            onOpenProcess={setProcessId}
          />
        </>
      ) : null}

      {active && viewedProcess ? (
        <ProcessViewer
          key={viewedProcess.process_id}
          sessionId={summary.id}
          workspace={summary.cwd}
          process={viewedProcess}
          receivedAt={view.processes.receivedAt}
          connected={connected}
          onClose={closeProcess}
          onOpenFile={openFile}
        />
      ) : null}

      {active && viewing ? (
        <FileViewer
          key={`${viewing.path}:${viewing.line ?? ''}:${viewing.view ?? ''}`}
          sessionId={summary.id}
          path={viewing.path}
          changed={viewing.changed}
          line={viewing.line}
          view={viewing.view}
          onClose={closeFile}
          onMention={mention}
        />
      ) : null}

      {active && commitOpen ? (
        <CommitPushDialog
          sessionId={summary.id}
          onDone={() => {
            setGitRefresh((value) => value + 1)
            setBranchRefresh((value) => value + 1)
          }}
          onClose={() => setCommitOpen(false)}
        />
      ) : null}
    </section>
    </SessionIdContext.Provider>
  )
}

/** The session title; click to rename (same as `/name <name>`). */
function SessionName({
  name,
  fallback,
  disabled,
  onRename,
}: {
  name: string | undefined
  fallback: string
  disabled: boolean
  onRename: (name: string) => boolean
}) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState('')
  const input = useRef<HTMLInputElement>(null)
  useEffect(() => {
    if (editing) input.current?.select()
  }, [editing])

  const commit = () => {
    if (!editing) return
    setEditing(false)
    const next = value.replace(/\s+/g, ' ').trim()
    if (next && next !== (name ?? '')) onRename(next)
  }

  if (editing) {
    return (
      <input
        {...NO_AUTOFILL}
        ref={input}
        className="name-input"
        value={value}
        placeholder={fallback}
        aria-label="Session name"
        maxLength={120}
        onChange={(event) => setValue(event.target.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            event.preventDefault()
            commit()
          } else if (event.key === 'Escape') {
            event.preventDefault()
            setEditing(false)
          }
        }}
      />
    )
  }
  return (
    <button
      type="button"
      className="name-btn"
      disabled={disabled}
      data-tip="Rename session"
      onClick={() => {
        setValue(name || fallback)
        setEditing(true)
      }}
    >
      <span className="clamp">{fallback}</span>
      <Pencil size={12} className="name-pencil" />
    </button>
  )
}
