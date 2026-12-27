import { X } from 'lucide-react'
import { useEffect, useState } from 'react'

import { errorMessage, forkChoices, type ForkChoice } from '../lib/api'
import { IconButton, LoadingHint, Modal } from './ui'

/** A local picker: choosing a fork point must not open a prompt on the source session. */
export function ForkPicker({ sessionId, onPick, onClose }: {
  sessionId: string
  onPick: (at: number) => void
  onClose: () => void
}) {
  const [choices, setChoices] = useState<ForkChoice[] | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let cancelled = false
    forkChoices(sessionId).then(
      (items) => { if (!cancelled) setChoices(items) },
      (exc) => { if (!cancelled) setError(errorMessage(exc)) },
    )
    return () => { cancelled = true }
  }, [sessionId])

  return (
    <Modal label="Fork session" onClose={onClose}>
      <header className="modal-head">
        <h2 className="grow">Fork session</h2>
        <IconButton icon={X} label="Close" onClick={onClose} />
      </header>
      <div className="fork-points">
        {error ? <p role="alert">{error}</p> : choices === null ? <LoadingHint>Loading replies…</LoadingHint>
          : choices.length === 0 ? <p>No completed replies to fork from.</p> : (
            <>
              <p>Choose the last reply to include in the new session.</p>
              <div className="prompt-choices">
                {choices.map(({ created_at, label }) => (
                  <button type="button" className="choice" key={created_at} onClick={() => onPick(created_at)}>{label}</button>
                ))}
              </div>
            </>
          )}
      </div>
    </Modal>
  )
}
