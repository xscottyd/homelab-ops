/**
 * The fresh check of who is sitting at the browser before a control action.
 *
 * The server decides whether a second factor is on; the code field is always
 * shown as an optional field so the same dialog works in both cases. The
 * password and the code are never stored, logged or shown again: the only
 * answer kept is how long the confirmation lasts.
 */
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError, post } from '../api/client'
import { Dialog } from './ui'

export interface StepUpAnswer {
  expires_at: string
  seconds: number
}

const clock = (seconds: number): string => {
  const left = Math.max(0, Math.round(seconds))
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`
}

export function StepUpDialog({
  open,
  onConfirmed,
  onCancel,
}: {
  open: boolean
  /** Called once the server accepted the password (and code, when 2FA is on). */
  onConfirmed: (answer: StepUpAnswer) => void | Promise<void>
  onCancel: () => void
}) {
  const { t } = useTranslation()
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [answer, setAnswer] = useState<StepUpAnswer | null>(null)
  const [remaining, setRemaining] = useState<number | null>(null)
  // One press goes out; the ref catches the click that lands before the first is drawn.
  const going = useRef(false)
  const live = useRef(true)

  useEffect(() => {
    live.current = true
    return () => {
      live.current = false
    }
  }, [])

  useEffect(() => {
    if (!open) return
    setPassword('')
    setCode('')
    setError(null)
    setBusy(false)
    setAnswer(null)
    setRemaining(null)
    going.current = false
  }, [open])

  useEffect(() => {
    if (remaining === null || remaining <= 0) return
    const timer = window.setTimeout(() => {
      setRemaining((current) => (current === null ? null : Math.max(0, current - 1)))
    }, 1000)
    return () => window.clearTimeout(timer)
  }, [remaining])

  const message = (failure: unknown): string => {
    if (!(failure instanceof ApiError)) return t('errors.network')
    if (failure.code === 'bad_credentials') return t('auth.wrong')
    if (failure.code === 'bad_code') return t('auth.twoFactor.wrongCode')
    if (failure.code === 'too_many_attempts') return t('auth.throttled')
    if (failure.code === 'session_required') return t('stepUp.sessionRequired')
    if (failure.code === 'home_session') return t('stepUp.homeSession')
    if (failure.code === 'no_password') return t('stepUp.noPassword')
    return failure.message || t('stepUp.failed')
  }

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (!open || busy || going.current || !password.trim() || answer) return
    going.current = true
    setBusy(true)
    setError(null)
    void post<StepUpAnswer>('/auth/step-up', { password, code: code.trim() })
      .then((result) => {
        if (!live.current) return
        setAnswer(result)
        setRemaining(result.seconds)
        const expiresAt = Date.parse(result.expires_at)
        void Promise.resolve(onConfirmed(result)).catch(() => undefined)
        // The server's answer is the authority on the window; keep the parsed
        // deadline only to avoid a negative countdown if the clock differs.
        if (Number.isFinite(expiresAt)) {
          const fromDeadline = Math.max(0, Math.round((expiresAt - Date.now()) / 1000))
          if (Math.abs(fromDeadline - result.seconds) <= 5) setRemaining(fromDeadline)
        }
      })
      .catch((failure) => {
        if (live.current) setError(message(failure))
      })
      .finally(() => {
        going.current = false
        if (live.current) setBusy(false)
      })
  }

  const footer = answer ? undefined : (
    <>
      <button type="button" className="btn" onClick={onCancel}>
        {t('common.cancel')}
      </button>
      <button type="submit" form="step-up-form" className="btn btn-accent" disabled={busy || !password.trim()}>
        {t('stepUp.submit')}
      </button>
    </>
  )

  return (
    <Dialog open={open} onClose={onCancel} title={t('stepUp.title')} size="sm" alert footer={footer}>
      {answer ? (
        <div role="status" data-testid="step-up-confirmed" className="flex flex-col gap-1 text-sm">
          <p className="font-medium text-ok">{t('stepUp.confirmed', { time: clock(remaining ?? answer.seconds) })}</p>
          <p className="text-[11.5px] text-faint">{t('stepUp.expiresIn', { time: clock(remaining ?? answer.seconds) })}</p>
        </div>
      ) : (
        <form id="step-up-form" onSubmit={submit} className="flex flex-col gap-3">
          <p className="text-sm text-muted">{t('stepUp.body')}</p>
          <label htmlFor="step-up-password" className="flex flex-col gap-1 text-sm">
            <span className="text-muted">{t('stepUp.password')}</span>
            <input
              id="step-up-password"
              className="input"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </label>
          <label htmlFor="step-up-code" className="flex flex-col gap-1 text-sm">
            <span className="text-muted">{t('stepUp.code')}</span>
            <input
              id="step-up-code"
              className="input num"
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={40}
              placeholder={t('stepUp.codePlaceholder')}
              value={code}
              onChange={(event) => setCode(event.target.value)}
            />
            <span className="text-[11.5px] text-faint">{t('stepUp.codeHelp')}</span>
          </label>
          {error && (
            <p role="alert" data-testid="step-up-error" className="text-sm text-bad">
              {error}
            </p>
          )}
          <p className="text-[11.5px] text-faint">{t('stepUp.note')}</p>
        </form>
      )}
    </Dialog>
  )
}
