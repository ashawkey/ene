import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { StrictMode } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { control, FakeSocket } from './test-socket'

// App and its API clients resolve their namespace once per document.
async function boot() {
  vi.resetModules()
  const { default: App } = await import('./App')
  return act(async () => render(<StrictMode><App /></StrictMode>))
}

beforeEach(() => {
  FakeSocket.all = []
  vi.stubGlobal('WebSocket', FakeSocket)
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  history.replaceState(null, '', '/')
})

it('recovers from a stalled exchange without opening a socket until the guest retries', async () => {
  vi.useFakeTimers()
  history.replaceState(null, '', '/s/grant/#memory-only')
  const fetcher = vi.fn().mockImplementationOnce((_url, { signal }: RequestInit) => new Promise((_, reject) => {
    signal!.addEventListener('abort', () => reject(signal!.reason), { once: true })
  })).mockResolvedValueOnce({ ok: true })
  vi.stubGlobal('fetch', fetcher)
  await boot()
  expect(location.hash).toBe('')
  await act(async () => vi.advanceTimersByTimeAsync(20_000))
  expect(screen.getByRole('alert')).not.toHaveTextContent('memory-only')
  expect(fetcher).toHaveBeenCalledTimes(1)
  expect(FakeSocket.all).toEqual([])
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Retry' })))
  expect(fetcher).toHaveBeenCalledTimes(2)
  expect(FakeSocket.all.map((s) => s.url)).toEqual([`ws://${location.host}/s/grant/api/ws`])
})

it('reboots and exchanges the original fragment again on same-tab navigation', async () => {
  const original = '/s/grant/#test-secret'
  history.replaceState(null, '', original)
  const fetcher = vi.fn().mockResolvedValue({ ok: true })
  vi.stubGlobal('fetch', fetcher)
  const reload = vi.fn()
  // jsdom cannot navigate; observe the reload request and model the fresh document below.
  vi.stubGlobal('location', { ...location, get hash() { return document.location.hash }, reload })
  const first = await boot()
  expect(location.hash).toBe('')
  expect(fetcher).toHaveBeenCalledTimes(1)
  act(() => control().onclose?.({ code: 4403 }))
  expect(screen.getByRole('alert')).toHaveTextContent(/reopen the original share link/i)
  fireEvent(window, new HashChangeEvent('hashchange'))
  expect(reload).not.toHaveBeenCalled()
  history.replaceState(null, '', original)
  fireEvent(window, new HashChangeEvent('hashchange'))
  expect(reload).toHaveBeenCalledTimes(1)
  expect(document.location.pathname + location.hash).toBe(original)
  first.unmount()
  fireEvent(window, new HashChangeEvent('hashchange'))
  expect(reload).toHaveBeenCalledTimes(1)
  await boot()
  expect(fetcher.mock.calls).toHaveLength(2)
  for (const [url, init] of fetcher.mock.calls) {
    expect(url).toBe('/s/grant/api/exchange')
    expect(init.body).toBe(JSON.stringify({ token: 'test-secret' }))
  }
  expect(FakeSocket.all.map((s) => s.url)).toEqual(Array(2).fill(`ws://${location.host}/s/grant/api/ws`))
  expect(location.hash).toBe('')
  expect(JSON.stringify([localStorage, sessionStorage, history.state])).not.toContain('test-secret')
})

it('does not treat an owner hash navigation as a guest exchange', async () => {
  history.replaceState(null, '', '/')
  const reload = vi.fn()
  vi.stubGlobal('location', { ...location, get hash() { return document.location.hash }, reload })
  const fetcher = vi.fn()
  vi.stubGlobal('fetch', fetcher)
  await boot()
  history.replaceState(null, '', '/#heading')
  fireEvent(window, new HashChangeEvent('hashchange'))
  expect(reload).not.toHaveBeenCalled()
  expect(fetcher).not.toHaveBeenCalled()
})
