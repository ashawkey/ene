import { ArrowUpFromLine, FolderGit2, GitCommitHorizontal, RefreshCw, X } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { errorMessage, gitCommitPush, listChanges } from '../lib/api'
import { MOD_KEY, hasShortcutModifier } from '../lib/platform'
import type { GitChanges, GitCommitPushResult } from '../lib/protocol'
import { toast } from '../lib/toast'
import { IconButton, LoadingHint, Modal, Spinner } from './ui'

const STATUS_LETTER: Record<string, string> = {
  modified: 'M',
  added: 'A',
  deleted: 'D',
  renamed: 'R',
  copied: 'C',
  conflict: 'U',
  untracked: '?',
}

const PREVIEW_LIMIT = 40

export function CommitPushDialog({
  sessionId,
  initialChanges,
  onDone,
  onClose,
}: {
  sessionId: string
  initialChanges?: GitChanges | null
  /** Called with refreshed git status after any commit or push succeeds. */
  onDone?: (result: GitCommitPushResult) => void
  onClose: () => void
}) {
  const [changes, setChanges] = useState<GitChanges | null>(initialChanges ?? null)
  const [loading, setLoading] = useState(!initialChanges)
  const [loadError, setLoadError] = useState('')
  const [message, setMessage] = useState('')
  const [stageAll, setStageAll] = useState(true)
  const [pending, setPending] = useState<'commit' | 'commit-push' | 'push' | null>(null)
  const [error, setError] = useState('')
  const [partialCommit, setPartialCommit] = useState<string | null>(null)
  const textarea = useRef<HTMLTextAreaElement>(null)
  const busy = pending !== null

  const refreshStatus = useCallback(async () => {
    setLoading(true)
    setLoadError('')
    try {
      const next = await listChanges(sessionId)
      setChanges(next)
      if (next.error) setLoadError(next.error)
    } catch (exc) {
      setLoadError(errorMessage(exc, 'Could not load Git changes.'))
    } finally {
      setLoading(false)
    }
  }, [sessionId])

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setLoadError('')
    listChanges(sessionId)
      .then((next) => {
        if (cancelled) return
        setChanges(next)
        if (next.error) setLoadError(next.error)
      })
      .catch((exc) => {
        if (!cancelled) setLoadError(errorMessage(exc, 'Could not load Git changes.'))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [sessionId])

  useEffect(() => {
    textarea.current?.focus()
  }, [])

  const items = changes?.changes ?? []
  const stagedCount = useMemo(() => items.filter((item) => item.staged).length, [items])
  const commitItems = useMemo(
    () => (stageAll ? items : items.filter((item) => item.staged)),
    [items, stageAll],
  )
  const ahead = changes?.ahead ?? 0
  const behind = changes?.behind ?? 0
  const detached = Boolean(changes?.detached)
  const truncated = Boolean(changes?.truncated)
  const isRepo = changes?.git !== false
  const hasMessage = message.trim().length > 0
  const canCommit = isRepo && !busy && hasMessage && commitItems.length > 0
  const showPushOnly = isRepo && !detached && !canCommit && (commitItems.length === 0 || Boolean(partialCommit)) && (ahead > 0 || Boolean(partialCommit) || !changes?.upstream)
  const canPushOnly = showPushOnly && !busy

  const run = async (action: 'commit' | 'commit-push' | 'push') => {
    if (busy) return
    setPending(action)
    setError('')
    try {
      const result = await gitCommitPush(sessionId, {
        message: action === 'push' ? '' : message.trim(),
        push: action !== 'commit',
        stage_all: stageAll,
      })
      setChanges(result.changes)
      onDone?.(result)

      if (result.committed && !result.pushed && action === 'commit-push') {
        setMessage('')
        setPartialCommit(result.commit || 'HEAD')
        setError(result.push_error || 'git push failed.')
        toast(`Committed ${result.commit || 'changes'}, but push failed.`, 'error')
        return
      }

      if (result.committed && result.pushed) {
        const target = result.upstream || result.branch || 'remote'
        toast(`Committed ${result.commit || ''} and pushed to ${target}.`.replace('  ', ' '), 'success')
      } else if (result.committed) {
        toast(`Committed ${result.commit || 'changes'} on ${result.branch || 'branch'}.`, 'success')
      } else if (result.pushed) {
        const target = result.upstream || result.branch || 'remote'
        toast(`Pushed to ${target}.`, 'success')
      }
      onClose()
    } catch (exc) {
      setError(errorMessage(exc, 'Git action failed.'))
    } finally {
      setPending(null)
    }
  }

  return (
    <Modal label="Commit & Push" className="git-commit-modal" onClose={() => { if (!busy) onClose() }}>
      <header className="modal-head">
        <h2 className="grow">Commit &amp; Push</h2>
        <IconButton
          icon={RefreshCw}
          size="sm"
          label="Refresh status"
          busy={loading}
          disabled={busy || loading}
          onClick={() => void refreshStatus()}
        />
        <IconButton icon={X} label="Close" disabled={busy} onClick={onClose} />
      </header>

      <form
        onSubmit={(event) => {
          event.preventDefault()
          if (canCommit && !detached) void run('commit-push')
          else if (canPushOnly) void run('push')
        }}
      >
        <div className="git-commit-meta">
          {changes?.branch ? (
            <span className="git-branch-pill">
              <FolderGit2 size={13} />
              <span>{changes.branch}</span>
              {changes.upstream ? <span className="muted">→ {changes.upstream}</span> : <span className="muted">no upstream</span>}
              {ahead || behind ? (
                <span className="tracking">
                  {ahead ? <span>↑{ahead}</span> : null}
                  {behind ? <span>↓{behind}</span> : null}
                </span>
              ) : null}
            </span>
          ) : loading ? (
            <LoadingHint>Checking repository…</LoadingHint>
          ) : null}
          {isRepo && items.length > 0 ? (
            <label className="git-stage-toggle">
              <input
                type="checkbox"
                checked={stageAll}
                disabled={busy}
                onChange={(event) => {
                  setStageAll(event.target.checked)
                  if (partialCommit) setPartialCommit(null)
                }}
              />
              <span>Stage all ({items.length}{truncated ? '+' : ''})</span>
            </label>
          ) : null}
        </div>

        {loadError ? <p className="form-error" role="alert">{loadError}</p> : null}
        {changes && !changes.git && !loadError ? (
          <p className="git-commit-empty">Workspace is not a Git repository.</p>
        ) : null}

        {isRepo ? (
          <>
            <div className="git-commit-files" aria-label="Files to commit">
              {loading && !changes ? (
                <LoadingHint>Loading changed files…</LoadingHint>
              ) : commitItems.length === 0 ? (
                <div className="git-commit-empty">
                  {items.length === 0
                    ? ahead > 0
                      ? `Working tree clean. ${ahead} local ${ahead === 1 ? 'commit' : 'commits'} ready to push.`
                      : 'Working tree clean.'
                    : `No staged files (${items.length} unstaged). Enable "Stage all" to include them.`}
                </div>
              ) : (
                <>
                  <div className="git-commit-files-head">
                    <span>
                      {stageAll
                        ? `${commitItems.length}${truncated ? '+' : ''} ${commitItems.length === 1 && !truncated ? 'file' : 'files'} to commit`
                        : `${stagedCount}${truncated ? '+' : ''} staged ${stagedCount === 1 && !truncated ? 'file' : 'files'} to commit`}
                    </span>
                  </div>
                  <ul>
                    {commitItems.slice(0, PREVIEW_LIMIT).map((change) => (
                      <li key={change.path}>
                        <span className={`git-badge ${change.status}`}>{STATUS_LETTER[change.status] ?? 'M'}</span>
                        <span className="git-commit-path" title={change.path}>{change.path}</span>
                      </li>
                    ))}
                    {commitItems.length > PREVIEW_LIMIT || truncated ? (
                      <li className="muted">
                        {truncated
                          ? '…and more (status list capped; all workspace changes will be staged)'
                          : `…and ${commitItems.length - PREVIEW_LIMIT} more`}
                      </li>
                    ) : null}
                  </ul>
                </>
              )}
            </div>

            <div className="field">
              <label className="field-label" htmlFor="git-commit-message">
                <span>Commit message</span>
                <span className="field-note">{MOD_KEY}↵ to commit &amp; push</span>
              </label>
              <textarea
                id="git-commit-message"
                ref={textarea}
                className="git-commit-textarea"
                rows={4}
                value={message}
                disabled={busy}
                placeholder="Describe your changes…"
                onChange={(event) => {
                  setMessage(event.target.value)
                  if (partialCommit && event.target.value.trim()) setPartialCommit(null)
                  if (error && !partialCommit) setError('')
                }}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && hasShortcutModifier(event) && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    if (canCommit && !detached) void run('commit-push')
                    else if (canPushOnly) void run('push')
                  }
                }}
              />
            </div>
          </>
        ) : null}

        {partialCommit ? (
          <p className="git-commit-notice" role="status">
            Commit <code>{partialCommit}</code> was created locally, but pushing failed. Fix the remote issue or retry Push below.
          </p>
        ) : null}
        {error ? <p className="form-error git-commit-error" role="alert">{error}</p> : null}

        <div className="modal-foot">
          <button type="button" className="btn" disabled={busy} onClick={onClose}>
            Cancel
          </button>
          {isRepo && commitItems.length > 0 ? (
            <button
              type="button"
              className="btn"
              disabled={!canCommit}
              onClick={() => void run('commit')}
            >
              {pending === 'commit' ? <Spinner size={14} /> : <GitCommitHorizontal size={15} />}
              <span>Commit</span>
            </button>
          ) : null}
          {showPushOnly ? (
            <button
              type="button"
              className="btn primary"
              disabled={busy}
              onClick={() => void run('push')}
            >
              {pending === 'push' ? <Spinner size={14} /> : <ArrowUpFromLine size={15} />}
              <span>{partialCommit ? 'Retry Push' : ahead > 0 ? `Push (↑${ahead})` : 'Push'}</span>
            </button>
          ) : (
            <button
              type="submit"
              className="btn primary"
              disabled={!canCommit || detached}
            >
              {pending === 'commit-push' ? <Spinner size={14} /> : <ArrowUpFromLine size={15} />}
              <span>Commit &amp; Push</span>
            </button>
          )}
        </div>
      </form>
    </Modal>
  )
}
