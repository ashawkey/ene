import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getLibrary,
  installLibraryItems,
  refreshLibrary,
  removeLibraryItems,
  updateLibraryItems,
  uploadLibraryItems,
} from '../lib/api'
import type { LibraryItem, LibraryState } from '../lib/protocol'
import { LibraryPanel } from './Library'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  getLibrary: vi.fn(),
  refreshLibrary: vi.fn(),
  installLibraryItems: vi.fn(),
  updateLibraryItems: vi.fn(),
  uploadLibraryItems: vi.fn(),
  removeLibraryItems: vi.fn(),
}))

function makeItem(partial: Partial<LibraryItem> & { name: string }): LibraryItem {
  return {
    kind: 'skill',
    description: `${partial.name} description`,
    effective_source: 'project',
    local_path: `.ene/skills/${partial.name}/SKILL.md`,
    project_path: `.ene/skills/${partial.name}/SKILL.md`,
    remote_path: `/home/user/.ene/library/cache/skills/${partial.name}/SKILL.md`,
    in_project: true,
    in_remote: true,
    sync_status: 'synced',
    warnings: [],
    shadowed: false,
    shadowed_by: null,
    ...partial,
  }
}

function makeState(partial: Partial<LibraryState> = {}): LibraryState {
  return {
    kind: 'skill',
    configured: true,
    repo: 'git@github.com:user/ene-skills.git',
    cached: true,
    fetched_at: Math.floor(Date.now() / 1000) - 120,
    remote_error: null,
    items: [
      makeItem({ name: 'alpha', description: 'Alpha helper', sync_status: 'synced' }),
      makeItem({
        name: 'remote-only',
        description: 'Remote skill to install',
        effective_source: null,
        local_path: null,
        project_path: null,
        in_project: false,
        in_remote: true,
        sync_status: 'not_installed',
      }),
      makeItem({
        name: 'local-only',
        description: 'Draft skill',
        in_project: true,
        in_remote: false,
        sync_status: 'local_only',
      }),
      makeItem({
        name: 'diverged',
        description: 'Modified on both sides',
        in_project: true,
        in_remote: true,
        sync_status: 'conflict',
      }),
    ],
    issues: { shadowed: [], local_errors: [], remote_errors: [] },
    ...partial,
  }
}

beforeEach(() => {
  localStorage.clear()
  vi.mocked(getLibrary).mockResolvedValue(makeState())
  vi.mocked(refreshLibrary).mockResolvedValue(makeState())
  vi.mocked(installLibraryItems).mockResolvedValue({
    results: [{ name: 'remote-only', status: 'installed' }],
    state: makeState(),
  })
  vi.mocked(updateLibraryItems).mockResolvedValue({
    results: [{ name: 'diverged', status: 'pushed' }],
    state: makeState(),
  })
  vi.mocked(uploadLibraryItems).mockResolvedValue({
    results: [{ name: 'local-only', status: 'uploaded' }],
    state: makeState(),
  })
  vi.mocked(removeLibraryItems).mockResolvedValue({
    results: [{ name: 'alpha', status: 'removed' }],
    state: makeState(),
  })
})

afterEach(() => {
  vi.clearAllMocks()
})

