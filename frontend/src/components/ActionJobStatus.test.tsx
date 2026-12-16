/**
 * One action job as a person reads it: the state chip, the message, who
 * started it, the local time and the honest sentence for an interrupted job.
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import type { ActionJob } from '../api/client'
import { ActionJobStatus } from './ActionJobStatus'

const JOB: ActionJob = {
  id: 7,
  user_id: 1,
  actor: 'e2e-admin',
  integration_id: 2,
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

describe('ActionJobStatus', () => {
  it.each([
    ['queued', 'Queued'],
    ['running', 'Running'],
    ['succeeded', 'Succeeded'],
    ['failed', 'Failed'],
    ['interrupted', 'Interrupted'],
  ])('shows the %s state chip', (state, label) => {
    render(<ActionJobStatus job={{ ...JOB, state }} />)
    expect(screen.getByTestId('action-job')).toHaveAttribute('data-state', state)
    expect(screen.getByTestId('action-job-state')).toHaveTextContent(label)
  })

  it('shows the message, the actor and a local time', () => {
    render(<ActionJobStatus job={JOB} />)
    expect(screen.getByTestId('action-job-message')).toHaveTextContent('Container restart sent.')
    expect(screen.getByTestId('action-job-actor')).toHaveTextContent('e2e-admin')
    const time = screen.getByTestId('action-job-time')
    expect(time).toHaveAttribute('datetime', JOB.finished_at)
    expect(time.textContent?.trim()).not.toBe('')
  })

  it('says nobody knows whether the remote side finished an interrupted job', () => {
    render(<ActionJobStatus job={{ ...JOB, state: 'interrupted', message: '' }} />)
    expect(screen.getByTestId('action-job-interrupted')).toHaveTextContent(/Nobody knows whether the remote side finished/i)
  })

  it('leaves that sentence out for a finished job', () => {
    render(<ActionJobStatus job={JOB} />)
    expect(screen.queryByTestId('action-job-interrupted')).toBeNull()
  })
})
