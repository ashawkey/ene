import { afterEach, describe, expect, it, vi } from 'vitest'

describe('chime', () => {
  afterEach(() => {
    window.localStorage.clear()
    vi.unstubAllGlobals()
    vi.resetModules()
  })

  it('is on by default and remembers being turned off', async () => {
    const { loadSound, saveSound } = await import('./chime')
    expect(loadSound()).toBe(true)
    saveSound(false)
    expect(loadSound()).toBe(false)
    saveSound(true)
    expect(loadSound()).toBe(true)
  })

  it.each(['pointerup', 'touchend'])('unlocks audio on a tap\'s %s', async (release) => {
    // A touch grants user activation on release; its pointerdown has none.
    let activation = false
    const contexts: FakeContext[] = []
    class FakeContext {
      state = 'suspended'
      resume = vi.fn(async () => {
        if (activation) this.state = 'running'
      })
      constructor() {
        contexts.push(this)
      }
    }
    vi.stubGlobal('AudioContext', FakeContext)
    const { armChime } = await import('./chime')
    const disarm = armChime()
    try {
      window.dispatchEvent(new Event('pointerdown'))
      activation = true
      window.dispatchEvent(new Event(release))
      expect(contexts[0].state).toBe('running')
    } finally {
      disarm()
    }
  })

  it('does nothing without Web Audio', async () => {
    vi.stubGlobal('AudioContext', undefined)
    const { playChime } = await import('./chime')
    expect(() => playChime()).not.toThrow()
  })

  it.each([
    ['finished', [1760, 2217, 1976, 2637]],
    ['question', [880, 1319]],
  ] as const)('schedules the %s chime strikes', async (kind, fundamentals) => {
    const started: number[] = []
    const frequencies: number[] = []
    const param = () => ({ value: 0, setValueAtTime: vi.fn(), exponentialRampToValueAtTime: vi.fn() })
    const node = () => ({ gain: param(), connect: vi.fn((next) => next) })
    class FakeContext {
      state = 'running'
      currentTime = 0
      destination = {}
      resume = vi.fn(async () => {})
      createGain = node
      createOscillator = () => ({
        ...node(),
        type: '',
        frequency: { setValueAtTime: (frequency: number) => frequencies.push(frequency) },
        start: (at: number) => started.push(at),
        stop: vi.fn(),
      })
    }
    vi.stubGlobal('AudioContext', FakeContext)
    const { playChime } = await import('./chime')
    if (kind === 'finished') playChime()
    else playChime(kind)
    // Each strike schedules a fundamental plus one overtone.
    expect(started).toHaveLength(fundamentals.length * 2)
    expect(frequencies.filter((_, index) => index % 2 === 0)).toEqual(fundamentals)
  })
})
