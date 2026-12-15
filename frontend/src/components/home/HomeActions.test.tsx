/**
 * Scenes, scripts and switches on a home page in the browser: scenes and
 * switches show their state read-only, a bar or grid lights the scene set
 * off last, a script says while it runs, a card of switches adds up their
 * power, the details are read-only, the picker adds a bar for each room,
 * arranging edits layout, and no ordinary click issues a mutation POST.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, vi } from 'vitest'

import { heightOf, latestScene, sceneSign, totalPower, widthOf, withNews, type ActionInfo, type ActionState, type HomeAnswer, type HomeElement } from '../../lib/home'
import { HomePage } from './HomePage'
import { watts } from './SwitchControl'

type Sent = { url: string; method: string; body: Record<string, unknown> | null }

const NOW = Date.now()
const MIN = 60_000

function scene(entity: string, name: string, area: string, last: number | null): ActionInfo {
  return { rid: `r-${entity}`, entity_id: `scene.${entity}`, name, area, device: '', kind: 'scene', unavailable: false, last }
}
function plug(entity: string, name: string, extra: Partial<ActionInfo> = {}): ActionInfo {
  return { rid: `r-${entity}`, entity_id: `switch.${entity}`, name, area: '', device: '', kind: 'switch', unavailable: false, on: true, since: NOW - 30 * MIN, power: null,
    power_entity: null, energy_entity: null, device_class: 'outlet', ...extra }
}
const ref = (one: ActionInfo) => ({ rid: one.rid, entity_id: one.entity_id, name: one.name })

const COZY = scene('cozy', 'Cozy', 'Living room', NOW - 10 * MIN)
const BRIGHT = scene('bright', 'Bright', 'Living room', NOW - 600 * MIN)
const CINEMA = scene('cinema', 'Cinema', 'Living room', null)
const COOKING = scene('cooking', 'Cooking', 'Kitchen', NOW - 90 * MIN)
const ROUTINE: ActionInfo = { rid: 'r-routine', entity_id: 'script.routine', name: 'Good night routine', area: '', device: '', kind: 'script', unavailable: false, running: true }
const COFFEE = plug('coffee', 'Coffee machine', { power: 1240, power_entity: 'sensor.coffee_power', energy_entity: 'sensor.coffee_energy' })
const TV = plug('tv', 'TV', { on: false, power: 0, power_entity: 'sensor.tv_power' })
const ROUTER = plug('router', 'Router', { power: 9, power_entity: 'sensor.router_power' })
const GUESTS: ActionInfo = { ...plug('guests', 'Guests here', { device_class: '' }), entity_id: 'input_boolean.guests', rid: 'r-guests' }
const DARK = plug('dark', 'Garden light', { unavailable: true, on: null })
const GONE = { rid: 'r-gone', entity_id: 'switch.thrown_away', name: 'Old plug' }

const STATES: Record<string, ActionState> = Object.fromEntries([COZY, BRIGHT, CINEMA, COOKING, ROUTINE, COFFEE, TV, ROUTER, GUESTS, DARK].map((one) => [one.entity_id, { ...one, missing: false } as ActionState]))
STATES[GONE.entity_id] = { missing: true }

const at = (id: string, y: number, rest: Record<string, unknown>) => ({ id, x: 16, y, ...rest }) as HomeElement

function page(elements: HomeElement[]): HomeAnswer {
  return { version: 1, problem: null, layout: { integration_id: 1, elements }, lights: {}, climates: {}, actions: STATES }
}

/** Node's own half-made localStorage hides jsdom's in this runner; a plain map stands in (as in player.test). */
function memoryStorage(): Storage {
  const items = new Map<string, string>()
  return {
    get length() {
      return items.size
    },
    clear: () => items.clear(),
    getItem: (key) => items.get(key) ?? null,
    key: (index) => [...items.keys()][index] ?? null,
    removeItem: (key) => void items.delete(key),
    setItem: (key, value) => void items.set(key, String(value)),
  }
}
beforeEach(() => vi.stubGlobal('localStorage', memoryStorage()))
afterEach(() => cleanup())

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } })

function show(answer: HomeAnswer, { editing = false, canEdit = true, canAct = true } = {}) {
  const sent: Sent[] = []
  let current = answer
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : null
    sent.push({ url, method, body })
    if (method === 'PUT') {
      current = { ...current, layout: { ...current.layout, elements: body.elements }, version: current.version + 1 }
      return json({ layout: current.layout, version: current.version })
    }
    if (url.includes('/energy')) return json({ today: 1.234, problem: null })
    if (url.includes('/home/scenes')) return json({ scenes: [BRIGHT, COZY, CINEMA, COOKING, ROUTINE], problem: null })
    if (url.includes('/home/switches')) return json({ switches: [COFFEE, TV, ROUTER, GUESTS, DARK], problem: null })
    return json(current)
  }))
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <HomePage pageId={9} editing={editing} canEdit={canEdit} canAct={canAct} onAddPage={() => undefined} onSettings={() => undefined} onDone={() => undefined} />
    </QueryClientProvider>,
  )
  return sent
}

