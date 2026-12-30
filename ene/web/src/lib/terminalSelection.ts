import type { Terminal } from '@xterm/xterm'
import { ClipboardPaste, Copy, SquareDashed } from 'lucide-react'
import type { MouseEvent } from 'react'

import type { MenuEntry, useContextMenu } from '../components/ContextMenu'
import { copyText } from '../components/ui'
import { isApple } from './platform'
import { toast } from './toast'

const LIMIT = 1024 * 1024
const LARGE = Symbol('large')
const PENDING = Symbol('pending')

function decodeSelection(payload: string) {
  if (payload.length > 4 * Math.ceil(LIMIT / 3)) return LARGE
  try {
    const raw = atob(payload)
    if (raw.length > LIMIT) return LARGE
    const bytes = new Uint8Array(raw.length)
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i)
    return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
  } catch {
    return ''
  }
}

function shortcut(event: KeyboardEvent, editKeys: boolean) {
  if (event.isComposing || event.altKey || event.ctrlKey === event.metaKey) return null
  const key = event.key.toLowerCase()
  if ((event.metaKey && !event.shiftKey) || (event.ctrlKey && event.shiftKey)) {
    if (key === 'c' || event.code === 'KeyC') return 'copy'
    if (key === 'v') return 'paste'
  }
  if (!editKeys) return null
  if (event.shiftKey) return key === 'z' ? '\x19' : null
  switch (key) {
    case 'c': return '\x03'
    case 'q': return event.ctrlKey ? '\x11' : null
    case 's': return '\x13'
    case 'a': return '\x01'
    case 'f': return '\x06'
    case 'z': return '\x1a'
    case 'y': return '\x19'
    case 'arrowleft': return event.metaKey ? '\x1b[H' : null
    case 'arrowright': return event.metaKey ? '\x1b[F' : null
    default: return null
  }
}

type SelectionSession = {
  editKeys: boolean
  appMenu: boolean
  copyKey: boolean
  native: boolean
  selection: string | typeof LARGE | typeof PENDING
}

