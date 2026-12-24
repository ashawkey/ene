import { ChartColumn, CircleX, Coins, Cpu, Gauge, Timer, Wrench } from 'lucide-react'
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'

import { compactNumber, duration, latency, percent, tokenRate } from '../lib/format'
import type { ContextSnapshot, RoundStats } from '../lib/protocol'
import { contextFraction, outputSplit, totals, withActiveRound } from '../lib/session'
import { store } from '../lib/storage'
import { FloatingTip } from './Tooltip'
import { ContextRing, Empty, useNow } from './ui'

const CHART_ROUNDS = 40
const DEFAULT_CHART_WIDTH = 320
const CHART_HEIGHT = 116
const TOKEN_MODE_KEY = 'ene.stats.tokenMode'

type TokenChartMode = 'total' | 'share'
type Series = { key: string; label: string; value: (round: RoundStats) => number }

// Stacked bottom-up in this order; colors are categorical slots 1-4.
const TOKEN_SERIES: Series[] = [
  { key: 'fresh', label: 'Input', value: (r) => Math.max(0, r.input_tokens - r.cached_tokens) },
  { key: 'cached', label: 'Cached', value: (r) => Math.min(r.cached_tokens, r.input_tokens) },
  { key: 'thinking', label: 'Thinking', value: (r) => outputSplit(r.output_tokens, r.reasoning_tokens).thinking },
  { key: 'output', label: 'Response', value: (r) => outputSplit(r.output_tokens, r.reasoning_tokens).response },
]

// Rounds recorded before the split was measured show only "Other".
const TIME_SERIES: Series[] = [
  { key: 'model', label: 'Model', value: (r) => Math.min(r.model_time, r.duration) },
  { key: 'tool', label: 'Tools', value: (r) => Math.min(r.tool_time, Math.max(0, r.duration - r.model_time)) },
  { key: 'other', label: 'Other', value: (r) => Math.max(0, r.duration - r.model_time - r.tool_time) },
]

function niceMax(value: number) {
  if (value <= 0) return 1
  const power = 10 ** Math.floor(Math.log10(value))
  const step = [1, 2, 2.5, 5, 10].find((candidate) => candidate * power >= value) ?? 10
  return step * power
}

type Hover = { roundId: string; anchor: Element }

/** Track the chart container's rendered CSS width so the SVG scales 1:1 with pixels. */
function useChartWidth(ref: RefObject<HTMLDivElement | null>): number {
  const [width, setWidth] = useState(DEFAULT_CHART_WIDTH)
  useLayoutEffect(() => {
    const element = ref.current
    if (!element) return
    const update = (next: number) => {
      const rounded = Math.round(next)
      if (rounded > 0) setWidth((prev) => (prev === rounded ? prev : rounded))
    }
    update(element.getBoundingClientRect().width)
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0]
      if (entry) update(entry.contentRect.width)
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [ref])
  return width
}

