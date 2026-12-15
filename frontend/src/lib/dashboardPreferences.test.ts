import { describe, expect, it } from 'vitest'

import {
  movePage,
  normalisePreferences,
  orderedPages,
  resetPreferences,
  setPageHidden,
  visiblePages,
  type PreferencePage,
} from './dashboardPreferences'

const pages: PreferencePage[] = [
  { id: 3, position: 2 },
  { id: 1, position: 0 },
  { id: 2, position: 1 },
]


describe('dashboard preferences', () => {
  it('defaults to Signal, global order and the first landing page', () => {
    expect(normalisePreferences(pages)).toEqual({
      overview_layout: 'signal',
      page_order: [1, 2, 3],
      hidden_pages: [],
      landing_page_id: 1,
    })
  })

  it('drops stale ids, appends new pages and recovers from all pages hidden', () => {
    expect(
      normalisePreferences(pages, {
        overview_layout: 'topology',
        page_order: [3, 99, 3],
        hidden_pages: [3, 1, 2, 99],
        landing_page_id: 99,
      }),
    ).toEqual({
      overview_layout: 'topology',
      page_order: [3, 1, 2],
      hidden_pages: [],
      landing_page_id: 3,
    })
  })

  it('keeps a valid landing page and falls back from a hidden one', () => {
    const stored = normalisePreferences(pages, { page_order: [2, 1, 3], landing_page_id: 2 })
    expect(stored.landing_page_id).toBe(2)
    const next = setPageHidden(stored, 2, true)
    expect(next.hidden_pages).toEqual([2])
    expect(next.landing_page_id).toBe(1)
    expect(visiblePages(pages, next).map((page) => page.id)).toEqual([1, 3])
  })

  it('moves pages in both directions without changing hidden or landing choices', () => {
    const stored = normalisePreferences(pages, { page_order: [1, 2, 3], hidden_pages: [2], landing_page_id: 3 })
    expect(movePage(stored, 3, -1)).toEqual({ ...stored, page_order: [1, 3, 2] })
    expect(movePage(stored, 1, 1)).toEqual({ ...stored, page_order: [2, 1, 3] })
    expect(movePage(stored, 1, -1)).toBe(stored)
    expect(orderedPages(pages, stored).map((page) => page.id)).toEqual([1, 2, 3])
  })

  it('refuses to hide the last visible page', () => {
    const stored = normalisePreferences(pages, { hidden_pages: [1, 2] })
    expect(() => setPageHidden(stored, 3, true)).toThrow('last_visible_page')
    expect(setPageHidden(stored, 3, false).hidden_pages).toEqual([1, 2])
  })

  it('resets to defaults from any stored view', () => {
    expect(resetPreferences(pages)).toEqual(normalisePreferences(pages))
  })
})
