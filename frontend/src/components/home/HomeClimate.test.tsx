/**
 * Thermostats on a home page in the browser: the room read by its sensor or,
 * when that one is gone, by the thermostat with a mark; targets, modes and
 * presets shown read-only; history in the details; sensor chosen while
 * arranging; thermostats added like lamps; and no mutation POST from any
 * ordinary click, key or pointer gesture.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { vi } from 'vitest'

import { CLIMATE_STYLES, type ClimateHistory, type ClimateOffer, type ClimateView, type HomeAnswer } from '../../lib/home'
import { HomePage } from './HomePage'

type Sent = { url: string; method: string; body: Record<string, unknown> | null }

function thermostat(rid: string, entity_id: string, name: string, extra: Partial<ClimateView> = {}): ClimateView {
  return {
    rid, entity_id, name, area: name, device: '', unavailable: false, on: true, mode: 'heat', modes: ['off', 'heat', 'auto'], action: 'heating',
    current: 20.5, target: 21.5, target_low: null, target_high: null, settable: true, min: 7, max: 30, step: 0.5,
    preset: 'comfort', presets: ['comfort', 'eco', 'away'], unit: '°C', reading: 20.5, sensor: null, ...extra,
  }
}

const LIVING = thermostat('r-heat-living', 'climate.living_room', 'Living room', { reading: 21.3, sensor: { name: 'Living room temperature', state: 'ok' } })
const BED = thermostat('r-heat-bed', 'climate.bedroom', 'Bedroom', { on: false, mode: 'off', modes: ['off', 'heat'], action: 'off', current: 18.2, reading: 18.2, target: 17, presets: [], preset: null,
  sensor: { name: 'Old sensor', state: 'missing' } })

const ANSWER: HomeAnswer = {
  version: 2,
  problem: null,
  layout: {
    integration_id: 1,
    elements: [
      { id: 'living-h', type: 'heading', x: 16, y: 16, text: 'Living room' },
      { id: 'garden-h', type: 'heading', x: 400, y: 16, text: 'Upstairs' },
      { id: 'living', type: 'climate', x: 16, y: 56, rid: 'r-heat-living', entity_id: 'climate.living_room', name: 'Living room', style: 'pill',
        sensor: { rid: 'r-temp-living', entity_id: 'sensor.living_room_temperature', name: 'Living room temperature' } },
      { id: 'bed', type: 'climate', x: 400, y: 56, rid: 'r-heat-bed', entity_id: 'climate.bedroom', name: 'Bedroom', style: 'pill',
        sensor: { rid: 'r-gone', entity_id: 'sensor.thrown_away', name: 'Old sensor' } },
      { id: 'bath', type: 'climate', x: 16, y: 112, rid: 'r-heat-bath', entity_id: 'climate.bathroom', name: 'Bathroom', style: 'pill', sensor: null },
    ],
  },
  lights: {},
  climates: {
    living: { ...LIVING, missing: false },
    bed: { ...BED, missing: false },
    bath: { missing: true },
  },
}

const OFFER: ClimateOffer = {
  problem: null,
  climates: [LIVING, BED, thermostat('r-heat-kids', 'climate.kids_room', 'Kids room'), thermostat('r-heat-hall', 'climate.hall', 'Hall')],
  sensors: [
    { rid: 'r-temp-bed', entity_id: 'sensor.bedroom_temperature', name: 'Bedroom temperature', area: 'Bedroom', device: '', current: 18.9, unit: '°C', unavailable: false },
    { rid: 'r-temp-living', entity_id: 'sensor.living_room_temperature', name: 'Living room temperature', area: 'Living room', device: '', current: 21.3, unit: '°C', unavailable: false },
  ],
}

const HOUR = 3_600_000
const START = Date.UTC(2026, 9, 19, 10)
/** A day of the living room: 18 at night, 21.5 from six, heating twice. */
const HISTORY: ClimateHistory = {
  period: '24h', start: START, end: START + 24 * HOUR, zone: 'Europe/Berlin', step: '5minute', sensor: 'sensor.living_room_temperature', problem: null,
  room: Array.from({ length: 24 }, (_, hour) => [START + hour * HOUR, 19 + hour / 10, 18.8 + hour / 10, 19.2 + hour / 10] as [number, number, number, number]),
  target: [[START, 21.5], [START + 12 * HOUR, 18], [START + 20 * HOUR, 21.5]],
  heating: [[START + 20 * HOUR, START + 21 * HOUR + 20 * 60_000], [START + 23 * HOUR, START + 23.5 * HOUR]],
  today: { low: 18.2, high: 21.6, heated: 3 * HOUR / 1000 + 20 * 60 }, yesterday: { heated: 4 * HOUR / 1000 + 5 * 60 },
}

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } })

