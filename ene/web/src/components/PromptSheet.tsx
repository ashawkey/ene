import { Check, CircleHelp, CornerDownLeft, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import { encodeChoiceAnswer, type Prompt } from '../lib/protocol'
import { inTerminal } from '../lib/terminalSocket'
import { Markdown } from './Markdown'
import { IconButton, modalOpen } from './ui'
import { NO_AUTOFILL } from '../lib/noAutofill'

const isField = (target: HTMLElement | null) =>
  target !== null && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' ||
    target.isContentEditable)

/** Number keys are ignored this long after an agent question opens, so typing cannot answer it. */
export const CHOICE_KEY_GRACE_MS = 500

/**
 * An agent question. Answers are idempotent per prompt id on the worker.
 *
 * Keys go to it only while its session is *active*, no dialog is open, and
 * focus is in the composer, the sheet, or outside any text field: other
 * fields (find bar, filters, session search) keep their own Escape and digits.
 * Agent questions (`choice`) open unprompted, so their number keys never come
 * from a text field and wait out a short grace period.
 */
export function PromptSheet({
  prompt,
  active,
  connected,
  onAnswer,
  onCancel,
}: {
  prompt: Prompt
  active: boolean
  connected: boolean
  /** False when the answer was not sent; the sheet then stays answerable. */
  onAnswer: (answer: string) => boolean | void
  onCancel: () => void
}) {
  const [text, setText] = useState(prompt.default)
  const [sent, setSent] = useState(false)
  const [picked, setPicked] = useState<string[]>([])
  const input = useRef<HTMLTextAreaElement>(null)
  const openedAt = useRef(Date.now())
  const choice = prompt.kind === 'choice'
  const options = choice ? prompt.options ?? [] : prompt.choices.map((label) => ({ label, description: undefined }))
  const multiple = choice && prompt.multiple === true
  const allowOther = choice && prompt.allow_other === true

  useEffect(() => {
    setText(prompt.default)
    setSent(false)
    setPicked([])
    openedAt.current = Date.now()
    if (!choice) input.current?.focus()
  }, [prompt.id, prompt.default, choice])

  // Still open after a reconnect means the answer never arrived; allow
  // another (answers are idempotent per prompt id).
  useEffect(() => {
    if (connected) setSent(false)
  }, [connected])

  const answer = (value: string) => {
    if (sent || !connected) return
    if (onAnswer(value) !== false) setSent(true)
  }

  /** Single choice answers at once; multiple choice toggles until submitted. */
  const pick = (label: string) => {
    if (!choice) {
      answer(label)
    } else if (!multiple) {
      answer(encodeChoiceAnswer([label], null))
    } else {
      setPicked((current) => current.includes(label) ? current.filter((item) => item !== label) : [...current, label])
    }
  }

  const other = text.trim()
  const canSubmitChoice = picked.length > 0 || (allowOther && other.length > 0)
  const submitChoice = () => {
    if (!canSubmitChoice) return
    // A single-choice typed answer replaces the options; multiple choice adds to them.
    answer(encodeChoiceAnswer(multiple ? picked : [], allowOther && other ? other : null))
  }

  useEffect(() => {
    if (!active) return
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null
      // An open select (model, effort) keeps its own keys.
      if (event.isComposing || event.keyCode === 229 || inTerminal(target) || modalOpen() || target?.getAttribute('aria-expanded') === 'true') return
      // The composer dismisses its own picker (including loading/empty notes) first.
      if (event.key === 'Escape' && target?.closest('.composer')?.querySelector('.suggestions')) return
      const field = isField(target)
      if (field && !target!.closest('.composer, .prompt-sheet')) return
      if (event.key === 'Escape') {
        // Captured first so the composer does not also stop the round.
        event.preventDefault()
        event.stopPropagation()
        onCancel()
        return
      }
      if (prompt.kind === 'text' || event.metaKey || event.ctrlKey || event.altKey) return
      // Digits stay typed text in the answer field, and in the composer once it holds text.
      if (field && (target!.closest('.prompt-sheet') || (target as HTMLTextAreaElement).value)) return
      if (choice && (field || Date.now() - openedAt.current < CHOICE_KEY_GRACE_MS)) return
      const number = Number(event.key)
      if (Number.isInteger(number) && number >= 1 && number <= options.length) {
        event.preventDefault()
        event.stopPropagation()
        pick(options[number - 1].label)
      }
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  })

  return (
    <div className="prompt-sheet glass" role="dialog" aria-label="Agent question">
      <div className="prompt-head">
        <CircleHelp size={16} />
        <span className="grow">{choice ? 'The agent asks' : 'Input needed'}</span>
        <IconButton icon={X} label="Dismiss (Esc)" size="sm" onClick={onCancel} disabled={!connected} />
      </div>
      <div className="prompt-body" key={prompt.id}>
        <div className="prompt-message"><Markdown text={prompt.message} /></div>
        {prompt.kind !== 'text' ? (
          <div className="prompt-choices" role={multiple ? 'group' : undefined}>
            {options.map((option, index) => {
              const selected = picked.includes(option.label)
              return (
                <button
                  type="button"
                  key={`${index}-${option.label}`}
                  className={`choice ${option.label === prompt.default || (choice && !multiple && index === 0) ? 'default' : ''} ${selected ? 'picked' : ''}`}
                  aria-pressed={multiple ? selected : undefined}
                  disabled={sent || !connected}
                  onClick={() => pick(option.label)}
                >
                  <span className="choice-key">{multiple && selected ? <Check size={12} /> : index + 1}</span>
                  <span className="choice-text">
                    <span>{option.label}</span>
                    {option.description ? <span className="choice-desc">{option.description}</span> : null}
                  </span>
                </button>
              )
            })}
          </div>
        ) : null}
        {prompt.kind === 'text' || allowOther || multiple ? (
          <form
            className="prompt-text"
            onSubmit={(event) => {
              event.preventDefault()
              if (choice) submitChoice()
              else answer(text)
            }}
          >
            {prompt.kind === 'text' || allowOther ? (
              <textarea
                {...NO_AUTOFILL}
                ref={input}
                value={text}
                rows={choice ? 1 : 2}
                placeholder={choice ? (multiple ? 'Add another answer (optional)' : 'Or type a different answer') : undefined}
                aria-label={choice ? 'Other answer' : 'Answer'}
                onChange={(event) => setText(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    if (choice) submitChoice()
                    else answer(text)
                  }
                }}
              />
            ) : <span className="grow muted small">{picked.length} selected</span>}
            <IconButton
              icon={CornerDownLeft}
              label={multiple ? 'Submit selection' : 'Answer'}
              tone="accent"
              type="submit"
              disabled={sent || !connected || (choice && !canSubmitChoice)}
            />
          </form>
        ) : null}
      </div>
    </div>
  )
}
