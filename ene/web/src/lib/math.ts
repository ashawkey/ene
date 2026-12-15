/**
 * Math preprocessing and remark plugin for Markdown rendering:
 * - Normalizes LaTeX `\(...\)` and `\[...\]` delimiters to `$...$` / `$$...$$`
 *   outside code fences, inline code spans, and URLs.
 * - Escapes single `$` that fail Pandoc's flanking rules (e.g. `$5 and $10`,
 *   `$HOME and $PATH`) so prose currency and shell variables stay literal.
 * - Promotes `$$...$$` parsed as `inlineMath` (single-line or inline after text)
 *   to `math-display` so KaTeX renders it in display mode.
 */

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/
const MATH_FENCE_OPEN = /^ {0,3}(\${2,})[ \t]*(?:\r?\n|$)/
const URL_START = /^https?:\/\/[^\s<>"'`]+/

function isWhitespace(ch: string | undefined): boolean {
  return ch === ' ' || ch === '\t' || ch === '\n' || ch === '\r'
}

function isDigit(ch: string | undefined): boolean {
  return ch !== undefined && ch >= '0' && ch <= '9'
}

/** End index of the line starting at *pos*, including its trailing newline. */
function lineEnd(text: string, pos: number): number {
  const nl = text.indexOf('\n', pos)
  return nl === -1 ? text.length : nl + 1
}

/** True if the line starting at *pos* is blank (spaces/tabs only). */
function isBlankLine(text: string, pos: number): boolean {
  let i = pos
  while (i < text.length && (text[i] === ' ' || text[i] === '\t' || text[i] === '\r')) i++
  return i === text.length || text[i] === '\n'
}

/** If *pos* (at line start) opens a fenced code block, return the index right after the block. */
function matchCodeFence(text: string, pos: number): number {
  const headEnd = lineEnd(text, pos)
  const head = text.slice(pos, headEnd).replace(/\r?\n$/, '')
  const match = FENCE_OPEN.exec(head)
  if (!match) return -1
  const marker = match[1]
  // CommonMark: backtick fence info strings cannot contain backticks.
  if (marker[0] === '`' && head.slice(match[0].length).includes('`')) return -1
  let cur = headEnd
  while (cur < text.length) {
    const next = lineEnd(text, cur)
    const line = text.slice(cur, next).replace(/\r?\n$/, '')
    const close = FENCE_OPEN.exec(line)
    if (close && close[1][0] === marker[0] && close[1].length >= marker.length && !line.slice(close[0].length).trim()) {
      return next
    }
    cur = next
  }
  return text.length
}

/** If *pos* (at line start) opens a `$$` flow math block, return the index right after the block. */
function matchMathFence(text: string, pos: number): number {
  const headEnd = lineEnd(text, pos)
  const head = text.slice(pos, headEnd)
  const match = MATH_FENCE_OPEN.exec(head)
  if (!match) return -1
  const minLen = match[1].length
  let cur = headEnd
  while (cur < text.length) {
    const next = lineEnd(text, cur)
    const line = text.slice(cur, next)
    const close = MATH_FENCE_OPEN.exec(line)
    if (close && close[1].length >= minLen) return next
    cur = next
  }
  return text.length
}

/** If *pos* opens a CommonMark inline code span, return the index right after its closing ticks. */
function matchInlineCode(text: string, pos: number): number {
  let ticks = 0
  while (pos + ticks < text.length && text[pos + ticks] === '`') ticks++
  if (ticks === 0) return -1
  let cur = pos + ticks
  while (cur < text.length) {
    if (text[cur] === '`') {
      let run = 0
      while (cur + run < text.length && text[cur + run] === '`') run++
      if (run === ticks) return cur + run
      cur += run
      continue
    }
    cur++
  }
  return -1
}

/** Find matching `\)` or `\]` from *start* without crossing a blank line or code fence. */
function findLatexClose(text: string, start: number, closeChar: ')' | ']'): number {
  let j = start
  while (j < text.length) {
    if (text[j] === '\\') {
      if (j + 1 < text.length && text[j + 1] === closeChar) return j
      j += 2
      continue
    }
    if (text[j] === '\n') {
      const next = j + 1
      if (isBlankLine(text, next) || matchCodeFence(text, next) !== -1) return -1
    }
    j++
  }
  return -1
}

/** Find the closing run of *count* `$` characters within the current paragraph. */
function findDollarRunClose(text: string, start: number, count: number): number {
  let j = start
  while (j < text.length) {
    if (text[j] === '\n') {
      const next = j + 1
      if (isBlankLine(text, next) || matchCodeFence(text, next) !== -1) return -1
      j++
      continue
    }
    if (text[j] === '`') {
      const end = matchInlineCode(text, j)
      if (end !== -1) {
        j = end
        continue
      }
      j++
      continue
    }
    if (text[j] === '$') {
      let run = 0
      while (j + run < text.length && text[j + run] === '$') run++
      if (run === count) return j
      // Single-dollar inline math cannot cross a `$$` display delimiter.
      if (count === 1 && run >= 2) return -1
      j += run
      continue
    }
    j++
  }
  return -1
}

/**
 * Normalize math delimiters and guard non-math `$` before `remark-math` parses.
 * Leaves fenced code blocks, inline code spans, and URLs untouched.
 */
export function preprocessMath(text: string): string {
  if (!text.includes('$') && !text.includes('\\(') && !text.includes('\\[')) return text
  const n = text.length
  let out = ''
  let i = 0

  while (i < n) {
    const atLineStart = i === 0 || text[i - 1] === '\n'
    if (atLineStart) {
      const codeEnd = matchCodeFence(text, i)
      if (codeEnd !== -1) {
        out += text.slice(i, codeEnd)
        i = codeEnd
        continue
      }
      const mathEnd = matchMathFence(text, i)
      if (mathEnd !== -1) {
        out += text.slice(i, mathEnd)
        i = mathEnd
        continue
      }
    }

    const ch = text[i]

    if (ch === '`') {
      const codeEnd = matchInlineCode(text, i)
      if (codeEnd !== -1) {
        out += text.slice(i, codeEnd)
        i = codeEnd
        continue
      }
      let run = 0
      while (i + run < n && text[i + run] === '`') run++
      out += text.slice(i, i + run)
      i += run
      continue
    }

    if (ch === 'h' && (text.startsWith('https://', i) || text.startsWith('http://', i))) {
      const url = URL_START.exec(text.slice(i))?.[0]
      if (url) {
        out += url
        i += url.length
        continue
      }
    }

    if (ch === '\\' && i + 1 < n) {
      const next = text[i + 1]
      if (next === '(') {
        const close = findLatexClose(text, i + 2, ')')
        if (close !== -1) {
          const inner = text.slice(i + 2, close)
          if (inner.trim().length > 0 && !inner.includes('$')) {
            out += `$${inner.trim()}$`
            i = close + 2
            continue
          }
        }
      } else if (next === '[') {
        const close = findLatexClose(text, i + 2, ']')
        if (close !== -1) {
          const inner = text.slice(i + 2, close)
          if (inner.trim().length > 0 && !inner.includes('$$')) {
            out += `$$${inner}$$`
            i = close + 2
            continue
          }
        }
      }
      out += text.slice(i, i + 2)
      i += 2
      continue
    }

    if (ch === '$') {
      let count = 0
      while (i + count < n && text[i + count] === '$') count++
      if (count >= 2) {
        const close = findDollarRunClose(text, i + count, count)
        if (close !== -1) {
          out += text.slice(i, close + count)
          i = close + count
        } else {
          out += text.slice(i, i + count)
          i += count
        }
        continue
      }
      // Single `$`: apply Pandoc's flanking rules so `$5 and $10` or `$HOME and $PATH` stay literal.
      if (isWhitespace(text[i + 1]) || i + 1 >= n) {
        out += '\\$'
        i += 1
        continue
      }
      const close = findDollarRunClose(text, i + 1, 1)
      if (close === -1 || isWhitespace(text[close - 1]) || isDigit(text[close + 1])) {
        out += '\\$'
        i += 1
        continue
      }
      out += text.slice(i, close + 1)
      i = close + 1
      continue
    }

    out += ch
    i++
  }

  return out
}

type MdNode = {
  type: string
  children?: MdNode[]
  position?: { start?: { offset?: number } }
  data?: { hProperties?: { className?: string[] }; [key: string]: unknown }
}

/**
 * Remark plugin: promote `inlineMath` nodes delimited by `$$` (single-line
 * `$$...$$` or `$$...$$` following text on the same line) to `math-display`
 * so `rehype-katex` renders them in display mode.
 */
export function remarkDisplayDoubleDollar() {
  return (tree: MdNode, file: { value?: unknown }) => {
    const source = typeof file.value === 'string' ? file.value : ''
    if (!source) return
    const walk = (node: MdNode) => {
      if (node.type === 'inlineMath') {
        const start = node.position?.start?.offset
        if (typeof start === 'number' && source.startsWith('$$', start)) {
          const hProperties = { ...(node.data?.hProperties ?? {}), className: ['language-math', 'math-display'] }
          node.data = { ...node.data, hProperties }
        }
        return
      }
      if (!node.children) return
      for (const child of node.children) walk(child)
    }
    walk(tree)
  }
}
