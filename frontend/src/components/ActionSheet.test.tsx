/**
 * The sheet that asks before an action runs, and fills in the blanks a card
 * left for it.
 *
 * ⚠️ What matters most is what it must not do: send a pick nobody made, or send
 * the press without the values that were picked. Either one reaches the server
 * as a refusal at best and as a title in the wrong folder at worst.
 */
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, type ActionJob } from '../api/client'
import { ActionSheet, type PendingAction } from './ActionSheet'
import type { Action, Ask } from '../lib/types'
import { startingValue, unanswered } from '../lib/unanswered'

const FOLDERS: Ask = {
  name: 'root_folder_path', label: 'Target folder', kind: 'choice',
  options: [{ value: '/media/films-4k', label: '/media/films-4k' }, { value: '/media/kids-4k', label: '/media/kids-4k' }],
}
const PROFILE: Ask = { name: 'quality_profile_id', label: 'Quality profile', kind: 'choice', options: [{ value: '7', label: 'Ultra-HD' }] }

/** The sheet with its state kept the way the board keeps it. */
function Harness({
  action,
  onRun,
  link,
}: {
  action: Action
  onRun: (widgetId: number, action: Action, key: string) => void | Promise<unknown>
  link?: string
}) {
  const [pending, setPending] = useState<PendingAction | null>({
    widgetId: 3,
    action,
    values: Object.fromEntries(unanswered(action).map((blank) => [blank.name, startingValue(blank)])),
    link,
  })
  return <ActionSheet pending={pending} onChange={setPending} onCancel={() => setPending(null)} onRun={onRun} />
}

const confirmButton = () => screen.getByRole('button', { name: /confirm|bestätigen|ok/i })

describe('ActionSheet', () => {
  it('will not run while a list has nothing picked', async () => {
    const onRun = vi.fn()
    render(<Harness action={{ id: 'approve', label: 'Approve', params: { id: 13 }, asks: [FOLDERS] }} onRun={onRun} />)
    expect(confirmButton()).toBeDisabled()
    await userEvent.click(confirmButton())
    expect(onRun).not.toHaveBeenCalled()
  })

  it('does not start a list of several on its first entry', () => {
    render(<Harness action={{ id: 'approve', label: 'Approve', params: { id: 13 }, asks: [FOLDERS] }} onRun={vi.fn()} />)
    expect((screen.getByLabelText(/Target folder|Zielordner/) as HTMLSelectElement).value).toBe('')
  })

  it('starts a list of exactly one on that one', () => {
    render(<Harness action={{ id: 'approve', label: 'Approve', params: { id: 13 }, asks: [PROFILE] }} onRun={vi.fn()} />)
    expect((screen.getByLabelText(/Quality profile|Qualitätsprofil/) as HTMLSelectElement).value).toBe('7')
    expect(confirmButton()).toBeEnabled()
  })

  it('sends what was picked together with what the card offered', async () => {
    const onRun = vi.fn()
    render(<Harness action={{ id: 'approve', label: 'Approve', params: { id: 13 }, asks: [FOLDERS, PROFILE] }} onRun={onRun} />)
    await userEvent.selectOptions(screen.getByLabelText(/Target folder|Zielordner/), '/media/kids-4k')
    await userEvent.click(confirmButton())
    expect(onRun).toHaveBeenCalledTimes(1)
    const [widgetId, sent] = onRun.mock.calls[0] as [number, Action]
    expect(widgetId).toBe(3)
    // ⚠️ The id stays. Without it the server cannot match the press to the
    // row it was offered on and refuses it.
    expect(sent.params).toEqual({ id: 13, root_folder_path: '/media/kids-4k', quality_profile_id: '7' })
  })

  it('asks only for a plain confirmation when nothing is blank', async () => {
    const onRun = vi.fn()
    render(<Harness action={{ id: 'reject', label: 'Turn down', confirm: true, danger: true, params: { id: 13 } }} onRun={onRun} />)
    expect(screen.queryByRole('combobox')).toBeNull()
    await userEvent.click(confirmButton())
    // Red asks a second time (KARTEN-8): the first press only moves on.
    expect(onRun).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Turn down' }))
    expect((onRun.mock.calls[0] as [number, Action])[1].params).toEqual({ id: 13 })
  })
})