const spot = (id: string) =>
  waitFor(() => {
    const found = document.querySelector(`[data-element="${id}"]`) as HTMLElement | null
    if (!found || !found.querySelector('[data-main], [data-member], [role=switch]')) throw new Error(`${id} is not drawn yet`)
    return found
  })
const posts = (sent: Sent[]) => sent.filter((one) => one.method === 'POST')
const puts = (sent: Sent[]) => sent.filter((one) => one.method === 'PUT')
const lastElements = (sent: Sent[]) => puts(sent).at(-1)!.body!.elements as Record<string, unknown>[]

// ---------------------------------------------------------------------------
// Scenes and scripts
// ---------------------------------------------------------------------------

it('shows scenes and scripts read-only, opens details and never sets one off', async () => {
  const sent = show(page([at('a', 16, { type: 'scene', ...ref(COZY), style: 'pill' }), at('e', 64, { type: 'scene', ...ref(ROUTINE), style: 'pill' })]))
  const cozy = await spot('a')
  expect(cozy.querySelector('[data-state]')).toHaveTextContent('Living room')
  fireEvent.click(cozy.querySelector('[data-main]')!)
  const panel = await screen.findByRole('dialog')
  expect(within(panel).queryByRole('button', { name: /Set off|Run|Stop/ })).not.toBeInTheDocument()
  fireEvent.keyDown(panel, { key: 'Escape' })
  const routine = await spot('e')
  expect(routine.querySelector('[data-state]')).toHaveTextContent('running')
  expect(within(routine).queryByRole('button', { name: /Stop Good night routine/ })).not.toBeInTheDocument()
  fireEvent.click(routine.querySelector('[data-main]')!)
  const script = await screen.findByRole('dialog')
  expect(within(script).queryByRole('button', { name: /Set off|Run|Stop/ })).not.toBeInTheDocument()
  await act(async () => new Promise((resolve) => window.setTimeout(resolve, 50)))
  expect(posts(sent)).toEqual([])
})

it('tells in the details when a scene was set off last, read-only', async () => {
  const sent = show(page([at('a', 16, { type: 'scene', ...ref(CINEMA), style: 'tile', colour: 'ocean' })]))
  const tile = await spot('a')
  expect((tile.querySelector('[data-main]') as HTMLElement).style.background).toContain('linear-gradient')
  fireEvent.contextMenu(tile.querySelector('[data-main]')!)
  expect(await screen.findByRole('dialog')).toHaveTextContent('Not set off yet')
  expect(posts(sent)).toEqual([])
})

it('lights the scene of a room set off last without activating anything on click', async () => {
  const sent = show(page([at('c', 16, { type: 'scenes', style: 'bar', title: '', sensors: [ref(BRIGHT), ref(COZY), ref(CINEMA)] }),
    at('d', 120, { type: 'scenes', style: 'grid', title: 'Evening', sensors: [ref(COOKING), ref(CINEMA)] })]))
  const bar = await spot('c')
  expect(bar).toHaveTextContent('Living room')
  const cozy = bar.querySelector('[data-member="scene.cozy"]') as HTMLElement
  const cinema = bar.querySelector('[data-member="scene.cinema"]') as HTMLElement
  expect(cozy).toHaveClass('is-on')
  expect(cinema).not.toHaveClass('is-on')
  expect(within(bar).queryByRole('button')).not.toBeInTheDocument()
  fireEvent.click(cinema)
  await act(async () => new Promise((resolve) => window.setTimeout(resolve, 50)))
  expect(cinema).not.toHaveClass('is-on')
  expect(posts(sent)).toEqual([])
  expect(await spot('d')).toHaveTextContent('Evening')
})

// ---------------------------------------------------------------------------
// Switches
// ---------------------------------------------------------------------------

