import type { WidgetView } from './types'

export type OpsSlot = 'attention' | 'kpis' | 'activity' | 'network' | 'spotlight' | 'systems' | 'map'
export type OpsGroups = Record<OpsSlot, WidgetView[]>

const SLOTS = new Set<OpsSlot>(['attention', 'kpis', 'activity', 'network', 'spotlight', 'systems', 'map'])
const KPI_RENDERERS = new Set(['value', 'gauge', 'stats', 'meter', 'segments', 'ring', 'counters', 'clock', 'weather'])

/** Automatic placement is a starting point; the widget setting always wins. */
export function opsSlot(widget: WidgetView): OpsSlot {
  const configured = widget.options?.ops_slot
  if (typeof configured === 'string' && SLOTS.has(configured as OpsSlot)) return configured as OpsSlot
  if (widget.renderer === 'attention') return 'attention'
  if (widget.renderer === 'topology' || widget.renderer === 'flow') return 'map'
  if (widget.renderer === 'chronicle' || widget.renderer === 'timeline') return 'activity'
  if (widget.renderer === 'chart' || widget.renderer === 'inout') return 'network'
  if (widget.renderer === 'camera' || widget.renderer === 'posters' || widget.renderer === 'image') return 'spotlight'
  if (KPI_RENDERERS.has(widget.renderer)) return 'kpis'
  return 'systems'
}

export function groupOpsWidgets(widgets: WidgetView[]): OpsGroups {
  const groups: OpsGroups = { attention: [], kpis: [], activity: [], network: [], spotlight: [], systems: [], map: [] }
  for (const widget of widgets) groups[opsSlot(widget)].push(widget)
  return groups
}
