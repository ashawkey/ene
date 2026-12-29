import { afterEach, describe, expect, it } from 'vitest'

import { applyAppearance, loadStyle, loadTheme, nextStyle } from './theme'

const root = document.documentElement

afterEach(() => {
  window.localStorage.clear()
  root.removeAttribute('data-theme')
  root.removeAttribute('data-style')
})

describe('appearance', () => {
  it('defaults to the flat style following the system theme', () => {
    expect(loadStyle()).toBe('flat')
    expect(loadTheme()).toBe('system')
    applyAppearance('system', 'flat')
    expect(root.dataset.style).toBe('flat')
    expect(window.localStorage.getItem('ene.style')).toBeNull()
    expect(root.hasAttribute('data-theme')).toBe(false)
  })

  it('persists a style and lets glass and flat follow the light/dark choice', () => {
    applyAppearance('dark', 'glass')
    expect(root.hasAttribute('data-style')).toBe(false)
    expect(root.dataset.theme).toBe('dark')
    expect(loadTheme()).toBe('dark')
    expect(loadStyle()).toBe('glass')
    applyAppearance('light', 'glass')
    expect(root.dataset.theme).toBe('light')
    applyAppearance('dark', 'flat')
    expect(root.dataset.style).toBe('flat')
    expect(window.localStorage.getItem('ene.style')).toBeNull()
    expect(root.dataset.theme).toBe('dark')
  })

  it('ignores unknown stored styles and cycles through all styles', () => {
    window.localStorage.setItem('ene.style', 'terminal')
    expect(loadStyle()).toBe('flat')
    expect(nextStyle('flat')).toBe('glass')
    expect(nextStyle('glass')).toBe('flat')
  })
})
