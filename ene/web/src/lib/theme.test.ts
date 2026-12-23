import { afterEach, describe, expect, it } from 'vitest'

import { applyAppearance, loadStyle, loadTheme, nextStyle } from './theme'

const root = document.documentElement

afterEach(() => {
  window.localStorage.clear()
  root.removeAttribute('data-theme')
  root.removeAttribute('data-style')
})

describe('appearance', () => {
  it('defaults to the glass style following the system theme', () => {
    expect(loadStyle()).toBe('glass')
    expect(loadTheme()).toBe('system')
    applyAppearance('system', 'glass')
    expect(root.hasAttribute('data-style')).toBe(false)
    expect(root.hasAttribute('data-theme')).toBe(false)
  })

  it('persists a style and pins light-only styles to light', () => {
    applyAppearance('dark', 'flat')
    expect(root.dataset.style).toBe('flat')
    expect(root.dataset.theme).toBe('light')
    // The dark choice is kept for styles that support it.
    expect(loadTheme()).toBe('dark')
    expect(loadStyle()).toBe('flat')
    applyAppearance(loadTheme(), 'glass')
    expect(root.hasAttribute('data-style')).toBe(false)
    expect(root.dataset.theme).toBe('dark')
  })

  it('lets the terminal style follow the light/dark choice', () => {
    applyAppearance('light', 'terminal')
    expect(root.dataset.style).toBe('terminal')
    expect(root.dataset.theme).toBe('light')
    applyAppearance('dark', 'terminal')
    expect(root.dataset.theme).toBe('dark')
  })

  it('ignores unknown stored styles and cycles through all styles', () => {
    window.localStorage.setItem('ene.style', 'neon')
    expect(loadStyle()).toBe('glass')
    expect(nextStyle('glass')).toBe('flat')
    expect(nextStyle('flat')).toBe('terminal')
    expect(nextStyle('terminal')).toBe('glass')
  })
})
