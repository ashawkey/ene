import { Bell, BellOff, Moon, Palette, Play, Settings, StarOff, Sun, SunMoon, Volume2, X } from 'lucide-react'

import type { ChimeKind, ChimePreset, ChimeSelection } from '../lib/chime'
import { CHIME_PRESET_INFO, playChime } from '../lib/chime'
import type { StarredSession } from '../lib/protocol'
import type { StyleChoice, ThemeChoice } from '../lib/theme'
import { IconButton, Modal } from './ui'

const THEME_OPTIONS: ReadonlyArray<{ value: ThemeChoice; label: string; icon: typeof Sun }> = [
  { value: 'system', label: 'System', icon: SunMoon },
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
]

const STYLE_OPTIONS: ReadonlyArray<{ value: StyleChoice; label: string }> = [
  { value: 'flat', label: 'Flat' },
  { value: 'glass', label: 'Glass' },
]

export function SettingsDialog({
  theme,
  style,
  sound,
  chimes,
  onTheme,
  onStyle,
  onSound,
  onChime,
  unavailableStars,
  onClose,
}: {
  theme: ThemeChoice
  style: StyleChoice
  sound: boolean
  chimes: ChimeSelection
  onTheme: (theme: ThemeChoice) => void
  onStyle: (style: StyleChoice) => void
  onSound: (enabled: boolean) => void
  onChime: (kind: ChimeKind, preset: ChimePreset) => void
  unavailableStars?: { items: StarredSession[]; busy: boolean; remove: (item: StarredSession) => void }
  onClose: () => void
}) {
  const pickPreset = (kind: ChimeKind, preset: ChimePreset) => {
    onChime(kind, preset)
    playChime(kind, preset)
  }

  return (
    <Modal onClose={onClose} className="settings-modal" label="Settings">
      <div className="modal-head">
        <Settings size={18} />
        <h2>Settings</h2>
        <span className="grow" />
        <IconButton icon={X} size="sm" label="Close" onClick={onClose} />
      </div>

      <div className="settings-body">
        <section className="settings-section">
          <div className="settings-section-head">
            <Palette size={14} aria-hidden="true" />
            <h3>Appearance</h3>
          </div>

          <div className="settings-row">
            <span className="settings-label">Style</span>
            <div className="settings-pills two" role="radiogroup" aria-label="Style">
              {STYLE_OPTIONS.map((option) => {
                const selected = style === option.value
                return (
                  <button
                    key={option.value}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    className={`settings-pill ${selected ? 'selected' : ''}`}
                    onClick={() => onStyle(option.value)}
                  >
                    <span>{option.label}</span>
                  </button>
                )
              })}
            </div>
          </div>

          <div className="settings-row">
            <span className="settings-label">Theme</span>
            <div className="settings-pills three" role="radiogroup" aria-label="Theme">
              {THEME_OPTIONS.map((option) => {
                const Icon = option.icon
                const selected = theme === option.value
                return (
                  <button
                    key={option.value}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    className={`settings-pill ${selected ? 'selected' : ''}`}
                    onClick={() => onTheme(option.value)}
                  >
                    <Icon size={14} aria-hidden="true" />
                    <span>{option.label}</span>
                  </button>
                )
              })}
            </div>
          </div>
        </section>

        <section className="settings-section">
          <div className="settings-section-head">
            <Volume2 size={14} aria-hidden="true" />
            <h3>Notifications</h3>
            <span className="grow" />
            <button
              type="button"
              role="switch"
              aria-checked={sound}
              className={`settings-toggle ${sound ? 'on' : ''}`}
              onClick={() => onSound(!sound)}
            >
              {sound ? <Bell size={13} aria-hidden="true" /> : <BellOff size={13} aria-hidden="true" />}
              <span>{sound ? 'On' : 'Off'}</span>
            </button>
          </div>

          <div className="settings-row with-action">
            <span className="settings-label">New message</span>
            <div className="settings-pills four" role="radiogroup" aria-label="New message sound">
              {CHIME_PRESET_INFO.map((preset) => {
                const selected = chimes.finished === preset.id
                return (
                  <button
                    key={preset.id}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    className={`settings-pill ${selected ? 'selected' : ''}`}
                    onClick={() => pickPreset('finished', preset.id)}
                  >
                    <span>{preset.name}</span>
                  </button>
                )
              })}
            </div>
            <IconButton
              icon={Play}
              size="sm"
              label="Preview new message sound"
              onClick={() => playChime('finished', chimes.finished)}
            />
          </div>

          <div className="settings-row with-action">
            <span className="settings-label">New question</span>
            <div className="settings-pills four" role="radiogroup" aria-label="New question sound">
              {CHIME_PRESET_INFO.map((preset) => {
                const selected = chimes.question === preset.id
                return (
                  <button
                    key={preset.id}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    className={`settings-pill ${selected ? 'selected' : ''}`}
                    onClick={() => pickPreset('question', preset.id)}
                  >
                    <span>{preset.name}</span>
                  </button>
                )
              })}
            </div>
            <IconButton
              icon={Play}
              size="sm"
              label="Preview new question sound"
              onClick={() => playChime('question', chimes.question)}
            />
          </div>
        </section>

        {unavailableStars && unavailableStars.items.length > 0 && (
          <section className="settings-section" aria-label="Unavailable starred history">
            <div className="settings-section-head"><StarOff size={14} aria-hidden="true" /><h3>Unavailable starred history</h3></div>
            <p className="muted small">The saved history for these stars could not be found.</p>
            {unavailableStars.items.map((item) => {
              const title = item.name || item.conversation_id
              return <div key={`${item.workspace}\0${item.conversation_id}`} className="unavailable-star">
                <span className="session-text">
                  <span className="clamp settings-label">{title}</span>
                  <span className="clamp muted small" title={item.workspace}>{item.workspace}</span>
                </span>
                <IconButton icon={StarOff} size="sm" label={`Remove star for ${title}`} disabled={unavailableStars.busy} onClick={() => unavailableStars.remove(item)} />
              </div>
            })}
          </section>
        )}
      </div>
    </Modal>
  )
}
