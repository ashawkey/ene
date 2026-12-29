export class FakeSocket {
  static all: FakeSocket[] = []
  static OPEN = 1
  static CONNECTING = 0
  readyState = 0
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: ((event: { code: number }) => void) | null = null

  constructor(public url: string) {
    FakeSocket.all.push(this)
  }

  send() {}

  close() {
    this.readyState = 3
  }

  open() {
    this.readyState = 1
    this.onopen?.()
  }

  push(message: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(message) })
  }
}

export const control = () => FakeSocket.all.filter((socket) => !socket.url.includes('session=')).at(-1)!

export const session = (state: string) => ({
  id: 's1', title: 'one', name: 'one', cwd: '/work', model: 'm', host: '', conversation_id: 'c',
  preview: '', attached_by: 'web', state, watchers: 0, background: 0,
})
