import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { ModelIcon, resolveModelBrand, type ModelBrand } from './ModelIcon'

describe('resolveModelBrand', () => {
  const cases: Array<[string, ModelBrand]> = [
    ['anthropic/Claude-Opus-5-5', 'claude'],
    ['claude-sonnet-4-6', 'claude'],
    ['azure/openai/GPT-6-SOL', 'openai'],
    ['gpt-5-codex', 'openai'],
    ['openai/o3-mini', 'openai'],
    ['o1', 'openai'],
    ['o4-mini', 'openai'],
    ['google/gemini-3-pro', 'gemini'],
    ['google/gemma-3-27b', 'gemma'],
    ['deepseek/DeepSeek-V4-Pro', 'deepseek'],
    ['z-ai/glm-5.3', 'glm'],
    ['zhipu/chatglm', 'glm'],
    ['moonshotai/kimi-k3', 'kimi'],
    ['Qwen/Qwen3.8-27B', 'qwen'],
    ['qwq-32b', 'qwen'],
    ['x-ai/grok-4', 'grok'],
    ['meta-llama/Llama-4-Maverick', 'meta'],
    ['mistralai/Codestral-2501', 'mistral'],
    ['MiniMax-M1', 'minimax'],
    ['bytedance/doubao-1.5-pro', 'doubao'],
    ['nvidia/llama-3.1-nemotron-70b', 'meta'],
    ['nvidia/nemotron-4-340b', 'nvidia'],
    ['cohere/command-a', 'cohere'],
    ['tencent/hunyuan-turbos', 'hunyuan'],
    ['stepfun/step-2-16k', 'stepfun'],
    ['perplexity/sonar-pro', 'perplexity'],
    ['01-ai/yi-lightning', 'yi'],
    ['baidu/ernie-4.5', 'wenxin'],
    ['amazon.nova-pro-v1:0', 'nova'],
    ['xiaomi/mimo-v2-flash', 'mimo'],
    ['ollama/local', 'ollama'],
    ['custom-deployment', 'custom'],
    ['my-local-model', 'custom'],
    ['', 'custom'],
  ]

  it.each(cases)('matches %s → %s', (name, expected) => {
    expect(resolveModelBrand(name)).toBe(expected)
  })

  it('prefers the model slug over a gateway prefix', () => {
    expect(resolveModelBrand('azure/openai/claude-sonnet')).toBe('claude')
  })

  it('falls back to alias when API model ID is unknown or missing', () => {
    expect(resolveModelBrand(undefined, 'claude')).toBe('claude')
    expect(resolveModelBrand('internal/v1', 'gemini-fast')).toBe('gemini')
    expect(resolveModelBrand('internal/v1', 'my-alias')).toBe('custom')
  })
})

describe('ModelIcon', () => {
  it('renders an inline SVG with unique gradient IDs per instance', () => {
    const { container } = render(
      <>
        <ModelIcon model="google/gemini-3-pro" />
        <ModelIcon model="google/gemini-3-flash" />
        <ModelIcon model="custom-model" />
      </>,
    )
    const svgs = container.querySelectorAll('svg.model-icon')
    expect(svgs).toHaveLength(3)
    expect(svgs[0]).toHaveAttribute('data-brand', 'gemini')
    expect(svgs[2]).toHaveAttribute('data-brand', 'custom')
    const ids = [...container.querySelectorAll('linearGradient')].map((el) => el.id)
    expect(ids.length).toBeGreaterThanOrEqual(7)
    expect(new Set(ids).size).toBe(ids.length)
  })
})
