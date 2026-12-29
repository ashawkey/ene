import { shareBase } from './share'

// A share opened beside the owner's tab must not overwrite its drafts, active
// session, or sidebar preferences (all tabs otherwise share localStorage).
const scopedKey = (key: string) => shareBase ? `${shareBase}:${key}` : key

/** localStorage that never throws (private mode, blocked storage, quotas). */
export const store = {
  get(key: string): string | null {
    try {
      return window.localStorage.getItem(scopedKey(key))
    } catch {
      return null
    }
  },
  set(key: string, value: string | null) {
    try {
      if (value === null || value === '') window.localStorage.removeItem(scopedKey(key))
      else window.localStorage.setItem(scopedKey(key), value)
    } catch {
      // Ignore: drafts and preferences are conveniences.
    }
  },
}
