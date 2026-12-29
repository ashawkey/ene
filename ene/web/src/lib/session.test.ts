import { describe, expect, it } from 'vitest'

import type { ServerEvent, StateFrame } from './protocol'
import type { SessionView, TimelineItem } from './session'
import { MAX_OUTPUT_CHARS, applyHistory, initialView, messageTime, outputSplit, reduce, roundsVersion, totals, withActiveRound } from './session'

function state(overrides: Partial<StateFrame> = {}): ServerEvent {
  return {
    type: 'state', csrf: 'c', session: 's1', stream_id: 'stream-a', latest_seq: 0, replay_from: 1,
    history_before: null, detail_from: null, operation_id: null, process_status: '', context_status: null,
    active_indicator: null, commands: { help: 'Help' }, prompt: null, pending: null, ...overrides,
  } as unknown as ServerEvent
}

function run(messages: ServerEvent[], view: SessionView = initialView()) {
  const signals = []
  for (const message of messages) {
    const [next, emitted] = reduce(view, message)
    view = next
    signals.push(...emitted)
  }
  return { view, signals }
}

const ev = (seq: number, type: string, data: Record<string, unknown> = {}): ServerEvent => ({ seq, type, data, timestamp: 1000 + seq })

describe('session reducer', () => {
  it('streams deltas into one item and finalizes it in place', () => {
    const { view } = run([
      state(),
      ev(1, 'thinking_delta', { text: 'hm' }),
      ev(2, 'assistant_delta', { text: 'Hel' }),
      ev(3, 'assistant_delta', { text: 'lo' }),
      ev(4, 'thinking', { text: 'hmm' }),
      ev(5, 'assistant_message', { text: 'Hello' }),
    ])
    expect(view.items.map((item) => [item.kind, 'text' in item ? item.text : ''])).toEqual([
      ['thinking', 'hmm'],
      ['assistant', 'Hello'],
    ])
    expect(view.items.every((item) => !('streaming' in item) || !item.streaming)).toBe(true)
  })

  it('ignores replayed events it already has', () => {
    const first = run([state(), ev(1, 'user_message', { text: 'a', source: 'web' })])
    const again = run([state(), ev(1, 'user_message', { text: 'a', source: 'web' })], first.view)
    expect(again.view.items).toHaveLength(1)
    expect(again.view.history).toEqual(['a'])
  })

  it('resets the timeline when the stream changes', () => {
    const first = run([state(), ev(1, 'system', { text: 'x' })])
    const { view, signals } = run([state({ stream_id: 'stream-b' })], first.view)
    expect(view.items).toEqual([])
    expect(view.lastSeq).toBe(0)
    expect(signals).toContainEqual({ kind: 'state', pendingActionId: null, streamChanged: true, resync: false })
  })

  it('starts at the newest page and prepends older pages on request', () => {
    const tail = run([
      state({ replay_from: 5, history_before: 5 }),
      ev(5, 'user_message', { text: 'second', source: 'web' }),
      ev(6, 'assistant_message', { text: 'B' }),
    ])
    expect(tail.view.lastSeq).toBe(6)
    expect(tail.view.historyBefore).toBe(5)
    const page = {
      type: 'history', session: 's1', stream_id: 'stream-a', before: 5,
      history_before: null, detail_from: 5,
      events: [
        ev(2, 'user_message', { text: 'first', source: 'web' }),
        ev(3, 'tool_start', { name: 'read_file', primary: 'a.py' }),
        ev(4, 'tool_result', { text: 'A', success: true }),
      ],
    }
    const { view } = run([page as unknown as ServerEvent], tail.view)
    expect(view.items.map((item) => item.key)).toEqual(['e2', 'e3', 'e5', 'e6'])
    expect(view.items[1].kind === 'tool' && view.items[1].result?.text).toBe('A')
    expect(view.history).toEqual(['first', 'second'])
    expect(view.historyBefore).toBeNull()
    expect(view.detailFrom).toBe(5)
    expect(view.lastSeq).toBe(6)
    // A page answered twice, or for another stream, is ignored.
    expect(applyHistory(view, page as never)).toBe(view)
    expect(applyHistory(tail.view, { ...page, stream_id: 'other' } as never)).toBe(tail.view)
  })

  it('restarts from the newest page when the cursor fell out of history', () => {
    const first = run([state(), ev(1, 'system', { text: 'old' })])
    const { view } = run([state({ replay_from: 50, history_before: 50 })], first.view)
    expect(view.items).toEqual([])
    expect(view.lastSeq).toBe(49)
    expect(view.historyBefore).toBe(50)
    const resumed = run([state({ replay_from: 2 })], first.view)
    expect(resumed.view.items).toHaveLength(1)
  })

  it('pairs tool results with their calls', () => {
    const { view } = run([
      state(),
      ev(1, 'tool_start', { name: 'read_file', primary: 'a.py' }),
      ev(2, 'tool_start', { name: 'search', primary: 'x' }),
      ev(3, 'tool_result', { text: 'A', success: true }),
      ev(4, 'tool_result', { text: 'B', success: false }),
    ])
    const tools = view.items.filter((item) => item.kind === 'tool')
    expect(tools.map((tool) => tool.kind === 'tool' && [tool.name, tool.result?.text, tool.result?.success])).toEqual([
      ['read_file', 'A', true],
      ['search', 'B', false],
    ])
  })

  it('pairs out-of-order parallel tool results by call_id', () => {
    const { view } = run([
      state(),
      ev(1, 'tool_start', { call_id: 'c1', name: 'subagent', primary: '"A"' }),
      ev(2, 'tool_start', { call_id: 'c2', name: 'subagent', primary: '"B"' }),
      ev(3, 'tool_result', { call_id: 'c2', text: 'a2 · completed', success: true, label: 'subagent "B"' }),
      ev(4, 'tool_result', { call_id: 'c1', text: 'a1 · failed', success: false, label: 'subagent "A"' }),
    ])
    const tools = view.items.filter((item) => item.kind === 'tool')
    expect(tools.map((tool) => tool.kind === 'tool' && [tool.callId, tool.primary, tool.result?.text, tool.result?.success])).toEqual([
      ['c1', '"A"', 'a1 · failed', false],
      ['c2', '"B"', 'a2 · completed', true],
    ])

    // An unknown call_id must not hijack another unanswered call with a different call_id.
    const isolated = run([
      state(),
      ev(1, 'tool_start', { call_id: 'c1', name: 'subagent', primary: '"A"' }),
      ev(2, 'tool_result', { call_id: 'other', text: 'stray', success: true }),
    ]).view
    const isolatedTools = isolated.items.filter((item) => item.kind === 'tool')
    expect(isolatedTools).toHaveLength(2)
    expect(isolatedTools[0].kind === 'tool' && isolatedTools[0].result).toBeNull()
    expect(isolatedTools[1].kind === 'tool' && isolatedTools[1].result?.text).toBe('stray')
  })

  it('keeps an image a tool loaded on its result', () => {
    const { view } = run([
      state(),
      ev(1, 'tool_start', { name: 'read_image', primary: 'a.png' }),
      ev(2, 'tool_result', { text: 'Image loaded', success: true, image: { path: '/w/a.png', mime: 'image/png' } }),
      ev(3, 'tool_start', { name: 'read_image', primary: 'b.png' }),
      ev(4, 'tool_result', { text: 'Image loaded', success: true, image: { mime: 'image/png' } }),
    ])
    const tools = view.items.filter((item) => item.kind === 'tool')
    expect(tools.map((tool) => tool.kind === 'tool' && tool.result?.image)).toEqual([
      { path: '/w/a.png', mime: 'image/png' },
      undefined,
    ])
  })

  it('upserts round statistics by id', () => {
    const round = { id: 'r1', index: 1, input_tokens: 10, output_tokens: 1, cached_tokens: 5, duration: 2, tool_calls: 1 }
    const { view } = run([
      state({ rounds: [{ id: 'saved', prompt: 'earlier' }] as never }),
      ev(1, 'operation_start', { id: 'op' }),
      ev(2, 'round_stats', round),
      ev(3, 'round_stats', { ...round, input_tokens: 30 }),
    ])
    expect(view.items.filter((item) => item.kind === 'round')).toHaveLength(1)
    expect(view.rounds.map((item) => [item.id, item.start_seq])).toEqual([['saved', 0], ['r1', 1]])
    expect(totals(view.rounds)).toMatchObject({ rounds: 2, input: 30, output: 1, tools: 1, ttft: null, tps: null })
    // A rewind replaces the list but keeps anchors learned from the stream.
    const rewound = run([ev(4, 'round_history', { rounds: [{ id: 'r1' }] })], view).view
    expect(rewound.rounds.map((item) => [item.id, item.start_seq])).toEqual([['r1', 1]])
  })

  it('tracks the running round live until it finishes', () => {
    const live = { id: 'r1', index: 1, duration: 30, ended_at: null, tool_calls: 3, input_tokens: 100 }
    const { view } = run([
      state({ rounds: [{ id: 'saved', duration: 10, input_tokens: 50 }] as never }),
      ev(1, 'operation_start', { id: 'op' }),
      ev(2, 'round_progress', { ...live, tool_calls: 1 }),
      ev(3, 'round_progress', live),
    ])
    expect(view.items.filter((item) => item.kind === 'round')).toHaveLength(0)
    expect(view.activeRound).toMatchObject({ id: 'r1', tool_calls: 3, ended_at: null, start_seq: 1 })
    expect(totals(withActiveRound(view.rounds, view.activeRound))).toMatchObject({ rounds: 2, duration: 40, input: 150, tools: 3 })

    const done = run([ev(4, 'round_stats', { ...live, ended_at: 200 }), ev(5, 'operation_end', { id: 'op' })], view).view
    expect(done.activeRound).toBeNull()
    expect(withActiveRound(done.rounds, done.activeRound).map((round) => round.id)).toEqual(['saved', 'r1'])

    // A browser joining mid-round gets the snapshot in its state frame.
    const joined = run([state({ operation_id: 'op', active_round: { ...live, started_at: 5 } as never })]).view
    expect(joined.activeRound).toMatchObject({ id: 'r1', tool_calls: 3 })
    expect(joined.operationSince).toBe(5)
  })

  it('parses model/tool time and streaming latency, averaging measured rounds', () => {
    const { view } = run([
      state(),
      ev(1, 'round_stats', { id: 'a', duration: 10, model_calls: 2, model_time: 6, tool_time: 3, ttft: 0.5, tps: 40 }),
      ev(2, 'round_stats', { id: 'b', duration: 4, model_time: 4, ttft: 1.5, tps: 60 }),
      ev(3, 'round_stats', { id: 'c', duration: 1, ttft: null }),
    ])
    expect(view.rounds[0]).toMatchObject({ model_calls: 2, model_time: 6, tool_time: 3, ttft: 0.5, tps: 40 })
    expect(view.rounds[2]).toMatchObject({ model_time: 0, ttft: null, tps: null })
    expect(totals(view.rounds)).toMatchObject({ modelTime: 10, toolTime: 3, ttft: 1, tps: 50 })
  })

  it('reports acknowledgements, rejections and withdrawals as signals', () => {
    const { signals, view } = run([
      state({ pending: { id: 'p0', text: 'old', source: 'web', action_id: 'a0' } }),
      { type: 'accepted', action_id: 'a1' },
      ev(1, 'pending_set', { id: 'p1', text: 'hi', source: 'web', action_id: 'a2' }),
      ev(2, 'submission_rejected', { action_id: 'a3', error: 'busy' }),
      ev(3, 'pending_cleared', { id: 'p1', reason: 'withdrawn', action_id: 'w1', text: 'hi' }),
      ev(4, 'draft_set', { text: 'restored' }),
    ])
    expect(signals).toEqual([
      { kind: 'state', pendingActionId: 'a0', streamChanged: false, resync: false },
      { kind: 'ack', actionId: 'a1' },
      { kind: 'ack', actionId: 'a2' },
      { kind: 'reject', actionId: 'a3', error: 'busy' },
      { kind: 'withdrawn', actionId: 'w1', text: 'hi' },
      { kind: 'draft', text: 'restored' },
    ])
    expect(view.pending).toBeNull()
  })

  it('reports a denied cancellation without treating any cancel acknowledgement as an operation end', () => {
    const { view } = run([state(), ev(1, 'operation_start', { id: 'running' })])
    const error = 'Only the owner can dismiss this prompt.'
    expect(reduce(view, { type: 'cancel_ack', ok: false, error })).toEqual([view, [{ kind: 'error', text: error }]])
    expect(reduce(view, { type: 'cancel_ack', ok: false })).toEqual([view, [{ kind: 'error', text: expect.any(String) }]])
    expect(reduce(view, { type: 'cancel_ack', ok: true })).toEqual([view, []])
    expect(reduce(view, state({ operation_id: null }))[0].operationId).toBeNull()
    expect(reduce(view, ev(2, 'operation_end', { id: 'running' }))[0].operationId).toBeNull()
  })

  it('tracks operation, indicator and prompt state', () => {
    const { view } = run([
      state(),
      ev(1, 'operation_start', { id: 'op' }),
      ev(2, 'thinking_start', { label: 'Thinking', context_tokens: 5, context_limit: 10, input_tokens: 1, output_tokens: 1 }),
      ev(3, 'prompt_open', { id: 'q', kind: 'select', message: 'ok?', choices: ['y'], default: 'y' }),
    ])
    expect(view.operationId).toBe('op')
    expect(view.indicator?.label).toBe('Thinking')
    expect(view.context?.context_limit).toBe(10)
    expect(view.prompt?.id).toBe('q')
    const done = run([ev(4, 'prompt_resolved', { id: 'q' }), ev(5, 'operation_end', { id: 'op' })], view).view
    expect(done.prompt).toBeNull()
    expect(done.operationId).toBeNull()
    expect(done.indicator).toBeNull()
  })

  it('accepts choice questions only with valid options', () => {
    const choice = { id: 'c', kind: 'choice', message: 'Which?', choices: [], default: '', multiple: true, allow_other: true }
    const open = run([state(), ev(1, 'prompt_open', { ...choice, options: [{ label: 'A', description: 'first' }, { label: 'B' }] })]).view
    expect(open.prompt?.kind).toBe('choice')
    expect(open.prompt?.options?.map((option) => option.label)).toEqual(['A', 'B'])
    const malformed = run([state(), ev(1, 'prompt_open', { ...choice, options: [{ description: 'no label' }] })]).view
    expect(malformed.prompt).toBeNull()
  })

  it('tracks the live plan from state frames and updates, dropping malformed steps', () => {
    const plan = [{ step: 'Read', status: 'completed' }, { step: 'Edit', status: 'in_progress' }]
    const { view } = run([state({ plan } as Partial<StateFrame>)])
    expect(view.plan).toEqual(plan)
    const updated = run([
      ev(1, 'plan_update', { plan: [...plan, { step: 'Test', status: 'pending' }, { step: 'Bad', status: 'unknown' }, 'junk'] }),
    ], view).view
    expect(updated.plan.map((item) => item.step)).toEqual(['Read', 'Edit', 'Test'])
    // A plan update is session state, not a timeline item: it cannot unpair tool results.
    expect(updated.items).toEqual(view.items)
    expect(run([ev(2, 'timeline_reset')], updated).view.plan).toHaveLength(3)
  })

  it('keeps the live output rate across indicator updates', () => {
    const { view } = run([
      state(),
      ev(1, 'thinking_start', { label: 'Working', suffix: 'ctx' }),
      ev(2, 'thinking_update', { tps: 42.5 }),
      ev(3, 'thinking_update', { suffix: 'ctx 2' }),
    ])
    expect(view.indicator).toMatchObject({ suffix: 'ctx 2', tps: 42.5 })
    const next = run([ev(4, 'thinking_stop'), ev(5, 'thinking_start', { label: 'Working' })], view).view
    expect(next.indicator?.tps).toBeNull()
  })

  it('keeps the time to first token across indicator updates', () => {
    const { view } = run([
      state(),
      ev(1, 'thinking_start', { label: 'Working' }),
      ev(2, 'thinking_update', { ttft: 1.8 }),
      ev(3, 'thinking_update', { tps: 40 }),
    ])
    expect(view.indicator).toMatchObject({ ttft: 1.8, tps: 40 })
    const next = run([ev(4, 'thinking_stop'), ev(5, 'thinking_start', { label: 'Working' })], view).view
    expect(next.indicator?.ttft).toBeNull()
  })

  it('stamps messages with their own time rather than the event time', () => {
    const { view } = run([
      state(),
      ev(1, 'user_message', { text: 'new', source: 'web', created_at: 500 }),
      ev(2, 'user_message', { text: 'old', source: 'replay', created_at: null }),
      ev(3, 'user_message', { text: 'legacy', source: 'web' }),
      ev(4, 'assistant_delta', { text: 'Hel' }),
      ev(5, 'assistant_delta', { text: 'lo' }),
      ev(6, 'assistant_message', { text: 'Hello', created_at: 503.5 }),
      ev(7, 'assistant_delta', { text: 'Again' }),
      ev(8, 'assistant_message', { text: 'Again' }),
      ev(9, 'assistant_message', { text: 'saved', created_at: null }),
    ])
    // Missing created_at (an older worker) falls back to the event time; a
    // streamed reply keeps the time its first text arrived.
    expect(view.items.map(messageTime)).toEqual([500, null, 1003, 503.5, 1007, null])
  })

  it('prefers the wide form of printed output', () => {
    const { view } = run([state(), ev(1, 'output', { text: 'a...', ansi: 'a...', wide_text: 'abcdef', wide_ansi: 'abcdef' })])
    expect(view.items[0]).toMatchObject({ kind: 'output', text: 'abcdef', ansi: 'abcdef' })
  })

  it('merges consecutive output blocks', () => {
    const { view } = run([state(), ev(1, 'output', { text: 'a' }), ev(2, 'output', { text: 'b', ansi: '\u001b[32mb\u001b[0m' })])
    expect(view.items).toHaveLength(1)
    expect(view.items[0]).toMatchObject({ kind: 'output', text: 'a\nb', ansi: 'a\n\u001b[32mb\u001b[0m' })
  })

  it('attaches output printed during a call to that call', () => {
    const { view } = run([
      state(),
      ev(1, 'tool_start', { name: 'exec_command', primary: 'ls' }),
      ev(2, 'output', { text: 'a' }),
      ev(3, 'output', { text: 'b' }),
      ev(4, 'tool_result', { text: 'exit 0', success: true }),
      ev(5, 'output', { text: 'after' }),
    ])
    expect(view.items).toHaveLength(2)
    expect(view.items[0]).toMatchObject({ kind: 'tool', output: { text: 'a\nb' }, result: { text: 'exit 0' } })
    expect(view.items[1]).toMatchObject({ kind: 'output', text: 'after' })
  })

  it('keeps slash command answers out of tool output', () => {
    const { view } = run([
      state(),
      ev(1, 'tool_start', { name: 'exec_command', primary: 'sleep 9' }),
      ev(2, 'output', { text: 'Context log', ansi: 'Context log', command: true }),
      ev(3, 'output', { text: '**Translation:**\n\npart 1', markdown: true }),
      ev(4, 'output', { text: 'part 2', markdown: true }),
    ])
    expect(view.items).toHaveLength(3)
    expect(view.items[0]).toMatchObject({ kind: 'tool', output: null })
    expect(view.items[1]).toMatchObject({ kind: 'command', markdown: false, text: 'Context log' })
    expect(view.items[2]).toMatchObject({ kind: 'command', markdown: true, text: '**Translation:**\n\npart 1\npart 2', ansi: null })
  })

  it('settles edit calls with their diffs', () => {
    const diff = (seq: number, path: string, success = true) =>
      ev(seq, 'diff', { path, old_text: 'a', new_text: 'b', success })
    const { view } = run([
      state(),
      ev(1, 'tool_start', { name: 'multi_edit', primary: 'x' }),
      diff(2, 'x.py'),
      diff(3, 'y.py', false),
    ])
    expect(view.items).toHaveLength(1)
    expect(view.items[0]).toMatchObject({ kind: 'tool', result: { success: false } })
    const tool = view.items[0] as Extract<TimelineItem, { kind: 'tool' }>
    expect(tool.diffs.map((d) => d.path)).toEqual(['x.py', 'y.py'])
    const orphan = run([state(), diff(1, 'z.py')]).view
    expect(orphan.items[0]).toMatchObject({ kind: 'diff', path: 'z.py' })
  })
})

