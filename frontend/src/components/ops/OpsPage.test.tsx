import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { OverviewLayout } from '../../lib/dashboardPreferences'
import type { PageView, WidgetData, WidgetView } from '../../lib/types'
import { OpsPage } from './OpsPage'

vi.mock('../WidgetCard', () => ({
  WidgetCard: ({ widget, data }: { widget: WidgetView; data?: WidgetData }) => (
    <div data-testid={`card-${widget.id}`}>{widget.title}:{data?.status ?? 'no-data'}</div>
  ),
}))

function widget(id: number, renderer: string, opsSlot?: string): WidgetView {
  return {
    id,
    kind: 'core.test',
    title: `Widget ${id}`,
    icon: '',
    link: '',
    renderer,
    options: opsSlot ? { ops_slot: opsSlot } : {},
    integration_id: null,
    refresh_seconds: null,
  }
}

const WIDGETS = [
  widget(1, 'attention'),
  widget(2, 'value'),
  widget(3, 'chronicle'),
  widget(4, 'chart'),
  widget(5, 'camera'),
  widget(6, 'list'),
  widget(7, 'topology'),
  widget(8, 'list', 'invented'),
]
const PAGE = { id: 1, name: 'Overview', slug: 'overview', icon: '', position: 0, kind: 'ops', layouts: { lg: [], md: [], sm: [] }, widgets: WIDGETS } as PageView
const PROPS = {
  page: PAGE,
  widgets: WIDGETS,
  data: { '1': { status: 'ok' } as WidgetData },
  series: {},
  canAct: false,
  onAction: vi.fn(),
  onRefresh: vi.fn(),
}

afterEach(() => cleanup())

describe('Ops Overview layouts', () => {
  it.each<OverviewLayout>(['signal', 'focus', 'topology'])('renders every widget exactly once in %s and passes real data through', (layout) => {
    const { container } = render(<OpsPage {...PROPS} layout={layout} />)
    const ids = [...container.querySelectorAll('[data-ops-widget]')].map((element) => Number(element.getAttribute('data-ops-widget')))
    expect(ids.sort((a, b) => a - b)).toEqual(WIDGETS.map((one) => one.id))
    expect(new Set(ids).size).toBe(WIDGETS.length)
    expect(screen.getByTestId('card-1')).toHaveTextContent('Widget 1:ok')
    expect(container.querySelector('[data-ops-layout]')).toHaveAttribute('data-ops-layout', layout)
  })

  it('uses an honest empty state instead of inventing a healthy system', () => {
    render(<OpsPage {...PROPS} widgets={[]} layout="signal" />)
    expect(screen.getByRole('heading', { name: 'Build your live Overview' })).toBeInTheDocument()
    expect(screen.getByText(/Use Edit board to add integrations and widgets/)).toBeInTheDocument()
    expect(screen.queryByTestId('card-1')).toBeNull()
  })

  it('says how to fill an empty Map region', () => {
    render(<OpsPage {...PROPS} widgets={[widget(9, 'value')]} layout="topology" />)
    expect(screen.getByText(/Add a topology or dependency card/)).toBeInTheDocument()
    expect(screen.getByTestId('card-9')).toHaveTextContent('no-data')
  })

  it('uses a six-column tablet composition between the single phone stack and the twelve-column desktop grid', () => {
    const { container } = render(<OpsPage {...PROPS} layout="signal" />)
    const activity = container.querySelector('[data-ops-slot="activity"]') as HTMLElement
    expect(activity.parentElement?.className).toContain('md:grid-cols-6')
    expect(activity.parentElement?.className).toContain('xl:grid-cols-12')
    expect(activity.className).toContain('md:col-span-4')
    expect(activity.className).toContain('xl:col-span-7')
  })

  it('leaves a card switched off for the phone out of the phone overview, keeping it wide', () => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
    const hidden = { ...widget(9, 'value'), options: { ops_slot: 'systems', phone_hide: true } }
    const wide = widget(10, 'value')
    const props = { ...PROPS, widgets: [hidden, wide], data: {} }
    const phone = render(<OpsPage {...props} layout="signal" />)
    expect(phone.container.querySelector('[data-ops-widget="9"]')).toBeNull()
    expect(phone.container.querySelector('[data-ops-widget="10"]')).not.toBeNull()
    phone.unmount()

    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
    const desktop = render(<OpsPage {...props} layout="signal" />)
    expect(desktop.container.querySelector('[data-ops-widget="9"]')).not.toBeNull()
    vi.unstubAllGlobals()
  })
})
