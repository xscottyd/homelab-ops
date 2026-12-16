import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest'

import { put } from '../api/client'
import { normalisePreferences } from '../lib/dashboardPreferences'
import type { PageView } from '../lib/types'
import { DashboardPreferencesSheet } from './DashboardPreferencesSheet'

vi.mock('../api/client', async (importOriginal) => ({ ...(await importOriginal<typeof import('../api/client')>()), put: vi.fn() }))

const pages = [
  { id: 1, name: 'Overview', slug: 'overview', icon: '', position: 0 },
  { id: 2, name: 'Compute', slug: 'compute', icon: '', position: 1 },
  { id: 3, name: 'Storage', slug: 'storage', icon: '', position: 2 },
] as PageView[]

function show() {
  const onSaved = vi.fn()
  const onClose = vi.fn()
  const preferences = normalisePreferences(pages)
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DashboardPreferencesSheet open slug="home" pages={pages} preferences={preferences} onSaved={onSaved} onClose={onClose} />
    </QueryClientProvider>,
  )
  return { onSaved, onClose }
}

beforeEach(() => {
  vi.clearAllMocks()
  ;(put as Mock).mockImplementation(async (_path, body) => body)
})
afterEach(() => cleanup())

describe('DashboardPreferencesSheet', () => {
  it('changes layout, order, visibility and landing page and saves the normalized result', async () => {
    const user = userEvent.setup()
    const { onSaved, onClose } = show()
    expect(screen.getByRole('radio', { name: /Signal/ })).toBeChecked()

    await user.click(screen.getByRole('radio', { name: /Focus/ }))
    await user.click(screen.getByRole('button', { name: 'Move Overview down' }))
    await user.click(screen.getByRole('checkbox', { name: 'Compute' }))
    await user.click(screen.getByRole('button', { name: 'Save' }))

    expect(put).toHaveBeenCalledWith('/boards/home/preferences', {
      overview_layout: 'focus',
      page_order: [2, 1, 3],
      hidden_pages: [2],
      landing_page_id: 1,
    })
    expect(onSaved).toHaveBeenCalledOnce()
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('protects the last visible page', async () => {
    const user = userEvent.setup()
    show()
    await user.click(screen.getByRole('checkbox', { name: 'Overview' }))
    await user.click(screen.getByRole('checkbox', { name: 'Compute' }))
    await user.click(screen.getByRole('checkbox', { name: 'Storage' }))
    expect(screen.getByRole('alert')).toHaveTextContent('Keep at least one page visible.')
    expect(put).not.toHaveBeenCalled()
    expect(screen.getByRole('checkbox', { name: 'Storage' })).toBeChecked()
  })

  it('resets to Signal, global order and all pages visible', async () => {
    const user = userEvent.setup()
    show()
    await user.click(screen.getByRole('radio', { name: /Map/ }))
    await user.click(screen.getByRole('checkbox', { name: 'Compute' }))
    await user.click(screen.getByRole('button', { name: 'Move Storage up' }))
    await user.click(screen.getByRole('button', { name: 'Reset defaults' }))
    expect(screen.getByRole('radio', { name: /Signal/ })).toBeChecked()
    for (const page of pages) expect(screen.getByRole('checkbox', { name: page.name })).toBeChecked()
    const rows = screen.getAllByRole('listitem')
    expect(rows.map((row) => within(row).getByRole('checkbox').getAttribute('name') ?? row.textContent)).toHaveLength(3)
    expect(rows[0]).toHaveTextContent('Overview')
    expect(rows[1]).toHaveTextContent('Compute')
    expect(rows[2]).toHaveTextContent('Storage')
  })

  it('reorders from the keyboard with 44px controls and keeps the drag handle for desktop only', async () => {
    const user = userEvent.setup()
    show()
    const move = screen.getByRole('button', { name: 'Move Overview down' })
    expect(move.className).toContain('h-11')
    expect(move.className).toContain('w-11')
    move.focus()
    await user.keyboard('{Enter}')
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent('Compute')
    const handle = screen.getAllByRole('listitem')[0].querySelector('svg.lucide-grip-vertical')?.parentElement
    expect(handle?.className).toContain('hidden')
    expect(handle?.className).toContain('lg:inline')
  })

  it('shows a real save error and stays open', async () => {
    const user = userEvent.setup()
    const { onClose } = show()
    ;(put as Mock).mockRejectedValueOnce(new Error('offline'))
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The preferences could not be saved.')
    expect(onClose).not.toHaveBeenCalled()
  })
})
