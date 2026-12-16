/**
 * The tiles presentation: each row of a list is a compact tile with its label,
 * value and unit, a status dot and truncated text, laid out in a grid that
 * follows the card's width through container queries.
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { DEMO_VIEWS } from '../demo/board'
import type { WidgetData, WidgetView } from '../lib/types'
import { TilesCard } from './TilesCard'

const VIEW = { ...DEMO_VIEWS[0], id: 71, kind: 'homeassistant.entities', renderer: 'list' } as WidgetView

function draw(items: Record<string, unknown>[], extra: Partial<WidgetData> = {}) {
  const data = { status: 'ok', items, ...extra } as WidgetData
  return render(<TilesCard widget={VIEW} data={data} />)
}

describe('the tiles card', () => {
  it('draws label, value with unit, subtitle and a status dot per row', () => {
    const { container } = draw([
      { id: 'a', title: 'Living room', subtitle: 'sensor.living_room_temperature', value: 22.4, unit: '°C', status: 'ok' },
      { id: 'b', title: 'Garden pump', value: 'off', status: 'warn' },
      { id: 'c', title: 'Battery', value: 18, unit: '%', status: 'bad' },
      { id: 'd', title: 'Old sensor', value: '', status: 'off' },
    ])
    const tiles = screen.getAllByTestId('tile')
    expect(tiles).toHaveLength(4)
    expect(tiles[0]).toHaveTextContent('Living room')
    expect(tiles[0]).toHaveTextContent('22')
    expect(tiles[0]).toHaveTextContent('°C')
    expect(tiles[0]).toHaveTextContent('sensor.living_room_temperature')
    expect(tiles[1]).toHaveTextContent('Garden pump')
    expect(tiles[2]).toHaveTextContent('18')
    expect(tiles[2]).toHaveTextContent('%')
    const dots = [...container.querySelectorAll('.dot')].map((dot) => dot.getAttribute('data-status'))
    expect(dots).toEqual(['ok', 'warn', 'bad', 'unknown'])
    // Long text is cut with an ellipsis, not wrapped across the tile.
    expect(container.querySelector('.truncate')).not.toBeNull()
  })

  it('keeps a long label whole in its title and shows the text in the tile', () => {
    const long = 'A very long entity name that cannot fit inside one small tile'
    draw([{ id: 'a', title: long, value: 1, status: 'ok' }])
    const tile = screen.getByTestId('tile')
    expect(tile).toHaveTextContent(long)
    expect(tile).toHaveAttribute('title', expect.stringContaining(long))
  })

  it('uses a grid that adapts to the card width with container queries', () => {
    draw([{ id: 'a', title: 'One', value: 1, status: 'ok' }])
    const grid = screen.getByTestId('tiles-grid')
    expect(grid.className).toContain('grid')
    expect(grid.className).toContain('grid-cols-2')
    expect(grid.className).toContain('@min-[300px]:grid-cols-3')
    expect(grid.className).toContain('@min-[420px]:grid-cols-4')
    expect(grid.className).toContain('@min-[560px]:grid-cols-5')
    expect(grid.className).toContain('@min-[720px]:grid-cols-6')
    expect(grid.parentElement?.className).toContain('@container')
  })

  it('says there is nothing to show when the list is empty', () => {
    draw([])
    expect(screen.getByTestId('tiles-empty')).toHaveTextContent('Nothing to show')
  })

  it('draws every row when the list is long', () => {
    const items = Array.from({ length: 48 }, (_, index) => ({
      id: index,
      title: `Entity ${index}`,
      value: index,
      unit: '%',
      status: index % 3 === 0 ? 'bad' : index % 3 === 1 ? 'warn' : 'ok',
    }))
    draw(items)
    expect(screen.getAllByTestId('tile')).toHaveLength(48)
    expect(screen.getByText('Entity 47')).toBeInTheDocument()
  })

  it('keeps the card footer chips', () => {
    draw([{ id: 'a', title: 'Container', value: 1, status: 'ok' }], {
      secondary: [{ label: 'Running', value: 1 }, { label: 'Stopped', value: 0 }],
    })
    expect(screen.getByText('Running')).toBeInTheDocument()
    expect(screen.getByText('Stopped')).toBeInTheDocument()
  })
})
