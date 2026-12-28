import { fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { playChime } from '../lib/chime'
import { SettingsDialog } from './Settings'

vi.mock('../lib/chime', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/chime')>()),
  playChime: vi.fn(),
}))

afterEach(() => {
  vi.mocked(playChime).mockClear()
})

describe('SettingsDialog', () => {
  function renderDialog(overrides: Partial<Parameters<typeof SettingsDialog>[0]> = {}) {
    const props = {
      theme: 'system' as const,
      style: 'glass' as const,
      sound: true,
      chimes: { finished: 'zen_rin' as const, question: 'zen_rin' as const },
      onTheme: vi.fn(),
      onStyle: vi.fn(),
      onSound: vi.fn(),
      onChime: vi.fn(),
      onClose: vi.fn(),
      ...overrides,
    }
    render(<SettingsDialog {...props} />)
    return props
  }

  it('lets the user pick style, theme, sound toggle, and independent chime presets with previews', () => {
    const props = renderDialog()

    const styleGroup = screen.getByRole('radiogroup', { name: 'Style' })
    expect(within(styleGroup).getByRole('radio', { name: /Glass/ })).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(within(styleGroup).getByRole('radio', { name: /Flat/ }))
    expect(props.onStyle).toHaveBeenCalledExactlyOnceWith('flat')

    const themeGroup = screen.getByRole('radiogroup', { name: 'Theme' })
    expect(within(themeGroup).getByRole('radio', { name: 'System' })).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(within(themeGroup).getByRole('radio', { name: 'Dark' }))
    expect(props.onTheme).toHaveBeenCalledExactlyOnceWith('dark')

    const toggle = screen.getByRole('switch')
    expect(toggle).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(toggle)
    expect(props.onSound).toHaveBeenCalledExactlyOnceWith(false)

    const msgGroup = screen.getByRole('radiogroup', { name: 'New message sound' })
    fireEvent.click(within(msgGroup).getByRole('radio', { name: /Glass Furin/ }))
    expect(props.onChime).toHaveBeenCalledWith('finished', 'furin')
    expect(playChime).toHaveBeenCalledWith('finished', 'furin')

    const qGroup = screen.getByRole('radiogroup', { name: 'New question sound' })
    fireEvent.click(within(qGroup).getByRole('radio', { name: /Silver Handbell/ }))
    expect(props.onChime).toHaveBeenCalledWith('question', 'handbell')
    expect(playChime).toHaveBeenCalledWith('question', 'handbell')

    vi.mocked(playChime).mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Preview new message sound' }))
    expect(playChime).toHaveBeenCalledExactlyOnceWith('finished', 'zen_rin')

    vi.mocked(playChime).mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Preview new question sound' }))
    expect(playChime).toHaveBeenCalledExactlyOnceWith('question', 'zen_rin')
  })
})
