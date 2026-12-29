import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { createRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionSummary, StarredSession } from '../lib/protocol'
import { Sidebar } from './Sidebar'

const session = (id: string, attached_by: string): SessionSummary => ({
  id, title: '', name: `proj-${id}`, cwd: `/work/${id}`, model: 'fast', host: 'box', conversation_id: `conv-${id}`, preview: '', attached_by, state: 'done',
})

const starredItem = (id: string, overrides: Partial<StarredSession> = {}): StarredSession => ({
  workspace: `/work/${id}`,
  conversation_id: `conv-${id}`,
  name: `saved-${id}`,
  model: 'fast',
  persona: '',
  reasoning_effort: '',
  starred_at: 100,
  updated_at: 100,
  preview: 'host web',
  available: true,
  ...overrides,
})

function renderSidebar(
  sessions: SessionSummary[],
  Component = Sidebar,
  starred: StarredSession[] = [],
) {
  const props = {
    sessions,
    starred,
    host: 'box',
    activeId: null,
    unread: new Set<string>(),
    busyId: null,
    open: true,
    status: 'open' as const,
    searchRef: createRef<HTMLInputElement>(),
    rail: false,
    onToggleRail: vi.fn(),
    onClose: vi.fn(),
    onSelect: vi.fn(),
    onAttach: vi.fn(),
    onDetach: vi.fn(),
    onEnd: vi.fn(),
    onReorder: vi.fn(),
    onResumeStarred: vi.fn(),
    onNew: vi.fn(),
    onShare: vi.fn(),
    sound: false,
    onSound: vi.fn(),
    onSettings: vi.fn(),
    onLogout: vi.fn(),
  }
  render(<Component {...props} />)
  return props
}

const search = (text: string) => {
  const input = screen.getByPlaceholderText(/Search sessions/)
  fireEvent.change(input, { target: { value: text } })
  fireEvent.keyDown(input, { key: 'Enter' })
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.resetModules()
  vi.unstubAllGlobals()
})

// jsdom has no PointerEvent, so pointer events would lose their coordinates and type.
class TestPointerEvent extends MouseEvent {
  pointerId: number
  pointerType: string
  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init)
    this.pointerId = init.pointerId ?? 0
    this.pointerType = init.pointerType ?? ''
  }
}

const row = (id: string) => document.querySelector(`.session-row[data-id="${id}"]`) as HTMLElement
const main = (id: string) => row(id).querySelector('.session-main') as HTMLElement

/** Stack rows 40px tall from the top, as the browser would lay them out. */
function layoutRows(ids: string[]) {
  ids.forEach((id, index) => {
    row(id).getBoundingClientRect = () => ({ top: index * 40, height: 40 } as DOMRect)
  })
}

function dragRow(id: string, toY: number, pointerType = 'mouse') {
  const start = row(id).getBoundingClientRect().top + 20
  fireEvent.pointerDown(main(id), { button: 0, clientX: 10, clientY: start, pointerType })
  fireEvent.pointerMove(main(id), { buttons: 1, clientX: 10, clientY: start + 10, pointerType })
  fireEvent.pointerMove(main(id), { buttons: 1, clientX: 10, clientY: toY, pointerType })
  fireEvent.pointerUp(main(id), { clientX: 10, clientY: toY, pointerType })
  // The browser follows a release over the row with a click.
  fireEvent.click(main(id))
}