function BarChart({
  rounds,
  series,
  format,
  axisFormat = format,
  normalized = false,
  onSelect,
  label,
}: {
  rounds: RoundStats[]
  series: Series[]
  format: (value: number) => string
  axisFormat?: (value: number) => string
  normalized?: boolean
  onSelect: (round: RoundStats) => void
  label: string
}) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const width = useChartWidth(containerRef)
  const [hover, setHover] = useState<Hover | null>(null)
  const hoveredRound = hover ? rounds.find((round) => round.id === hover.roundId) ?? null : null
  useEffect(() => {
    if (hover && (!hoveredRound || !hover.anchor.isConnected)) setHover(null)
  }, [hover, hoveredRound])
  useEffect(() => {
    if (!hover) return
    const dismiss = () => setHover(null)
    document.addEventListener('scroll', dismiss, true)
    window.addEventListener('resize', dismiss)
    window.addEventListener('blur', dismiss)
    return () => {
      document.removeEventListener('scroll', dismiss, true)
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('blur', dismiss)
    }
  }, [hover])
  const height = CHART_HEIGHT
  const top = 8
  const bottom = 18
  const left = 36
  const right = 4
  const plotWidth = Math.max(1, width - left - right)
  const plot = height - top - bottom
  const valueOf = (round: RoundStats) => series.reduce((sum, item) => sum + item.value(round), 0)
  const max = normalized ? 1 : niceMax(Math.max(0, ...rounds.map(valueOf)))
  const formatAxis = normalized ? percent : axisFormat
  const slot = plotWidth / Math.max(rounds.length, 8)
  const gapX = slot >= 10 ? 2 : slot >= 5 ? 1 : 0.5
  const bar = Math.max(2, Math.min(28, slot - gapX))
  const y = (value: number) => top + plot - (value / max) * plot
  const hoveredTotal = hoveredRound ? valueOf(hoveredRound) : 0
  return (
    <div ref={containerRef} className="chart" onMouseLeave={() => setHover(null)}>
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label}>
        {[0, 0.5, 1].map((fraction) => (
          <g key={fraction}>
            <line className="grid" x1={left} x2={left + plotWidth} y1={y(max * fraction)} y2={y(max * fraction)} />
            <text className="axis" x={left - 6} y={y(max * fraction) + 3} textAnchor="end">{formatAxis(max * fraction)}</text>
          </g>
        ))}
        {rounds.map((round, index) => {
          const x = left + index * slot + (slot - bar) / 2
          const total = valueOf(round)
          let base = 0
          const parts = series.map((item) => {
            const raw = item.value(round)
            return { key: item.key, value: normalized ? (total > 0 ? raw / total : 0) : raw }
          })
          const visible = parts.filter((part) => part.value > 0)
          return (
            <g key={round.id} className={hoveredRound?.id === round.id ? 'hovered' : ''}>
              {visible.map((part, partIndex) => {
                const y0 = y(base)
                base += part.value
                const y1 = y(base)
                const gap = partIndex > 0 ? 1 : 0
                const h = Math.max(0, y0 - y1 - gap)
                const isTop = partIndex === visible.length - 1
                return (
                  <path
                    key={part.key}
                    className={`bar s-${part.key} ${round.cancelled ? 'cancelled' : ''} ${round.ended_at === null ? 'live' : ''}`}
                    d={roundedTop(x, y1, bar, h, isTop ? Math.min(4, bar / 2, h) : 0)}
                  />
                )
              })}
              {/* Hit target spans the full column, larger than the mark. */}
              <rect
                className="hit"
                x={left + index * slot}
                y={top}
                width={slot}
                height={plot}
                onMouseEnter={(event) => setHover({ roundId: round.id, anchor: event.currentTarget })}
                onClick={() => onSelect(round)}
              />
            </g>
          )
        })}
        <line className="baseline" x1={left} x2={left + plotWidth} y1={top + plot} y2={top + plot} />
        {rounds.length ? (
          <>
            <text className="axis" x={left} y={height - 4}>#{rounds[0].index}</text>
            {rounds.length > 1 ? (
              <text className="axis" x={left + plotWidth} y={height - 4} textAnchor="end">#{rounds.at(-1)!.index}</text>
            ) : null}
          </>
        ) : null}
      </svg>
      {hover && hoveredRound && hover.anchor.isConnected ? (
        <FloatingTip anchor={hover.anchor} preferred="top" className="chart-tip glass">
          <div className="tip-title">Round {hoveredRound.index} · {duration(hoveredRound.duration)}{hoveredRound.ended_at === null ? ' so far' : ''}</div>
          {series.map((item) => {
            const raw = item.value(hoveredRound)
            const share = hoveredTotal > 0 ? raw / hoveredTotal : 0
            return (
              <div className="tip-row" key={item.key}>
                <span className={`swatch s-${item.key}`} />
                <span>{item.label}</span>
                <b>
                  {normalized ? (
                    <>{percent(share)} <span className="tip-raw">({format(raw)})</span></>
                  ) : (
                    format(raw)
                  )}
                </b>
              </div>
            )
          })}
          {hoveredRound.ttft !== null ? <div className="tip-row"><span>TTFT</span><b>{latency(hoveredRound.ttft)}</b></div> : null}
          {hoveredRound.tps !== null ? <div className="tip-row"><span>Speed</span><b>{tokenRate(hoveredRound.tps)}</b></div> : null}
          {hoveredRound.prompt ? <div className="tip-prompt clamp">{hoveredRound.prompt}</div> : null}
        </FloatingTip>
      ) : null}
    </div>
  )
}

