import { store } from './storage'

/** Notification sounds for completed work and new questions. */

const KEY = 'ene.sound'
const FINISHED_KEY = 'ene.sound.finished'
const QUESTION_KEY = 'ene.sound.question'
const VOLUME = 0.72

export type ChimeKind = 'finished' | 'question'

export const CHIME_PRESETS = ['zen_rin', 'furin', 'handbell', 'classic'] as const
export type ChimePreset = (typeof CHIME_PRESETS)[number]

export const DEFAULT_CHIME_PRESET: ChimePreset = 'zen_rin'

export type ChimePresetInfo = {
  id: ChimePreset
  name: string
}

export const CHIME_PRESET_INFO: readonly ChimePresetInfo[] = [
  { id: 'zen_rin', name: 'Zen Orin' },
  { id: 'furin', name: 'Glass Furin' },
  { id: 'handbell', name: 'Silver Handbell' },
  { id: 'classic', name: 'Classic' },
]

export type ChimeSelection = Record<ChimeKind, ChimePreset>

function isChimePreset(value: string | null): value is ChimePreset {
  return value !== null && (CHIME_PRESETS as readonly string[]).includes(value)
}

export function loadSound(): boolean {
  return store.get(KEY) !== 'off'
}

export function saveSound(enabled: boolean) {
  store.set(KEY, enabled ? null : 'off')
}

export function loadChimePreset(kind: ChimeKind): ChimePreset {
  const value = store.get(kind === 'finished' ? FINISHED_KEY : QUESTION_KEY)
  return isChimePreset(value) ? value : DEFAULT_CHIME_PRESET
}

export function saveChimePreset(kind: ChimeKind, preset: ChimePreset) {
  store.set(kind === 'finished' ? FINISHED_KEY : QUESTION_KEY, preset === DEFAULT_CHIME_PRESET ? null : preset)
}

export function loadChimeSelection(): ChimeSelection {
  return {
    finished: loadChimePreset('finished'),
    question: loadChimePreset('question'),
  }
}

let context: AudioContext | null = null
let noiseBuffer: AudioBuffer | null = null
let noiseContext: AudioContext | null = null

