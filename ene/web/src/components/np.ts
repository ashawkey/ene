import type { Terminal } from '@xterm/xterm'
import { ClipboardPaste, Copy, SquareDashed } from 'lucide-react'
import type { MouseEvent } from 'react'

import { toast } from '../lib/toast'
import type { useContextMenu } from './ContextMenu'
import { copyText } from './ui'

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

function shortcut(event: KeyboardEvent) {
  if (event.isComposing || event.altKey || event.ctrlKey === event.metaKey) return null
  const key = event.key.toLowerCase()
  if ((event.metaKey && !event.shiftKey) || (event.ctrlKey && event.shiftKey)) {
    if (key === 'c') return 'copy'
    if (key === 'v') return 'paste'
  }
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

type Editor = { selection: string | typeof LARGE | typeof PENDING }

/** One np binding per xterm. Only a user gesture can move text across the clipboard boundary. */
export function attachNp(
  term: Terminal,
  live: () => boolean,
  visible: () => boolean,
  closeMenu: () => void,
) {
  let editor: Editor | null = null
  let dragging = false
  // Hidden terminals stay connected: track live selections, but don't allow actions.
  const current = () => editor && live() && visible() && term.buffer.active.type === 'alternate' ? editor : null

  const release = () => {
    dragging = false
    document.removeEventListener('mouseup', release, true)
    window.removeEventListener('blur', release)
  }
  // Replacing the object also cancels a pending menu paste, even if the user
  // switches back to this tab or starts a different np before the read resolves.
  function reset(start = false) {
    if (editor) closeMenu()
    release()
    editor = start ? { selection: '' } : null
  }
  const buffer = term.buffer.onBufferChange(() => reset())
  const osc = term.parser.registerOscHandler(777, (payload) => {
    if (!payload.startsWith('np;')) return false
    // Replay can restore editor mode, but never a historical selection.
    if (payload === 'np;start') reset(term.buffer.active.type === 'alternate')
    else if (payload === 'np;end') reset()
    else if (editor && live() && !dragging) {
      if (payload === 'np;large') editor.selection = LARGE
      else if (payload.startsWith('np;sel;')) editor.selection = decodeSelection(payload.slice(7))
    }
    return true
  })

  async function copy(active: Editor) {
    if (active !== current()) return
    // A forced xterm selection (e.g. Shift+drag) never reaches np.
    const selection = term.getSelection() || active.selection
    if (selection === PENDING) return toast('Selection is syncing. Try copying again when ready.', 'info')
    if (selection === LARGE) return toast('Selection exceeds 1 MiB. Select less text to copy.')
    if (!selection) return toast('No selection to copy.', 'info')
    const copied = await copyText(selection)
    // The plain HTTP fallback briefly focuses a temporary textarea.
    if (active === current()) term.focus()
    if (copied) toast('Copied selection.', 'success')
    else toast('Could not copy selection.')
  }

  async function paste(active: Editor) {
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

  function input(active: Editor, sequence: string) {
    if (active !== current()) return
    // Don't copy the previous selection while a selection-changing key is in flight.
    if (sequence !== '\x13') active.selection = '' // Save preserves the selection.
    term.input(sequence)
  }

  return {
    reset,
    hide() {
      if (!editor) return
      closeMenu()
      editor = { selection: dragging ? '' : editor.selection }
      release()
    },
    mouseDown(event: MouseEvent) {
      const active = current()
      if (!active) return
      if (event.button === 2) {
        // Don't send an SGR right click to the editor underneath the menu.
        event.preventDefault()
        event.stopPropagation()
      } else if (event.button === 0 && !event.shiftKey) {
        // Keep PENDING after release until np reports the new selection (or clear).
        active.selection = PENDING
        dragging = true
        document.addEventListener('mouseup', release, true)
        window.addEventListener('blur', release)
      }
    },
    contextMenu(event: MouseEvent<HTMLElement>, open: ReturnType<typeof useContextMenu>['open']) {
      const active = current()
      if (!active) return
      term.focus()
      open(event, 'np', [
        { label: 'Copy', icon: Copy, onSelect: () => void copy(active) },
        { label: 'Paste', icon: ClipboardPaste, onSelect: () => void paste(active) },
        { label: 'Select All', icon: SquareDashed, onSelect: () => input(active, '\x01') },
      ])
    },
    handleKey(event: KeyboardEvent) {
      const active = current()
      if (!active) return false
      const action = shortcut(event)
      if (!action) {
        if (event.type === 'keydown' && (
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
        if (action === 'copy') void copy(active)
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