function show({ canAct = true, canEdit = true, editing = false, answer = ANSWER, history = HISTORY as ClimateHistory } = {}) {
  const sent: Sent[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : null
    sent.push({ url, method, body })
    if (method === 'PUT') return json({ layout: { ...answer.layout, elements: body.elements }, version: answer.version + 1 })
    if (url.includes('/history')) return json(history)
    if (url.includes('/home/climates')) return json(OFFER)
    if (url.includes('/home/lights')) return json({ lights: [], problem: null })
    return json(answer)
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <HomePage pageId={9} editing={editing} canEdit={canEdit} canAct={canAct} onAddPage={() => undefined} onSettings={() => undefined} onDone={() => undefined} />
    </QueryClientProvider>,
  )
  return sent
}

const posts = (sent: Sent[]) => sent.filter((one) => one.method === 'POST')
const puts = (sent: Sent[]) => sent.filter((one) => one.method === 'PUT')
const pill = (entity: string) => document.querySelector(`[data-climate="${entity}"]`) as HTMLElement
/** Waits until the page has drawn the thermostat, then hands it over. */
const findPill = (entity: string) =>
  waitFor(() => {
    const found = pill(entity)
    if (!found) throw new Error(`${entity} is not drawn yet`)
    return found
  })
const wait = (ms: number) => act(async () => new Promise((resolve) => window.setTimeout(resolve, ms)))

it('reads each room by its sensor, and marks the one read by its thermostat because the sensor went', async () => {
  show()
  await screen.findByText('Living room', { selector: '[data-climate] *' })
  const living = pill('climate.living_room')
  expect(within(living).getByText('21.3°', { exact: false })).toHaveAttribute('data-reading')
  expect(living.querySelector('[data-target]')).toHaveTextContent('21.5°')
  const bed = pill('climate.bedroom')
  expect(bed.querySelector('[data-reading]')).toHaveTextContent('18.2° *')
  expect(bed.title).toContain('Old sensor is not answering')
  expect(bed.querySelector('[data-target]')).toHaveTextContent('off')
  expect(within(bed).queryByRole('button', { name: /Warmer/ })).not.toBeInTheDocument()
  expect(pill('climate.bathroom')).toHaveTextContent('gone')
})

it('shows the target read-only with no plus or minus controls and no mutation', async () => {
  const sent = show()
  const living = await findPill('climate.living_room')
  expect(within(living).queryByRole('button', { name: /Warmer|Colder/ })).not.toBeInTheDocument()
  expect(living.querySelector('[data-target]')).toHaveTextContent('21.5°')
  const mainButton = main('climate.living_room')
  fireEvent.keyDown(mainButton, { key: 'ArrowRight' })
  fireEvent.pointerDown(mainButton, { pointerId: 1, button: 0, clientX: 100, clientY: 20 })
  fireEvent.pointerMove(mainButton, { pointerId: 1, clientX: 160, clientY: 20 })
  fireEvent.pointerUp(mainButton, { pointerId: 1, clientX: 160, clientY: 20 })
  await wait(1200)
  expect(posts(sent)).toEqual([])
  expect(living.querySelector('[data-target]')).toHaveTextContent('21.5°')
})