it('says whether a switch is on and what it draws, offline or gone, and opens details read-only', async () => {
  const sent = show(page([at('f', 16, { type: 'switch', ...ref(COFFEE), style: 'pill' }), at('t', 64, { type: 'switch', ...ref(TV), style: 'outlet' }),
    at('d', 240, { type: 'switch', ...ref(DARK), style: 'chip' }), at('x', 290, { type: 'switch', ...GONE, style: 'pill' })]))
  const coffee = await spot('f')
  expect(coffee.querySelector('[data-state]')).toHaveTextContent('on · 1.2 kW')
  expect((await spot('t')).querySelector('[data-state]')).toHaveTextContent('off')
  expect((await spot('d')).querySelector('[data-state]')).toHaveTextContent('offline')
  expect((await spot('x')).querySelector('[data-state]')).toHaveTextContent('gone')
  expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  const tv = await spot('t')
  fireEvent.click(tv.querySelector('[data-main]')!)
  const details = await screen.findByRole('dialog')
  expect(within(details).queryByRole('switch')).not.toBeInTheDocument()
  expect(within(details).queryByRole('button', { name: /Switch/ })).not.toBeInTheDocument()
  fireEvent.keyDown(details, { key: 'Escape' })
  fireEvent.click(coffee.querySelector('[data-main]')!)
  await screen.findByRole('dialog')
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
  await act(async () => new Promise((resolve) => window.setTimeout(resolve, 50)))
  expect(posts(sent)).toEqual([])
  expect((await spot('t')).querySelector('[data-state]')).toHaveTextContent('off')
})

it('asks nothing and offers no ask-first switch while arranging', async () => {
  const sent = show(page([at('r', 16, { type: 'switch', ...ref(ROUTER), style: 'toggle', confirm: true })]), { editing: true })
  const router = await spot('r')
  expect(within(router).queryByRole('switch')).not.toBeInTheDocument()
  expect(within(router).getByRole('img', { name: 'Router' })).toBeInTheDocument()
  expect(within(router).queryByRole('button', { name: 'Ask before switching off' })).not.toBeInTheDocument()
  // Arranging does not open read-only details either, and never mutates.
  fireEvent.click(router.querySelector('[data-main]')!)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  await act(async () => new Promise((resolve) => window.setTimeout(resolve, 50)))
  expect(posts(sent)).toEqual([])
  expect(puts(sent)).toEqual([])
})

it('shows in the details what a switch draws, used today and since when it is on, read-only', async () => {
  const sent = show(page([at('f', 16, { type: 'switch', ...ref(COFFEE), style: 'tile' }), at('r', 200, { type: 'switch', ...ref(ROUTER), style: 'pill' })]))
  const coffee = await spot('f')
  expect(coffee).toHaveTextContent('1.2 kW')
  fireEvent.contextMenu(coffee.querySelector('[data-main]')!)
  const details = await screen.findByRole('dialog')
  await waitFor(() => expect(details.querySelector('[data-energy]')).toHaveTextContent('1.23 kWh'))
  expect(details.querySelector('[data-power]')).toHaveTextContent('1.2 kW')
  expect(details).toHaveTextContent('on since')
  expect(within(details).queryByRole('switch')).not.toBeInTheDocument()
  fireEvent.keyDown(details, { key: 'Escape' })
  fireEvent.contextMenu((await spot('r')).querySelector('[data-main]')!)
  const router = await screen.findByRole('dialog')
  expect(router.querySelector('[data-energy]')).toBeNull()
  expect(sent.filter((one) => one.url.includes('/energy'))).toHaveLength(1)
  expect(posts(sent)).toEqual([])
})

it('shows a card of switches read-only with its total power and member details', async () => {
  const sent = show(page([at('k', 16, { type: 'switches', title: 'Office', sensors: [ref(COFFEE), ref(TV), ref(ROUTER), ref(DARK), GONE] })]))
  const card = await spot('k')
  expect(card.querySelector('[data-total]')).toHaveTextContent('together 1.2 kW')
  expect(card.querySelector('[data-member="switch.thrown_away"]')).toHaveTextContent('gone')
  expect(within(card).queryByRole('button', { name: /All on|All off/ })).not.toBeInTheDocument()
  expect(within(card).queryByRole('switch')).not.toBeInTheDocument()
  fireEvent.click(card.querySelector('[data-member="switch.tv"] button')!)
  const details = await screen.findByRole('dialog')
  expect(details).toHaveTextContent('TV')
  expect(within(details).queryByRole('switch')).not.toBeInTheDocument()
  await act(async () => new Promise((resolve) => window.setTimeout(resolve, 50)))
  expect(posts(sent)).toEqual([])
  expect(card.querySelector('[data-total]')).toHaveTextContent('together 1.2 kW')
})

