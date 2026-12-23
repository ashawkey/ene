import { store } from './storage'

export type ThemeChoice = 'system' | 'light' | 'dark'
const KEY = 'ene.theme'

/** Visual styles, independent of light/dark; the first is the default. */
export const STYLES = ['glass', 'flat'] as const
export type StyleChoice = (typeof STYLES)[number]
const STYLE_KEY = 'ene.style'

/** Styles that follow the light/dark choice; the others are light only. */
export const hasDarkMode = (style: StyleChoice) => style === 'glass'

export function loadTheme(): ThemeChoice {
  const value = store.get(KEY)
  return value === 'light' || value === 'dark' ? value : 'system'
}

export function loadStyle(): StyleChoice {
  const value = store.get(STYLE_KEY)
  return STYLES.find((style) => style === value) ?? STYLES[0]
}

/**
 * Save both choices and reflect them on `<html>`: `data-style` names a
 * non-default style, `data-theme` an explicit light/dark choice. Light-only
 * styles pin `data-theme="light"` so dark rules never apply to them.
 */
export function applyAppearance(theme: ThemeChoice, style: StyleChoice) {
  store.set(KEY, theme === 'system' ? null : theme)
  store.set(STYLE_KEY, style === STYLES[0] ? null : style)
  const root = document.documentElement
  if (style === STYLES[0]) root.removeAttribute('data-style')
  else root.setAttribute('data-style', style)
  const effective = hasDarkMode(style) ? theme : 'light'
  if (effective === 'system') root.removeAttribute('data-theme')
  else root.setAttribute('data-theme', effective)
}

export const nextTheme = (choice: ThemeChoice): ThemeChoice =>
  choice === 'system' ? 'light' : choice === 'light' ? 'dark' : 'system'

export const nextStyle = (choice: StyleChoice): StyleChoice => STYLES[(STYLES.indexOf(choice) + 1) % STYLES.length]
