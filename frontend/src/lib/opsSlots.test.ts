import { describe, expect, it } from 'vitest'

import { groupOpsWidgets, opsSlot } from './opsSlots'
import type { WidgetView } from './types'

function widget(id: number, renderer: string, options: Record<string, unknown> = {}): WidgetView {
  return {
    id,
    kind: 'core.test',
    title: String(id),
    icon: '',
    link: '',
    renderer,
    options,
    integration_id: null,
    refresh_seconds: null,
  }
}


describe('Overview regions', () => {
  it('uses explicit valid region assignments', () => {
    expect(opsSlot(widget(1, 'value', { ops_slot: 'network' }))).toBe('network')
    expect(opsSlot(widget(2, 'list', { ops_slot: 'map' }))).toBe('map')
  })

  it('falls back safely for unknown assignments', () => {
    expect(opsSlot(widget(1, 'value', { ops_slot: 'invented' }))).toBe('kpis')
  })

  it('separates mixed widget types instead of producing one widget wall', () => {
    const groups = groupOpsWidgets([
      widget(1, 'attention'),
      widget(2, 'value'),
      widget(3, 'chronicle'),
      widget(4, 'chart'),
      widget(5, 'camera'),
      widget(6, 'topology'),
      widget(7, 'list'),
    ])
    expect(Object.fromEntries(Object.entries(groups).map(([slot, widgets]) => [slot, widgets.map((one) => one.id)]))).toEqual({
      attention: [1],
      kpis: [2],
      activity: [3],
      network: [4],
      spotlight: [5],
      systems: [7],
      map: [6],
    })
  })
})
