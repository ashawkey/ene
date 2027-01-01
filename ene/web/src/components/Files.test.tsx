import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, checkZip, createFolder, existingUploads, fileDiff, fileLog, findFiles, gitCommitPush, listChanges, listFiles, readFile, uploadRaw } from '../lib/api'
import { highlight } from '../lib/highlight'
import { splitLines } from '../lib/splitDiff'
import { resetTransfers } from '../lib/transfers'
import type { DirEntry, DirListing, GitChange, GitChanges } from '../lib/protocol'
import { FileBrowser, FileViewer } from './Files'
import { Toasts, copyText } from './ui'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  fileDiff: vi.fn(),
  fileLog: vi.fn(),
  findFiles: vi.fn(),
  gitCommitPush: vi.fn(),
  listChanges: vi.fn(),
  listFiles: vi.fn(),
  readFile: vi.fn(),
  checkZip: vi.fn(),
  createFolder: vi.fn(),
  existingUploads: vi.fn(),
  uploadRaw: vi.fn(),
}))

vi.mock('../lib/highlight', { spy: true })
vi.mock('../lib/splitDiff', { spy: true })

vi.mock('./ui', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./ui')>()),
  copyText: vi.fn(async () => true),
}))

const entry = (name: string, type: 'dir' | 'file', extra: Partial<DirEntry> = {}): DirEntry => (
  { name, type, size: 0, mtime: 0, hidden: false, symlink: false, ...extra }
)
const folder = (path: string, entries: DirEntry[]): DirListing => ({ root: '/work', path, entries, truncated: false })

const FOLDERS: Record<string, DirListing> = {
  '': folder('', [entry('src', 'dir'), entry('README.md', 'file')]),
  src: folder('src', [entry('escape', 'dir', { symlink: true }), entry('main.py', 'file')]),
}

function serveFolders(failures: Record<string, ApiError> = {}) {
  vi.mocked(listFiles).mockImplementation(async (_session, path) => {
    if (failures[path]) throw failures[path]
    if (FOLDERS[path]) return FOLDERS[path]
    throw new ApiError('Path not found.', 404)
  })
}

const Browser = () => (
  <>
    <FileBrowser sessionId="s1" onOpen={() => {}} onMention={() => {}} refreshKey={0} />
    <Toasts />
  </>
)
const crumbs = () => within(screen.getByRole('navigation', { name: 'Folder path' }))

beforeEach(() => {
  vi.mocked(listChanges).mockResolvedValue({ git: false, branch: '', changes: [] })
})

afterEach(() => {
  act(() => resetTransfers())
  vi.clearAllMocks()
  localStorage.clear()
})