describe('LibraryPanel', () => {
  it('loads offline state on mount without automatically fetching remote', async () => {
    vi.mocked(getLibrary).mockResolvedValueOnce(makeState({ cached: false, items: [] }))

    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText(/not fetched yet/i)).toBeInTheDocument()
    expect(getLibrary).toHaveBeenCalledWith('s1', 'skill')
    expect(refreshLibrary).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: /^fetch remote$/i }))
    await waitFor(() => expect(refreshLibrary).toHaveBeenCalledWith('s1', 'skill'))
  })

  it('switches between Skills and Personas and filters items by query', async () => {
    const personaState = makeState({
      kind: 'persona',
      items: [
        makeItem({
          name: 'reviewer',
          kind: 'persona',
          description: 'Strict code reviewer',
          local_path: '.ene/personas/reviewer/PERSONA.md',
          project_path: '.ene/personas/reviewer/PERSONA.md',
        }),
      ],
    })
    vi.mocked(getLibrary)
      .mockResolvedValueOnce(makeState())
      .mockResolvedValueOnce(personaState)

    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox', { name: /search skills/i }), {
      target: { value: 'draft' },
    })
    expect(screen.getByText('local-only')).toBeInTheDocument()
    expect(screen.queryByText('alpha')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /personas/i }))
    await waitFor(() => expect(getLibrary).toHaveBeenCalledWith('s1', 'persona'))
    fireEvent.change(screen.getByRole('textbox', { name: /search personas/i }), {
      target: { value: '' },
    })
    expect(await screen.findByText('reviewer')).toBeInTheDocument()
  })

  it('installs a remote skill and prompts to reload the session', async () => {
    const onCommand = vi.fn(() => true)
    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={onCommand}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()
    // Remote-only items live under Available, not Installed.
    expect(screen.queryByText('remote-only')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /available/i }))
    expect(await screen.findByText('remote-only')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^install$/i }))

    await waitFor(() => expect(installLibraryItems).toHaveBeenCalledWith('s1', 'skill', ['remote-only']))
    expect(await screen.findByText(/project skills changed/i)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /^reload$/i }))
    expect(onCommand).toHaveBeenCalledWith('/skills reload')
  })

  it('uploads local-only skills and confirms destructive local/remote deletes and force push', async () => {
    const onAsk = vi.fn()
    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={onAsk}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('local-only')).toBeInTheDocument()

    // Upload local-only skill
    fireEvent.click(screen.getByRole('button', { name: /^upload$/i }))
    await waitFor(() => expect(uploadLibraryItems).toHaveBeenCalledWith('s1', 'skill', ['local-only'], false))

    // Conflict: Ask agent inserts merge prompt
    fireEvent.click(screen.getByRole('button', { name: /ask agent/i }))
    expect(onAsk).toHaveBeenCalledWith(expect.stringContaining('diverged'))

    // Conflict: Force push requires confirmation modal
    fireEvent.click(screen.getByRole('button', { name: /force push/i }))
    expect(screen.getByRole('dialog', { name: /force push skill/i })).toBeInTheDocument()
    const confirmButtons = screen.getAllByRole('button', { name: /force push/i })
    fireEvent.click(confirmButtons[confirmButtons.length - 1])
    await waitFor(() => expect(updateLibraryItems).toHaveBeenCalledWith('s1', 'skill', ['diverged'], true))

    // Remote delete uses two-click arming (same pattern as End session / Stop process)
    const deleteRemoteButtons = screen.getAllByRole('button', { name: /delete from remote library/i })
    fireEvent.click(deleteRemoteButtons[0])
    expect(removeLibraryItems).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /click again to delete from remote library/i }))
    await waitFor(() => expect(removeLibraryItems).toHaveBeenCalledWith('s1', 'skill', ['alpha'], 'remote'))
  })

  it('opens both local and cached remote files in the standard file viewer', async () => {
    const onOpenFile = vi.fn()
    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={onOpenFile}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /open file/i })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'alpha' }))
    expect(onOpenFile).toHaveBeenCalledWith('.ene/skills/alpha/SKILL.md')

    fireEvent.click(screen.getByRole('button', { name: /available/i }))
    fireEvent.click(screen.getByRole('button', { name: 'remote-only' }))
    expect(onOpenFile).toHaveBeenCalledWith('/home/user/.ene/library/cache/skills/remote-only/SKILL.md')
  })

  it('inserts the item name into the composer from the @ button', async () => {
    const onAsk = vi.fn()
    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={onAsk}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()
    const mention = screen.getByRole('button', { name: 'Mention alpha in message' })
    expect(mention).toHaveAttribute('data-tip', 'Mention in message')
    fireEvent.click(mention)
    expect(onAsk).toHaveBeenCalledWith('alpha ')
  })

  it('handles 409 upload conflict by refreshing offline cache and offering overwrite confirmation', async () => {
    const { ApiError } = await import('../lib/api')
    vi.mocked(uploadLibraryItems)
      .mockRejectedValueOnce(new ApiError('skill already exists in library: local-only', 409))
      .mockResolvedValueOnce({
        results: [{ name: 'local-only', status: 'uploaded' }],
        state: makeState(),
      })

    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('local-only')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^upload$/i }))

    expect(await screen.findByRole('dialog', { name: /overwrite remote skill/i })).toBeInTheDocument()
    // Offline reload runs to update badges from the newly fetched cache.
    expect(getLibrary).toHaveBeenCalledTimes(2)

    fireEvent.click(screen.getByRole('button', { name: /overwrite remote/i }))
    await waitFor(() => expect(uploadLibraryItems).toHaveBeenLastCalledWith('s1', 'skill', ['local-only'], true))
  })

  it('confirms local deletion and supports Sync all', async () => {
    vi.mocked(updateLibraryItems).mockResolvedValueOnce({
      results: [{ name: 'alpha', status: 'pulled' }],
      state: makeState(),
    })

    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()

    // Sync all triggers batch update with names omitted and surfaces reload banner on pull.
    fireEvent.click(screen.getByRole('button', { name: /sync all project skills/i }))
    await waitFor(() => expect(updateLibraryItems).toHaveBeenCalledWith('s1', 'skill'))
    expect(await screen.findByText(/project skills changed/i)).toBeInTheDocument()

    // Remove local copy uses two-click arming.
    const removeLocalButtons = screen.getAllByRole('button', { name: /remove local copy/i })
    fireEvent.click(removeLocalButtons[0])
    expect(removeLibraryItems).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /click again to remove local copy/i }))
    await waitFor(() => expect(removeLibraryItems).toHaveBeenCalledWith('s1', 'skill', ['alpha'], 'local'))
  })

  it('hides bundled items by default and toggles them with the Eye/EyeOff button', async () => {
    vi.mocked(getLibrary).mockResolvedValueOnce(
      makeState({
        items: [
          makeItem({ name: 'alpha' }),
          makeItem({
            name: 'code-review',
            effective_source: 'bundled',
            local_path: '/pkg/bundled_skills/code-review/SKILL.md',
            project_path: null,
            in_project: false,
            in_remote: false,
            sync_status: null,
          }),
        ],
      }),
    )

    render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('alpha')).toBeInTheDocument()
    // Already-synced items do not show a redundant Sync button.
    expect(screen.queryByRole('button', { name: /^sync$/i })).not.toBeInTheDocument()
    expect(screen.queryByText('code-review')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /show bundled skills/i }))
    expect(screen.getByText('code-review')).toBeInTheDocument()
    expect(localStorage.getItem('ene.library.bundled')).toBe('1')

    fireEvent.click(screen.getByRole('button', { name: /hide bundled skills/i }))
    expect(screen.queryByText('code-review')).not.toBeInTheDocument()
    expect(localStorage.getItem('ene.library.bundled')).toBeNull()
  })

  it('shows only Sync (not duplicate Upload) before cache is fetched and keeps confirm modal open across refreshKey ticks', async () => {
    vi.mocked(getLibrary).mockResolvedValue(
      makeState({
        cached: false,
        items: [
          makeItem({
            name: 'uncached-local',
            in_project: true,
            in_remote: false,
            remote_path: null,
            sync_status: null,
          }),
        ],
      }),
    )

    const { rerender } = render(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={0}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )

    expect(await screen.findByText('uncached-local')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^sync$/i })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^upload$/i })).not.toBeInTheDocument()

    // Trigger a force-push confirm modal via conflict item or 409, then verify
    // refreshKey increments keep the modal open.
    const { ApiError } = await import('../lib/api')
    vi.mocked(updateLibraryItems).mockRejectedValueOnce(new ApiError('conflict', 409))
    fireEvent.click(screen.getByRole('button', { name: /^sync$/i }))
    expect(await screen.findByRole('dialog', { name: /force push skill/i })).toBeInTheDocument()
    rerender(
      <LibraryPanel
        sessionId="s1"
        connected
        refreshKey={1}
        onOpenFile={() => {}}
        onAsk={() => {}}
        onCommand={() => true}
      />,
    )
    await waitFor(() => expect(getLibrary).toHaveBeenCalledTimes(3))
    expect(screen.getByRole('dialog', { name: /force push skill/i })).toBeInTheDocument()
  })
})