it('opens the details at a tap and shows the mode and preset read-only', async () => {
  const sent = show()
  const bed = await findPill('climate.bedroom')
  fireEvent.click(within(bed).getByRole('button', { name: /^Bedroom/ }))
  const panel = await screen.findByRole('dialog')
  expect(panel).toHaveTextContent('Old sensor is not answering')
  expect(within(panel).queryByRole('radio', { name: 'Comfort' })).not.toBeInTheDocument()
  // No presets, and no heading for them either.
  expect(panel).not.toHaveTextContent('Preset')
  expect(within(panel).queryByRole('button', { name: 'Heat' })).not.toBeInTheDocument()
  expect(panel.querySelector('[data-mode="off"]')).toHaveAttribute('aria-current', 'true')
  expect(panel.querySelector('[data-mode="heat"]')).not.toHaveAttribute('aria-current')
  fireEvent.click(panel.querySelector('[data-mode="heat"]')!)
  await wait(50)
  expect(posts(sent)).toEqual([])
  fireEvent.keyDown(window, { key: 'Escape' })
  fireEvent.click(within(pill('climate.living_room')).getByRole('button', { name: /^Living room/ }))
  const living = await screen.findByRole('dialog')
  expect(within(living).getByText('Heating')).toHaveAttribute('data-action')
  expect(living.querySelector('[data-preset="comfort"]')).toHaveAttribute('aria-current', 'true')
  expect(living.querySelector('[data-preset="eco"]')).not.toHaveAttribute('aria-current')
  expect(within(living).queryByRole('button', { name: 'Eco' })).not.toBeInTheDocument()
  fireEvent.click(living.querySelector('[data-preset="eco"]')!)
  await wait(50)
  expect(posts(sent)).toEqual([])
})

it('gives nobody plus, minus, mode or preset buttons, while keeping history readable', async () => {
  const sent = show({ canAct: false, canEdit: false })
  const living = await findPill('climate.living_room')
  expect(within(living).queryByRole('button', { name: /Warmer|Colder/ })).not.toBeInTheDocument()
  fireEvent.click(within(living).getByRole('button', { name: /^Living room/ }))
  const panel = await screen.findByRole('dialog')
  expect(within(panel).queryByRole('button', { name: /Warmer|Colder/ })).not.toBeInTheDocument()
  expect(within(panel).queryByRole('slider')).not.toBeInTheDocument()
  expect(within(panel).queryByRole('radio', { name: 'Eco' })).not.toBeInTheDocument()
  const modes = within(panel).getByRole('group', { name: 'Mode' })
  expect(within(modes).queryAllByRole('button')).toHaveLength(0)
  expect(within(panel).getByRole('radio', { name: '7 d' })).toBeEnabled()
  expect(posts(sent)).toEqual([])
})