describe('session order', () => {
  beforeEach(() => {
    vi.stubGlobal('PointerEvent', TestPointerEvent)
    HTMLElement.prototype.setPointerCapture = () => {}
  })

  it('drags a row within its group without attaching it', () => {
    // Interleaved groups: moving within Available keeps Open here in its slots.
    const props = renderSidebar([session('a', ''), session('w', 'web'), session('b', ''), session('c', '')])
    layoutRows(['a', 'b', 'c'])
    dragRow('a', 110)
    expect(props.onReorder).toHaveBeenCalledExactlyOnceWith(['b', 'w', 'c', 'a'])
    expect(props.onAttach).not.toHaveBeenCalled()
  })

  it('marks the drop point while dragging', () => {
    renderSidebar([session('a', ''), session('b', ''), session('c', '')])
    layoutRows(['a', 'b', 'c'])
    fireEvent.pointerDown(main('c'), { button: 0, clientX: 10, clientY: 100, pointerType: 'mouse' })
    fireEvent.pointerMove(main('c'), { buttons: 1, clientX: 10, clientY: 10, pointerType: 'mouse' })
    expect(row('c')).toHaveClass('dragging')
    expect(row('a')).toHaveClass('drop-before')
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.pointerUp(main('c'), { clientX: 10, clientY: 10, pointerType: 'mouse' })
    expect(row('a')).not.toHaveClass('drop-before')
  })

  it('treats a short press as a click', () => {
    const props = renderSidebar([session('a', ''), session('b', '')])
    layoutRows(['a', 'b'])
    fireEvent.pointerDown(main('a'), { button: 0, clientX: 10, clientY: 20, pointerType: 'mouse' })
    fireEvent.pointerMove(main('a'), { buttons: 1, clientX: 12, clientY: 21, pointerType: 'mouse' })
    fireEvent.pointerUp(main('a'), { clientX: 12, clientY: 21, pointerType: 'mouse' })
    fireEvent.click(main('a'))
    expect(props.onReorder).not.toHaveBeenCalled()
    expect(props.onAttach).toHaveBeenCalledExactlyOnceWith('a')
  })

  it('ignores touch, terminal rows, and filtered lists', () => {
    const props = renderSidebar([session('a', ''), session('b', ''), session('t', 'terminal'), session('u', 'terminal')])
    layoutRows(['a', 'b'])
    dragRow('a', 70, 'touch')
    fireEvent.pointerDown(row('t'), { button: 0, clientX: 10, clientY: 20, pointerType: 'mouse' })
    fireEvent.pointerMove(row('t'), { buttons: 1, clientX: 10, clientY: 90, pointerType: 'mouse' })
    fireEvent.pointerUp(row('t'), { clientX: 10, clientY: 90, pointerType: 'mouse' })
    fireEvent.change(screen.getByPlaceholderText(/Search sessions/), { target: { value: 'proj' } })
    layoutRows(['a', 'b'])
    dragRow('a', 70)
    fireEvent.keyDown(main('a'), { key: 'ArrowDown', altKey: true })
    expect(props.onReorder).not.toHaveBeenCalled()
  })

  it('moves the focused row with Alt+Arrow keys', () => {
    const props = renderSidebar([session('w', 'web'), session('x', 'web'), session('a', '')])
    fireEvent.keyDown(main('w'), { key: 'ArrowDown', altKey: true })
    expect(props.onReorder).toHaveBeenLastCalledWith(['x', 'w', 'a'])
    // Already at the top: nothing to move.
    fireEvent.keyDown(main('w'), { key: 'ArrowUp', altKey: true })
    expect(props.onReorder).toHaveBeenCalledTimes(1)
  })
})

it.each([false, true])('opens the global sharing dialog from beside New session (rail=%s)', (rail) => {
  const props = renderSidebar([session('a', 'web')], (p) => <Sidebar {...p} rail={rail} />)
  const sidebar = within(screen.getByRole('navigation', { name: 'Sessions' }))
  const share = sidebar.getByRole('button', { name: 'Share sessions' })
  expect(sidebar.getByRole('button', { name: 'New session' }).nextElementSibling).toBe(share)
  fireEvent.click(share)
  expect(props.onShare).toHaveBeenCalledTimes(1)
  expect(props.onNew).not.toHaveBeenCalled()
})

