import { describe, expect, it } from 'vitest'

import { parseAnsi, stripAnsi } from './ansi'
import { compactNumber, duration, messageClock } from './format'
import type { TimelineItem } from './session'
import { backoffDelay } from './socket'
import { groupItems, tailStartIndex } from './timeline'

describe('ansi', () => {
  it('splits styled spans', () => {
    expect(parseAnsi('a\u001b[1;31mb\u001b[0mc')).toEqual([
      { text: 'a' },
      { text: 'b', bold: true, fg: 1 },
      { text: 'c' },
    ])
    expect(stripAnsi('\u001b[2Kx\u001b[0m')).toBe('x')
  })
})

describe('format', () => {
  it('formats numbers and durations', () => {
    expect(compactNumber(950)).toBe('950')
    expect(compactNumber(12_345)).toBe('12.3k')
    expect(compactNumber(2_500_000)).toBe('2.5M')
    expect(duration(3.25)).toBe('3.3s')
    expect(duration(75)).toBe('1m 15s')
  })
})

describe('message clock', () => {
  it('adds the date only for earlier days', () => {
    const noon = new Date(2026, 10, 11, 12, 0).getTime()
    const today = messageClock(new Date(2026, 10, 11, 9, 5).getTime() / 1000, noon)
    const earlier = messageClock(new Date(2026, 10, 9, 9, 5).getTime() / 1000, noon)
    expect(earlier.endsWith(today)).toBe(true)
    expect(earlier.length).toBeGreaterThan(today.length)
  })
})

describe('backoff', () => {
  it('grows to a jittered ceiling', () => {
    expect(backoffDelay(0, () => 0.5)).toBe(400)
    expect(backoffDelay(50, () => 0.5)).toBe(12000)
    expect(backoffDelay(50, () => 0)).toBe(9000)
  })
})

describe('grouping', () => {
  const tool = (n: number): TimelineItem => ({ kind: 'tool', key: `t${n}`, seq: n, ts: 0, name: 'x', primary: '', qualifiers: [], text: '', result: null, output: null, diffs: [] })
  const say = (n: number): TimelineItem => ({ kind: 'assistant', key: `a${n}`, seq: n, ts: 0, text: 'hi', streaming: false })
  it('folds runs of three or more tool calls', () => {
    const nodes = groupItems([tool(1), tool(2), say(3), tool(4), tool(5), tool(6)], true)
    expect(nodes.map((node) => node.kind)).toEqual(['item', 'item', 'item', 'group'])
    expect(nodes[3]).toMatchObject({ kind: 'group', live: true })
  })

  it('aligns tailStartIndex to node boundaries without splitting an ActivityGroup', () => {
    const items = [say(1), tool(2), tool(3), tool(4), say(5)]
    // Top-level nodes: [say(1), group(t2..t4), say(5)]. Taking the last 2 nodes
    // starts at t2 (index 1), keeping the whole group intact.
    expect(tailStartIndex(items, 2, false)).toBe(1)
    expect(tailStartIndex(items, 3, false)).toBe(0)
    expect(tailStartIndex(items, 1, false)).toBe(4)
  })
})

describe('highlighted line splitting', () => {
  it('carries open spans across newlines', async () => {
    const { splitHighlightedLines } = await import('./highlight')
    expect(splitHighlightedLines('a<span class="s">"x\ny"</span>b\nc')).toEqual([
      'a<span class="s">"x</span>',
      '<span class="s">y"</span>b',
      'c',
    ])
  })
})

describe('shell command highlighting helpers', () => {
  it('highlights both bash and powershell commands', async () => {
    const { highlight, languageForPath } = await import('./highlight')
    expect(highlight('echo "hi" && ls -la', 'bash')).toContain('hljs-')
    expect(highlight('Get-ChildItem | Select-Object -First 5', 'powershell')).toContain('hljs-')
    expect(highlight('$x = 1', 'pwsh')).toContain('hljs-')
    expect(languageForPath('scripts/deploy.ps1')).toBe('powershell')
  })

  it('infers powershell for Windows workspaces and bash otherwise', async () => {
    const { shellLanguageForWorkspace } = await import('./highlight')
    expect(shellLanguageForWorkspace('C:\\Users\\alice\\repo')).toBe('powershell')
    expect(shellLanguageForWorkspace('D:/work/project')).toBe('powershell')
    expect(shellLanguageForWorkspace('\\\\server\\share\\repo')).toBe('powershell')
    expect(shellLanguageForWorkspace('/home/alice/repo')).toBe('bash')
    expect(shellLanguageForWorkspace('')).toBe('bash')
    expect(shellLanguageForWorkspace(undefined)).toBe('bash')
  })

  it('unwraps JSON-quoted commands and leaves plain strings intact', async () => {
    const { unwrapQuotedCommand } = await import('./highlight')
    expect(unwrapQuotedCommand(JSON.stringify('echo "hello world" && ls'))).toBe('echo "hello world" && ls')
    expect(unwrapQuotedCommand(JSON.stringify('Get-Content C:\\foo\\bar.txt'))).toBe('Get-Content C:\\foo\\bar.txt')
    expect(unwrapQuotedCommand('echo "hello"')).toBe('echo "hello"')
    expect(unwrapQuotedCommand('"a" && "b"')).toBe('"a" && "b"')
  })
})
