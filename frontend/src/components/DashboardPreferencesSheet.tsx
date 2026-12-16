import { useQueryClient } from '@tanstack/react-query'
import { ArrowDown, ArrowUp, GripVertical, Map, ScanLine, Signal } from 'lucide-react'
import { useEffect, useState, type DragEvent } from 'react'
import { useTranslation } from 'react-i18next'

import { ApiError, put } from '../api/client'
import {
  movePage,
  normalisePreferences,
  resetPreferences,
  setPageHidden,
  type DashboardPreferences,
  type OverviewLayout,
} from '../lib/dashboardPreferences'
import type { PageView } from '../lib/types'
import { Dialog } from './ui'

interface Props {
  open: boolean
  slug: string
  pages: PageView[]
  preferences: DashboardPreferences
  onClose: () => void
  onSaved: (preferences: DashboardPreferences) => void
}

const LAYOUTS = [
  { id: 'focus', icon: ScanLine, label: 'Focus', help: 'Exceptions, alerts and a small KPI band.' },
  { id: 'signal', icon: Signal, label: 'Signal', help: 'KPIs, activity, network and one spotlight.' },
  { id: 'topology', icon: Map, label: 'Map', help: 'Dependencies and problems in context.' },
] as const

/** Per-account page order, visibility, landing page and Overview composition. */
export function DashboardPreferencesSheet({ open, slug, pages, preferences, onClose, onSaved }: Props) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [draft, setDraft] = useState<DashboardPreferences>(preferences)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [dragged, setDragged] = useState<number | null>(null)

  useEffect(() => {
    if (!open) return
    setDraft(normalisePreferences(pages, preferences))
    setError('')
    setDragged(null)
  }, [open, pages, preferences])

  const change = (next: DashboardPreferences) => {
    setDraft(next)
    setError('')
  }

  const moveTo = (sourceId: number, targetId: number) => {
    if (sourceId === targetId) return
    const order = draft.page_order.filter((id) => id !== sourceId)
    order.splice(order.indexOf(targetId), 0, sourceId)
    change({ ...draft, page_order: order })
  }

  const hide = (pageId: number, value: boolean) => {
    try {
      change(setPageHidden(draft, pageId, value))
    } catch {
      setError(t('dashboard.lastVisible', { defaultValue: 'Keep at least one page visible.' }))
    }
  }

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      const cleaned = normalisePreferences(pages, draft)
      const answer = await put<DashboardPreferences>(`/boards/${slug}/preferences`, cleaned)
      queryClient.setQueryData(['dashboard-preferences', slug], answer)
      onSaved(answer)
      onClose()
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : t('dashboard.saveFailed', { defaultValue: 'The preferences could not be saved.' }))
    } finally {
      setSaving(false)
    }
  }

  const drop = (event: DragEvent<HTMLLIElement>, targetId: number) => {
    event.preventDefault()
    if (dragged !== null) moveTo(dragged, targetId)
    setDragged(null)
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title={t('dashboard.title', { defaultValue: 'Pages and Overview layout' })}
      size="lg"
      footer={
        <div className="flex w-full flex-wrap items-center justify-end gap-2">
          <button type="button" className="btn mr-auto" onClick={() => change(resetPreferences(pages))} disabled={saving}>
            {t('dashboard.reset', { defaultValue: 'Reset defaults' })}
          </button>
          <button type="button" className="btn" onClick={onClose} disabled={saving}>
            {t('common.cancel')}
          </button>
          <button type="button" className="btn btn-accent" onClick={() => void save()} disabled={saving}>
            {saving ? t('dashboard.saving', { defaultValue: 'Saving…' }) : t('common.save')}
          </button>
        </div>
      }
    >
      <p className="text-sm text-muted mb-4">
        {t('dashboard.help', { defaultValue: 'Your choices are saved to your account. Hidden pages still open from direct and contextual links.' })}
      </p>
      {error && <p className="mb-3 rounded-lg border border-bad/40 px-3 py-2 text-sm text-bad" role="alert">{error}</p>}

      <fieldset>
        <legend className="text-sm font-semibold mb-2">{t('dashboard.layout', { defaultValue: 'Overview layout' })}</legend>
        <div className="grid gap-2 md:grid-cols-3">
          {LAYOUTS.map(({ id, icon: Icon, label, help }) => (
            <label
              key={id}
              className={`flex min-h-20 cursor-pointer items-start gap-3 rounded-xl border p-3 ${draft.overview_layout === id ? 'border-[var(--nd-accent)] bg-accent-soft' : 'border-line'}`}
            >
              <input
                type="radio"
                name="overview-layout"
                className="mt-1 accent-[var(--nd-accent)]"
                checked={draft.overview_layout === id}
                onChange={() => change({ ...draft, overview_layout: id as OverviewLayout })}
              />
              <Icon size={18} className="mt-0.5 shrink-0 text-accent" aria-hidden="true" />
              <span>
                <span className="block text-sm font-medium">{t(`dashboard.${id}`, { defaultValue: label })}</span>
                <span className="mt-0.5 block text-xs text-muted">{t(`dashboard.${id}Help`, { defaultValue: help })}</span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>

      <div className="mt-5 flex items-end justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold">{t('dashboard.pages', { defaultValue: 'Page tabs' })}</h3>
          <p className="mt-0.5 text-xs text-muted">
            {t('dashboard.pagesHelp', { defaultValue: 'Use Up and Down on touch devices, or drag rows on desktop.' })}
          </p>
        </div>
        <span className="text-xs text-muted">{t('dashboard.visibleCount', { defaultValue: '{{shown}} of {{total}} visible', shown: draft.page_order.length - draft.hidden_pages.length, total: pages.length })}</span>
      </div>
      <ul className="mt-2 grid gap-2" aria-label={t('dashboard.pages', { defaultValue: 'Page tabs' })}>
        {draft.page_order.map((pageId, index) => {
          const page = pages.find((one) => one.id === pageId)
          if (!page) return null
          const hidden = draft.hidden_pages.includes(pageId)
          return (
            <li
              key={pageId}
              draggable
              onDragStart={(event) => {
                setDragged(pageId)
                event.dataTransfer.effectAllowed = 'move'
                event.dataTransfer.setData('text/plain', String(pageId))
              }}
              onDragEnd={() => setDragged(null)}
              onDragOver={(event) => event.preventDefault()}
              onDrop={(event) => drop(event, pageId)}
              className={`grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 rounded-xl border border-line p-2.5 ${dragged === pageId ? 'opacity-50' : ''}`}
              data-page-preference={pageId}
            >
              <div className="flex min-w-0 items-center gap-2">
                <span className="hidden lg:inline cursor-grab text-faint" aria-hidden="true"><GripVertical size={17} /></span>
                <label className="flex min-h-11 min-w-0 flex-1 cursor-pointer items-center gap-2.5 text-sm">
                  <input type="checkbox" className="size-4 shrink-0 accent-[var(--nd-accent)]" checked={!hidden} onChange={(event) => hide(pageId, !event.target.checked)} />
                  <span className={`truncate ${hidden ? 'text-muted' : ''}`}>{page.name}</span>
                </label>
              </div>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  className="btn btn-icon h-11 w-11"
                  disabled={index === 0}
                  onClick={() => change(movePage(draft, pageId, -1))}
                  aria-label={t('dashboard.moveUp', { defaultValue: 'Move {{name}} up', name: page.name })}
                  title={t('dashboard.up', { defaultValue: 'Up' })}
                >
                  <ArrowUp size={17} />
                </button>
                <button
                  type="button"
                  className="btn btn-icon h-11 w-11"
                  disabled={index === draft.page_order.length - 1}
                  onClick={() => change(movePage(draft, pageId, 1))}
                  aria-label={t('dashboard.moveDown', { defaultValue: 'Move {{name}} down', name: page.name })}
                  title={t('dashboard.down', { defaultValue: 'Down' })}
                >
                  <ArrowDown size={17} />
                </button>
              </div>
              <label className={`col-span-2 flex min-h-11 items-center gap-2.5 pl-7 text-xs ${hidden ? 'text-faint' : 'text-muted'}`}>
                <input
                  type="radio"
                  name="landing-page"
                  className="size-4 accent-[var(--nd-accent)]"
                  checked={draft.landing_page_id === pageId}
                  disabled={hidden}
                  onChange={() => change({ ...draft, landing_page_id: pageId })}
                />
                {t('dashboard.landing', { defaultValue: 'Open this page when I open the board' })}
              </label>
            </li>
          )
        })}
      </ul>
    </Dialog>
  )
}