describe('file browser', () => {
  it('folds a folder back when it cannot be opened', async () => {
    serveFolders({ 'src/escape': new ApiError('Path is outside the workspace.', 403) })
    render(<Browser />)
    fireEvent.click(await screen.findByText('src'))
    fireEvent.click(await screen.findByText('escape'))
    expect(await screen.findByText('Path is outside the workspace.')).toBeInTheDocument()
    await act(async () => {})
    expect(screen.getByText('escape').closest('button')).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByText('main.py')).toBeInTheDocument()
    expect(JSON.parse(localStorage.getItem('ene.files.open.s1') ?? '[]')).toEqual(['src'])
  })

  it('expands folders in place, remembers them, and browses into one from its menu', async () => {
    serveFolders()
    const { unmount } = render(<Browser />)
    const src = await screen.findByText('src')
    expect(src.closest('button')).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(src)
    expect(await screen.findByText('main.py')).toBeInTheDocument()
    expect(src.closest('button')).toHaveAttribute('aria-expanded', 'true')
    unmount()

    render(<Browser />)
    expect(await screen.findByText('main.py')).toBeInTheDocument()
    fireEvent.contextMenu(screen.getByText('src'))
    fireEvent.click(within(screen.getByRole('menu')).getByRole('menuitem', { name: 'Browse into folder' }))
    expect(within(await screen.findByRole('navigation', { name: 'Folder path' })).getByRole('button', { name: 'src' })).toBeInTheDocument()
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('moves through rows with the arrow keys and opens folders with Right', async () => {
    serveFolders()
    render(<Browser />)
    await screen.findByText('src')
    const finder = screen.getByRole('textbox', { name: /find files in the workspace/ })
    fireEvent.keyDown(finder, { key: 'ArrowDown' })
    const srcRow = screen.getByText('src').closest('button')!
    expect(srcRow).toHaveFocus()
    fireEvent.keyDown(srcRow, { key: 'ArrowRight' })
    expect(await screen.findByText('main.py')).toBeInTheDocument()
    fireEvent.keyDown(srcRow, { key: 'ArrowDown' })
    const escape = screen.getByText('escape').closest('button')!
    expect(escape).toHaveFocus()
    fireEvent.keyDown(escape, { key: 'ArrowLeft' })
    expect(srcRow).toHaveFocus()
    fireEvent.keyDown(srcRow, { key: 'ArrowLeft' })
    await waitFor(() => expect(screen.queryByText('main.py')).toBeNull())
  })

  it('offers file actions from the context menu', async () => {
    serveFolders()
    const onAsk = vi.fn()
    const onTerminal = vi.fn()
    const onOpen = vi.fn()
    render(<FileBrowser sessionId="s1" onOpen={onOpen} onMention={() => {}} onAsk={onAsk} onTerminal={onTerminal} refreshKey={0} />)
    fireEvent.click(await screen.findByText('src'))
    const pick = (name: string) => {
      fireEvent.contextMenu(screen.getByText('main.py'))
      fireEvent.click(within(screen.getByRole('menu')).getByRole('menuitem', { name }))
    }
    await screen.findByText('main.py')
    pick('Copy relative path')
    expect(copyText).toHaveBeenCalledWith('src/main.py')
    pick('Copy absolute path')
    expect(copyText).toHaveBeenCalledWith('/work/src/main.py')
    pick('Open in terminal')
    expect(onTerminal).toHaveBeenCalledWith('src')
    pick('Ask to explain')
    expect(onAsk).toHaveBeenCalledWith('Explain @src/main.py ')
    pick('Open')
    expect(onOpen).toHaveBeenCalledWith('src/main.py')
    // Not a Git repo here: no history, and no changes to review.
    fireEvent.contextMenu(screen.getByText('main.py'))
    const menu = within(screen.getByRole('menu'))
    expect(menu.queryByRole('menuitem', { name: 'File history' })).toBeNull()
    expect(menu.queryByRole('menuitem', { name: 'Ask to review changes' })).toBeNull()
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('groups changed files and shows their line counts', async () => {
    serveFolders()
    const change = (path: string, status: GitChange['status'], staged: boolean, unstaged: boolean, added: number | null, removed: number | null): GitChange => (
      { path, status, staged, unstaged, added, removed }
    )
    vi.mocked(listChanges).mockResolvedValue({
      git: true,
      branch: 'main',
      upstream: 'origin/main',
      ahead: 2,
      behind: 0,
      changes: [
        change('src/main.py', 'modified', true, false, 3, 1),
        change('README.md', 'modified', true, true, 5, 0),
        change('notes.txt', 'untracked', false, true, 7, 0),
      ],
    })
    render(<Browser />)
    fireEvent.click(await screen.findByRole('tab', { name: 'Changes (3)' }))
    const group = (name: string) => within(screen.getByRole('group', { name }))
    expect(group('Staged').getByText('main.py')).toBeInTheDocument()
    expect(group('Staged').getByText('+3')).toBeInTheDocument()
    expect(group('Staged').getByText('−1')).toBeInTheDocument()
    expect(group('Changes').getByText('README.md').closest('button')).toHaveAttribute('data-tip', 'Partially staged')
    expect(group('Untracked').getByText('+7')).toBeInTheDocument()
    expect(screen.getByText('↑2')).toBeInTheDocument()
    expect(screen.queryByText(/↓/)).toBeNull()
  })

  it('notes a folder that is still listing under its row', async () => {
    serveFolders()
    let resolve: (value: DirListing) => void = () => {}
    const served = vi.mocked(listFiles).getMockImplementation()!
    vi.mocked(listFiles).mockImplementation((session, path) => (
      path === 'src' ? new Promise<DirListing>((done) => { resolve = done }) : served(session, path)
    ))
    render(<Browser />)
    fireEvent.click(await screen.findByText('src'))
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    await act(async () => resolve(FOLDERS.src))
    expect(screen.queryByText('Loading…')).toBeNull()
    expect(screen.getByText('main.py')).toBeInTheDocument()
  })

  it('shows the Changes tab while git status is still running', async () => {
    serveFolders()
    let resolve: (value: GitChanges) => void = () => {}
    vi.mocked(listChanges).mockReturnValue(new Promise<GitChanges>((done) => { resolve = done }))
    render(<Browser />)
    fireEvent.click(screen.getByRole('tab', { name: 'Changes' }))
    expect(screen.getByRole('status')).toHaveTextContent('Running git status…')
    await act(async () => resolve({ git: true, branch: 'main', changes: [] }))
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.getByText('Working tree clean.')).toBeInTheDocument()
  })

  it('opens the first match for the query typed when Enter is pressed', async () => {
    serveFolders()
    const hit = (path: string) => ({ path, type: 'file' as const })
    const answers: Record<string, string[]> = {
      app: ['src/application/x.py', 'web/app.py'],
      'app.py': ['web/app.py', 'src/application/x.py'],
    }
    vi.mocked(findFiles).mockImplementation(async (_session, query) => ({ results: (answers[query] ?? []).map(hit), truncated: false }))
    const onOpen = vi.fn()
    render(<FileBrowser sessionId="s1" onOpen={onOpen} onMention={() => {}} refreshKey={0} />)
    await screen.findByText('src')
    const finder = screen.getByRole('textbox', { name: /find files in the workspace/ })
    fireEvent.change(finder, { target: { value: 'app' } })
    expect(await screen.findByText('Workspace')).toBeInTheDocument()

    // Enter before the debounced lookup for "app.py" has even started.
    fireEvent.change(finder, { target: { value: 'app.py' } })
    fireEvent.keyDown(finder, { key: 'Enter' })
    await waitFor(() => expect(onOpen).toHaveBeenCalled())
    expect(onOpen).toHaveBeenCalledExactlyOnceWith('web/app.py', undefined)
  })

  it('highlights fuzzy path matches after characters outside the BMP', async () => {
    serveFolders()
    vi.mocked(findFiles).mockResolvedValue({ results: [{ path: '🚀/docs/x.md', type: 'file' }], truncated: false })
    const { container } = render(<FileBrowser sessionId="s1" onOpen={() => {}} onMention={() => {}} refreshKey={0} />)
    await screen.findByText('src')
    fireEvent.change(screen.getByRole('textbox', { name: /find files in the workspace/ }), { target: { value: 'doc' } })
    await screen.findByText('Workspace')
    expect([...container.querySelectorAll('.file-list mark')].map((mark) => mark.textContent)).toEqual(['doc'])
  })

  it('falls back to the root when the remembered folder is gone', async () => {
    localStorage.setItem('ene.files.s1', 'deleted')
    serveFolders()
    render(<Browser />)
    expect(await screen.findByText('README.md')).toBeInTheDocument()
    expect(screen.queryByRole('navigation', { name: 'Folder path' })).toBeNull()
    expect(document.querySelector('.panel-error')).toBeNull()
    expect(listFiles).toHaveBeenCalledWith('s1', 'deleted')
  })
})

const serveText = (path: string, text: string) => {
  vi.mocked(readFile).mockResolvedValue({ path, name: path, size: text.length, mtime: 0, kind: 'text', text })
  vi.mocked(fileDiff).mockResolvedValue({ path, status: 'unchanged', old: text, new: text, binary: false, too_large: false })
}

describe('file viewer', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('copies and mentions the lines picked in the gutter', async () => {
    serveText('a.py', 'one\ntwo\nthree\nfour\n')
    const onMention = vi.fn()
    const { container } = render(<FileViewer sessionId="s1" path="a.py" onClose={() => {}} onMention={onMention} />)
    await waitFor(() => expect(container.querySelector('.code-view')).not.toBeNull())
    const gutter = (line: number) => container.querySelector(`.code-line[data-line="${line}"] .ln`)!
    fireEvent.mouseDown(gutter(2))
    fireEvent.mouseDown(gutter(4), { shiftKey: true })
    expect(screen.getByText('Lines 2–4')).toBeInTheDocument()
    expect(container.querySelectorAll('.code-line.selected')).toHaveLength(3)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Copy lines' })) })
    expect(copyText).toHaveBeenCalledWith('two\nthree\nfour')
    fireEvent.click(screen.getByRole('button', { name: 'Mention' }))
    expect(onMention).toHaveBeenCalledWith('a.py:2-4')
    fireEvent.mouseDown(gutter(1))
    expect(screen.getByText('Line 1')).toBeInTheDocument()
  })

  it('finds text and jumps to a line', async () => {
    serveText('a.py', 'alpha\nbeta\nalphabet\n')
    const { container } = render(<FileViewer sessionId="s1" path="a.py" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.code-view')).not.toBeNull())
    fireEvent.keyDown(window, { key: 'f', ctrlKey: true, metaKey: true })
    const input = await screen.findByRole('textbox', { name: 'Find in file' })
    fireEvent.change(input, { target: { value: 'alpha' } })
    expect(await screen.findByText('1/2')).toBeInTheDocument()
    expect(container.querySelector('.code-line.current')).toHaveAttribute('data-line', '1')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(await screen.findByText('2/2')).toBeInTheDocument()
    expect(container.querySelector('.code-line.current')).toHaveAttribute('data-line', '3')
    fireEvent.change(input, { target: { value: ':2' } })
    await waitFor(() => expect(container.querySelector('.code-line.target')).toHaveAttribute('data-line', '2'))
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(screen.queryByRole('textbox', { name: 'Find in file' })).toBeNull()
  })

  it('keeps live code ranges when stepping through matches across syntax spans', async () => {
    const highlights = new Map<string, Set<Range>>()
    vi.stubGlobal('CSS', { highlights })
    vi.stubGlobal('Highlight', class extends Set<Range> {
      constructor(...ranges: Range[]) { super(ranges) }
    })
    // Cross the 200-line chunk boundary between the two matches.
    serveText('a.py', 'return Alpha' + '\n'.repeat(200) + 'return alpha\n')
    render(<FileViewer sessionId="s1" path="a.py" onClose={() => {}} onMention={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Find in file/ }))
    const input = screen.getByRole('textbox', { name: 'Find in file' })
    fireEvent.change(input, { target: { value: 'return alpha' } })
    await screen.findByText('1/2')
    const all = highlights.get('ene-find')!
    expect(Array.from(highlights.get('ene-find-current')!, String)).toEqual(['return Alpha'])
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(highlights.get('ene-find')).toBe(all)
    expect(Array.from(all, String)).toEqual(['return Alpha', 'return alpha'])
    expect(Array.from(highlights.get('ene-find-current')!, String)).toEqual(['return alpha'])
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(highlights.size).toBe(0)
  })

  it('says when the hub is too old to have file history', async () => {
    serveText('b.py', 'one\n')
    vi.mocked(fileLog).mockRejectedValue(new ApiError('Not Found', 404))
    render(<FileViewer sessionId="s1" path="b.py" view="history" onClose={() => {}} onMention={() => {}} />)
    expect(await screen.findByText(/Restart `ene hub`/)).toBeInTheDocument()
  })

  it('plays video and audio from the hub, and says when the browser cannot', async () => {
    vi.mocked(fileDiff).mockRejectedValue(new ApiError('Not a repo', 400))
    vi.mocked(readFile).mockResolvedValue({ path: 'clip.mp4', name: 'clip.mp4', size: 10, mtime: 0, kind: 'video', mime: 'video/mp4' })
    const { container, unmount } = render(<FileViewer sessionId="s1" path="clip.mp4" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-media video')).not.toBeNull())
    const video = container.querySelector('.viewer-media video')!
    expect(video.getAttribute('src')).toContain('/raw?path=clip.mp4')
    expect(video).toHaveAttribute('controls')
    fireEvent.error(video)
    expect(await screen.findByText('This browser cannot play this file (video/mp4).')).toBeInTheDocument()
    unmount()

    vi.mocked(readFile).mockResolvedValue({ path: 'a.mp3', name: 'a.mp3', size: 10, mtime: 0, kind: 'audio', mime: 'audio/mpeg' })
    const audio = render(<FileViewer sessionId="s1" path="a.mp3" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(audio.container.querySelector('.viewer-media audio')).not.toBeNull())
  })

  it('switches views with labeled tabs and keeps file actions in a menu', async () => {
    serveText('README.md', '# Title\n')
    const { container } = render(<FileViewer sessionId="s1" path="README.md" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-markdown h1')).not.toBeNull())
    const tabs = within(screen.getByRole('tablist', { name: 'View' }))
    expect(tabs.getAllByRole('tab').map((tab) => tab.getAttribute('aria-label'))).toEqual(['Preview', 'Source', 'History'])
    expect(tabs.getByRole('tab', { name: 'Preview' })).toHaveAttribute('aria-selected', 'true')
    fireEvent.click(tabs.getByRole('tab', { name: 'Source' }))
    expect(container.querySelector('.code-view')).not.toBeNull()
    expect(screen.getByRole('button', { name: /Wrap long lines/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'More actions' }))
    const menu = within(screen.getByRole('menu'))
    expect(menu.getAllByRole('menuitem').map((item) => item.textContent)).toEqual(['Copy path', 'Copy contents', 'Download', 'Reload'])
    fireEvent.click(menu.getByRole('menuitem', { name: 'Copy path' }))
    expect(copyText).toHaveBeenCalledWith('README.md')
  })

  it('finds text in rendered Markdown without leaving it', async () => {
    serveText('README.md', '# Setup\n\nRun **set**up first.\n')
    const { container } = render(<FileViewer sessionId="s1" path="README.md" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-markdown h1')).not.toBeNull())
    fireEvent.click(screen.getByRole('button', { name: /Find in file/ }))
    const input = await screen.findByRole('textbox', { name: 'Find in file' })
    fireEvent.change(input, { target: { value: 'setup' } })
    expect(await screen.findByText('1/2')).toBeInTheDocument()
    expect(container.querySelector('.viewer-markdown')).not.toBeNull()
    expect(screen.getByText(/4 lines/)).toBeInTheDocument()
    expect(highlight).not.toHaveBeenCalled()
    fireEvent.change(input, { target: { value: ':3' } })
    await waitFor(() => expect(container.querySelector('.code-line.target')).toHaveAttribute('data-line', '3'))
    expect(highlight).toHaveBeenCalledTimes(1)
  })

  it('only computes the visible diff and shares its rows with the header stats', async () => {
    const text = '# New\n'
    serveText('README.md', text)
    vi.mocked(fileDiff).mockResolvedValue({ path: 'README.md', status: 'modified', old: '# Old\n', new: text, binary: false, too_large: false })
    render(<FileViewer sessionId="s1" path="README.md" onClose={() => {}} onMention={() => {}} />)
    const changes = await screen.findByRole('tab', { name: 'Changes' })
    expect(splitLines).not.toHaveBeenCalled()
    fireEvent.click(changes)
    expect(screen.getByText('+1')).toBeInTheDocument()
    expect(screen.getByText('−1')).toBeInTheDocument()
    expect(splitLines).toHaveBeenCalledExactlyOnceWith('# Old\n', text)
    // Only SplitDiff's two sides need highlighting, not a hidden Source view.
    expect(highlight).toHaveBeenCalledTimes(2)
    const source = screen.getByRole('tab', { name: 'Source' })
    fireEvent.click(source)
    expect(highlight).toHaveBeenCalledTimes(3)
    fireEvent.click(screen.getByRole('tab', { name: 'Preview' }))
    fireEvent.click(source)
    expect(highlight).toHaveBeenCalledTimes(3)
    fireEvent.click(changes)
    expect(splitLines).toHaveBeenCalledTimes(1)
  })

  it('lists the file history and shows a commit diff', async () => {
    serveText('b.py', 'one\ntwo\n')
    vi.mocked(fileLog).mockResolvedValue({
      path: 'b.py',
      truncated: false,
      commits: [
        { hash: 'f'.repeat(40), short: 'fffffff', author: 'Ann', time: 0, subject: 'extend b', path: 'b.py' },
        { hash: 'e'.repeat(40), short: 'eeeeeee', author: 'Ann', time: 0, subject: 'add a', path: 'a.py' },
        { hash: 'd'.repeat(40), short: 'ddddddd', author: 'Bo', time: 0, subject: 'from elsewhere', path: null },
      ],
    })
    const { container } = render(<FileViewer sessionId="s1" path="b.py" view="history" onClose={() => {}} onMention={() => {}} />)
    expect(await screen.findByText('extend b')).toBeInTheDocument()
    expect(highlight).not.toHaveBeenCalled()
    expect(screen.getByText('from elsewhere').closest('button')).toBeDisabled()
    vi.mocked(fileDiff).mockResolvedValue({ path: 'a.py', status: 'added', old: '', new: 'one\n', binary: false, too_large: false })
    fireEvent.click(screen.getByText('add a'))
    await waitFor(() => expect(container.querySelector('.split-diff')).not.toBeNull())
    expect(fileDiff).toHaveBeenLastCalledWith('s1', 'a.py', 'e'.repeat(40))
    expect(splitLines).toHaveBeenCalledExactlyOnceWith('', 'one\n')
    expect(screen.getByText('+1')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Back to history' }))
    expect(screen.getByText('extend b')).toBeInTheDocument()
  })

  it('shows the file when a changed file has no content diff', async () => {
    // A mode-only change (chmod +x) is listed as modified, but its content is unchanged.
    const text = 'echo hi\n'
    vi.mocked(readFile).mockResolvedValue({ path: 'run.sh', name: 'run.sh', size: text.length, mtime: 0, kind: 'text', text })
    vi.mocked(fileDiff).mockResolvedValue({ path: 'run.sh', status: 'unchanged', old: text, new: text, binary: false, too_large: false })
    const { container } = render(<FileViewer sessionId="s1" path="run.sh" changed onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.code-view')).not.toBeNull())
    expect(container.querySelector('.split-diff')).toBeNull()
    expect(splitLines).not.toHaveBeenCalled()
    expect(screen.getByText(/2 lines/)).toBeInTheDocument()
  })

  it('previews static HTML in a sandboxed iframe and switches to source for editing or find', async () => {
    const html = '<!doctype html><html><body><h1>Hello</h1><script>alert(1)</script></body></html>'
    serveText('demo.html', html)
    const { container } = render(<FileViewer sessionId="s1" path="demo.html" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-html-frame')).not.toBeNull())
    const frame = container.querySelector('.viewer-html-frame') as HTMLIFrameElement
    expect(frame).toHaveAttribute('sandbox', '')
    expect(frame).toHaveAttribute('referrerpolicy', 'no-referrer')
    expect(frame.getAttribute('srcdoc')).toBe(html)
    const tabs = within(screen.getByRole('tablist', { name: 'View' }))
    expect(tabs.getByRole('tab', { name: 'Preview' })).toHaveAttribute('aria-selected', 'true')
    expect(tabs.getByRole('tab', { name: 'Source' })).toHaveAttribute('aria-selected', 'false')

    // Ctrl/Cmd+F switches to Source so text find works.
    fireEvent.keyDown(window, { key: 'f', ctrlKey: true, metaKey: true })
    expect(await screen.findByRole('textbox', { name: 'Find in file' })).toBeInTheDocument()
    expect(container.querySelector('.code-view')).not.toBeNull()
    expect(container.querySelector('.viewer-html-frame')).toBeNull()
    expect(tabs.getByRole('tab', { name: 'Source' })).toHaveAttribute('aria-selected', 'true')

    fireEvent.click(tabs.getByRole('tab', { name: 'Preview' }))
    expect(container.querySelector('.viewer-html-frame')).not.toBeNull()
  })

  it('zooms images and videos with controls, double-click, wheel, and keyboard shortcuts', async () => {
    vi.mocked(fileDiff).mockRejectedValue(new ApiError('Not a repo', 400))
    vi.mocked(readFile).mockResolvedValue({ path: 'plot.png', name: 'plot.png', size: 10, mtime: 0, kind: 'image', mime: 'image/png' })
    const { container, unmount } = render(<FileViewer sessionId="s1" path="plot.png" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-image img')).not.toBeNull())
    const img = container.querySelector('.viewer-image img') as HTMLImageElement
    Object.defineProperty(img, 'naturalWidth', { value: 800, configurable: true })
    Object.defineProperty(img, 'naturalHeight', { value: 600, configurable: true })
    fireEvent.load(img)

    const zoomBar = within(screen.getByRole('group', { name: 'Zoom' }))
    expect(zoomBar.getByRole('button', { name: 'Actual size (100%)' })).toHaveTextContent('Fit')
    fireEvent.click(zoomBar.getByRole('button', { name: 'Zoom in (+)' }))
    expect(zoomBar.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('125%')
    expect(img.style.width).toBe('1000px')
    expect(container.querySelector('.viewer-image')).toHaveClass('zoomed')

    fireEvent.keyDown(window, { key: '0' })
    expect(zoomBar.getByRole('button', { name: 'Actual size (100%)' })).toHaveTextContent('Fit')
    expect(img.style.width).toBe('')

    fireEvent.doubleClick(img)
    expect(zoomBar.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('100%')
    expect(img.style.width).toBe('800px')

    fireEvent.wheel(container.querySelector('.viewer-body')!, { deltaY: -100, ctrlKey: true })
    expect(zoomBar.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('125%')
    unmount()

    vi.mocked(readFile).mockResolvedValue({ path: 'clip.mp4', name: 'clip.mp4', size: 10, mtime: 0, kind: 'video', mime: 'video/mp4' })
    const videoView = render(<FileViewer sessionId="s1" path="clip.mp4" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(videoView.container.querySelector('.viewer-media video')).not.toBeNull())
    const video = videoView.container.querySelector('.viewer-media video') as HTMLVideoElement
    Object.defineProperty(video, 'videoWidth', { value: 640, configurable: true })
    Object.defineProperty(video, 'videoHeight', { value: 360, configurable: true })
    fireEvent.loadedMetadata(video)

    const videoZoom = within(screen.getByRole('group', { name: 'Zoom' }))
    fireEvent.keyDown(window, { key: '+' })
    expect(videoZoom.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('125%')
    expect(video.style.width).toBe('800px')
    expect(videoView.container.querySelector('.viewer-media')).toHaveClass('zoomed')
    fireEvent.keyDown(window, { key: '-' })
    expect(videoZoom.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('100%')
    expect(video.style.width).toBe('640px')
  })

  it('previews PDFs in an iframe served from /raw and shows a message when oversized', async () => {
    vi.mocked(fileDiff).mockRejectedValue(new ApiError('Not a repo', 400))
    vi.mocked(readFile).mockResolvedValue({ path: 'paper.pdf', name: 'paper.pdf', size: 1024, mtime: 0, kind: 'pdf', mime: 'application/pdf', too_large: false })
    const { container, unmount } = render(<FileViewer sessionId="s1" path="paper.pdf" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-frame')).not.toBeNull())
    const frame = container.querySelector('.viewer-frame') as HTMLIFrameElement
    expect(frame.getAttribute('src')).toContain('/raw?path=paper.pdf')
    expect(frame).not.toHaveAttribute('sandbox')
    unmount()

    vi.mocked(readFile).mockResolvedValue({ path: 'big.pdf', name: 'big.pdf', size: 70_000_000, mtime: 0, kind: 'pdf', mime: 'application/pdf', too_large: true })
    const oversized = render(<FileViewer sessionId="s1" path="big.pdf" onClose={() => {}} onMention={() => {}} />)
    expect(await oversized.findByText(/PDF is too large to preview/)).toBeInTheDocument()
    expect(oversized.container.querySelector('.viewer-frame')).toBeNull()
  })

  it('previews SVG safely as an image with zoom and switches to Source for find', async () => {
    const svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><rect width="100" height="50"/></svg>'
    serveText('icon.svg', svg)
    const { container } = render(<FileViewer sessionId="s1" path="icon.svg" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-image img')).not.toBeNull())
    const img = container.querySelector('.viewer-image img') as HTMLImageElement
    expect(img.getAttribute('src')).toMatch(/^data:image\/svg\+xml;charset=utf-8,/)
    const zoomBar = within(screen.getByRole('group', { name: 'Zoom' }))
    fireEvent.click(zoomBar.getByRole('button', { name: 'Zoom in (+)' }))
    expect(zoomBar.getByRole('button', { name: 'Fit to view (0)' })).toHaveTextContent('125%')

    fireEvent.keyDown(window, { key: 'f', ctrlKey: true, metaKey: true })
    expect(await screen.findByRole('textbox', { name: 'Find in file' })).toBeInTheDocument()
    expect(container.querySelector('.code-view')).not.toBeNull()
    expect(screen.queryByRole('group', { name: 'Zoom' })).toBeNull()
  })

  it('previews CSV and TSV files as tables, strips UTF-8 BOM, and skips row numbers in find', async () => {
    serveText('metrics.csv', '\uFEFF"name",note\nalpha,"hello, ""world"""\nbeta,plain\n')
    const { container } = render(<FileViewer sessionId="s1" path="metrics.csv" onClose={() => {}} onMention={() => {}} />)
    await waitFor(() => expect(container.querySelector('.viewer-table')).not.toBeNull())
    expect(screen.getByRole('columnheader', { name: 'name' })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'note' })).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: 'hello, "world"' })).toBeInTheDocument()

    // Searching "1" should not match the synthetic row number cell.
    fireEvent.keyDown(window, { key: 'f', ctrlKey: true, metaKey: true })
    const input = await screen.findByRole('textbox', { name: 'Find in file' })
    fireEvent.change(input, { target: { value: '1' } })
    expect(await screen.findByText('0/0')).toBeInTheDocument()
    fireEvent.change(input, { target: { value: 'alpha' } })
    expect(await screen.findByText('1/1')).toBeInTheDocument()

    const tabs = within(screen.getByRole('tablist', { name: 'View' }))
    fireEvent.click(tabs.getByRole('tab', { name: 'Source' }))
    expect(container.querySelector('.code-view')).not.toBeNull()
  })
})

/** A drop of plain files (no folder entries), as jsdom can build it. */
const fileDrop = (...files: File[]) => ({
  dataTransfer: { types: ['Files'], items: files.map(() => ({ kind: 'file' })), files, dropEffect: 'none' },
})

describe('creating a subfolder', () => {
  it('creates under the right-clicked directory and refreshes its children', async () => {
    serveFolders()
    vi.mocked(createFolder).mockImplementation(async () => {
      vi.mocked(listFiles).mockImplementation(async (_session, path) => (
        path === 'src' ? folder('src', [...FOLDERS.src.entries, entry('new folder', 'dir')]) : FOLDERS[path]
      ))
      return { path: 'src/new folder' }
    })
    render(<Browser />)
    const src = await screen.findByText('src')
    expect(src.closest('button')).toHaveAttribute('aria-expanded', 'false')
    fireEvent.contextMenu(src)
    fireEvent.click(screen.getByRole('menuitem', { name: 'New subfolder…' }))
    const dialog = within(screen.getByRole('dialog', { name: 'New subfolder' }))
    const name = dialog.getByRole('textbox', { name: 'Folder name' })
    expect(name).toHaveFocus()
    expect(dialog.getByRole('button', { name: 'Create' })).toBeDisabled()
    fireEvent.change(name, { target: { value: 'new folder' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Create' }))
    expect(await screen.findByText('new folder')).toBeInTheDocument()
    expect(createFolder).toHaveBeenCalledWith('s1', 'src', 'new folder')
    expect(src.closest('button')).toHaveAttribute('aria-expanded', 'true')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('offers creation only for directories and keeps the dialog open on conflict', async () => {
    serveFolders()
    vi.mocked(createFolder).mockRejectedValue(new ApiError('An item with that name already exists.', 409))
    render(<Browser />)
    fireEvent.contextMenu(await screen.findByText('README.md'))
    expect(screen.queryByRole('menuitem', { name: 'New subfolder…' })).toBeNull()
    fireEvent.contextMenu(screen.getByText('src'))
    fireEvent.click(screen.getByRole('menuitem', { name: 'New subfolder…' }))
    const dialog = within(screen.getByRole('dialog', { name: 'New subfolder' }))
    const name = dialog.getByRole('textbox', { name: 'Folder name' })
    fireEvent.change(name, { target: { value: 'main.py' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Create' }))
    expect(await dialog.findByRole('alert')).toHaveTextContent('An item with that name already exists.')
    expect(name).toHaveValue('main.py')
    fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('file browser transfers', () => {
  it('uploads files dropped on a folder there, asking before replacing', async () => {
    serveFolders()
    vi.mocked(existingUploads).mockResolvedValue(['main.py'])
    vi.mocked(uploadRaw).mockResolvedValue({ path: 'src/new.py' })
    const onMention = vi.fn()
    render(<FileBrowser sessionId="s1" onOpen={() => {}} onMention={onMention} refreshKey={0} />)
    const src = (await screen.findByText('src')).closest('.file-item')!
    fireEvent.dragOver(src, fileDrop())
    expect(src).toHaveClass('drop-target')
    fireEvent.drop(src, fileDrop(new File(['x'], 'main.py'), new File(['y'], 'new.py')))
    const dialog = await screen.findByRole('dialog', { name: 'Replace existing files?' })
    expect(existingUploads).toHaveBeenCalledWith('s1', 'src', ['main.py', 'new.py'])
    fireEvent.click(within(dialog).getByRole('button', { name: 'Skip existing' }))
    await waitFor(() => expect(uploadRaw).toHaveBeenCalledTimes(1))
    expect(vi.mocked(uploadRaw).mock.calls[0][0]).toBe('/api/sessions/s1/upload?dir=src&name=new.py&overwrite=')
    // Finished uploads stay listed (no toast) until closed, and can be mentioned.
    const region = await screen.findByRole('region', { name: 'Uploads' })
    expect(await within(region).findByText('Uploaded 1 of 1 file')).toBeInTheDocument()
    const mention = within(region).getByRole('button', { name: 'Mention src/new.py in message' })
    const dismiss = within(region).getByRole('button', { name: 'Dismiss src/new.py' })
    const close = within(region).getByRole('button', { name: 'Close uploads' })
    expect(mention).toHaveAttribute('data-tip', 'Mention in message')
    expect(dismiss).toHaveAttribute('data-tip', 'Dismiss upload')
    expect(close).toHaveAttribute('data-tip', 'Close uploads')
    for (const button of [mention, dismiss, close]) expect(button).not.toHaveAttribute('title')
    fireEvent.click(mention)
    expect(onMention).toHaveBeenCalledWith('src/new.py')
    fireEvent.click(close)
    expect(screen.queryByRole('region', { name: 'Uploads' })).toBeNull()
  })

  it('shows upload progress with a cancel button', async () => {
    serveFolders()
    vi.mocked(existingUploads).mockResolvedValue([])
    let signal: AbortSignal | undefined
    vi.mocked(uploadRaw).mockImplementation((_url, _body, progress, abort) => new Promise((_resolve, reject) => {
      signal = abort
      progress(1, 4)
      abort.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')))
    }))
    render(<Browser />)
    const list = (await screen.findByText('src')).closest('.file-list')!
    fireEvent.drop(list, fileDrop(new File(['abcd'], 'big.bin')))
    const region = await screen.findByRole('region', { name: 'Uploads' })
    expect(within(region).getByText('big.bin')).toBeInTheDocument()
    expect(within(region).getByRole('progressbar')).toBeInTheDocument()
    fireEvent.click(within(region).getByRole('button', { name: 'Cancel upload of big.bin' }))
    expect(signal?.aborted).toBe(true)
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Uploads' })).toBeNull())
  })

  it('downloads a multi-selection as one zip', async () => {
    serveFolders()
    vi.mocked(checkZip).mockResolvedValue({ name: 'work.zip', files: 2, bytes: 10 })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    render(<Browser />)
    fireEvent.click(await screen.findByText('src'), { ctrlKey: true, metaKey: true })
    fireEvent.click(screen.getByText('README.md'), { ctrlKey: true, metaKey: true })
    expect(screen.getByText('2 selected')).toBeInTheDocument()
    fireEvent.contextMenu(screen.getByText('README.md'))
    fireEvent.click(within(screen.getByRole('menu')).getByRole('menuitem', { name: 'Download 2 items as zip' }))
    await waitFor(() => expect(click).toHaveBeenCalled())
    expect(checkZip).toHaveBeenCalledWith('s1', ['src', 'README.md'])
    const link = click.mock.contexts[0] as HTMLAnchorElement
    expect(link.getAttribute('href')).toBe('/api/sessions/s1/download/zip?path=src&path=README.md')
    expect(link.download).toBe('work.zip')
    click.mockRestore()
  })

  it('opens the Commit & Push dialog from the Changes tab and submits', async () => {
    serveFolders()
    const dirty: GitChanges = {
      git: true,
      branch: 'main',
      upstream: 'origin/main',
      ahead: 0,
      behind: 0,
      changes: [{ path: 'README.md', status: 'modified', staged: false, unstaged: true, added: 1, removed: 0 }],
    }
    const clean: GitChanges = { git: true, branch: 'main', upstream: 'origin/main', ahead: 0, behind: 0, changes: [] }
    vi.mocked(listChanges).mockResolvedValue(dirty)
    vi.mocked(gitCommitPush).mockResolvedValue({
      committed: true,
      pushed: true,
      commit: '1234abc',
      branch: 'main',
      upstream: 'origin/main',
      push_error: '',
      changes: clean,
    })

    render(<Browser />)
    fireEvent.click(await screen.findByRole('tab', { name: /Changes/ }))
    const openBtn = await screen.findByRole('button', { name: 'Commit & Push' })
    fireEvent.click(openBtn)

    const dialog = await screen.findByRole('dialog', { name: 'Commit & Push' })
    fireEvent.change(within(dialog).getByLabelText(/Commit message/), { target: { value: 'docs: update readme' } })
    await act(async () => {
      fireEvent.click(within(dialog).getByRole('button', { name: 'Commit & Push' }))
    })

    expect(gitCommitPush).toHaveBeenCalledWith('s1', {
      message: 'docs: update readme',
      push: true,
      stage_all: true,
    })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Commit & Push' })).toBeNull())
  })
})
