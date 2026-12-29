import { afterEach, expect, it, vi } from 'vitest'

afterEach(() => {
  history.replaceState(null, '', '/')
  localStorage.clear()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetModules()
})

it('exchanges a fragment secret once, with no secret in request URLs or browser history', async () => {
  history.replaceState(null, '', '/s/link_1/#test-token')
  const fetcher = vi.fn().mockResolvedValue({ ok: true })
  vi.stubGlobal('fetch', fetcher)
  const { exchangeShare } = await import('./share')
  await Promise.all([exchangeShare(), exchangeShare()])
  expect(location.hash).toBe('')
  expect(fetcher).toHaveBeenCalledTimes(1)
  expect(fetcher).toHaveBeenCalledWith('/s/link_1/api/exchange', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ token: 'test-token' }),
  }))
})

it('reuses the in-memory token after network and temporary HTTP failures without restoring the fragment', async () => {
  history.replaceState(null, '', '/s/link_1/#test-token')
  const fetcher = vi.fn().mockRejectedValueOnce(new TypeError('Network error'))
    .mockResolvedValueOnce({ ok: false, status: 503 }).mockResolvedValue({ ok: true })
  vi.stubGlobal('fetch', fetcher)
  const { exchangeShare } = await import('./share')
  await expect(exchangeShare()).rejects.toThrow('Network error')
  expect(location.hash).toBe('')
  await expect(exchangeShare()).rejects.toThrow('unavailable')
  await Promise.all([exchangeShare(), exchangeShare()])
  expect(fetcher.mock.calls).toHaveLength(3)
  for (const [url, init] of fetcher.mock.calls) {
    expect(url).toBe('/s/link_1/api/exchange')
    expect(init.body).toBe(JSON.stringify({ token: 'test-token' }))
  }
  expect(location.hash).toBe('')
  expect(localStorage.length).toBe(0)
  expect(sessionStorage.length).toBe(0)
})

it('aborts a stalled exchange and retries from memory with a new signal', async () => {
  vi.useFakeTimers()
  history.replaceState(null, '', '/s/link_1/?lang=en#test-token')
  const fetcher = vi.fn().mockImplementationOnce((_url, { signal }: RequestInit) => new Promise((_, reject) => {
    signal!.addEventListener('abort', () => reject(signal!.reason), { once: true })
  })).mockResolvedValueOnce({ ok: true })
  vi.stubGlobal('fetch', fetcher)
  const { exchangeShare } = await import('./share')
  const first = exchangeShare()
  expect(exchangeShare()).toBe(first)
  expect(location.href).toBe(`${location.origin}/s/link_1/?lang=en`)
  const failure = expect(first).rejects.toMatchObject({ name: 'AbortError' })
  await vi.advanceTimersByTimeAsync(20_000)
  await failure
  await exchangeShare()
  expect(fetcher).toHaveBeenCalledTimes(2)
  for (const [url, init] of fetcher.mock.calls) {
    expect(url).toBe('/s/link_1/api/exchange')
    expect(init).toMatchObject({ method: 'POST', redirect: 'error', body: JSON.stringify({ token: 'test-token' }) })
  }
  expect(fetcher.mock.calls[0][1].signal.aborted).toBe(true)
  expect(fetcher.mock.calls[1][1].signal.aborted).toBe(false)
  expect(vi.getTimerCount()).toBe(0)
  expect(location.hash).toBe('')
  expect(localStorage.length + sessionStorage.length).toBe(0)
})

it('does not retry a definitively rejected token', async () => {
  history.replaceState(null, '', '/s/link_1/#bad-token')
  const fetcher = vi.fn().mockResolvedValue({ ok: false, status: 403 })
  vi.stubGlobal('fetch', fetcher)
  const { exchangeShare, ShareRejected } = await import('./share')
  await expect(exchangeShare()).rejects.toBeInstanceOf(ShareRejected)
  await expect(exchangeShare()).rejects.toBeInstanceOf(ShareRejected)
  expect(fetcher).toHaveBeenCalledTimes(1)
  expect(location.hash).toBe('')
})

it('keeps API, download and terminal URLs and drafts in the guest namespace on reload', async () => {
  history.replaceState(null, '', '/s/link_1/')
  const fetcher = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ sessions: [] }) })
  vi.stubGlobal('fetch', fetcher)
  const { exchangeShare } = await import('./share')
  await exchangeShare()
  expect(fetcher).not.toHaveBeenCalled()
  const { listSessions, detachSession, rawFileUrl, uploadUrl, terminalSocketUrl } = await import('./api')
  await listSessions()
  await detachSession('target')
  expect(fetcher.mock.calls.map(([path]) => path)).toEqual(['/s/link_1/api/sessions', '/s/link_1/api/sessions/target/detach'])
  expect(rawFileUrl('target', 'file')).toBe('/s/link_1/api/sessions/target/raw?path=file')
  expect(uploadUrl('target', '', 'file', false)).toContain('/s/link_1/api/sessions/target/upload?')
  expect(terminalSocketUrl('target', 't')).toBe(`ws://${location.host}/s/link_1/api/sessions/target/terminals/t/ws`)
  localStorage.setItem('ene.draft.target', 'owner draft')
  const { store } = await import('./storage')
  expect(store.get('ene.draft.target')).toBeNull()
  store.set('ene.draft.target', 'guest draft')
  expect(localStorage.getItem('ene.draft.target')).toBe('owner draft')
})
