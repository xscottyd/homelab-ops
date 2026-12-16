/**
 * The question an action asks before it runs: "sure?", and, when the card left
 * blanks, what to fill them with.
 *
 * One component for the board and the wall display. They used to carry the
 * same confirmation twice, and the day a card first needed a pick list only
 * one of the two would have learned it: a press on the wall would have gone
 * out with the blanks empty and come back refused.
 *
 * Under the question stands what the button would hit, where nexdeck knows
 * it (roadmap M3): streams that end, downloads that stop, lights a scene
 * switches. Asked when the question opens; without an answer it is left out.
 *
 * Packet P4.5 adds the step-up phase: a control action refused with
 * ``step_up_required`` asks for the password in StepUpDialog and then retries
 * once with the same Idempotency-Key. The returned job is shown in place, with
 * the link to the service's own page when the card has one.
 */
import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError, actionIdempotencyKey, post, type ActionAnswer, type ActionJob } from '../api/client'
import { actionFailureText } from '../lib/actionResult'
import { actionText } from '../lib/customCard'
import { factText, type Fact } from '../lib/assistant'
import { safeUrl } from '../lib/safeUrl'
import type { Action, Pressed } from '../lib/types'
import { numberProblem, unanswered } from '../lib/unanswered'
import { ActionJobStatus } from './ActionJobStatus'
import { StepUpDialog } from './StepUpDialog'
import { Confirm, Dialog } from './ui'

export interface PendingAction {
  widgetId: number
  action: Action
  /** What has been picked or typed for the blanks, by parameter name. */
  values: Record<string, string>
  /** The card's own address, when it has one; shown after the action completes. */
  link?: string
}

const ERROR_KEYS: Record<string, string> = {
  step_up_required: 'board.actionError.step_up_required',
  control_needs_session: 'board.actionError.control_needs_session',
  forbidden: 'board.actionError.forbidden',
  target_not_bound: 'board.actionError.target_not_bound',
  no_such_action: 'board.actionError.no_such_action',
  idempotency_key_required: 'board.actionError.idempotency_key_required',
}

function isAnswer(value: unknown): value is ActionAnswer {
  return Boolean(value && typeof value === 'object' && typeof (value as { message?: unknown }).message === 'string')
}

