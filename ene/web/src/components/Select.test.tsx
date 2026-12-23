import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { Select } from './Select'

const OPTIONS = ['low', 'medium', 'high'].map((value) => ({ value }))

afterEach(() => vi.restoreAllMocks())

describe('select', () => {
  it('picks with the keyboard and keeps focus on the button', () => {
    const onChange = vi.fn()
    render(<Select label="Effort" value="medium" options={OPTIONS} onChange={onChange} />)
    const button = screen.getByRole('combobox', { name: 'Effort' })
    button.focus()
    fireEvent.keyDown(button, { key: 'ArrowDown' })
    expect(button).toHaveAttribute('aria-expanded', 'true')
    const active = () => document.getElementById(button.getAttribute('aria-activedescendant') ?? '')
    expect(active()).toHaveTextContent('medium')
    fireEvent.keyDown(button, { key: 'ArrowDown' })
    expect(active()).toHaveTextContent('high')
    fireEvent.keyDown(button, { key: 'l' })
    expect(active()).toHaveTextContent('low')
    fireEvent.keyDown(button, { key: 'Enter' })
    expect(onChange).toHaveBeenCalledExactlyOnceWith('low')
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(document.activeElement).toBe(button)
  })

  it('closes on Escape without picking, and on an outside click', () => {
    const onChange = vi.fn()
    render(<Select label="Effort" value="low" options={OPTIONS} onChange={onChange} />)
    const button = screen.getByRole('combobox', { name: 'Effort' })
    fireEvent.click(button)
    fireEvent.keyDown(button, { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.click(button)
    fireEvent.pointerDown(document.body)
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onChange).not.toHaveBeenCalled()
  })

  it('opens upwards when the button sits at the bottom of the screen', () => {
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(
      { left: 20, right: 120, top: window.innerHeight - 40, bottom: window.innerHeight - 12, width: 100, height: 28, x: 20, y: 0, toJSON: () => ({}) },
    )
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(120)
    render(<Select label="Effort" value="low" options={OPTIONS} onChange={() => {}} />)
    fireEvent.click(screen.getByRole('combobox', { name: 'Effort' }))
    const menu = screen.getByRole('listbox')
    expect(menu).toHaveAttribute('data-side', 'top')
    expect(menu.style.bottom).toBe('44px')
    expect(menu.style.top).toBe('')
  })
})
