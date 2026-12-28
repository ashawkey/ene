import { afterEach, describe, expect, it, vi } from 'vitest'

function fakeAudioContext() {
  const started: number[] = []
  const frequencies: number[] = []
  const param = () => ({
    value: 0,
    setValueAtTime: vi.fn(),
    linearRampToValueAtTime: vi.fn(),
    exponentialRampToValueAtTime: vi.fn(),
  })
  const node = () => ({ gain: param(), connect: vi.fn((next) => next) })
  class FakeContext {
    state = 'running'
    currentTime = 0
    sampleRate = 44100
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
  return { FakeContext, started, frequencies }
}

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

  it('defaults both event chimes to zen_rin and persists independent choices', async () => {
    const { loadChimePreset, loadChimeSelection, saveChimePreset } = await import('./chime')
    expect(loadChimeSelection()).toEqual({ finished: 'zen_rin', question: 'zen_rin' })

    saveChimePreset('finished', 'furin')
    saveChimePreset('question', 'handbell')
    expect(loadChimePreset('finished')).toBe('furin')
    expect(loadChimePreset('question')).toBe('handbell')
    expect(window.localStorage.getItem('ene.sound.finished')).toBe('furin')
    expect(window.localStorage.getItem('ene.sound.question')).toBe('handbell')

    // Restoring default clears storage; unknown values fall back to default.
    saveChimePreset('finished', 'zen_rin')
    expect(window.localStorage.getItem('ene.sound.finished')).toBeNull()
    window.localStorage.setItem('ene.sound.question', 'unknown')
    expect(loadChimePreset('question')).toBe('zen_rin')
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
    ['zen_rin', 'finished', 6, 698.46],
    ['zen_rin', 'question', 10, 659.25],
    ['furin', 'finished', 20, 1318.5],
    ['furin', 'question', 8, 880],
    ['handbell', 'finished', 12, 1760],
    ['handbell', 'question', 10, 1318.51],
    ['classic', 'finished', 8, 1760],
    ['classic', 'question', 4, 880],
  ] as const)('schedules %s (%s) partials', async (preset, kind, count, firstFreq) => {
    const { FakeContext, started, frequencies } = fakeAudioContext()
    vi.stubGlobal('AudioContext', FakeContext)
    const { playChime, saveChimePreset } = await import('./chime')
    saveChimePreset(kind, preset)
    if (kind === 'finished') playChime()
    else playChime(kind)
    expect(started).toHaveLength(count)
    expect(frequencies[0]).toBeCloseTo(firstFreq, 2)
  })
})