const JOB: ActionJob = {
  id: 9,
  user_id: 1,
  actor: 'e2e-admin',
  integration_id: 4,
  action: 'restart',
  target: '{"id":"000000000000"}',
  risk: 'destructive',
  state: 'succeeded',
  remote_task_id: '',
  message: 'Container restart sent.',
  log_excerpt: '',
  error_code: '',
  created_at: '2026-12-16T10:00:00+00:00',
  started_at: '2026-12-16T10:00:01+00:00',
  finished_at: '2026-12-16T10:00:02+00:00',
}

const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } })
const STEP_UP = { expires_at: new Date(Date.now() + 300_000).toISOString(), seconds: 300 }
const RESTART: Action = { id: 'restart', label: 'Restart', confirm: true, params: { id: '000000000000' } }

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('step-up before a control action', () => {
  it('opens the dialog on step_up_required and retries once with the same key, then shows the job', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/auth/step-up')) return json(STEP_UP)
      return json({}, 404)
    })
    vi.stubGlobal('fetch', fetchMock)
    const calls: [number, Action, string][] = []
    const onRun = vi.fn(async (widgetId: number, action: Action, key: string) => {
      calls.push([widgetId, action, key])
      if (calls.length === 1) throw new ApiError(403, 'step_up_required', 'Confirm your password before running this control action.')
      return { ok: true, message: 'Container restart sent.', job: JOB }
    })
    render(<Harness action={RESTART} onRun={onRun} link="https://docker.example.com" />)
    await userEvent.click(confirmButton())
    expect(await screen.findByRole('dialog', { name: 'Confirm your password' })).toBeInTheDocument()
    expect(onRun).toHaveBeenCalledTimes(1)
    await userEvent.type(screen.getByLabelText('Password'), 'the-password')
    await userEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    expect(await screen.findByTestId('action-job')).toHaveTextContent('Succeeded')
    expect(onRun).toHaveBeenCalledTimes(2)
    expect(calls[0][0]).toBe(3)
    expect(calls[1][0]).toBe(3)
    expect(calls[0][2]).toMatch(/^action-/)
    expect(calls[1][2]).toBe(calls[0][2])
    expect(calls[1][1].params).toEqual({ id: '000000000000' })
    expect(screen.getByTestId('action-job-message')).toHaveTextContent('Container restart sent.')
    expect(screen.getByTestId('action-job-actor')).toHaveTextContent('e2e-admin')
    expect(screen.getByTestId('action-native-link')).toHaveAttribute('href', 'https://docker.example.com')
  })

  it('shows the step_up_required sentence when the step-up is cancelled', async () => {
    const onRun = vi.fn(async () => {
      throw new ApiError(403, 'step_up_required', 'Confirm your password before running this control action.')
    })
    render(<Harness action={RESTART} onRun={onRun} />)
    await userEvent.click(confirmButton())
    await screen.findByRole('dialog', { name: 'Confirm your password' })
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(await screen.findByTestId('action-error')).toHaveTextContent('Confirm your password before running this control action.')
    expect(onRun).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['target_not_bound', 400, 'That target is no longer offered by this card. Refresh the board and try again.'],
    ['no_such_action', 400, 'This card is no longer offering that action.'],
    ['idempotency_key_required', 400, 'The action request was incomplete. Try again.'],
    ['control_needs_session', 403, 'Control actions need a signed-in browser session, not a kiosk or shared display.'],
    ['forbidden', 403, 'You may look at this board, but not act on it.'],
  ])('shows the %s refusal in the error area', async (code, status, wording) => {
    const onRun = vi.fn(async () => {
      throw new ApiError(status, code, 'server words')
    })
    render(<Harness action={RESTART} onRun={onRun} />)
    await userEvent.click(confirmButton())
    expect(await screen.findByTestId('action-error')).toHaveTextContent(wording)
  })

  it('shows the job of an adapter failure that carried one', async () => {
    const failed = { ...JOB, state: 'failed', message: 'Docker refused.', error_code: 'action_failed' }
    const onRun = vi.fn(async () => {
      throw new ApiError(400, 'action_failed', 'Docker refused.', undefined, { code: 'action_failed', message: 'Docker refused.', job: failed })
    })
    render(<Harness action={RESTART} onRun={onRun} />)
    await userEvent.click(confirmButton())
    expect(await screen.findByTestId('action-error')).toHaveTextContent('Docker refused.')
    expect(screen.getByTestId('action-job')).toHaveTextContent('Failed')
  })

  it('clears the pending action when the sheet is cancelled', async () => {
    render(<Harness action={RESTART} onRun={vi.fn()} />)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /cancel|abbrechen/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})
