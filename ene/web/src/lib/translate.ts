/** Client-side CN/EN direction detection and bounded translation cache. */

import type { TranslateTarget } from './api'

const CACHE_LIMIT = 128
const cache = new Map<string, string>()

/** Strip code blocks, inline code, and URLs so prose language dominates. */
function stripCodeAndUrls(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/~~~[\s\S]*?~~~/g, ' ')
    .replace(/`[^`\n]+`/g, ' ')
    .replace(/https?:\/\/\S+/gi, ' ')
}

/**
 * Pick the opposite CN/EN target for *text*:
 * Chinese-heavy replies translate to English (`en`); otherwise Simplified Chinese (`cn`).
 */
export function detectTranslationTarget(text: string): TranslateTarget {
  const prose = stripCodeAndUrls(text)
  const cjk = (prose.match(/[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/g) ?? []).length
  if (cjk === 0) return 'cn'
  const latin = (prose.match(/[A-Za-z]/g) ?? []).length
  // Chinese characters carry ~3x the semantic weight of individual Latin letters.
  return cjk * 3 >= latin ? 'en' : 'cn'
}

/** Fast non-cryptographic hash pair + length for client-side cache keys. */
function textKey(text: string, target: TranslateTarget): string {
  let h1 = 0x811c9dc5
  let h2 = 0x01000193
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i)
    h1 = Math.imul(h1 ^ c, 0x01000193)
    h2 = Math.imul(h2 ^ (c + i), 0x85ebca6b)
  }
  return `${target}:${text.length}:${(h1 >>> 0).toString(36)}:${(h2 >>> 0).toString(36)}`
}

export function getCachedTranslation(text: string, target: TranslateTarget): string | undefined {
  const key = textKey(text, target)
  const value = cache.get(key)
  if (value !== undefined) {
    // Refresh LRU order.
    cache.delete(key)
    cache.set(key, value)
  }
  return value
}

export function setCachedTranslation(text: string, target: TranslateTarget, translated: string): void {
  const key = textKey(text, target)
  cache.delete(key)
  cache.set(key, translated)
  while (cache.size > CACHE_LIMIT) {
    const oldest = cache.keys().next().value
    if (oldest === undefined) break
    cache.delete(oldest)
  }
}

export function clearTranslationCache(): void {
  cache.clear()
}
