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

  it('persists a style and lets flat follow the light/dark choice', () => {
    applyAppearance('dark', 'flat')
    expect(root.dataset.style).toBe('flat')
    expect(root.dataset.theme).toBe('dark')
    expect(loadTheme()).toBe('dark')
    expect(loadStyle()).toBe('flat')
    applyAppearance('light', 'flat')
    expect(root.dataset.theme).toBe('light')
    applyAppearance('dark', 'glass')
    expect(root.hasAttribute('data-style')).toBe(false)
    expect(root.dataset.theme).toBe('dark')
  })

  it('ignores unknown stored styles and cycles through all styles', () => {
    window.localStorage.setItem('ene.style', 'terminal')
    expect(loadStyle()).toBe('glass')
    expect(nextStyle('glass')).toBe('flat')
    expect(nextStyle('flat')).toBe('glass')
  })
})
