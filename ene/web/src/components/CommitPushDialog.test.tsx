import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, gitCommitPush, listChanges } from '../lib/api'
import type { GitChanges, GitCommitPushResult } from '../lib/protocol'
import { CommitPushDialog } from './CommitPushDialog'
import { Toasts } from './ui'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  listChanges: vi.fn(),
  gitCommitPush: vi.fn(),
}))

const sampleChanges: GitChanges = {
  git: true,
  branch: 'main',
  upstream: 'origin/main',
  ahead: 0,
  behind: 0,
  changes: [
    { path: 'src/app.ts', status: 'modified', staged: true, unstaged: false, added: 5, removed: 2 },
    { path: 'src/new.ts', status: 'untracked', staged: false, unstaged: true, added: 10, removed: 0 },
  ],
}

const cleanChanges: GitChanges = {
  git: true,
  branch: 'main',
  upstream: 'origin/main',
  ahead: 0,
  behind: 0,
  changes: [],
}

afterEach(() => {
  vi.clearAllMocks()
})

describe('CommitPushDialog', () => {
  it('commits and pushes with the entered commit message and closes on success', async () => {
    vi.mocked(listChanges).mockResolvedValue(sampleChanges)
    const result: GitCommitPushResult = {
      committed: true,
      pushed: true,
      commit: 'abc1234',
      branch: 'main',
      upstream: 'origin/main',
      push_error: '',
      changes: cleanChanges,
    }
    vi.mocked(gitCommitPush).mockResolvedValue(result)
    const onDone = vi.fn()
    const onClose = vi.fn()

    render(
      <>
        <CommitPushDialog sessionId="s1" initialChanges={sampleChanges} onDone={onDone} onClose={onClose} />
        <Toasts />
      </>,
    )

    expect(screen.getByText('src/app.ts')).toBeInTheDocument()
    expect(screen.getByText('src/new.ts')).toBeInTheDocument()

    const submit = screen.getByRole('button', { name: 'Commit & Push' })
    expect(submit).toBeDisabled()

    const input = screen.getByLabelText(/Commit message/)
    fireEvent.change(input, { target: { value: 'feat: add shortcut' } })
    expect(submit).toBeEnabled()

    await act(async () => {
      fireEvent.click(submit)
    })

    expect(gitCommitPush).toHaveBeenCalledWith('s1', {
      message: 'feat: add shortcut',
      push: true,
      stage_all: true,
    })
    expect(onDone).toHaveBeenCalledWith(result)
    expect(onClose).toHaveBeenCalled()
    expect(screen.getByText(/Committed abc1234 and pushed to origin\/main/)).toBeInTheDocument()
  })

  it('keeps the dialog open with Retry Push when commit succeeds but push fails', async () => {
    vi.mocked(listChanges).mockResolvedValue(sampleChanges)
    const partial: GitCommitPushResult = {
      committed: true,
      pushed: false,
      commit: 'def5678',
      branch: 'main',
      upstream: 'origin/main',
      push_error: 'remote rejected: permission denied',
      changes: { ...cleanChanges, ahead: 1 },
    }
    vi.mocked(gitCommitPush)
      .mockResolvedValueOnce(partial)
      .mockResolvedValueOnce({
        committed: false,
        pushed: true,
        commit: '',
        branch: 'main',
        upstream: 'origin/main',
        push_error: '',
        changes: cleanChanges,
      })

    const onClose = vi.fn()
    render(
      <>
        <CommitPushDialog sessionId="s1" initialChanges={sampleChanges} onClose={onClose} />
        <Toasts />
      </>,
    )

    fireEvent.change(screen.getByLabelText(/Commit message/), { target: { value: 'fix: bug' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Commit & Push' }))
    })

    expect(onClose).not.toHaveBeenCalled()
    const dialog = screen.getByRole('dialog', { name: 'Commit & Push' })
    expect(within(dialog).getByRole('alert')).toHaveTextContent('remote rejected: permission denied')
    const retry = screen.getByRole('button', { name: 'Retry Push' })

    await act(async () => {
      fireEvent.click(retry)
    })

    expect(gitCommitPush).toHaveBeenLastCalledWith('s1', {
      message: '',
      push: true,
      stage_all: true,
    })
    expect(onClose).toHaveBeenCalled()
  })

  it('supports commit-only with staged files only and shows API errors', async () => {
    vi.mocked(listChanges).mockResolvedValue(sampleChanges)
    vi.mocked(gitCommitPush).mockRejectedValueOnce(new ApiError('hook failed', 500))

    render(<CommitPushDialog sessionId="s1" initialChanges={sampleChanges} onClose={() => {}} />)

    const toggle = screen.getByRole('checkbox', { name: /Stage all/ })
    fireEvent.click(toggle)
    expect(screen.getByText('src/app.ts')).toBeInTheDocument()
    expect(screen.queryByText('src/new.ts')).toBeNull()

    fireEvent.change(screen.getByLabelText(/Commit message/), { target: { value: 'staged only' } })
    fireEvent.click(screen.getByRole('button', { name: 'Commit' }))

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('hook failed'))
    expect(gitCommitPush).toHaveBeenCalledWith('s1', {
      message: 'staged only',
      push: false,
      stage_all: false,
    })
  })

  it('disables push actions on detached HEAD while still allowing local commit', async () => {
    const detached: GitChanges = {
      git: true,
      branch: 'abc1234',
      detached: true,
      changes: [{ path: 'src/app.ts', status: 'modified', staged: false, unstaged: true, added: 1, removed: 0 }],
    }
    vi.mocked(listChanges).mockResolvedValue(detached)
    await act(async () => {
      render(<CommitPushDialog sessionId="s1" initialChanges={detached} onClose={() => {}} />)
    })

    fireEvent.change(screen.getByLabelText(/Commit message/), { target: { value: 'detached commit' } })
    expect(screen.getByRole('button', { name: 'Commit' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Commit & Push' })).toBeDisabled()
  })
})
