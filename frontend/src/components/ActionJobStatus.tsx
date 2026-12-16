/**
 * One durable control action job as a person reads it: what state it is in,
 * what it said, who started it and when. An interrupted job gets the plain
 * sentence that nobody knows whether the remote side finished.
 */
import { useTranslation } from 'react-i18next'

import type { ActionJob } from '../api/client'

const STATE_KEYS: Record<string, string> = {
  queued: 'actionJob.state.queued',
  running: 'actionJob.state.running',
  succeeded: 'actionJob.state.succeeded',
  failed: 'actionJob.state.failed',
  interrupted: 'actionJob.state.interrupted',
}

export function ActionJobStatus({ job }: { job: ActionJob }) {
  const { t, i18n } = useTranslation()
  const stateKey = STATE_KEYS[job.state] ?? 'actionJob.state.queued'
  const moment = job.finished_at ?? job.started_at ?? job.created_at
  const parsed = moment ? new Date(moment) : null
  const local = parsed && !Number.isNaN(parsed.getTime()) ? parsed.toLocaleString(i18n.language || undefined) : moment
  return (
    <div className="mt-3 rounded-lg border border-line p-3 text-sm" data-testid="action-job" data-state={job.state}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="chip font-medium" data-testid="action-job-state">
          {t(stateKey, { defaultValue: job.state })}
        </span>
        <span className="text-[12px] text-muted" data-testid="action-job-actor">
          {t('actionJob.actor', { actor: job.actor })}
        </span>
        {moment ? (
          <time className="text-[11.5px] text-faint" dateTime={moment} data-testid="action-job-time">
            {local}
          </time>
        ) : null}
      </div>
      {job.message ? (
        <p className="mt-2 text-[13px]" data-testid="action-job-message">
          {job.message}
        </p>
      ) : null}
      {job.state === 'interrupted' ? (
        <p className="mt-2 text-[12.5px] text-warn" role="status" data-testid="action-job-interrupted">
          {t('actionJob.interrupted')}
        </p>
      ) : null}
    </div>
  )
}
