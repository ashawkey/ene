import { afterEach, describe, expect, it } from 'vitest'

import {
  clearTranslationCache,
  detectTranslationTarget,
  getCachedTranslation,
  setCachedTranslation,
} from './translate'

afterEach(() => {
  clearTranslationCache()
})

describe('detectTranslationTarget', () => {
  it('picks Chinese for English prose and code-heavy English replies', () => {
    expect(detectTranslationTarget('This fixes the race condition in `server.py`.')).toBe('cn')
    expect(detectTranslationTarget('```py\n# 中文注释\nx = 1\n```\nDone.')).toBe('cn')
  })

  it('picks English for Chinese prose, even with inline code and URLs', () => {
    expect(detectTranslationTarget('已修复 `ene/hub/server.py` 中的竞态问题，详见 https://example.com/issue/123。')).toBe('en')
    expect(detectTranslationTarget('这是一个简短的中文回复。')).toBe('en')
  })
})

describe('translation cache', () => {
  it('stores and retrieves translations per text and target', () => {
    expect(getCachedTranslation('Hello', 'cn')).toBeUndefined()
    setCachedTranslation('Hello', 'cn', '你好')
    expect(getCachedTranslation('Hello', 'cn')).toBe('你好')
    expect(getCachedTranslation('Hello', 'en')).toBeUndefined()
  })
})