export function ActionSheet({
  pending,
  onChange,
  onCancel,
  onRun,
}: {
  pending: PendingAction | null
  onChange: (next: PendingAction) => void
  onCancel: () => void
  /** Gives back the pending request when there is one; the sheet stays shut until it is answered. */
  onRun: (widgetId: number, action: Action, idempotencyKey: string) => Pressed
}) {
  const { t, i18n } = useTranslation()
  const blanks = pending ? unanswered(pending.action) : []
  const [facts, setFacts] = useState<Fact[]>([])
  // One string, so the question is asked again only when the button changes.
  const asked = pending ? JSON.stringify([pending.widgetId, pending.action.id, pending.action.params ?? {}]) : ''
  useEffect(() => {
    setFacts([])
    if (!asked) return
    const [widgetId, actionId, params] = JSON.parse(asked) as [number, string, Record<string, unknown>]
    let dropped = false
    void post<{ impact: Fact[] }>(`/widgets/${widgetId}/actions/${actionId}/impact`, { params })
      .then((answer) => {
        if (!dropped) setFacts(answer.impact)
      })
      .catch(() => undefined)
    return () => {
      dropped = true
    }
  }, [asked])
  // The second question of a dangerous action: asked after the first is answered, and asked again for the next press.
  const [sure, setSure] = useState(false)
  // ⚠️ One press goes out. The ref catches the second click that lands before the first is drawn.
  const [running, setRunning] = useState(false)
  const going = useRef(false)
  const [stepUp, setStepUp] = useState(false)
  const [error, setError] = useState<{ code: string; text: string } | null>(null)
  const [failedJob, setFailedJob] = useState<ActionJob | null>(null)
  const [completed, setCompleted] = useState<{ message: string; job?: ActionJob } | null>(null)
  // One attempt has one key; the retry after step-up reuses it, a new press gets a new one.
  const attemptKey = useRef<string | null>(null)
  const retried = useRef(false)
  const closed = pending === null
  useEffect(() => {
    setSure(false)
    setStepUp(false)
    setError(null)
    setFailedJob(null)
    setCompleted(null)
    setRunning(false)
    going.current = false
    attemptKey.current = null
    retried.current = false
  }, [asked, closed])
  // ⚠️ A number outside its range is as unfinished as an empty field: it never
  // goes out, and the field says why.
  const incomplete =
    pending !== null &&
    blanks.some((blank) => {
      const value = String(pending.values[blank.name] ?? '')
      return !value.trim() || numberProblem(blank, value) !== null
    })

  const actionToRun = (current: PendingAction): Action => {
    // A number goes out as a number, not as the text that was typed.
    const typed = Object.fromEntries(
      Object.entries(current.values).map(([name, text]) => [
        name,
        blanks.find((blank) => blank.name === name)?.kind === 'number' ? Number(text) : text,
      ]),
    )
    return { ...current.action, params: { ...(current.action.params ?? {}), ...typed } }
  }

  const failure = (thing: unknown, fromStepUp: boolean) => {
    if (thing instanceof ApiError && thing.code === 'step_up_required' && !fromStepUp && !retried.current) {
      setError(null)
      setStepUp(true)
      return
    }
    if (thing instanceof ApiError) {
      const key = ERROR_KEYS[thing.code]
      setError({ code: thing.code, text: key ? t(key) : actionFailureText(t, i18n.language ?? 'en', thing) })
      if (thing.job) setFailedJob(thing.job)
      return
    }
    setError({ code: 'error', text: actionFailureText(t, i18n.language ?? 'en', thing) })
  }

  const begin = (fromStepUp: boolean) => {
    if (!pending || going.current) return
    const current = pending
    if (!attemptKey.current) attemptKey.current = actionIdempotencyKey()
    const key = attemptKey.current
    if (fromStepUp) retried.current = true
    setError(null)
    setFailedJob(null)
    setCompleted(null)
    let result: Pressed
    try {
      result = onRun(current.widgetId, actionToRun(current), key)
    } catch (thing) {
      if (fromStepUp) setStepUp(false)
      failure(thing, fromStepUp)
      return
    }
    if (!result || typeof (result as PromiseLike<unknown>).then !== 'function') {
      if (fromStepUp) setStepUp(false)
      return
    }
    going.current = true
    setRunning(true)
    Promise.resolve(result)
      .then(
        (value) => {
          if (isAnswer(value)) setCompleted({ message: value.message, job: value.job })
          if (fromStepUp) setStepUp(false)
        },
        (thing) => {
          if (fromStepUp) setStepUp(false)
          failure(thing, fromStepUp)
        },
      )
      .finally(() => {
        going.current = false
        setRunning(false)
      })
  }

  if (pending && stepUp) {
    return (
      <StepUpDialog
        open
        onConfirmed={() => {
          begin(true)
        }}
        onCancel={() => {
          setStepUp(false)
          setError({ code: 'step_up_required', text: t('board.actionError.step_up_required') })
        }}
      />
    )
  }

  if (pending && completed) {
    const href = safeUrl(pending.link)
    const job = completed.job ? { ...completed.job, message: completed.job.message || completed.message } : undefined
    return (
      <Dialog
        open
        onClose={onCancel}
        title={actionText(pending.action, pending.action.label)}
        size="sm"
        alert
        footer={
          <button type="button" className="btn btn-accent" onClick={onCancel}>
            {t('common.done')}
          </button>
        }
      >
        {job ? (
          <ActionJobStatus job={job} />
        ) : (
          <p className="text-sm" role="status" data-testid="action-completed">
            {completed.message}
          </p>
        )}
        {href && (
          <a
            className="mt-3 inline-flex items-center gap-1.5 text-[12.5px] text-accent hover:underline"
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            data-testid="action-native-link"
          >
            {t('board.openInService')}
          </a>
        )}
      </Dialog>
    )
  }

  return (
    <Confirm
      open={pending !== null}
      title={pending ? (sure ? t('board.reallyTitle') : `${actionText(pending.action, pending.action.label)}?`) : ''}
      body={
        pending && sure
          ? t('board.reallyBody', { name: actionText(pending.action, pending.action.label) })
          : blanks.length
            ? t('board.chooseBeforeAction')
            : t('board.confirmAction')
      }
      danger={pending?.action.danger}
      confirmLabel={pending && sure ? actionText(pending.action, pending.action.label) : undefined}
      confirmDisabled={incomplete || running}
      onCancel={onCancel}
      onConfirm={() => {
        if (!pending || incomplete || going.current) return
        // ⚠️ Red means two presses: the first one only asks again, with the button's own name on it.
        if (pending.action.danger && !sure) {
          setSure(true)
          return
        }
        begin(false)
      }}
    >
      {!sure && facts.length > 0 && (
        <ul className="mt-2 text-[12.5px] text-muted" data-testid="action-impact">
          {facts.map((fact, index) => (
            <li key={index}>{factText(t, fact)}</li>
          ))}
        </ul>
      )}
      {pending && !sure && blanks.length > 0 && (
        <div className="flex flex-col gap-3 mt-3">
          {blanks.map((blank) => {
            const value = pending.values[blank.name] ?? ''
            const set = (next: string) => onChange({ ...pending, values: { ...pending.values, [blank.name]: next } })
            const wrong = numberProblem(blank, value)
            return (
              <label key={blank.name} className="flex flex-col gap-1 text-sm">
                <span className="text-muted">{actionText(pending.action, blank.label)}</span>
                {blank.kind === 'choice' ? (
                  <select className="input" value={value} onChange={(event) => set(event.target.value)}>
                    {/* ⚠️ No silent first entry. "Nobody chose" must not turn
                        into a folder a title then lands in. */}
                    <option value="" disabled>
                      {t('board.pickOne')}
                    </option>
                    {(blank.options ?? []).map((one) => (
                      <option key={one.value} value={one.value}>
                        {one.label}
                      </option>
                    ))}
                  </select>
                ) : blank.kind === 'number' ? (
                  <>
                    <input
                      className="input"
                      type="number"
                      inputMode="decimal"
                      value={value}
                      min={blank.min}
                      max={blank.max}
                      step={blank.step ?? 'any'}
                      placeholder={blank.placeholder || undefined}
                      aria-invalid={wrong ? true : undefined}
                      onChange={(event) => set(event.target.value)}
                    />
                    {wrong && (
                      <span className="text-bad text-xs" role="alert">
                        {t(`board.number.${wrong}`, { min: blank.min, max: blank.max, step: blank.step, from: blank.min ?? 0 })}
                      </span>
                    )}
                  </>
                ) : (
                  <input
                    className="input"
                    type="text"
                    value={value}
                    placeholder={blank.placeholder || undefined}
                    maxLength={blank.max_length || undefined}
                    onChange={(event) => set(event.target.value)}
                  />
                )}
              </label>
            )
          })}
        </div>
      )}
      {error && (
        <p className="mt-3 text-sm text-bad" role="alert" data-testid="action-error">
          {error.text}
        </p>
      )}
      {failedJob && <ActionJobStatus job={failedJob} />}
    </Confirm>
  )
}
