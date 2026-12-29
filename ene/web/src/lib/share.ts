/** The public grant id scopes every guest request, including WS and file URLs.
 * After removing the fragment, keep the secret only in memory for a local retry.
 */
// Even a malformed id must go to the guest endpoints, not the owner's UI.
export const shareBase = /^\/s\/[^/]+/.exec(location.pathname)?.[0] ?? ''
export type ShareMode = 'read' | 'collab'
export type Share = { id: string; mode: ShareMode; expires_at: number; session_ids: string[] }

export class ShareRejected extends Error {}

const EXCHANGE_TIMEOUT = 20_000
let retryToken = ''
let exchange: Promise<void> | undefined
export function exchangeShare(): Promise<void> {
  // Share a single exchange across mounts (including React StrictMode).
  if (exchange) return exchange
  const token = location.hash.slice(1) || retryToken
  if (!shareBase || !token) return Promise.resolve()
  retryToken = ''
  if (location.hash) history.replaceState(history.state, '', location.pathname + location.search)
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), EXCHANGE_TIMEOUT)
  exchange = fetch(`${shareBase}/api/exchange`, {
    method: 'POST', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ token }),
  }).then((response) => {
    if (response.ok) return
    if ([400, 401, 403, 404, 410].includes(response.status)) throw new ShareRejected('Share link rejected.')
    throw new Error('Share exchange unavailable.')
  }).catch((error) => {
    if (!(error instanceof ShareRejected)) {
      retryToken = token
      exchange = undefined
    }
    throw error
  }).finally(() => window.clearTimeout(timer))
  return exchange
}
