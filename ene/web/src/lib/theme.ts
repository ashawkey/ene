import { store } from './storage'

export type ThemeChoice = 'system' | 'light' | 'dark'
const KEY = 'ene.theme'

/** Visual styles, independent of light/dark; the first is the default. */
export const STYLES = ['flat', 'glass'] as const
export type StyleChoice = (typeof STYLES)[number]
const STYLE_KEY = 'ene.style'

export function loadTheme(): ThemeChoice {
  const value = store.get(KEY)
  return value === 'light' || value === 'dark' ? value : 'system'
}

export function loadStyle(): StyleChoice {
  const value = store.get(STYLE_KEY)
  return STYLES.find((style) => style === value) ?? STYLES[0]
}

/**
 * Save both choices and reflect them on `<html>`: `data-style` activates
 * non-base CSS themes (such as `flat`), `data-theme` an explicit light/dark choice.
 */
export function applyAppearance(theme: ThemeChoice, style: StyleChoice) {
  store.set(KEY, theme === 'system' ? null : theme)
  store.set(STYLE_KEY, style === STYLES[0] ? null : style)
  const root = document.documentElement
  if (style === 'glass') root.removeAttribute('data-style')
  else root.setAttribute('data-style', style)
  if (theme === 'system') root.removeAttribute('data-theme')
  else root.setAttribute('data-theme', theme)
}

export const nextTheme = (choice: ThemeChoice): ThemeChoice =>
  choice === 'system' ? 'light' : choice === 'light' ? 'dark' : 'system'

export const nextStyle = (choice: StyleChoice): StyleChoice => STYLES[(STYLES.indexOf(choice) + 1) % STYLES.length]
