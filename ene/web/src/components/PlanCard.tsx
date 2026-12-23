import { ChevronDown, ChevronUp, Circle, CircleCheck, ListChecks, LoaderCircle } from 'lucide-react'
import { type CSSProperties, useState } from 'react'

import type { PlanStep } from '../lib/protocol'
import { store } from '../lib/storage'

const EXPANDED = 'ene.plan.expanded'

/** Progress of a plan: completed steps, total, and the step being worked on. */
export function planProgress(plan: PlanStep[]) {
  const completed = plan.filter((item) => item.status === 'completed').length
  const current =
    plan.find((item) => item.status === 'in_progress') ?? plan.find((item) => item.status === 'pending') ?? null
  return { completed, total: plan.length, current }
}

const ICONS = {
  completed: <CircleCheck size={14} className="ok" aria-label="Completed" />,
  in_progress: <LoaderCircle size={14} className="plan-active" aria-label="In progress" />,
  pending: <Circle size={14} className="muted" aria-label="Pending" />,
}

/**
 * The agent's live task plan above the composer. It disappears once every
 * step is done; the timeline keeps each update as a tool call. *collapsed*
 * folds it while a question needs the room, without changing the saved choice.
 */
export function PlanCard({ plan, collapsed = false }: { plan: PlanStep[]; collapsed?: boolean }) {
  const [saved, setExpanded] = useState(() => store.get(EXPANDED) !== '0')
  const expanded = saved && !collapsed
  const { completed, total, current } = planProgress(plan)
  if (total === 0 || completed === total) return null

  const toggle = () => {
    if (collapsed) return
    setExpanded((value) => {
      store.set(EXPANDED, value ? '0' : '1')
      return !value
    })
  }

  return (
    <section className="plan-card glass-soft" aria-label="Task plan">
      <button type="button" className="plan-head" aria-expanded={expanded} disabled={collapsed} onClick={toggle}>
        <ListChecks size={15} className="plan-icon" />
        <span className="plan-count">{completed}/{total}</span>
        <span className="plan-meter" aria-hidden="true" style={{ '--plan-steps': total } as CSSProperties}>
          <span style={{ width: `${(completed / total) * 100}%` }} />
        </span>
        <span className="plan-current clamp">{current?.step}</span>
        {expanded ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
      </button>
      {expanded ? (
        <ol className="plan-steps">
          {plan.map((item, index) => (
            <li key={`${index}-${item.step}`} className={`plan-step ${item.status}`}>
              {ICONS[item.status]}
              <span>{item.step}</span>
            </li>
          ))}
        </ol>
      ) : null}
    </section>
  )
}
