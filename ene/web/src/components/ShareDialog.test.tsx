import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import * as api from '../lib/api'
import type { SessionSummary } from '../lib/protocol'
import { session } from '../test-socket'
import { ShareDialog } from './ShareDialog'
import * as ui from './ui'

const first = { ...session('idle'), share_epoch: 'generation-one' }
const second = { ...first, id: 's2', name: 'Notes', share_epoch: 'generation-two' }
const share: api.Share = { id: 'link', mode: 'read', expires_at: 2000000000, session_ids: [first.id, second.id] }

function picker(sessions: SessionSummary[], initialId = first.id) {
  return <ShareDialog sessions={sessions} initialId={initialId} onClose={vi.fn()} />
}
const checkbox = (name: string) => screen.getByRole('checkbox', { name })
const createButton = () => screen.getByRole('button', { name: 'Create link' })

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

const row = (id: string) => within(screen.getByRole('button', { name: `Revoke link ${id}` }).closest('li')!)
const clickCreate = () => act(async () => fireEvent.click(createButton()))

it('keeps a copyable URL per created grant, but not after revocation or reopening the dialog', async () => {
  const another = { ...share, id: 'another' }
  const list = vi.spyOn(api, 'listShares').mockResolvedValue([])
  vi.spyOn(api, 'createShare').mockResolvedValueOnce({ ...share, token: 'one' }).mockResolvedValueOnce({ ...another, token: 'two' })
  vi.spyOn(api, 'revokeShare').mockResolvedValue({ ok: true })
  const copy = vi.spyOn(ui, 'copyText').mockResolvedValue(true)
  const view = render(<ShareDialog sessions={[first, second]} initialId={first.id} onClose={() => view.unmount()} />)
  await screen.findByText('No active links.')
  await clickCreate()
  await clickCreate()
  for (const [id, token] of [['link', 'one'], ['another', 'two']]) {
    const url = `${location.origin}/s/${id}/#${token}`
    expect(row(id).getByLabelText('New share link')).toHaveValue(url)
    await act(async () => fireEvent.click(row(id).getByRole('button', { name: 'Copy share link' })))
    expect(copy).toHaveBeenLastCalledWith(url)
  }
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Revoke link link' })))
  expect(screen.queryByDisplayValue(/#one$/)).toBeNull()
  expect(row('another').getByLabelText('New share link')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  list.mockResolvedValue([another])
  await act(async () => { render(picker([first, second])) })
  expect(row('another').queryByLabelText('New share link')).toBeNull()
})

it('reconciles an already-revoked link on 404 instead of leaving a copyable stale URL', async () => {
  const list = vi.spyOn(api, 'listShares').mockResolvedValue([])
  vi.spyOn(api, 'createShare').mockResolvedValue({ ...share, token: 'secret' })
  vi.spyOn(api, 'revokeShare').mockRejectedValue(new api.ApiError('Not found', 404))
  render(picker([first, second]))
  await screen.findByText('No active links.')
  await clickCreate()
  list.mockResolvedValue([{ ...share, id: 'elsewhere' }])
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Revoke link link' })))
  expect(screen.getByRole('button', { name: 'Revoke link elsewhere' })).toBeVisible()
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.queryByLabelText('New share link')).toBeNull()
})

it('revalidates on focus after an in-flight creation and ignores a superseded listing when visible', async () => {
  const list = vi.spyOn(api, 'listShares').mockResolvedValue([])
  let finishCreate!: (grant: api.Share & { token: string }) => void
  vi.spyOn(api, 'createShare').mockReturnValue(new Promise((resolve) => { finishCreate = resolve }))
  render(picker([first, second]))
  await screen.findByText('No active links.')
  fireEvent.click(createButton())
  fireEvent.focus(window)
  expect(list).toHaveBeenCalledTimes(1)
  let finishOldRead!: (items: api.Share[]) => void
  list.mockReturnValueOnce(new Promise((resolve) => { finishOldRead = resolve }))
  await act(async () => finishCreate({ ...share, token: 'secret' }))
  expect(list).toHaveBeenCalledTimes(2)
  expect(screen.queryByLabelText('New share link')).toBeNull()
  const trimmed = { ...share, session_ids: [first.id] }
  list.mockResolvedValue([trimmed])
  await act(async () => fireEvent(document, new Event('visibilitychange')))
  await act(async () => finishOldRead([]))
  expect(row('link').getByLabelText('New share link')).toHaveValue(`${location.origin}/s/link/#secret`)
  expect(row('link').queryByText(second.name)).toBeNull()
  // Losing the grant in a fresh snapshot must also forget its URL.
  list.mockResolvedValue([])
  await act(async () => fireEvent.focus(window))
  expect(screen.getByText('No active links.')).toBeVisible()
  list.mockResolvedValue([trimmed])
  await act(async () => fireEvent.focus(window))
  expect(row('link').queryByLabelText('New share link')).toBeNull()
})

it('removes expired links on their deadline and rejects expired rows in the refreshed list', async () => {
  vi.useFakeTimers()
  const soon = { ...share, expires_at: (Date.now() + 1000) / 1000 }
  const list = vi.spyOn(api, 'listShares').mockResolvedValue([])
  vi.spyOn(api, 'createShare').mockResolvedValue({ ...soon, token: 'secret' })
  await act(async () => { render(picker([first, second])) })
  await clickCreate()
  expect(row('link').getByLabelText('New share link')).toBeVisible()
  list.mockResolvedValue([soon, { ...share, id: 'still-active' }])
  await act(async () => vi.advanceTimersByTime(1000))
  expect(list).toHaveBeenCalledTimes(2)
  expect(screen.queryByRole('button', { name: 'Revoke link link' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Revoke link still-active' })).toBeVisible()
  expect(screen.queryByLabelText('New share link')).toBeNull()
})

it('does not preselect or allow selection of sessions without a usable epoch', async () => {
  vi.spyOn(api, 'listShares').mockResolvedValue([])
  const legacy = session('idle') // No share_epoch field in an older worker's summary.
  const unsupported = { ...second, share_epoch: '' }
  await act(async () => { render(picker([legacy, unsupported])) })
  for (const { name } of [legacy, unsupported]) {
    expect(checkbox(name)).not.toBeChecked()
    expect(checkbox(name)).toBeDisabled()
  }
  expect(createButton()).toBeDisabled()
})

it.each([false, true])('drops a checked session whose epoch changes without changing its ID or title (filtered out: %s)', async (hidden) => {
  vi.spyOn(api, 'listShares').mockResolvedValue([])
  const create = vi.spyOn(api, 'createShare').mockResolvedValue({ ...share, session_ids: [second.id], token: 'token' })
  const view = render(picker([first, second]))
  await screen.findByText('No active links.')
  expect(checkbox(first.name)).toBeChecked()
  fireEvent.click(checkbox(second.name))
  const search = screen.getByRole('searchbox', { name: 'Search sessions' })
  if (hidden) {
    fireEvent.change(search, { target: { value: second.name } })
    expect(screen.queryByRole('checkbox', { name: first.name })).toBeNull()
  }

  const replacement = { ...first, share_epoch: 'new-generation' }
  await act(async () => view.rerender(picker([replacement, second])))
  expect(checkbox(second.name)).toBeChecked()
  // Submit before clearing the filter: hidden checks still affect the request.
  await act(async () => fireEvent.click(createButton()))
  expect(create).toHaveBeenCalledExactlyOnceWith([second.id], 'read', { [second.id]: second.share_epoch })
  if (hidden) fireEvent.change(search, { target: { value: '' } })
  expect(checkbox(replacement.name)).not.toBeChecked()
  expect(checkbox(replacement.name)).toBeEnabled()
})

it.each(['removed', 'replaced'])('refreshes link memberships without losing the copyable URL when a member is %s', async (change) => {
  const expired = { ...share, id: 'old-link', session_ids: [second.id] }
  const list = vi.spyOn(api, 'listShares').mockResolvedValue([expired])
  vi.spyOn(api, 'createShare').mockResolvedValue({ ...share, token: 'once' })
  const copy = vi.spyOn(ui, 'copyText').mockResolvedValue(true)
  const view = render(picker([first, second]))
  await screen.findByRole('button', { name: 'Revoke link old-link' })
  fireEvent.click(checkbox(second.name))
  await act(async () => fireEvent.click(createButton()))
  const url = `${location.origin}/s/link/#once`
  expect(screen.getByLabelText('New share link')).toHaveValue(url)

  // The hub trimmed the surviving link and revoked the single-member link.
  list.mockClear().mockResolvedValue([{ ...share, session_ids: [first.id] }])
  const sessions = change === 'removed' ? [first] : [first, { ...second, share_epoch: 'new-generation' }]
  await act(async () => view.rerender(picker(sessions)))
  expect(list).toHaveBeenCalled()
  const links = within(screen.getByRole('region', { name: 'Active links' }))
  expect(links.queryByRole('button', { name: 'Revoke link old-link' })).toBeNull()
  const scope = within(links.getByRole('list', { name: 'Shared sessions' }))
  expect(scope.getAllByRole('listitem').map((item) => item.textContent)).toEqual([first.name])
  expect(links.getByLabelText('New share link')).toHaveValue(url)
  await act(async () => fireEvent.click(links.getByRole('button', { name: 'Copy share link' })))
  expect(copy).toHaveBeenCalledExactlyOnceWith(url)
})
