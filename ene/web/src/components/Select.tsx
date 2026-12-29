import { Check, ChevronDown } from 'lucide-react'
import { type KeyboardEvent, type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

export type SelectOption = { value: string; label?: string; icon?: ReactNode }

const MARGIN = 8
const GAP = 4
const MAX_HEIGHT = 320

type Place = { left: number; top?: number; bottom?: number; maxHeight: number; side: 'top' | 'bottom' }

const text = (option: SelectOption | undefined) => (option ? option.label ?? option.value : '')

/**
 * A themed single-choice select: a button that opens a listbox in a portal.
 * The list opens below the button, or above it when there is more room there
 * (a control at the bottom of the screen). Focus stays on the button: arrows,
 * Home/End, and typed letters move, Enter or Space picks, Escape or Tab closes.
 * *children* replaces the button's content (the selected label by default).
 */
export function Select({
  value,
  options,
  onChange,
  label,
  disabled,
  className = '',
  tip,
  caret = true,
  onOpen,
  children,
}: {
  value: string
  options: SelectOption[]
  onChange: (value: string) => void
  label: string
  disabled?: boolean
  className?: string
  tip?: string
  caret?: boolean
  onOpen?: () => void
  children?: ReactNode
}) {
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const [width, setWidth] = useState(0)
  const [place, setPlace] = useState<Place | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  const id = useId()
  const selected = options.findIndex((option) => option.value === value)

  const show = () => {
    if (disabled || !options.length) return
    setActive(Math.max(0, selected))
    setWidth(trigger.current?.offsetWidth ?? 0)
    setOpen(true)
    onOpen?.()
  }
  const pick = (index: number) => {
    setOpen(false)
    const option = options[index]
    if (option && option.value !== value) onChange(option.value)
  }

  useEffect(() => {
    if (disabled) setOpen(false)
  }, [disabled])

  // Place the list where it fits best, keeping it inside the viewport.
  useLayoutEffect(() => {
    if (!open) {
      setPlace(null)
      return
    }
    const element = menu.current
    const anchor = trigger.current
    if (!element || !anchor) return
    const rect = anchor.getBoundingClientRect()
    const height = element.scrollHeight + element.offsetHeight - element.clientHeight
    const below = window.innerHeight - rect.bottom - GAP - MARGIN
    const above = rect.top - GAP - MARGIN
    const side = height <= below || below >= above ? 'bottom' : 'top'
    const maxHeight = Math.min(MAX_HEIGHT, side === 'bottom' ? below : above)
    const menuWidth = element.offsetWidth
    let left = rect.left
    if (left + menuWidth > window.innerWidth - MARGIN) left = rect.right - menuWidth
    left = Math.max(MARGIN, Math.min(left, window.innerWidth - MARGIN - menuWidth))
    setPlace(side === 'bottom'
      ? { left, top: rect.bottom + GAP, maxHeight, side }
      : { left, bottom: window.innerHeight - rect.top + GAP, maxHeight, side })
  }, [open, options.length])

  useEffect(() => {
    if (open && place) menu.current?.querySelector('.active')?.scrollIntoView({ block: 'nearest' })
  }, [open, place, active])

  useEffect(() => {
    if (!open) return
    const outside = (event: Event) => {
      const target = event.target as Node
      if (!menu.current?.contains(target) && !trigger.current?.contains(target)) setOpen(false)
    }
    const scroll = (event: Event) => {
      if (!menu.current?.contains(event.target as Node)) setOpen(false)
    }
    const dismiss = () => setOpen(false)
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('scroll', scroll, true)
    window.addEventListener('resize', dismiss)
    window.addEventListener('blur', dismiss)
    return () => {
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('scroll', scroll, true)
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('blur', dismiss)
    }
  }, [open])

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (!open) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Enter' || event.key === ' ') {
        event.preventDefault()
        show()
      }
      return
    }
    const last = options.length - 1
    let next: number | null = null
    if (event.key === 'ArrowDown') next = Math.min(last, active + 1)
    else if (event.key === 'ArrowUp') next = Math.max(0, active - 1)
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = last
    else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      pick(active)
      return
    } else if (event.key === 'Escape') {
      // Handled here so an enclosing dialog stays open.
      event.preventDefault()
      event.stopPropagation()
      setOpen(false)
      return
    } else if (event.key === 'Tab') {
      setOpen(false)
      return
    } else if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      // Type-ahead: the next option starting with the typed letter.
      const key = event.key.toLowerCase()
      const order = options.map((_, index) => (active + 1 + index) % options.length)
      const found = order.find((index) => text(options[index]).toLowerCase().startsWith(key))
      if (found !== undefined) next = found
    }
    if (next !== null) {
      event.preventDefault()
      setActive(next)
    }
  }

  return (
    <>
      <button
        type="button"
        ref={trigger}
        role="combobox"
        aria-label={label}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? `${id}list` : undefined}
        aria-activedescendant={open ? `${id}${active}` : undefined}
        className={`select ${className}`}
        data-tip={open ? undefined : tip}
        disabled={disabled}
        onClick={() => (open ? setOpen(false) : show())}
        onKeyDown={onKeyDown}
        onBlur={() => setOpen(false)}
      >
        {children ?? (
          <>
            {selected >= 0 ? options[selected].icon : null}
            <span className="clamp">{selected >= 0 ? text(options[selected]) : value}</span>
          </>
        )}
        {caret ? <ChevronDown size={13} className="select-caret" aria-hidden /> : null}
      </button>
      {open
        ? createPortal(
          <div
            className="select-menu"
            role="listbox"
            id={`${id}list`}
            aria-label={label}
            ref={menu}
            data-side={place?.side}
            style={place
              ? { left: place.left, top: place.top, bottom: place.bottom, maxHeight: place.maxHeight, minWidth: width }
              : { left: 0, top: 0, minWidth: width, visibility: 'hidden' }}
            // Keep focus (and the keys) on the button.
            onMouseDown={(event) => event.preventDefault()}
          >
            {options.map((option, index) => (
              <div
                role="option"
                id={`${id}${index}`}
                key={option.value}
                aria-selected={index === selected}
                className={index === active ? 'active' : undefined}
                onMouseMove={() => setActive(index)}
                onClick={() => pick(index)}
              >
                {option.icon}
                <span className="clamp">{text(option)}</span>
                {index === selected ? <Check size={14} className="select-check" aria-hidden /> : null}
              </div>
            ))}
          </div>,
          document.body,
        )
        : null}
    </>
  )
}