describe('command output', () => {
  const line = (block: number, index: number) => `${block}:${index} ${'x'.repeat(40)}`
  const block = (n: number) => Array.from({ length: 200 }, (_, index) => line(n, index)).join('\n')

  it('keeps only the newest output of a long-running call', () => {
    // Every output event of a chatty command was kept and re-scanned on each
    // render, without bound.
    let view = reduce(initialView(), { type: 'tool_start', seq: 1, data: { name: 'run_command', primary: 'make' } } as ServerEvent)[0]
    for (let n = 0; n < 100; n++) {
      const text = block(n)
      view = reduce(view, { type: 'output', seq: 2 + n, data: { text, ansi: `\u001b[2m${text}\u001b[22m` } } as ServerEvent)[0]
    }
    const tool = view.items[0] as Extract<TimelineItem, { kind: 'tool' }>
    const output = tool.output!
    expect(output.text.length).toBeLessThanOrEqual(MAX_OUTPUT_CHARS)
    const shown = output.text.split('\n')
    expect(shown.at(-1)).toBe(line(99, 199))
    expect(shown[0]).toMatch(/^\d+:\d+ x{40}$/)
    expect((output.trimmed ?? 0) + shown.length).toBe(100 * 200)
    expect(output.ansi!.split('\n')).toHaveLength(shown.length)
  })

  it('caps loose output blocks the same way', () => {
    let view = initialView()
    for (let n = 0; n < 100; n++) {
      view = reduce(view, { type: 'output', seq: 1 + n, data: { text: block(n) } } as ServerEvent)[0]
    }
    expect(view.items).toHaveLength(1)
    const output = view.items[0] as Extract<TimelineItem, { kind: 'output' }>
    expect(output.text.length).toBeLessThanOrEqual(MAX_OUTPUT_CHARS)
    expect((output.trimmed ?? 0) + output.text.split('\n').length).toBe(100 * 200)
  })
})

