// Reconnect / connect a bank. Production redirect URLs must be HTTPS and this
// app is local http, so linking is paste-back: open the bank, do the SCA, land on
// a (dead) https://localhost page, paste that address here. About twice a year.
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import { queryKeys } from '../api/hooks'

export function BankLink({ institution, label = 'Reconnect' }: { institution: string; label?: string }) {
  const qc = useQueryClient()
  const [step, setStep] = useState<'idle' | 'paste'>('idle')
  const [url, setUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const start = async () => {
    setBusy(true)
    setError(null)
    try {
      const r = await api.bankSync.connect(institution)
      window.open(r.url, '_blank', 'noopener')
      setStep('paste')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  const finish = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api.bankSync.callback(url.trim())
      setStep('idle')
      setUrl('')
      await Promise.all(
        [queryKeys.bankSync(), queryKeys.attention()].map((queryKey) => qc.invalidateQueries({ queryKey })),
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  if (step === 'idle') {
    return (
      <span className="attention-inline">
        <button className="btn" onClick={start} disabled={busy}>{busy ? 'Opening…' : label}</button>
        {error && <span className="form-error">{error}</span>}
      </span>
    )
  }
  return (
    <form className="attention-inline" onSubmit={finish}>
      <input
        value={url}
        placeholder="Paste the address you landed on (https://localhost…)"
        onChange={(e) => setUrl(e.target.value)}
        aria-label="Address after approving at the bank"
        size={34}
      />
      <button className="btn primary" disabled={busy || !url.trim()}>{busy ? 'Linking…' : 'Finish'}</button>
      <button type="button" className="link-btn" onClick={() => setStep('idle')}>cancel</button>
      {error && <span className="form-error">{error}</span>}
    </form>
  )
}