/** OSC 777 selection reports cache text only. Clipboard access requires a user gesture. */
export function attachTerminalSelection(
  term: Terminal,
  live: () => boolean,
  visible: () => boolean,
  closeMenu: () => void,
) {
  let session: SelectionSession | null = null
  let pressed = false
  // Hidden terminals stay connected: track live selections, but don't allow actions.
  const current = () => session && live() && visible() && term.buffer.active.type === 'alternate' ? session : null

  // An OSC 52 response is broadcast to every viewer. Only accept it in
  // the focused terminal after a local gesture, once, and never on replay.
  let copyUntil = 0
  let menuOpened = false
  function cancelCopy() {
    copyUntil = 0
    window.removeEventListener('blur', cancelCopy)
    term.textarea?.removeEventListener('blur', cancelCopy)
  }
  function allowCopy() {
    copyUntil = performance.now() + 1500
    window.addEventListener('blur', cancelCopy)
    term.textarea?.addEventListener('blur', cancelCopy)
  }
  const release = (event?: Event) => {
    if (event?.type === 'mouseup' && (event as globalThis.MouseEvent).button !== 0) return
    pressed = false
    document.removeEventListener('mouseup', release, true)
    window.removeEventListener('blur', release)
  }
  // Replacing the session also cancels outstanding menu reads across a restart or tab switch.
  function reset() {
    cancelCopy()
    if (session) closeMenu()
    release()
    menuOpened = false
    session = null
  }
  const buffer = term.buffer.onBufferChange(reset)
  const osc = term.parser.registerOscHandler(777, (payload) => {
    // Replay can restore the profile, but never a historical selection.
    if (payload === 'selection;begin' || payload === 'selection;begin;edit-keys') {
      reset()
      if (term.buffer.active.type === 'alternate') {
        session = {
          editKeys: payload === 'selection;begin;edit-keys', selection: '',
          appMenu: false, copyKey: false, native: false,
        }
      }
      return true
    }
    if (payload === 'selection;end') {
      reset()
      return true
    }
    if (!session) return false
    if (payload === 'selection;app-menu') {
      session.appMenu = true
      return true
    }
    if (payload === 'selection;copy-key') {
      session.copyKey = true
      return true
    }
    if (!live() || pressed) return false
    if (payload === 'selection;clear') session.selection = ''
    else if (payload === 'selection;large') session.selection = LARGE
    else if (payload.startsWith('selection;set;')) {
      session.selection = decodeSelection(payload.slice('selection;set;'.length))
    } else return false
    return true
  })

  async function write(active: SelectionSession, text: string) {
    const copied = await copyText(text)
    // The plain HTTP fallback briefly focuses a temporary textarea.
    if (active !== current()) return
    if (document.activeElement === document.body) term.focus()
    if (copied) toast('Copied selection.', 'success')
    else toast('Could not copy selection.')
  }

  function copy(active: SelectionSession) {
    if (active !== current()) return
    // A forced terminal selection (e.g. Shift+drag) never reaches the application.
    const native = active.native && term.getSelection()
    // The application processes this fixed CSI-u Ctrl+Shift+C after all
    // preceding mouse and keyboard events. Never guess from an old snapshot.
    if (!native && !pressed && active.copyKey) {
      term.focus()
      allowCopy()
      term.input('\x1b[99;6u')
      return
    }
    const selection = native || active.selection
    if (selection === PENDING) return toast('Selection is syncing. Try copying again when ready.', 'info')
    if (selection === LARGE) return toast('Selection exceeds 1 MiB. Select less text to copy.')
    if (!selection) return toast('No selection to copy.', 'info')
    void write(active, selection)
  }

  async function paste(active: SelectionSession) {
    if (active !== current()) return
    let text: string
    try {
      text = await navigator.clipboard.readText()
    } catch {
      if (active === current()) {
        term.focus()
        toast('Use Cmd+V or Ctrl+Shift+V to paste.', 'info')
      }
      return
    }
    if (active !== current() || !text) return
    // Parse any queued exit / buffer switch before injecting asynchronous input.
    term.write('', () => {
      if (active !== current()) return
      active.selection = ''
      term.focus()
      term.paste(text)
    })
  }

  function input(active: SelectionSession, sequence: string) {
    if (active !== current()) return
    // Don't copy the previous selection while a selection-changing key is in flight.
    if (sequence !== '\x13') active.selection = '' // Save preserves the selection.
    term.input(sequence)
  }

  return {
    reset,
    // An application's own Copy item can use OSC 52. Give it the same
    // HTTP fallback and visible success/failure as keyboard copy.
    copyRequest(text: string) {
      if (!session?.appMenu && !session?.copyKey) return false
      const active = current()
      if (active && document.activeElement === term.textarea && performance.now() < copyUntil) {
        cancelCopy()
        void write(active, text)
      }
      return true
    },
    hide() {
      cancelCopy()
      menuOpened = false
      if (!session) return
      closeMenu()
      session = { ...session, selection: pressed ? '' : session.selection }
      release()
    },
    mouseDown(event: MouseEvent) {
      const active = current()
      if (!active) return
      cancelCopy()
      if (event.button === 2) {
        if (active.appMenu) {
          menuOpened = true
          return // xterm forwards the normal mouse report
        }
        // Don't send an SGR right click to the application underneath the menu.
        event.preventDefault()
        event.stopPropagation()
      } else if (event.button === 0) {
        // Match xterm's native selection override. Even a stationary click
        // can select a new word/line; require a fresh report on release.
        active.native = isApple() ? event.altKey && !!term.options.macOptionClickForcesSelection : event.shiftKey
        if (active.native) return
        if (menuOpened) allowCopy()
        menuOpened = false
        term.clearSelection()
        pressed = true
        active.selection = PENDING
        document.addEventListener('mouseup', release, true)
        window.addEventListener('blur', release)
      }
    },
    contextMenu(event: MouseEvent<HTMLElement>, open: ReturnType<typeof useContextMenu>['open']) {
      const active = current()
      if (!active) return
      term.focus()
      if (active.appMenu) {
        event.preventDefault()
        event.stopPropagation()
        return
      }
      const items: MenuEntry[] = [
        { label: 'Copy', icon: Copy, onSelect: () => void copy(active) },
        { label: 'Paste', icon: ClipboardPaste, onSelect: () => void paste(active) },
      ]
      if (active.editKeys) items.push({ label: 'Select All', icon: SquareDashed, onSelect: () => input(active, '\x01') })
      open(event, 'Terminal selection', items)
    },
    handleKey(event: KeyboardEvent) {
      const active = current()
      if (!active) return false
      const action = shortcut(event, active.editKeys)
      if (event.type === 'keydown' && !['Control', 'Shift', 'Meta'].includes(event.key)) {
        cancelCopy()
        // Apps may bind their own control keys or confirm a command/menu
        // with Enter. Don't map those keys here or assume any app's bindings.
        if ((active.copyKey || active.appMenu) && !action && (event.key === 'Enter' || event.ctrlKey)) allowCopy()
        if (!['ArrowDown', 'ArrowUp'].includes(event.key)) menuOpened = active.appMenu && event.key === 'Enter'
      }
      if (!action) {
        if (active.editKeys && event.type === 'keydown' && (
          (event.key.length === 1 && !event.metaKey && !event.ctrlKey && !event.altKey)
          || /^(Arrow(Left|Right|Up|Down)|Home|End|Backspace|Delete|Enter|Escape)$/.test(event.key)
        )) active.selection = ''
        return false
      }
      // Bypass xterm's key translation but allow the browser's native paste
      // event through to xterm, which applies bracketed paste even on HTTP.
      if (action === 'paste') {
        if (event.type === 'keydown') active.selection = ''
        return true
      }
      event.preventDefault()
      if (event.type === 'keydown') {
        // A second interrupt can confirm discarding edits. Require a new press.
        if (event.repeat && (action === '\x03' || action === '\x11')) return true
        if (action === 'copy') copy(active)
        else input(active, action)
      }
      return true
    },
    dispose() {
      reset()
      buffer.dispose()
      osc.dispose()
    },
  }
}
