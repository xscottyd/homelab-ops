import { LayoutDashboard, Settings2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { groupOpsWidgets, type OpsSlot } from '../../lib/opsSlots'
import type { OverviewLayout } from '../../lib/dashboardPreferences'
import { hiddenOnPhone } from '../../lib/phone'
import type { Action, PageView, WidgetData, WidgetView } from '../../lib/types'
import { WidgetCard } from '../WidgetCard'

/** The breakpoint below which the board stacks its cards and leaves phone-only opt-outs out. */
const PHONE = '(max-width: 699px)'

/** Whether the Overview is drawn as the phone stack. */
function usePhone(): boolean {
  const [phone, setPhone] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia(PHONE).matches : false,
  )
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return
    const query = window.matchMedia(PHONE)
    const update = () => setPhone(query.matches)
    update()
    if (typeof query.addEventListener === 'function') query.addEventListener('change', update)
    else query.addListener?.(update)
    return () => {
      if (typeof query.removeEventListener === 'function') query.removeEventListener('change', update)
      else query.removeListener?.(update)
    }
  }, [])
  return phone
}

interface OpsCardProps {
  widgets: WidgetView[]
  data: Record<string, WidgetData>
  series: Record<number, Record<string, number[]>>
  canAct: boolean
  onAction: (widgetId: number, action: Action) => void | Promise<unknown>
  onRefresh: (widgetId: number) => void
}

interface Props extends OpsCardProps {
  page: PageView
  layout: OverviewLayout
  onOpenPreferences?: () => void
}

interface SectionProps extends OpsCardProps {
  slot: OpsSlot
  title: string
  widgets: WidgetView[]
  className?: string
}

function Cards({ widgets, data, series, canAct, onAction, onRefresh, compact = false }: OpsCardProps & { compact?: boolean }) {
  return widgets.map((widget) => (
    <div key={widget.id} className={`${compact ? 'h-32' : 'min-h-56'} min-w-0 [&>.card]:h-full`} data-ops-widget={widget.id}>
      <WidgetCard
        widget={widget}
        data={data[String(widget.id)]}
        series={series[widget.id]}
        canAct={canAct}
        canWrite={false}
        onAction={(action) => onAction(widget.id, action)}
        onRefresh={() => onRefresh(widget.id)}
      />
    </div>
  ))
}

function Section({ slot, title, widgets, className = '', ...cardProps }: SectionProps) {
  if (widgets.length === 0) return null
  return (
    <section className={`min-w-0 ${className}`} data-ops-slot={slot}>
      <h2 className="mb-1.5 px-0.5 text-xs font-medium text-muted">{title}</h2>
      <div className={`grid min-w-0 gap-3 ${slot === 'systems' && widgets.length > 1 ? '2xl:grid-cols-2' : ''}`}>
        <Cards {...cardProps} widgets={widgets} />
      </div>
    </section>
  )
}

function Empty({ title, body }: { title: string; body: string }) {
  return (
    <div className="glass flex min-h-52 flex-col items-center justify-center rounded-2xl p-8 text-center">
      <LayoutDashboard className="text-accent" size={28} aria-hidden="true" />
      <h2 className="mt-3 font-semibold">{title}</h2>
      <p className="mt-1 max-w-lg text-sm text-muted">{body}</p>
    </div>
  )
}

/** Shared Signal composition, also used by the account-free wall display. */
function SignalLayout(props: OpsCardProps & { groups: ReturnType<typeof groupOpsWidgets>; labels: Record<OpsSlot, string> }) {
  const { groups, labels } = props
  const kpis = groups.kpis.slice(0, 4)
  const systems = [...groups.systems, ...groups.kpis.slice(4)]
  return (
    <>
      <Section {...props} slot="attention" title={labels.attention} widgets={groups.attention} />
      {kpis.length > 0 && (
        <section className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-4" data-ops-slot="kpis" aria-label={labels.kpis}>
          <Cards {...props} widgets={kpis} compact />
        </section>
      )}
      <div className="grid min-w-0 gap-3 md:grid-cols-6 xl:grid-cols-12">
        <Section {...props} slot="activity" title={labels.activity} widgets={groups.activity} className="md:col-span-4 xl:col-span-7" />
        <Section {...props} slot="network" title={labels.network} widgets={groups.network} className="md:col-span-2 xl:col-span-5" />
        <Section {...props} slot="spotlight" title={labels.spotlight} widgets={groups.spotlight} className="md:col-span-2 xl:col-span-5" />
        <Section {...props} slot="systems" title={labels.systems} widgets={systems} className="md:col-span-4 xl:col-span-7" />
        <Section {...props} slot="map" title={labels.map} widgets={groups.map} className="md:col-span-6 xl:col-span-12" />
      </div>
    </>
  )
}

