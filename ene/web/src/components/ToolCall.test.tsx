import { fireEvent, render, waitFor } from '@testing-library/react'
import { createRef } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { ProcessActivity } from '../lib/protocol'
import type { TimelineItem } from '../lib/session'
import { initialView } from '../lib/session'
import type { TimelineHandle } from './Timeline'
import { Timeline } from './Timeline'
import { OpenProcessContext, ToolCall, UserMessage } from './TimelineItems'

type ToolItem = Extract<TimelineItem, { kind: 'tool' }>

const command = 'python -m pytest tests/test_backend.py tests/test_context.py -q -k "long and expression"'

function tool(overrides: Partial<ToolItem> = {}): ToolItem {
  return {
    kind: 'tool', key: 't', seq: 1, ts: 0, name: 'exec_command', primary: command,
    qualifiers: [], text: '', result: { text: '', success: true }, output: null, diffs: [],
    ...overrides,
  }
}

function stubWidths(scroll: number, client: number) {
  vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(scroll)
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(client)
}

afterEach(() => vi.restoreAllMocks())

describe('tool call arguments', () => {
  it('shows a clipped command in full in the body', () => {
    stubWidths(800, 200)
    const { container } = render(<ToolCall item={tool({ name: 'start_process' })} live={false} />)
    expect(container.querySelector('.tool-full')?.textContent).toBe(command)
    // Open, the header drops the clipped preview instead of repeating it.
    expect(container.querySelector('.step-head .tool-primary')).toBeNull()
    fireEvent.click(container.querySelector('.step-head')!)
    expect(container.querySelector('.tool-full')).toBeNull()
    expect(container.querySelector('.step-head .tool-primary')?.textContent).toBe(command)
  })

  it('stays a plain row when the command fits', () => {
    stubWidths(200, 200)
    const { container } = render(<ToolCall item={tool({ name: 'start_process' })} live={false} />)
    expect(container.querySelector('.tool-full')).toBeNull()
    expect(container.querySelector('button.step-head')).toBeNull()
  })
})

describe('exec command disclosure', () => {
  it('keeps the full command accessible before any output arrives and while output streams', () => {
    const raw = `cd ${'/long/path'.repeat(40)} && npm test 2>&1 | tail -15`
    const primary = JSON.stringify(raw)
    const item = tool({ primary, qualifiers: ['timeout 920s'], result: null })
    const { container, getByRole, getByText, queryByRole, queryByText, rerender } = render(<ToolCall item={item} live />)
    const toggle = () => container.querySelector('button.step-head')!
    expect(toggle()).toHaveAttribute('aria-expanded', 'true')
    expect(queryByText(/Show command|Hide command/i)).toBeNull()
    // The command is shown once: in the body while open, in the header while folded.
    expect(container.querySelector('.tool-primary')).toBeNull()
    expect(container.querySelector('.tool-command')?.textContent).toBe(raw)
    expect(container.querySelector('.tool-command code.hljs .hljs-built_in')).not.toBeNull()
    expect(getByText('timeout 920s')).toBeVisible()
    expect(getByRole('button', { name: 'Copy command' })).toBeVisible()

    fireEvent.click(toggle())
    expect(toggle()).toHaveAttribute('aria-expanded', 'false')
    expect(queryByText(/Show command|Hide command/i)).toBeNull()
    expect(container.querySelector('.tool-primary')?.textContent).toBe(raw)
    expect(queryByRole('button', { name: 'Copy command' })).not.toBeInTheDocument()

    rerender(<ToolCall item={{ ...item, output: { text: 'first line', ansi: null } }} live />)
    fireEvent.click(toggle())
    expect(toggle()).toHaveAttribute('aria-expanded', 'true')
    expect(container.querySelector('.tool-command')?.textContent).toBe(raw)
    expect(getByText('first line')).toBeVisible()
  })

  it('unwraps JSON quotes, highlights PowerShell commands, and copies the unquoted command', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    const raw = 'Get-ChildItem "C:\\work" | Select-Object -First 5'
    const item = tool({ primary: JSON.stringify(raw), result: null })
    const { container, getByRole } = render(<ToolCall item={item} live shell="powershell" />)
    expect(container.querySelector('.tool-command')?.textContent).toBe(raw)
    expect(container.querySelector('.tool-command code.hljs .hljs-built_in')).not.toBeNull()

    const copyBtn = getByRole('button', { name: 'Copy command' })
    fireEvent.click(copyBtn)
    expect(writeText).toHaveBeenCalledWith(raw)
    await waitFor(() => expect(copyBtn).toHaveAttribute('data-tip', 'Copied'))
    fireEvent.click(container.querySelector('button.step-head')!)
    expect(container.querySelector('.tool-primary')?.textContent).toBe(raw)
    expect(container.querySelector('.tool-primary .hljs-built_in')).not.toBeNull()
  })

  it('picks PowerShell highlighting in Timeline when the session workspace is a Windows path', () => {
    HTMLElement.prototype.scrollTo = () => {}
    const raw = 'Get-ChildItem -Recurse | Select-String "needle"'
    const view = {
      ...initialView(),
      items: [tool({ primary: JSON.stringify(raw), result: null })],
    }
    const { container } = render(
      <Timeline
        view={view}
        active
        workspace="C:\\Users\\alice\\repo"
        handle={createRef<TimelineHandle>()}
        onOpenFile={() => {}}
      />,
    )
    expect(container.querySelector('.tool-primary')?.textContent).toBe(raw)
    expect(container.querySelector('.tool-primary .hljs-built_in')?.textContent).toBe('Get-ChildItem')
    fireEvent.click(container.querySelector('button.step-head')!)
    expect(container.querySelector('.tool-command')?.textContent).toBe(raw)
    expect(container.querySelector('.tool-command code.hljs .hljs-built_in')?.textContent).toBe('Get-ChildItem')
    expect(container.querySelector('.tool-primary')).toBeNull()
  })

  it('offers to show the command even when long output starts folded', () => {
    const item = tool({ output: { text: 'log\n'.repeat(30), ansi: null } })
    const { container } = render(<ToolCall item={item} live={false} />)
    expect(container.querySelector('.tool-command')).toBeNull()
    fireEvent.click(container.querySelector('button.step-head')!)
    expect(container.querySelector('.tool-command')?.textContent).toBe(command)
  })
})