describe('footer buttons', () => {
  it('shows sound, settings, and sign out buttons in expanded and rail modes', () => {
    const props = renderSidebar([])
    expect(screen.getByRole('button', { name: 'Sound: off' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    expect(props.onSettings).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Style:/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Theme:/ })).not.toBeInTheDocument()

    cleanup()
    const railProps = renderSidebar([], (p) => <Sidebar {...p} rail />)
    expect(screen.getByRole('button', { name: 'Sound: off' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    expect(railProps.onSettings).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeInTheDocument()
  })
})

describe('end session button', () => {
  it('stays armed for the full delay when armed again soon after', () => {
    vi.useFakeTimers()
    try {
      const props = renderSidebar([session('a', '')])
      const end = () => screen.getByRole('button', { name: /end session/i })
      fireEvent.click(end())
      act(() => { vi.advanceTimersByTime(1000) })
      fireEvent.click(end())
      expect(props.onEnd).toHaveBeenCalledTimes(1)
      // Ending did not take; arm again 2 s after the first arm.
      act(() => { vi.advanceTimersByTime(1000) })
      fireEvent.click(end())
      act(() => { vi.advanceTimersByTime(1500) })
      expect(end()).toHaveAccessibleName('Click again to end session')
      fireEvent.click(end())
      expect(props.onEnd).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('drops its disarm timer when unmounted', () => {
    vi.useFakeTimers()
    try {
      renderSidebar([session('a', '')])
      fireEvent.click(screen.getByRole('button', { name: 'End session' }))
      cleanup()
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('session search', () => {
  it('opens the first row shown on Enter, not the oldest match', () => {
    // The hub lists sessions by creation; the sidebar shows Open here first.
    const props = renderSidebar([session('a', ''), session('w', 'web')])
    search('proj')
    expect(props.onSelect).toHaveBeenCalledExactlyOnceWith('w')
    expect(props.onAttach).not.toHaveBeenCalled()
  })

  it('skips sessions owned by a terminal', () => {
    const props = renderSidebar([session('t', 'terminal'), session('a', '')])
    search('proj')
    expect(props.onAttach).toHaveBeenCalledExactlyOnceWith('a')
  })

  it('shows the search shortcut for the platform', () => {
    renderSidebar([])
    expect(screen.getByPlaceholderText(/Search sessions/)).toHaveAttribute('placeholder', 'Search sessions  Ctrl+K')
  })

  it('shows the Command key on a Mac', async () => {
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
    vi.resetModules()
    const { Sidebar: MacSidebar } = await import('./Sidebar')
    renderSidebar([], MacSidebar)
    expect(screen.getByPlaceholderText(/Search sessions/)).toHaveAttribute('placeholder', 'Search sessions  ⌘K')
    expect(screen.getByRole('button', { name: 'Collapse sidebar (⌘B)' })).toBeInTheDocument()
  })

  it('shows the session name on the first line and workdir on the second without the user message', () => {
    renderSidebar([{ ...session('a', 'web'), name: 'my-session', cwd: '/home/user/workspace/repo', preview: 'last user message' }])
    expect(document.querySelector('.session-title')?.textContent).toBe('my-session')
    expect(document.querySelector('.session-sub')?.textContent).toBe('repo')
    expect(screen.queryByText('last user message')).not.toBeInTheDocument()
  })

  it('puts background processes beside the workdir and marks starred sessions in the title', () => {
    renderSidebar([{ ...session('a', 'web'), cwd: '/w/repo', background: 2, watchers: 1, starred: true }])
    expect(document.querySelector('.session-sub')?.textContent).toBe('repo3')
    expect(document.querySelector('.session-tasks')).toHaveAttribute('data-tip', 'Background processes')
    expect(screen.getByRole('img', { name: 'Starred' })).toBeInTheDocument()
  })

  it.each([
    { active: true, viewers: 1, confirm: false },
    { active: true, viewers: 2, confirm: true },
    { active: false, viewers: 1, confirm: true }, // An inactive row's first viewer is another browser.
  ])('requires detach confirmation only for other viewers (active=$active, viewers=$viewers)', ({ active, viewers, confirm }) => {
    const target = { ...session('target', 'web'), viewers }
    const props = renderSidebar([target], (p) => <Sidebar {...p} activeId={active ? target.id : null} />)
    const mainButton = within(screen.getByRole('button', { name: /proj-target/ }))
    if (confirm) expect(mainButton.getByText(String(viewers))).toBeVisible()
    else expect(mainButton.queryByText(String(viewers))).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Detach (keeps running)' }))
    if (confirm) {
      expect(props.onDetach).not.toHaveBeenCalled()
      fireEvent.click(screen.getByRole('button', { name: `Click again to detach (${viewers} viewing)` }))
    }
    expect(props.onDetach).toHaveBeenCalledExactlyOnceWith(target.id)
  })
})

describe('starred sessions', () => {
  it('renders stopped starred sessions after In a terminal and resumes on click', () => {
    const stopped = starredItem('web')
    const props = renderSidebar(
      [session('w', 'web'), session('t', 'terminal')],
      Sidebar,
      [stopped],
    )
    const headings = [...document.querySelectorAll('.session-groups h3')].map((el) => el.childNodes[0]?.textContent)
    expect(headings).toEqual(['Open here', 'In a terminal', 'Starred'])

    expect(screen.queryByRole('button', { name: 'Unstar session' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /saved-web/ }))
    expect(props.onResumeStarred).toHaveBeenCalledExactlyOnceWith(stopped)
  })

  it('leaves unavailable starred rows disabled with no unstar action', () => {
    const missing = starredItem('gone', { available: false })
    const props = renderSidebar([], Sidebar, [missing])
    const resume = screen.getByRole('button', { name: /saved-gone/ })
    expect(resume).toBeDisabled()
    // Cleanup belongs to Settings, not a hover (or always-visible touch) row action.
    expect(within(resume.closest<HTMLElement>('.session-row')!).getAllByRole('button')).toEqual([resume])
    fireEvent.click(resume)
    expect(props.onResumeStarred).not.toHaveBeenCalled()
  })

  it.each([
    ['web', ['Detach (keeps running)', 'End session']],
    ['', ['End session']],
    ['terminal', []],
  ] as const)('marks starred live rows but offers only applicable lifecycle actions (attached_by=%s)', (attachedBy, actions) => {
    renderSidebar([{ ...session('a', attachedBy), starred: true }])
    const liveRow = within(row('a'))
    const open = liveRow.getByRole('button', { name: /proj-a/ })
    expect(within(open).getByRole('img', { name: 'Starred' })).toBeInTheDocument()
    expect(liveRow.getAllByRole('button').filter((button) => button !== open).map((button) => button.getAttribute('aria-label'))).toEqual(actions)
  })

  it('resumes the first available starred match on Enter when no live session matches', () => {
    const stopped = starredItem('site')
    const props = renderSidebar([session('a', 'web')], Sidebar, [stopped])
    search('saved-site')
    expect(props.onResumeStarred).toHaveBeenCalledExactlyOnceWith(stopped)
  })
})
