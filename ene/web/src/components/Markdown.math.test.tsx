import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { preprocessMath } from '../lib/math'
import { Markdown } from './Markdown'

describe('Markdown math rendering', () => {
  it('renders inline $...$ and inline $$...$$ display formulas in prose', () => {
    const text = [
      'Student 策略：只看问题 $x$（与推理时一致）： $$p_S(\\cdot \\mid x) \\triangleq p_\\theta(\\cdot \\mid x)$$',
      'Teacher 策略：同时看问题 $x$ 和特权信息（privileged information）——即参考解 $y^\\star$： $$p_T(\\cdot \\mid x, y^\\star) \\triangleq p_{\\theta_{\\text{init}}}(\\cdot \\mid x, y^\\star)$$',
    ].join('\n')
    const { container } = render(<Markdown text={text} />)

    // 3 inline ($x$, $x$, $y^\star$) + 2 display ($$...$$) = 5 KaTeX formulas.
    expect(container.querySelectorAll('.katex')).toHaveLength(5)
    expect(container.querySelectorAll('.katex-display')).toHaveLength(2)
    expect(container.querySelectorAll('.katex-error')).toHaveLength(0)
    // Underscores inside formulas must not be eaten as Markdown emphasis.
    expect(container.querySelectorAll('em')).toHaveLength(0)
    // Raw LaTeX commands should not leak into rendered HTML spans.
    expect(container.querySelector('.katex-html')?.textContent).not.toContain('\\triangleq')
  })

  it('renders standalone single-line and multi-line $$ blocks in display mode', () => {
    const text = '$$E = mc^2$$\n\n$$\n\\begin{aligned}\na &= b + c \\\\\nd &= e + f\n\\end{aligned}\n$$'
    const { container } = render(<Markdown text={text} />)
    expect(container.querySelectorAll('.katex-display')).toHaveLength(2)
    expect(container.querySelectorAll('.katex-error')).toHaveLength(0)
  })

  it('supports LaTeX \\(...\\) and \\[...\\] delimiters', () => {
    const text = 'Inline \\( x^2 + 1 \\) and display:\n\\[\n\\frac{a}{b} \\\\\n= c\n\\]'
    const { container } = render(<Markdown text={text} />)
    expect(container.querySelectorAll('.katex')).toHaveLength(2)
    expect(container.querySelectorAll('.katex-display')).toHaveLength(1)
    expect(container.querySelectorAll('.katex-error')).toHaveLength(0)
  })

  it('keeps currency and shell variables literal without breaking math on the same line', () => {
    const { container } = render(
      <Markdown text={'Costs $5 and $10, range $5-$10, env $HOME and $PATH. Price $5 gives $x + 1$.'} />,
    )
    expect(container.querySelectorAll('.katex')).toHaveLength(1)
    expect(container.textContent).toContain('Costs $5 and $10, range $5-$10, env $HOME and $PATH. Price $5 gives ')
  })

  it('keeps $ inside inline code, fenced code, and URLs untouched', () => {
    const text = [
      'Inline `$x$` and `\\(y\\)`, plus echo $HOME and `$PATH`.',
      '',
      'See https://example.com/$a/$b for details.',
      '',
      '```bash',
      'echo "$x$ and $$y$$ and \\(z\\)"',
      '```',
    ].join('\n')
    const { container } = render(<Markdown text={text} />)
    expect(container.querySelectorAll('.katex')).toHaveLength(0)
    expect(container.querySelector('a')?.getAttribute('href')).toBe('https://example.com/$a/$b')
    expect(container.querySelector('.code-block pre')?.textContent).toContain('$x$ and $$y$$ and \\(z\\)')
  })

  it('does not crash on malformed or streaming incomplete math', () => {
    const { container } = render(<Markdown text={'Bad $\\unknowncmd{x}$ and partial $$p_S(\\cdot'} streaming />)
    expect(container.querySelectorAll('.katex')).toHaveLength(1)
    expect(container.textContent).toContain('partial $$p_S(\\cdot')
  })

  it('keeps raw HTML disabled and KaTeX trust disabled', () => {
    const { container } = render(
      <Markdown text={'<b>raw</b> $\\href{javascript:alert(1)}{click}$'} />,
    )
    expect(container.querySelector('b')).toBeNull()
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull()
  })
})

describe('preprocessMath', () => {
  it('returns plain text without math delimiters unchanged', () => {
    expect(preprocessMath('Hello world')).toBe('Hello world')
  })

  it('preserves escaped backslashes before parens and brackets', () => {
    expect(preprocessMath('\\\\(not math\\\\) and \\\\[also not\\\\]')).toBe('\\\\(not math\\\\) and \\\\[also not\\\\]')
  })
})
