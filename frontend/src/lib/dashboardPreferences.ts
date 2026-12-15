export type OverviewLayout = 'focus' | 'signal' | 'topology'

export interface DashboardPreferences {
  overview_layout: OverviewLayout
  page_order: number[]
  hidden_pages: number[]
  landing_page_id: number | null
}

export interface PreferencePage {
  id: number
  position: number
}

/** Mirror the server's tolerant read against older rows and changed pages. */
export function normalisePreferences<T extends PreferencePage>(pages: T[], stored?: Partial<DashboardPreferences> | null): DashboardPreferences {
  const globalOrder = [...pages].sort((a, b) => a.position - b.position || a.id - b.id).map((page) => page.id)
  const known = new Set(globalOrder)
  const seen = new Set<number>()
  const pageOrder = (stored?.page_order ?? []).filter((id) => {
    if (!known.has(id) || seen.has(id)) return false
    seen.add(id)
    return true
  })
  pageOrder.push(...globalOrder.filter((id) => !seen.has(id)))
  let hidden = [...new Set(stored?.hidden_pages ?? [])].filter((id) => known.has(id))
  let visible = pageOrder.filter((id) => !hidden.includes(id))
  if (globalOrder.length > 0 && visible.length === 0) {
    hidden = []
    visible = [...pageOrder]
  }
  const requestedLanding = stored?.landing_page_id
  const landing = requestedLanding !== null && requestedLanding !== undefined && visible.includes(requestedLanding) ? requestedLanding : (visible[0] ?? null)
  const layout = stored?.overview_layout
  return {
    overview_layout: layout === 'focus' || layout === 'topology' || layout === 'signal' ? layout : 'signal',
    page_order: pageOrder,
    hidden_pages: pageOrder.filter((id) => hidden.includes(id)),
    landing_page_id: landing,
  }
}

export function orderedPages<T extends PreferencePage>(pages: T[], preferences: DashboardPreferences): T[] {
  const byId = new Map(pages.map((page) => [page.id, page]))
  return preferences.page_order.map((id) => byId.get(id)).filter((page): page is T => Boolean(page))
}

export function visiblePages<T extends PreferencePage>(pages: T[], preferences: DashboardPreferences): T[] {
  const hidden = new Set(preferences.hidden_pages)
  return orderedPages(pages, preferences).filter((page) => !hidden.has(page.id))
}

export function movePage(preferences: DashboardPreferences, pageId: number, direction: -1 | 1): DashboardPreferences {
  const order = [...preferences.page_order]
  const index = order.indexOf(pageId)
  const target = index + direction
  if (index < 0 || target < 0 || target >= order.length) return preferences
  ;[order[index], order[target]] = [order[target], order[index]]
  return { ...preferences, page_order: order }
}

export function setPageHidden(preferences: DashboardPreferences, pageId: number, hide: boolean): DashboardPreferences {
  if (!preferences.page_order.includes(pageId)) return preferences
  const hidden = new Set(preferences.hidden_pages)
  if (hide) hidden.add(pageId)
  else hidden.delete(pageId)
  const visible = preferences.page_order.filter((id) => !hidden.has(id))
  if (visible.length === 0) throw new Error('last_visible_page')
  return {
    ...preferences,
    hidden_pages: preferences.page_order.filter((id) => hidden.has(id)),
    landing_page_id: hide && preferences.landing_page_id === pageId ? visible[0] : preferences.landing_page_id,
  }
}

export function resetPreferences<T extends PreferencePage>(pages: T[]): DashboardPreferences {
  return normalisePreferences(pages)
}
