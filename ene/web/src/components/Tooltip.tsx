import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

export type TipSide = 'top' | 'bottom' | 'left' | 'right'

export type TipRect = { left: number; top: number; right: number; bottom: number; width: number; height: number }

export type TipPlacement = { left: number; top: number; side: TipSide }

const GAP = 6
const MARGIN = 8
const SHOW_DELAY = 350

/**
 * Compute viewport coordinates for a fixed tooltip anchored to *anchor*,
 * preferring *preferred*, flipping to the opposite side when there is not
 * enough room, and clamping inside the viewport with *margin* padding.
 */
export function placeTip(
  anchor: TipRect,
  tip: { width: number; height: number },
  viewport: { width: number; height: number },
  preferred: TipSide = 'bottom',
  gap = GAP,
  margin = MARGIN,
): TipPlacement {
  const clampX = (x: number) => Math.max(margin, Math.min(x, Math.max(margin, viewport.width - margin - tip.width)))
  const clampY = (y: number) => Math.max(margin, Math.min(y, Math.max(margin, viewport.height - margin - tip.height)))
  const centerX = anchor.left + anchor.width / 2 - tip.width / 2
  const centerY = anchor.top + anchor.height / 2 - tip.height / 2

  if (preferred === 'right' || preferred === 'left') {
    const rightSpace = viewport.width - anchor.right - gap - margin
    const leftSpace = anchor.left - gap - margin
    const fitsRight = tip.width <= rightSpace
    const fitsLeft = tip.width <= leftSpace
    let side: TipSide | null = preferred
    if (preferred === 'right' && !fitsRight) side = fitsLeft ? 'left' : null
    else if (preferred === 'left' && !fitsLeft) side = fitsRight ? 'right' : null

    if (side === 'right') return { left: Math.round(anchor.right + gap), top: Math.round(clampY(centerY)), side }
    if (side === 'left') return { left: Math.round(anchor.left - gap - tip.width), top: Math.round(clampY(centerY)), side }
    // Neither horizontal side fits: fall back to vertical placement.
    preferred = 'bottom'
  }

  const belowSpace = viewport.height - anchor.bottom - gap - margin
  const aboveSpace = anchor.top - gap - margin
  let side: 'top' | 'bottom' = preferred
  if (preferred === 'bottom' && tip.height > belowSpace && aboveSpace > belowSpace) side = 'top'
  else if (preferred === 'top' && tip.height > aboveSpace && belowSpace > aboveSpace) side = 'bottom'

  const rawTop = side === 'bottom' ? anchor.bottom + gap : anchor.top - gap - tip.height
  return {
    left: Math.round(clampX(centerX)),
    top: Math.round(clampY(rawTop)),
    side,
  }
}

function readAnchorRect(anchor: Element | TipRect): TipRect | null {
  if (anchor instanceof Element) {
    if (!anchor.isConnected) return null
    const rect = anchor.getBoundingClientRect()
    return { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height }
  }
  return anchor
}

/**
 * Top-layer floating hover surface rendered in a document.body portal so no
 * ancestor stacking context or overflow clip can obscure it.
 */