describe('rounds version', () => {
  it('changes with every finished round, past the 500 kept', () => {
    // Panels refresh after each round; keyed on the list length, they
    // stopped once the list was full.
    let view = initialView()
    const lengths = new Set<number>()
    const versions = new Set<number>()
    for (let index = 0; index < 503; index++) {
      const data = { id: `r${index}`, index, started_at: 1000 + index, ended_at: 1000.5 + index }
      view = reduce(view, { type: 'round_stats', seq: 1 + index, data } as ServerEvent)[0]
      lengths.add(view.rounds.length)
      versions.add(roundsVersion(view.rounds))
    }
    expect(lengths.size).toBe(500)
    expect(versions.size).toBe(503)
  })
})

describe('context status', () => {
  it('retains per-model reasoning_efforts from context_status frames', () => {
    const { view } = run([
      state(),
      ev(1, 'context_status', {
        context_tokens: 100,
        context_limit: 1000,
        input_tokens: 50,
        output_tokens: 10,
        cached_tokens: 0,
        model: 'gpt-6.2-astra',
        reasoning_effort: 'ultra',
        reasoning_efforts: ['low', 'medium', 'high', 'ultra'],
      }),
    ])
    expect(view.context?.reasoning_effort).toBe('ultra')
    expect(view.context?.reasoning_efforts).toEqual(['low', 'medium', 'high', 'ultra'])
  })

  it('splits thinking and response tokens in totals and context snapshots', () => {
    expect(outputSplit(200, 150)).toEqual({ thinking: 150, response: 50 })
    expect(outputSplit(100, 140)).toEqual({ thinking: 100, response: 0 })
    const { view } = run([
      state(),
      ev(1, 'context_status', {
        context_tokens: 100,
        context_limit: 1000,
        input_tokens: 50,
        output_tokens: 200,
        cached_tokens: 10,
        reasoning_tokens: 150,
      }),
      ev(2, 'round_stats', {
        id: 'r1', index: 1, kind: 'user', model: 'm', prompt: 'hi',
        started_at: 0, ended_at: 2, duration: 2, input_tokens: 50,
        output_tokens: 200, cached_tokens: 10, reasoning_tokens: 150,
        context_tokens: 100, context_limit: 1000, tool_calls: 0,
        tool_failures: 0, edits: 0, cancelled: false, model_calls: 1,
        model_time: 2, tool_time: 0, ttft: null, tps: null,
      }),
    ])
    expect(view.context?.reasoning_tokens).toBe(150)
    const sum = totals(view.rounds)
    expect(sum.reasoning).toBe(150)
    expect(sum.response).toBe(50)
  })

  it('retains structured inbox payload on inbox user_message events', () => {
    const inbox = {
      events: [
        { source: 'process:1 build', label: '↻ 1 [build]', text: 'line 1\nline 2', time: '2026-12-23T10:00:00' },
      ],
      dropped: [{ source: 'process:2', label: '↻ 2', count: 4 }],
    }
    const { view } = run([
      state(),
      ev(1, 'user_message', { text: '↻ 1 [build] line 1 line 2', source: 'inbox', inbox }),
    ])
    expect(view.items).toHaveLength(1)
    expect(view.items[0]).toMatchObject({
      kind: 'user',
      source: 'inbox',
      inbox: {
        events: [{ source: 'process:1 build', label: '↻ 1 [build]', text: 'line 1\nline 2', time: '2026-12-23T10:00:00' }],
        dropped: [{ source: 'process:2', label: '↻ 2', count: 4 }],
      },
    })
  })

  it('explains when a prompt answer arrives after another viewer answered', () => {
    const { signals } = run([
      state({ prompt: null }),
      { type: 'prompt_ack', ok: false },
    ])
    expect(signals).toContainEqual({ kind: 'error', text: 'This question was already answered.' })
  })
})