function audio(): AudioContext | null {
  if (context) return context
  const Ctor = window.AudioContext ?? (window as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
  if (!Ctor) return null
  try {
    context = new Ctor()
  } catch {
    return null
  }
  return context
}

function getNoiseBuffer(ctx: AudioContext): AudioBuffer | null {
  if (noiseBuffer && noiseContext === ctx) return noiseBuffer
  if (typeof ctx.createBuffer !== 'function' || !ctx.sampleRate) return null
  try {
    const length = Math.max(1, Math.floor(ctx.sampleRate * 0.15))
    const buffer = ctx.createBuffer(1, length, ctx.sampleRate)
    const data = buffer.getChannelData(0)
    for (let i = 0; i < length; i++) data[i] = Math.random() * 2 - 1
    noiseBuffer = buffer
    noiseContext = ctx
    return buffer
  } catch {
    return null
  }
}

function makePan(ctx: AudioContext, dest: AudioNode, pan: number): AudioNode {
  if (pan && typeof ctx.createStereoPanner === 'function') {
    const panner = ctx.createStereoPanner()
    panner.pan.value = pan
    panner.connect(dest)
    return panner
  }
  return dest
}

/** Subtle stereo echo for airy bells; degrades cleanly on minimal AudioContext mocks. */
function makeAirBus(ctx: AudioContext, dest: AudioNode, wet: number, delaySec: number, pan: number): AudioNode {
  const dryDest = makePan(ctx, dest, pan)
  if (typeof ctx.createDelay !== 'function' || typeof ctx.createBiquadFilter !== 'function') {
    return dryDest
  }
  const input = ctx.createGain()
  const dry = ctx.createGain()
  dry.gain.value = 1

  const delay = ctx.createDelay(0.5)
  delay.delayTime.value = delaySec

  const lp = ctx.createBiquadFilter()
  lp.type = 'lowpass'
  lp.frequency.value = 4200

  const feedback = ctx.createGain()
  feedback.gain.value = 0.28

  const wetGain = ctx.createGain()
  wetGain.gain.value = wet

  input.connect(dry).connect(dryDest)
  input.connect(delay).connect(lp)
  lp.connect(feedback).connect(delay)
  lp.connect(wetGain).connect(makePan(ctx, dest, -pan * 0.8))
  return input
}

/** Short filtered noise burst to emulate mallet or clapper contact. */
function strikeTransient(
  ctx: AudioContext,
  dest: AudioNode,
  at: number,
  options: { freq: number; q: number; level: number; dur: number },
) {
  if (typeof ctx.createBufferSource !== 'function' || typeof ctx.createBiquadFilter !== 'function') return
  const buffer = getNoiseBuffer(ctx)
  if (!buffer) return
  const src = ctx.createBufferSource()
  src.buffer = buffer

  const filter = ctx.createBiquadFilter()
  filter.type = 'bandpass'
  filter.frequency.setValueAtTime(options.freq, at)
  filter.Q.setValueAtTime(options.q, at)

  const env = ctx.createGain()
  env.gain.setValueAtTime(0.0001, at)
  if (typeof env.gain.linearRampToValueAtTime === 'function') {
    env.gain.linearRampToValueAtTime(options.level, at + 0.0015)
  } else {
    env.gain.exponentialRampToValueAtTime(options.level, at + 0.0015)
  }
  env.gain.exponentialRampToValueAtTime(0.0001, at + options.dur)

  src.connect(filter).connect(env).connect(dest)
  src.start(at)
  src.stop(at + options.dur + 0.01)
}

type Partial = readonly [ratio: number, level: number, decay: number, detuneHz?: number]

function modalBellNote(
  ctx: AudioContext,
  dest: AudioNode,
  at: number,
  freq: number,
  options: { partials: readonly Partial[]; duration: number; peak: number; attack: number },
) {
  for (const [ratio, level, decay, detuneHz = 0] of options.partials) {
    const osc = ctx.createOscillator()
    const env = ctx.createGain()
    const end = at + Math.max(0.04, options.duration * decay)
    osc.type = 'sine'
    osc.frequency.setValueAtTime(freq * ratio + detuneHz, at)
    env.gain.setValueAtTime(0.0001, at)
    if (typeof env.gain.linearRampToValueAtTime === 'function') {
      env.gain.linearRampToValueAtTime(options.peak * level, at + options.attack)
    } else {
      env.gain.exponentialRampToValueAtTime(options.peak * level, at + options.attack)
    }
    env.gain.exponentialRampToValueAtTime(0.0001, end)
    osc.connect(env).connect(dest)
    osc.start(at)
    osc.stop(end + 0.04)
  }
}

// --- Preset definitions ---

const CLASSIC_STRIKES: Record<ChimeKind, ReadonlyArray<readonly [frequency: number, offset: number]>> = {
  finished: [[1760, 0], [2217, 0.11], [1976, 0.26], [2637, 0.38]],
  question: [[880, 0], [1319, 0.16]],
}
const CLASSIC_PARTIALS: readonly Partial[] = [[1, 1, 1], [2.76, 0.15, 0.4]]

function scheduleClassic(ctx: AudioContext, dest: AudioNode, now: number, kind: ChimeKind) {
  for (const [frequency, offset] of CLASSIC_STRIKES[kind]) {
    for (const [ratio, level, decay] of CLASSIC_PARTIALS) {
      const osc = ctx.createOscillator()
      const envelope = ctx.createGain()
      const start = now + offset
      const end = start + 1.4 * decay
      osc.type = 'sine'
      osc.frequency.setValueAtTime(frequency * ratio, start)
      envelope.gain.setValueAtTime(0.0001, start)
      envelope.gain.exponentialRampToValueAtTime(0.18 * level, start + 0.008)
      envelope.gain.exponentialRampToValueAtTime(0.0001, end)
      osc.connect(envelope).connect(dest)
      osc.start(start)
      osc.stop(end + 0.05)
    }
  }
}

function scheduleZenRin(ctx: AudioContext, dest: AudioNode, now: number, kind: ChimeKind) {
  if (kind === 'finished') {
    const bus = makePan(ctx, dest, 0)
    const rin: readonly Partial[] = [
      [1.00, 1.00, 1.00, 0],
      [1.00, 0.55, 0.96, 1.8],
      [2.76, 0.34, 0.72, 0],
      [2.76, 0.20, 0.68, 3.4],
      [5.18, 0.11, 0.42, 0],
      [8.12, 0.04, 0.18, 0],
    ]
    strikeTransient(ctx, bus, now, { freq: 1800, q: 1.4, level: 0.06, dur: 0.016 })
    modalBellNote(ctx, bus, now, 698.46, { partials: rin, duration: 2.45, peak: 0.21, attack: 0.006 })
    return
  }
  const rin: readonly Partial[] = [
    [1.00, 1.00, 1.00, 0],
    [1.00, 0.50, 0.95, 2.0],
    [2.76, 0.30, 0.68, 0],
    [2.76, 0.16, 0.64, 3.2],
    [5.18, 0.09, 0.36, 0],
  ]
  const hits: ReadonlyArray<readonly [freq: number, offset: number, pan: number, amp: number, dur: number]> = [
    [659.25, 0.00, -0.15, 0.85, 1.45],
    [987.77, 0.22, 0.18, 1.00, 2.15],
  ]
  for (const [freq, offset, pan, amp, duration] of hits) {
    const bus = makePan(ctx, dest, pan)
    strikeTransient(ctx, bus, now + offset, { freq: 2100, q: 1.5, level: 0.055 * amp, dur: 0.014 })
    modalBellNote(ctx, bus, now + offset, freq, { partials: rin, duration, peak: 0.19 * amp, attack: 0.005 })
  }
}

function scheduleFurin(ctx: AudioContext, dest: AudioNode, now: number, kind: ChimeKind) {
  if (kind === 'finished') {
    const partials: readonly Partial[] = [
      [1.0, 1.0, 1.0, 0],
      [1.0, 0.25, 0.85, 2.4],
      [2.32, 0.22, 0.48, 0],
      [3.85, 0.09, 0.22, 0],
      [5.41, 0.04, 0.12, 0],
    ]
    const notes: ReadonlyArray<readonly [freq: number, offset: number, pan: number, amp: number]> = [
      [1318.5, 0.00, -0.25, 1.0],
      [1975.5, 0.10, 0.22, 0.88],
      [1661.2, 0.22, -0.10, 0.82],
      [2637.0, 0.34, 0.18, 0.72],
    ]
    for (const [freq, offset, pan, amp] of notes) {
      const bus = makeAirBus(ctx, dest, 0.16, 0.09, pan)
      strikeTransient(ctx, bus, now + offset, { freq: 6200, q: 3.5, level: 0.055 * amp, dur: 0.008 })
      modalBellNote(ctx, bus, now + offset, freq, { partials, duration: 1.55, peak: 0.17 * amp, attack: 0.0025 })
    }
    return
  }
  const partials: readonly Partial[] = [
    [1.0, 1.0, 1.0, 0],
    [1.0, 0.28, 0.85, 2.0],
    [2.32, 0.24, 0.45, 0],
    [3.85, 0.10, 0.22, 0],
  ]
  const notes: ReadonlyArray<readonly [freq: number, offset: number, pan: number, amp: number]> = [
    [880.0, 0.00, -0.18, 0.95],
    [1318.5, 0.17, 0.22, 1.0],
  ]
  for (const [freq, offset, pan, amp] of notes) {
    const bus = makeAirBus(ctx, dest, 0.16, 0.085, pan)
    strikeTransient(ctx, bus, now + offset, { freq: 5400, q: 3.2, level: 0.06 * amp, dur: 0.009 })
    modalBellNote(ctx, bus, now + offset, freq, { partials, duration: 1.45, peak: 0.19 * amp, attack: 0.0025 })
  }
}

function scheduleHandbell(ctx: AudioContext, dest: AudioNode, now: number, kind: ChimeKind) {
  if (kind === 'finished') {
    const silver: readonly Partial[] = [
      [1.00, 1.00, 1.00, 0],
      [1.00, 0.30, 0.92, 1.9],
      [1.50, 0.18, 0.65, 0],
      [2.00, 0.32, 0.58, 2.5],
      [3.00, 0.15, 0.34, 0],
      [4.20, 0.06, 0.18, 0],
    ]
    const notes: ReadonlyArray<readonly [freq: number, offset: number, pan: number, amp: number, dur: number]> = [
      [1760.00, 0.00, -0.18, 0.90, 1.20],
      [1318.51, 0.14, 0.18, 1.00, 1.75],
    ]
    for (const [freq, offset, pan, amp, duration] of notes) {
      const bus = makeAirBus(ctx, dest, 0.18, 0.09, pan)
      strikeTransient(ctx, bus, now + offset, { freq: 5800, q: 3.0, level: 0.06 * amp, dur: 0.008 })
      modalBellNote(ctx, bus, now + offset, freq, { partials: silver, duration, peak: 0.18 * amp, attack: 0.003 })
    }
    return
  }
  const silver: readonly Partial[] = [
    [1.00, 1.00, 1.00, 0],
    [1.00, 0.30, 0.92, 1.9],
    [1.50, 0.18, 0.65, 0],
    [2.00, 0.32, 0.58, 2.5],
    [3.00, 0.15, 0.34, 0],
  ]
  const notes: ReadonlyArray<readonly [freq: number, offset: number, pan: number, amp: number, dur: number]> = [
    [1318.51, 0.00, -0.18, 0.90, 1.10],
    [1975.53, 0.15, 0.18, 1.00, 1.75],
  ]
  for (const [freq, offset, pan, amp, duration] of notes) {
    const bus = makeAirBus(ctx, dest, 0.18, 0.09, pan)
    strikeTransient(ctx, bus, now + offset, { freq: 5800, q: 3.0, level: 0.06 * amp, dur: 0.008 })
    modalBellNote(ctx, bus, now + offset, freq, { partials: silver, duration, peak: 0.18 * amp, attack: 0.003 })
  }
}

const SCHEDULERS: Record<ChimePreset, (ctx: AudioContext, dest: AudioNode, now: number, kind: ChimeKind) => void> = {
  zen_rin: scheduleZenRin,
  furin: scheduleFurin,
  handbell: scheduleHandbell,
  classic: scheduleClassic,
}

// A mouse press or a key is a user gesture, but a touch (or pen) becomes one
// only on release: on a phone, pointerdown alone never unlocks audio.
const GESTURES = ['pointerdown', 'pointerup', 'touchend', 'keydown']

/**
 * Browsers only allow audio after a user gesture; resume the context on the
 * first one so a later chime can play while the tab sits in the background.
 */
export function armChime(): () => void {
  const unlock = () => {
    const ctx = audio()
    if (ctx?.state === 'suspended') void ctx.resume().catch(() => {})
    if (!ctx || ctx.state === 'running') remove()
  }
  const remove = () => {
    for (const type of GESTURES) window.removeEventListener(type, unlock, true)
  }
  for (const type of GESTURES) window.addEventListener(type, unlock, true)
  return remove
}

export function playChime(kind: ChimeKind = 'finished', preset: ChimePreset = loadChimePreset(kind)) {
  const ctx = audio()
  if (!ctx) return
  if (ctx.state === 'suspended') void ctx.resume().catch(() => {})
  try {
    const now = ctx.currentTime + 0.02
    const master = ctx.createGain()
    master.gain.value = preset === 'classic' ? 0.6 : VOLUME
    if (typeof ctx.createDynamicsCompressor === 'function') {
      const compressor = ctx.createDynamicsCompressor()
      compressor.threshold.value = -10
      compressor.knee.value = 12
      compressor.ratio.value = 3
      compressor.attack.value = 0.003
      compressor.release.value = 0.12
      master.connect(compressor).connect(ctx.destination)
    } else {
      master.connect(ctx.destination)
    }
    SCHEDULERS[preset](ctx, master, now, kind)
  } catch {
    // Sound is a courtesy; never let it break the UI.
  }
}