function roundedTop(x: number, y: number, w: number, h: number, r: number) {
  if (h <= 0) return ''
  if (r <= 0) return `M${x},${y}h${w}v${h}h${-w}Z`
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`
}

// Memoized: the inspector re-renders on every streamed update, and the round
// table and charts must not re-render with it.
export const StatsPanel = memo(function StatsPanel({
  rounds: finished,
  activeRound,
  active,
  context,
  operationSince,
  onJump,
}: {
  rounds: RoundStats[]
  /** The running round's live statistics, shown alongside finished rounds. */
  activeRound: RoundStats | null
  active: boolean
  context: ContextSnapshot | null
  operationSince: number | null
  onJump: (round: RoundStats) => void
}) {
  const rounds = useMemo(() => withActiveRound(finished, activeRound), [finished, activeRound])
  const sum = useMemo(() => totals(rounds), [rounds])
  const done = useMemo(() => totals(finished), [finished])
  const recent = rounds.slice(-CHART_ROUNDS)
  const now = useNow(active)
  const fraction = contextFraction(context)
  const hit = sum.input > 0 ? sum.cached / sum.input : 0
  const avg = done.rounds ? done.duration / done.rounds : 0
  const contextSplit = context ? outputSplit(context.output_tokens, context.reasoning_tokens ?? 0) : null
  const [tokenMode, setTokenModeState] = useState<TokenChartMode>(() =>
    store.get(TOKEN_MODE_KEY) === 'share' ? 'share' : 'total',
  )
  const [hiddenTokens, setHiddenTokens] = useState<string[]>([])
  const setTokenMode = (mode: TokenChartMode) => {
    setTokenModeState(mode)
    store.set(TOKEN_MODE_KEY, mode === 'share' ? 'share' : null)
  }
  const toggleTokenSeries = (key: string) => {
    setHiddenTokens((prev) => {
      if (prev.includes(key)) return prev.filter((item) => item !== key)
      // Clicking the last remaining visible series restores all instead of blanking the chart.
      if (prev.length + 1 >= TOKEN_SERIES.length) return []
      return [...prev, key]
    })
  }
  const visibleTokenSeries = useMemo(
    () => TOKEN_SERIES.filter((item) => !hiddenTokens.includes(item.key)),
    [hiddenTokens],
  )

  return (
    <div className="stats">
      <div className="tiles">
        <div className="tile">
          <span className="tile-label"><ChartColumn size={13} />Rounds</span>
          <span className="tile-value">{sum.rounds}</span>
          <span className="tile-sub">{active && operationSince ? `running ${duration(now / 1000 - operationSince)}` : `avg ${duration(avg)}`}</span>
        </div>
        <div className="tile">
          <span className="tile-label"><Timer size={13} />Agent time</span>
          <span className="tile-value">{duration(sum.duration)}</span>
          <span className="tile-sub">{sum.edits} edits</span>
        </div>
        <div className="tile">
          <span className="tile-label"><Cpu size={13} />Model time</span>
          <span className="tile-value">{duration(sum.modelTime)}</span>
          <span className="tile-sub">{sum.duration > 0 ? `${percent(Math.min(1, sum.modelTime / sum.duration))} of agent time` : '—'}</span>
        </div>
        <div className="tile">
          <span className="tile-label"><Wrench size={13} />Tool time</span>
          <span className="tile-value">{duration(sum.toolTime)}</span>
          <span className="tile-sub">
            {sum.tools} calls{sum.failures ? <> · <CircleX size={11} className="fail" /> {sum.failures} failed</> : null}
          </span>
        </div>
        <div className="tile">
          <span className="tile-label"><Coins size={13} />Tokens</span>
          <span className="tile-value">{compactNumber(sum.input + sum.output)}</span>
          <span className="tile-sub">↑{compactNumber(sum.input)} ↓{compactNumber(sum.output)} · {percent(hit)} cached</span>
          {sum.reasoning > 0 ? (
            <span className="tile-sub token-split">
              <span><i className="swatch s-thinking" />{compactNumber(sum.reasoning)} thinking</span>
              <span><i className="swatch s-output" />{compactNumber(sum.response)} response</span>
            </span>
          ) : null}
        </div>
        <div className="tile">
          <span className="tile-label"><Gauge size={13} />Speed</span>
          <span className="tile-value">{sum.tps !== null ? tokenRate(sum.tps) : '—'}</span>
          <span className="tile-sub">{sum.ttft !== null ? `TTFT ${latency(sum.ttft)} avg` : 'TTFT —'}</span>
        </div>
      </div>

      {context ? (
        <div className="context-card">
          <ContextRing fraction={fraction} size={34} />
          <div>
            <div className="tile-label">Context window</div>
            <div className="context-line">
              <b>{compactNumber(context.context_tokens)}</b>
              {context.context_limit ? <span className="muted"> / {compactNumber(context.context_limit)} · {percent(fraction ?? 0)}</span> : null}
            </div>
            <div className="tile-sub">Session ↑{compactNumber(context.input_tokens)} ↓{compactNumber(context.output_tokens)}</div>
            {contextSplit && contextSplit.thinking > 0 ? (
              <div className="tile-sub token-split">
                <span><i className="swatch s-thinking" />{compactNumber(contextSplit.thinking)} thinking</span>
                <span><i className="swatch s-output" />{compactNumber(contextSplit.response)} response</span>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}

      {rounds.length === 0 ? (
        <Empty icon={ChartColumn}>Statistics appear after the first round.</Empty>
      ) : (
        <>
          <section className="chart-card">
            <header>
              <div className="chart-head">
                <span>Tokens per round</span>
                <div className="chart-mode" role="group" aria-label="Token chart scale">
                  <button
                    type="button"
                    className={tokenMode === 'total' ? 'on' : ''}
                    aria-pressed={tokenMode === 'total'}
                    onClick={() => setTokenMode('total')}
                  >
                    Total
                  </button>
                  <button
                    type="button"
                    className={tokenMode === 'share' ? 'on' : ''}
                    aria-pressed={tokenMode === 'share'}
                    onClick={() => setTokenMode('share')}
                  >
                    %
                  </button>
                </div>
              </div>
              <div className="legend">
                {TOKEN_SERIES.map((item) => {
                  const shown = !hiddenTokens.includes(item.key)
                  return (
                    <button
                      type="button"
                      key={item.key}
                      className={`legend-item ${shown ? '' : 'off'}`}
                      aria-pressed={shown}
                      title={shown ? `Hide ${item.label}` : `Show ${item.label}`}
                      onClick={() => toggleTokenSeries(item.key)}
                    >
                      <i className={`swatch s-${item.key}`} />
                      {item.label}
                    </button>
                  )
                })}
              </div>
            </header>
            <BarChart
              rounds={recent}
              series={visibleTokenSeries}
              format={compactNumber}
              normalized={tokenMode === 'share'}
              onSelect={onJump}
              label="Tokens per round"
            />
          </section>
          <section className="chart-card">
            <header>
              <span>Time per round</span>
              <span className="legend">
                {TIME_SERIES.map((item) => (
                  <span key={item.key}><i className={`swatch s-${item.key}`} />{item.label}</span>
                ))}
              </span>
            </header>
            <BarChart
              rounds={recent}
              series={TIME_SERIES}
              format={duration}
              axisFormat={(value) => duration(value).replace(/\.\d+s$/, 's')}
              onSelect={onJump}
              label="Time per round"
            />
          </section>
          <section className="round-table" aria-label="Rounds">
            <div className="rt-head">
              <span>#</span><span>Prompt</span><span>Time</span><span>Tokens</span><span>tok/s</span><span>Tools</span>
            </div>
            {[...rounds].reverse().map((round) => {
              const split = outputSplit(round.output_tokens, round.reasoning_tokens)
              const tokenDetail = split.thinking > 0
                ? `Input ${compactNumber(round.input_tokens)} (${compactNumber(round.cached_tokens)} cached) · Thinking ${compactNumber(split.thinking)} · Response ${compactNumber(split.response)}`
                : `Input ${compactNumber(round.input_tokens)} (${compactNumber(round.cached_tokens)} cached) · Output ${compactNumber(round.output_tokens)}`
              return (
                <button type="button" className={`rt-row ${round.cancelled ? 'cancelled' : ''} ${round.ended_at === null ? 'live' : ''}`} key={round.id} onClick={() => onJump(round)}>
                  <span className="muted">{round.index}</span>
                  <span className="clamp">{round.prompt || <em className="muted">{round.kind === 'notification' ? 'notification' : 'continued'}</em>}</span>
                  <span>{duration(round.duration)}</span>
                  <span title={tokenDetail}>{compactNumber(round.input_tokens + round.output_tokens)}</span>
                  <span>{round.tps !== null ? Math.round(round.tps) : '—'}</span>
                  <span>{round.tool_calls}{round.tool_failures ? <em className="fail">·{round.tool_failures}</em> : null}</span>
                </button>
              )
            })}
          </section>
        </>
      )}
    </div>
  )
})