it('gives who may only look the same read-only switch state and sends nothing', async () => {
  const sent = show(page([at('f', 16, { type: 'switch', ...ref(COFFEE), style: 'pill' }), at('a', 64, { type: 'scene', ...ref(COZY), style: 'pill' }),
    at('k', 120, { type: 'switches', title: '', sensors: [ref(TV)] }), at('i', 300, { type: 'switch', ...ref(GUESTS), style: 'toggle' })]), { canAct: false, canEdit: false })
  expect(within(await spot('i')).getByRole('img', { name: 'Guests here' })).toBeInTheDocument()
  expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  fireEvent.click((await spot('f')).querySelector('[data-main]')!)
  await screen.findByRole('dialog')
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
  fireEvent.click((await spot('a')).querySelector('[data-main]')!)
  await screen.findByRole('dialog')
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
  const card = await spot('k')
  expect(within(card).queryByRole('button', { name: 'All on' })).not.toBeInTheDocument()
  expect(within(card).queryByRole('switch')).not.toBeInTheDocument()
  expect(posts(sent)).toEqual([])
})

// ---------------------------------------------------------------------------
// Picking and arranging
// ---------------------------------------------------------------------------

it('adds a bar for each room the chosen scenes are in', async () => {
  const sent = show(page([]), { editing: true })
  fireEvent.click((await screen.findAllByRole('button', { name: 'Scene' }))[0])
  const dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Cooking')
  fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'bar' } })
  for (const name of ['Bright', 'Cooking', 'Cinema']) fireEvent.click(within(dialog).getByRole('checkbox', { name }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect(lastElements(sent).map((one) => [one.type, one.style, (one.sensors as { entity_id: string }[]).map((sensor) => sensor.entity_id)])).toEqual([
    ['scenes', 'bar', ['scene.bright', 'scene.cinema']], ['scenes', 'bar', ['scene.cooking']]])
})

it('adds switches in the picked style while arranging, without mutation-only ask-first settings', async () => {
  const sent = show(page([]), { editing: true })
  fireEvent.click((await screen.findAllByRole('button', { name: 'Switch' }))[0])
  const dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Router')
  expect(within(dialog).queryByRole('checkbox', { name: /Ask before switching off/ })).not.toBeInTheDocument()
  fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'toggle' } })
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Router' }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect(lastElements(sent)[0]).toMatchObject({ type: 'switch', style: 'toggle', entity_id: 'switch.router' })
  expect(lastElements(sent)[0]).not.toHaveProperty('confirm')
  const router = await spot(lastElements(sent)[0].id as string)
  expect(within(router).queryByRole('button', { name: 'Ask before switching off' })).not.toBeInTheDocument()
  expect(posts(sent)).toEqual([])
})

it('gives a scene tile another colour while arranging', async () => {
  const sent = show(page([at('b', 16, { type: 'scene', ...ref(COZY), style: 'tile' })]), { editing: true })
  const tile = await spot('b')
  fireEvent.click(within(tile).getByRole('button', { name: 'Colour of the tile' }))
  fireEvent.click(within(tile).getByRole('menuitemradio', { name: 'Forest' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect(lastElements(sent)[0]).toMatchObject({ colour: 'forest' })
})

// ---------------------------------------------------------------------------
// The arithmetic
// ---------------------------------------------------------------------------

it('finds the scene set off last, adds up the power, writes watts and finds a sign by the name', () => {
  expect(latestScene([ref(BRIGHT), ref(COZY), ref(CINEMA)], STATES)).toBe('scene.cozy')
  expect(latestScene([ref(CINEMA)], STATES)).toBeNull()
  expect(latestScene([ref(COZY), ref(BRIGHT)], STATES)).toBe('scene.cozy')
  const tile = { id: 't', type: 'switch', x: 0, y: 0, ...ref(COFFEE), style: 'tile' } as HomeElement
  expect([widthOf(tile), heightOf(tile)]).toEqual([150, 118])
  const sceneTile = { id: 's', type: 'scene', x: 0, y: 0, ...ref(COZY), style: 'tile' } as HomeElement
  expect([widthOf(sceneTile), heightOf(sceneTile)]).toEqual([150, 118])
  expect(totalPower([ref(COFFEE), ref(TV), ref(ROUTER), ref(GUESTS)], STATES)).toBe(1249)
  expect(totalPower([ref(GUESTS)], STATES)).toBeNull()
  expect([watts(9), watts(1240), watts(12_500), watts(null)]).toEqual(['9 W', '1.2 kW', '13 kW', ''])
  expect([sceneSign('Kino'), sceneSign('Gute Nacht'), sceneSign('Cozy'), sceneSign('Whatever')]).toEqual(['film', 'moon', 'sofa', 'spark'])
  const after = withNews(page([]), { page_id: 9, actions: { [COFFEE.entity_id]: { missing: false, power: 17 } } })
  expect(after.actions![COFFEE.entity_id]).toMatchObject({ power: 17, on: true, name: 'Coffee machine' })
})