function FocusLayout(props: OpsCardProps & { groups: ReturnType<typeof groupOpsWidgets>; labels: Record<OpsSlot, string> }) {
  const { groups, labels } = props
  return (
    <>
      <div className="grid min-w-0 gap-3 md:grid-cols-6 xl:grid-cols-12">
        <Section {...props} slot="attention" title={labels.attention} widgets={groups.attention} className="md:col-span-4 xl:col-span-7" />
        <Section {...props} slot="network" title={labels.network} widgets={groups.network} className="md:col-span-2 xl:col-span-5" />
        <Section {...props} slot="map" title={labels.map} widgets={groups.map} className="md:col-span-6 xl:col-span-12" />
      </div>
      {groups.kpis.length > 0 && (
        <section className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-4" data-ops-slot="kpis" aria-label={labels.kpis}>
          <Cards {...props} widgets={groups.kpis.slice(0, 4)} compact />
        </section>
      )}
      <div className="grid min-w-0 gap-3 md:grid-cols-6 xl:grid-cols-2">
        <Section {...props} slot="systems" title={labels.systems} widgets={[...groups.systems, ...groups.kpis.slice(4)]} className="md:col-span-3 xl:col-span-1" />
        <Section {...props} slot="activity" title={labels.activity} widgets={groups.activity} className="md:col-span-3 xl:col-span-1" />
        <Section {...props} slot="spotlight" title={labels.spotlight} widgets={groups.spotlight} className="md:col-span-6 xl:col-span-1" />
      </div>
    </>
  )
}

function MapLayout(props: OpsCardProps & { groups: ReturnType<typeof groupOpsWidgets>; labels: Record<OpsSlot, string> }) {
  const { t } = useTranslation()
  const { groups, labels } = props
  return (
    <>
      <div className="grid min-w-0 gap-3 md:grid-cols-6 xl:grid-cols-12">
        <div className="min-w-0 md:col-span-6 xl:col-span-8">
          {groups.map.length ? (
            <Section {...props} slot="map" title={labels.map} widgets={groups.map} />
          ) : (
            <section data-ops-slot="map">
              <h2 className="mb-1.5 px-0.5 text-xs font-medium text-muted">{labels.map}</h2>
              <Empty title={labels.map} body={t('ops.mapEmpty', { defaultValue: 'Add a topology or dependency card and choose the Map region in its widget settings.' })} />
            </section>
          )}
        </div>
        <Section {...props} slot="attention" title={labels.attention} widgets={groups.attention} className="md:col-span-6 xl:col-span-4" />
      </div>
      {groups.kpis.length > 0 && (
        <section className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-4" data-ops-slot="kpis" aria-label={labels.kpis}>
          <Cards {...props} widgets={groups.kpis.slice(0, 4)} compact />
        </section>
      )}
      <div className="grid min-w-0 gap-3 md:grid-cols-6 xl:grid-cols-2">
        <Section {...props} slot="systems" title={labels.systems} widgets={[...groups.systems, ...groups.kpis.slice(4)]} className="md:col-span-3 xl:col-span-1" />
        <Section {...props} slot="network" title={labels.network} widgets={groups.network} className="md:col-span-3 xl:col-span-1" />
        <Section {...props} slot="activity" title={labels.activity} widgets={groups.activity} className="md:col-span-3 xl:col-span-1" />
        <Section {...props} slot="spotlight" title={labels.spotlight} widgets={groups.spotlight} className="md:col-span-3 xl:col-span-1" />
      </div>
    </>
  )
}

/** The real Overview: three compositions over the board's live adapter data. */
export function OpsPage({ page, layout, widgets, data, series, canAct, onAction, onRefresh, onOpenPreferences }: Props) {
  const { t } = useTranslation()
  const phone = usePhone()
  const shown = useMemo(
    () => (phone ? widgets.filter((widget) => !hiddenOnPhone(widget, data[String(widget.id)])) : widgets),
    [phone, widgets, data],
  )
  const groups = useMemo(() => groupOpsWidgets(shown), [shown])
  const labels: Record<OpsSlot, string> = {
    attention: t('ops.attention', { defaultValue: 'Needs attention' }),
    kpis: t('ops.kpis', { defaultValue: 'Key signals' }),
    activity: t('ops.activity', { defaultValue: 'Now' }),
    network: t('ops.network', { defaultValue: 'Network signal' }),
    spotlight: t('ops.spotlight', { defaultValue: 'Spotlight' }),
    systems: t('ops.systems', { defaultValue: 'System status' }),
    map: t('ops.map', { defaultValue: 'Infrastructure map' }),
  }
  const shared = { widgets: shown, data, series, canAct, onAction, onRefresh, groups, labels }
  return (
    <div className="grid min-w-0 gap-4" data-ops-layout={layout}>
      <header className="flex flex-wrap items-end justify-between gap-3" data-no-picture>
        <div>
          <h1 className="text-xl font-semibold tracking-tight">{page.name}</h1>
          <p className="mt-0.5 text-sm text-muted">{t('ops.subtitle', { defaultValue: 'Live signals from the widgets you choose.' })}</p>
        </div>
        {onOpenPreferences && (
          <button type="button" className="btn min-h-11 lg:min-h-9" onClick={onOpenPreferences}>
            <Settings2 size={15} aria-hidden="true" />
            {t('ops.manage', { defaultValue: 'Pages and layout' })}
          </button>
        )}
      </header>
      {shown.length === 0 ? (
        <Empty title={t('ops.emptyTitle', { defaultValue: 'Build your live Overview' })} body={t('ops.emptyBody', { defaultValue: 'Use Edit board to add integrations and widgets. Each widget can choose its Overview region in its settings.' })} />
      ) : layout === 'focus' ? (
        <FocusLayout {...shared} />
      ) : layout === 'topology' ? (
        <MapLayout {...shared} />
      ) : (
        <SignalLayout {...shared} />
      )}
    </div>
  )
}
