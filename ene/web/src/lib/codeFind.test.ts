import { describe, expect, it } from 'vitest'

import { compileFind, findInElement, findInLines, patternMatches, gotoLine, lineRef, lineSpan, textRange } from './codeFind'

describe('find in file', () => {
  it('matches smart-cased, non-overlapping, and capped', () => {
    expect(findInLines(['Foo foo', 'xfoofoo'], 'foo').matches).toEqual([
      { line: 0, start: 0, end: 3 },
      { line: 0, start: 4, end: 7 },
      { line: 1, start: 1, end: 4 },
      { line: 1, start: 4, end: 7 },
    ])
    expect(findInLines(['Foo foo'], 'Foo').matches).toEqual([{ line: 0, start: 0, end: 3 }])
    expect(findInLines(['aaaa'], 'aa').matches).toHaveLength(2)
    expect(findInLines(['a a a'], 'a', 2)).toEqual({ matches: [{ line: 0, start: 0, end: 1 }, { line: 0, start: 2, end: 3 }], truncated: true })
    expect(findInLines(['x'], '').matches).toEqual([])
  })

  it('reads go-to-line queries and formats line references', () => {
    expect(gotoLine(':42')).toBe(42)
    expect(gotoLine(': 7 ')).toBe(7)
    expect(gotoLine(':0')).toBeNull()
    expect(gotoLine('42')).toBeNull()
    expect(lineSpan({ anchor: 9, head: 3 })).toEqual([3, 9])
    expect(lineRef('a.py', 3, 3)).toBe('a.py:3')
    expect(lineRef('a.py', 3, 9)).toBe('a.py:3-9')
  })

  it('maps character offsets across highlighted spans', () => {
    const code = document.createElement('code')
    code.innerHTML = '<span>def</span> <span>foo</span>()'
    expect(textRange(code, 4, 7)?.toString()).toBe('foo')
    expect(textRange(code, 2, 6)?.toString()).toBe('f fo')
    expect(textRange(code, 8, 20)).toBeNull()
  })

  it('finds rendered text across elements', () => {
    const root = document.createElement('div')
    root.innerHTML = '<h1>Setup</h1><p>Run <b>set</b>up, then <code>SETUP</code>.</p>'
    const found = findInElement(root, 'setup')
    expect(found.ranges.map((range) => range.toString())).toEqual(['Setup', 'setup', 'SETUP'])
    expect(findInElement(root, 'SETUP').ranges.map((range) => range.toString())).toEqual(['SETUP'])
    expect(findInElement(root, 'setup', 2).truncated).toBe(true)
    expect(findInElement(root, 'missing').ranges).toEqual([])
  })

  it('finds regular expressions and skips code block labels', () => {
    const root = document.createElement('div')
    root.innerHTML = '<div class="code-head"><span>python</span></div><pre><code>py_test pytest</code></pre>'
    const pattern = /py\w+/g
    expect(findInElement(root, pattern).ranges.map((range) => range.toString())).toEqual(['py_test', 'pytest'])
  })
})

describe('find options', () => {
  const find = (query: string, options: Partial<{ caseSensitive: boolean; wholeWord: boolean; regex: boolean }>, text: string) => {
    const compiled = compileFind(query, { caseSensitive: false, wholeWord: false, regex: false, ...options })
    if (!compiled || !('pattern' in compiled)) return compiled
    return patternMatches(text, compiled.pattern, 100).map(([start, end]) => text.slice(start, end))
  }

  it('matches plain text case-insensitively unless asked', () => {
    expect(find('a.b', {}, 'A.B axb a.b')).toEqual(['A.B', 'a.b'])
    expect(find('a.b', { caseSensitive: true }, 'A.B axb a.b')).toEqual(['a.b'])
    expect(compileFind('', { caseSensitive: false, wholeWord: false, regex: false })).toBeNull()
  })

  it('matches whole words, in any script', () => {
    expect(find('cat', { wholeWord: true }, 'cat concat cat_ Cat.')).toEqual(['cat', 'Cat'])
    expect(find('日志', { wholeWord: true }, '日志 日志文件')).toEqual(['日志'])
  })

  it('supports regular expressions and reports invalid ones', () => {
    expect(find('fo+\\b', { regex: true }, 'fooo fob FO')).toEqual(['fooo', 'FO'])
    expect(find('err.*?:', { regex: true }, 'Error: x error2: y')).toEqual(['Error:', 'error2:'])
    expect(find('(', { regex: true }, 'x')).toHaveProperty('error')
    // Empty matches neither loop nor count.
    expect(find('x*', { regex: true }, 'axxb😀')).toEqual(['xx'])
  })
})