export function FloatingTip({
  anchor,
  preferred = 'bottom',
  gap = GAP,
  className = '',
  role = 'tooltip',
  children,
}: {
  anchor: Element | TipRect
  preferred?: TipSide
  gap?: number
  className?: string
  role?: string
  children: ReactNode
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [place, setPlace] = useState<TipPlacement | null>(null)

  useLayoutEffect(() => {
    const element = ref.current
    if (!element) return
    const rect = readAnchorRect(anchor)
    if (!rect) {
      setPlace(null)
      return
    }
    // Reset coordinates before measuring so a previous position near the right
    // viewport edge cannot squeeze shrink-to-fit width during re-measurement.
    element.style.left = '0px'
    element.style.top = '0px'
    const { width, height } = element.getBoundingClientRect()
    const next = placeTip(rect, { width, height }, { width: window.innerWidth, height: window.innerHeight }, preferred, gap)
    element.style.left = `${next.left}px`
    element.style.top = `${next.top}px`
    setPlace(next)
  }, [anchor, preferred, gap, children])

  return createPortal(
    <div
      ref={ref}
      role={role}
      className={`floating-tip ${className}`}
      data-side={place?.side}
      style={place ? { left: place.left, top: place.top } : { left: 0, top: 0, visibility: 'hidden' }}
    >
      {children}
    </div>,
    document.body,
  )
}

const VALID_SIDES = new Set<TipSide>(['top', 'bottom', 'left', 'right'])

function preferredSideFor(target: Element): TipSide {
  const explicit = target.getAttribute('data-tip-side') as TipSide | null
  if (explicit && VALID_SIDES.has(explicit)) return explicit
  if (target.closest('.sidebar.rail')) return 'right'
  if (target.closest('.composer-bar, .dock, .sidebar-foot, .timeline')) return 'top'
  return 'bottom'
}

function findTipTarget(node: EventTarget | null): HTMLElement | null {
  if (!(node instanceof Element)) return null
  const found = node.closest<HTMLElement>('[data-tip]')
  if (!found) return null
  const text = found.getAttribute('data-tip')
  return text ? found : null
}

function canHover() {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return true
  return !window.matchMedia('(hover: none)').matches
}

type ActiveTip = { anchor: HTMLElement; text: string; side: TipSide; visible: boolean }

/**
 * Global portal host for all `[data-tip]` tooltips. Mount once near the app root.
 * Keeps every tooltip in the topmost viewport layer, automatically flipping and
 * clamping to the viewport so panels and scroll containers never clip them.
 */
export function TooltipLayer() {
  const [tip, setTip] = useState<ActiveTip | null>(null)
  const anchorRef = useRef<HTMLElement | null>(null)
  const timerRef = useRef<number | null>(null)
  const touchAtRef = useRef(0)

  useEffect(() => {
    const clearTimer = () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current)
        timerRef.current = null
      }
    }

    const hide = () => {
      clearTimer()
      anchorRef.current = null
      setTip(null)
    }

    const showFor = (target: HTMLElement) => {
      const text = target.getAttribute('data-tip')
      if (!text) {
        hide()
        return
      }
      if (anchorRef.current === target) {
        setTip((current) => (current && current.text === text ? current : current ? { ...current, text } : null))
        return
      }
      clearTimer()
      anchorRef.current = target
      const side = preferredSideFor(target)
      setTip({ anchor: target, text, side, visible: false })
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null
        if (anchorRef.current !== target || !target.isConnected) return
        const latest = target.getAttribute('data-tip')
        if (!latest) {
          hide()
          return
        }
        setTip({ anchor: target, text: latest, side: preferredSideFor(target), visible: true })
      }, SHOW_DELAY)
    }

    const onPointerDown = (event: PointerEvent) => {
      if (event.pointerType === 'touch') touchAtRef.current = Date.now()
      hide()
    }

    const onTouchStart = () => {
      touchAtRef.current = Date.now()
      hide()
    }

    const onMouseOver = (event: MouseEvent) => {
      // Ignore active drags (buttons held) and synthetic mouse events after touch.
      if (event.buttons !== 0 || Date.now() - touchAtRef.current < 500 || !canHover()) return
      const target = findTipTarget(event.target)
      if (target) showFor(target)
      else if (anchorRef.current) hide()
    }

    const onMouseOut = (event: MouseEvent) => {
      const current = anchorRef.current
      if (!current) return
      const next = findTipTarget(event.relatedTarget)
      if (next === current) return
      if (next && event.buttons === 0) showFor(next)
      else hide()
    }

    const onMouseDown = () => hide()
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') hide()
    }

    document.addEventListener('mouseover', onMouseOver, true)
    document.addEventListener('mouseout', onMouseOut, true)
    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('mousedown', onMouseDown, true)
    document.addEventListener('touchstart', onTouchStart, { capture: true, passive: true })
    document.addEventListener('scroll', hide, true)
    window.addEventListener('resize', hide)
    window.addEventListener('blur', hide)
    window.addEventListener('keydown', onKeyDown)

    return () => {
      clearTimer()
      document.removeEventListener('mouseover', onMouseOver, true)
      document.removeEventListener('mouseout', onMouseOut, true)
      document.removeEventListener('pointerdown', onPointerDown, true)
      document.removeEventListener('mousedown', onMouseDown, true)
      document.removeEventListener('touchstart', onTouchStart, true)
      document.removeEventListener('scroll', hide, true)
      window.removeEventListener('resize', hide)
      window.removeEventListener('blur', hide)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [])

  // Keep the active tip synchronized if its attribute changes or any ancestor unmounts it.
  const activeAnchor = tip?.anchor ?? null
  useEffect(() => {
    if (!activeAnchor) return
    const sync = () => {
      if (!activeAnchor.isConnected) {
        if (timerRef.current !== null) {
          window.clearTimeout(timerRef.current)
          timerRef.current = null
        }
        anchorRef.current = null
        setTip(null)
        return
      }
      const next = activeAnchor.getAttribute('data-tip')
      if (!next) {
        if (timerRef.current !== null) {
          window.clearTimeout(timerRef.current)
          timerRef.current = null
        }
        anchorRef.current = null
        setTip(null)
        return
      }
      const nextSide = preferredSideFor(activeAnchor)
      setTip((current) => (current && current.anchor === activeAnchor
        ? (current.text === next && current.side === nextSide ? current : { ...current, text: next, side: nextSide })
        : current))
    }
    const attrObserver = new MutationObserver(sync)
    attrObserver.observe(activeAnchor, { attributes: true, attributeFilter: ['data-tip', 'data-tip-side'] })
    const treeObserver = new MutationObserver(() => {
      if (!activeAnchor.isConnected) sync()
    })
    treeObserver.observe(document.body, { childList: true, subtree: true })
    return () => {
      attrObserver.disconnect()
      treeObserver.disconnect()
    }
  }, [activeAnchor])

  if (!tip || !tip.visible || !tip.anchor.isConnected) return null

  return (
    <FloatingTip
      anchor={tip.anchor}
      preferred={tip.side}
      gap={tip.side === 'right' || tip.side === 'left' ? 10 : GAP}
      className="tip-bubble"
    >
      {tip.text}
    </FloatingTip>
  )
}