it('reads a room by the sensor chosen while arranging, or by the thermostat again', async () => {
  const sent = show({ editing: true })
  const bed = await findPill('climate.bedroom')
  // The tools stand beside the pill, which clips what reaches past its edge.
  const tools = bed.parentElement as HTMLElement
  fireEvent.click(within(tools).getByRole('button', { name: 'Read the room by' }))
  fireEvent.click(await within(tools).findByRole('menuitemradio', { name: /Bedroom temperature/ }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  const chosen = (puts(sent)[0].body!.elements as Record<string, unknown>[]).find((element) => element.id === 'bed')
  expect(chosen).toMatchObject({ type: 'climate', sensor: { rid: 'r-temp-bed', entity_id: 'sensor.bedroom_temperature', name: 'Bedroom temperature' } })
  // The reading comes from the server, so the page is asked again.
  await waitFor(() => expect(sent.filter((one) => one.method === 'GET' && one.url.endsWith('/pages/9/home')).length).toBeGreaterThan(1))
  fireEvent.click(within(pill('climate.living_room').parentElement as HTMLElement).getByRole('button', { name: 'Read the room by' }))
  fireEvent.click(await within(pill('climate.living_room').parentElement as HTMLElement).findByRole('menuitemradio', { name: 'The thermostat itself' }))
  expect(within(pill('climate.living_room')).queryByRole('menu')).not.toBeInTheDocument()
  await waitFor(() => expect(puts(sent)).toHaveLength(2))
  expect((puts(sent)[1].body!.elements as Record<string, unknown>[]).find((element) => element.id === 'living')).toMatchObject({ sensor: null })
})

it('adds thermostats as lamps are added, below what stands, read by themselves', async () => {
  const sent = show({ editing: true })
  await findPill('climate.living_room')
  fireEvent.click(screen.getByRole('button', { name: 'Heating' }))
  expect(await screen.findByRole('checkbox', { name: 'Living room' })).toBeDisabled()
  fireEvent.click(screen.getByRole('checkbox', { name: 'Kids room' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Hall' }))
  fireEvent.click(screen.getByRole('button', { name: 'Add (2)' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  const added = (puts(sent)[0].body!.elements as Record<string, unknown>[]).filter((element) => !['living-h', 'garden-h', 'living', 'bed', 'bath'].includes(String(element.id)))
  // Side by side as far apart as a thermostat's pill is wide (320 and a gap), not a lamp's.
  expect(added).toEqual([
    expect.objectContaining({ type: 'climate', rid: 'r-heat-kids', entity_id: 'climate.kids_room', name: 'Kids room', style: 'pill', sensor: null, x: 16, y: 168 }),
    expect.objectContaining({ type: 'climate', rid: 'r-heat-hall', entity_id: 'climate.hall', name: 'Hall', sensor: null, x: 352, y: 168 }),
  ])
})

it('shows a phone each thermostat under its heading, the width of the screen', async () => {
  const wide = window.matchMedia
  window.matchMedia = ((query: string) => ({ matches: true, media: query, addEventListener: () => undefined, removeEventListener: () => undefined })) as unknown as typeof window.matchMedia
  try {
    show()
    await findPill('climate.bedroom')
    expect(within(document.querySelector('[data-phone-group="garden-h"]') as HTMLElement).getByText('Bedroom')).toBeInTheDocument()
    expect(pill('climate.bedroom').parentElement).toHaveClass('w-full')
    expect(pill('climate.bedroom')).toHaveClass('w-full')
  } finally {
    window.matchMedia = wide
  }
})

// -- swiping, turning and the ten styles -------------------------------------------

const main = (entity: string) => (pill(entity).matches('button') ? pill(entity) : (pill(entity).querySelector('[data-main]') as HTMLElement))

it('issues no mutation on swipe, pointer or key gestures over a thermostat', async () => {
  const sent = show()
  await findPill('climate.living_room')
  const surface = main('climate.living_room')
  fireEvent.pointerDown(surface, { pointerId: 1, button: 0, clientX: 100, clientY: 20 })
  fireEvent.pointerMove(surface, { pointerId: 1, clientX: 180, clientY: 20 })
  fireEvent.pointerMove(surface, { pointerId: 1, clientX: 100, clientY: 140 })
  fireEvent.pointerUp(surface, { pointerId: 1, clientX: 100, clientY: 140 })
  fireEvent.keyDown(surface, { key: 'ArrowRight' })
  fireEvent.keyDown(surface, { key: 'ArrowUp' })
  await wait(1200)
  expect(posts(sent)).toEqual([])
  expect(pill('climate.living_room').querySelector('[data-target]')).toHaveTextContent('21.5°')
})

const STYLED = (style: string): HomeAnswer => ({
  ...ANSWER,
  layout: { ...ANSWER.layout, elements: ANSWER.layout.elements.map((element) => (element.id === 'living' ? { ...element, style } : element)) as HomeAnswer['layout']['elements'] },
})

it('draws a dial read-only and sends nothing when it is touched', async () => {
  const measured = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({ left: 0, top: 0, width: 100, height: 124, right: 100, bottom: 124, x: 0, y: 0, toJSON: () => ({}) } as DOMRect)
  try {
    const sent = show({ answer: STYLED('dial') })
    await findPill('climate.living_room')
    const dial = main('climate.living_room')
    expect(dial).toHaveAttribute('data-style', 'dial')
    fireEvent.pointerDown(dial, { pointerId: 1, button: 0, clientX: 50, clientY: 10 })
    fireEvent.pointerMove(dial, { pointerId: 1, clientX: 100, clientY: 50 })
    fireEvent.pointerUp(dial, { pointerId: 1, clientX: 100, clientY: 50 })
    expect(dial.querySelector('[data-target]')).toHaveTextContent('21.5°')
    await wait(1200)
    expect(posts(sent)).toEqual([])
  } finally {
    measured.mockRestore()
  }
})

it('draws a thermostat in each of the ten styles, each with its room and its target', async () => {
  for (const style of CLIMATE_STYLES) {
    cleanup()
    show({ answer: STYLED(style) })
    const living = await findPill('climate.living_room')
    expect(living, style).toHaveAttribute('data-style', style)
    expect(living.querySelector('[data-reading]'), style).toHaveTextContent('21.3°')
    // The valve head says the mark of its scale: 21.5 degrees are about a 3.
    expect(living.querySelector('[data-target]'), style).toHaveTextContent(style === 'valve' ? '3' : '21.5°')
    expect(main('climate.living_room').getAttribute('aria-label'), style).toContain('21.5°')
    // Every style is read-only: no plus or minus controls anywhere.
    const steps = within(living.parentElement as HTMLElement).queryAllByRole('button', { name: /Warmer|Colder/ })
    expect(steps.length, style).toBe(0)
  }
})

it('changes the style of a thermostat while arranging, and adds new ones in the style picked', async () => {
  const sent = show({ editing: true })
  await findPill('climate.bedroom')
  const tools = pill('climate.bedroom').parentElement as HTMLElement
  fireEvent.click(within(tools).getByRole('button', { name: 'Choose a style' }))
  fireEvent.click(within(tools).getByRole('menuitemradio', { name: 'Dial' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect((puts(sent)[0].body!.elements as Record<string, unknown>[]).find((element) => element.id === 'bed')).toMatchObject({ style: 'dial' })

  fireEvent.click(screen.getByRole('button', { name: 'Heating' }))
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Kids room' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Hall' }))
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'digits' } })
  fireEvent.click(screen.getByRole('button', { name: 'Add (2)' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(2))
  const added = (puts(sent)[1].body!.elements as Record<string, unknown>[]).filter((element) => ['r-heat-kids', 'r-heat-hall'].includes(String(element.rid)))
  // Spaced for big digits (150 and a gap).
  expect(added.map((element) => [element.style, element.x])).toEqual([['digits', 16], ['digits', 184]])
})

it('shows a valve head read-only, its mark unchanged by key presses', async () => {
  const sent = show({ answer: STYLED('valve') })
  const valve = main(await findPill('climate.living_room').then(() => 'climate.living_room'))
  expect(valve.querySelector('[data-target]')).toHaveTextContent('3')
  fireEvent.keyDown(valve, { key: 'ArrowUp' })
  fireEvent.keyDown(valve, { key: 'ArrowUp' })
  await wait(1200)
  expect(valve.querySelector('[data-target]')).toHaveTextContent('3')
  expect(posts(sent)).toEqual([])
})

it('shows a thermostat that steps in tenths read-only without controls', async () => {
  const tenths: HomeAnswer = { ...ANSWER, climates: { ...ANSWER.climates, living: { ...LIVING, step: 0.1, target: 21.3, missing: false } } }
  const sent = show({ answer: tenths })
  await findPill('climate.living_room')
  const living = pill('climate.living_room')
  expect(living.querySelector('[data-target]')).toHaveTextContent('21.3°')
  expect(within(living).queryByRole('button', { name: /Warmer|Colder/ })).not.toBeInTheDocument()
  fireEvent.keyDown(main('climate.living_room'), { key: 'ArrowRight' })
  await wait(1200)
  expect(posts(sent)).toEqual([])
  expect(living.querySelector('[data-target]')).toHaveTextContent('21.3°')
})

it('shows in the details what the thermostat did, and asks for the week when the week is chosen', async () => {
  const sent = show()
  fireEvent.click(within(await findPill('climate.living_room')).getByRole('button', { name: /^Living room/ }))
  const details = await screen.findByRole('dialog')
  const history = await waitFor(() => {
    const found = details.querySelector('[data-history-stats]')
    if (!found) throw new Error('no history yet')
    return found as HTMLElement
  })
  expect(sent.some((one) => one.url.endsWith('/pages/9/home/climates/living/history?period=24h'))).toBe(true)
  expect(within(history).getByText('3 h 20')).toBeInTheDocument()
  expect(within(history).getByText('4 h 05')).toBeInTheDocument()
  expect(details.querySelectorAll('[data-span]')).toHaveLength(2)
  expect(details.querySelector('[data-steps]')).not.toBeNull()
  fireEvent.click(within(details).getByRole('radio', { name: '7 d' }))
  await waitFor(() => expect(sent.some((one) => one.url.endsWith('/climates/living/history?period=7d'))).toBe(true))
})

it('says so when a thermostat never tells when it heats, rather than drawing a day without heating', async () => {
  show({ history: { ...HISTORY, heating: null, today: { ...HISTORY.today, heated: null }, yesterday: { heated: null } } })
  fireEvent.click(within(await findPill('climate.living_room')).getByRole('button', { name: /^Living room/ }))
  const details = await screen.findByRole('dialog')
  await waitFor(() => expect(details.querySelector('[data-no-heating]')).not.toBeNull())
  expect(details.querySelector('[data-heated]')).toBeNull()
  expect(details.querySelectorAll('[data-span]')).toHaveLength(0)
})