describe('tool call output', () => {
  it('says how many earlier lines were dropped from long output', () => {
    stubWidths(200, 200)
    const item = { ...tool(), output: { text: 'last line', ansi: null, trimmed: 12345 } }
    const { container } = render(<ToolCall item={item} live />)
    expect(container.textContent).toContain('12,345 earlier lines not shown')
  })

  it('links a subagent tool card to its conversation viewer', () => {
    stubWidths(200, 200)
    const opened: string[] = []
    const subagent: ProcessActivity = {
      process_id: 'a1',
      label: 'inspect parser',
      command: 'subagent (explorer)',
      elapsed_seconds: 2,
      last_line: 'done',
      watching: false,
      status: 'exited',
      exit_code: 0,
      log_bytes: 64,
      events_bytes: 256,
      kind: 'agent',
    }
    const item = tool({
      name: 'subagent',
      primary: '"inspect parser"',
      result: { text: 'a1 · completed · explorer · inspect parser', success: true },
    })
    const { getByRole } = render(
      <OpenProcessContext.Provider
        value={{
          find: (id) => (id === 'a1' ? subagent : null),
          open: (id) => opened.push(id),
        }}
      >
        <ToolCall item={item} live={false} />
      </OpenProcessContext.Provider>,
    )
    fireEvent.click(getByRole('button', { name: /Open subagent conversation/i }))
    expect(opened).toEqual(['a1'])
  })
})

describe('inbox notification row', () => {
  it('starts collapsed and expands to show full verbatim events and dropped counts', () => {
    const item: Extract<TimelineItem, { kind: 'user' }> = {
      kind: 'user',
      key: 'e1',
      seq: 1,
      ts: 100,
      text: '↻ 1 [build] Exited with code 1.\n↻ 2 3 older event(s) dropped',
      source: 'inbox',
      steer: false,
      inbox: {
        events: [
          {
            source: 'process:1 build',
            label: '↻ 1 [build]',
            text: 'Exited with code 1.\nLast 2 output lines:\nERR line 1\nERR line 2',
            time: '2026-12-23T10:00:00',
          },
        ],
        dropped: [{ source: 'process:2', label: '↻ 2', count: 3 }],
      },
    }
    const { container, queryByText } = render(<UserMessage item={item} />)
    const toggle = container.querySelector('button.step-head')!
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle.textContent).toContain('2 notifications · ↻ 1 [build] Exited with code 1.')
    expect(queryByText(/ERR line 2/)).toBeNull()

    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(container.querySelector('.inbox-text')?.textContent).toBe(
      'Exited with code 1.\nLast 2 output lines:\nERR line 1\nERR line 2',
    )
    expect(container.textContent).toContain('↻ 2 3 older event(s) dropped')
    // Open, the header names the batch instead of repeating the first line.
    expect(toggle.textContent).toContain('2 notifications')
    expect(toggle.textContent).not.toContain('Exited with code 1.')
  })

  it('titles a single event by its source and shows its text once', () => {
    const item: Extract<TimelineItem, { kind: 'user' }> = {
      kind: 'user',
      key: 'e3',
      seq: 3,
      ts: 100,
      text: '↻ 1 [build] Exited with code 0.',
      source: 'inbox',
      steer: false,
      inbox: {
        events: [{ source: 'process:1 build', label: '↻ 1 [build]', text: 'Exited with code 0.', time: '2026-12-23T10:00:00' }],
        dropped: [],
      },
    }
    const { container } = render(<UserMessage item={item} />)
    const toggle = container.querySelector('button.step-head')!
    fireEvent.click(toggle)
    expect(toggle.textContent).toContain('↻ 1 [build]')
    expect(toggle.textContent).not.toContain('Exited')
    expect(container.querySelector('.inbox-event-head')).toBeNull()
    expect(container.querySelector('.inbox-text')?.textContent).toBe('Exited with code 0.')
  })

  it('still allows expanding legacy inbox messages without structured payload', () => {
    const item: Extract<TimelineItem, { kind: 'user' }> = {
      kind: 'user',
      key: 'e2',
      seq: 2,
      ts: 100,
      text: '↻ 1 first\n↻ 2 second',
      source: 'inbox',
      steer: false,
    }
    const { container } = render(<UserMessage item={item} />)
    const toggle = container.querySelector('button.step-head')!
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggle)
    expect(container.querySelector('.inbox-text')?.textContent).toBe('↻ 1 first\n↻ 2 second')
  })
})
