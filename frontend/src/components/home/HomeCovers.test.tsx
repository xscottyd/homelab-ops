/**
 * Shutters and blinds on a home page in the browser: what each style says
 * read-only (where, moving, offline, gone), the slats of a blind, the
 * details, a group and positions of a card's own, the picker and arranging,
 * and no mutation POST from any ordinary gesture. jsdom measures nothing:
 * the drawings are stood in for at 300 by 100 pixels.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterAll, afterEach, beforeAll, beforeEach, vi } from 'vitest'

import { positionAt, sceneHolds, withNews, type CoverInfo, type CoverState, type HomeAnswer, type HomeElement } from '../../lib/home'
import { HomePage } from './HomePage'

type Sent = { url: string; method: string; body: Record<string, unknown> | null }

function cover(entity: string, name: string, extra: Partial<CoverInfo> = {}): CoverInfo {
  return { rid: `r-${entity}`, entity_id: `cover.${entity}`, name, area: 'Living room', device: '', device_class: 'shutter', unavailable: false, position: 0, tilt: null,
    moving: null, can_open: true, can_close: true, settable: true, stoppable: true, tiltable: false, ...extra }
}
const ref = (one: CoverInfo) => ({ rid: one.rid, entity_id: one.entity_id, name: one.name })

const TERRACE = cover('terrace', 'Terrace')
const KITCHEN = cover('kitchen', 'Kitchen', { position: 45 })
const BEDROOM = cover('bedroom', 'Bedroom', { position: 70, moving: 'down' })
const OFFICE = cover('office', 'Office blind', { position: 100, tilt: 45, tiltable: true, device_class: 'blind' })
const GARAGE = cover('garage', 'Garage door', { settable: false, stoppable: false })
const GUEST = cover('guest', 'Guest room', { unavailable: true, position: null })
const GONE = { rid: 'r-gone', entity_id: 'cover.thrown_away', name: 'Old shutter' }

const STATES: Record<string, CoverState> = Object.fromEntries([TERRACE, KITCHEN, BEDROOM, OFFICE, GARAGE, GUEST].map((one) => [one.entity_id, { ...one, missing: false } as CoverState]))
STATES[GONE.entity_id] = { missing: true }

const at = (id: string, y: number, rest: Record<string, unknown>) => ({ id, x: 16, y, ...rest }) as HomeElement

function page(elements: HomeElement[]): HomeAnswer {
  return { version: 1, problem: null, layout: { integration_id: 1, elements }, lights: {}, climates: {}, covers: STATES }
}

const measured = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect')
beforeAll(() => {
  measured.mockImplementation(function (this: HTMLElement) {
    const size = this.hasAttribute('data-main') ? { width: 300, height: 100 } : { width: 0, height: 0 }
    return { left: 0, top: 0, ...size, right: size.width, bottom: size.height, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
  })
})
afterAll(() => measured.mockRestore())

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
    if (url.includes('/home/covers')) return json({ covers: [TERRACE, KITCHEN, BEDROOM, OFFICE, GARAGE, GUEST], problem: null })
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
    if (!found || !found.querySelector('[data-state], [data-covers]') && !found.querySelector('[data-scene], [data-member]')) throw new Error(`${id} is not drawn yet`)
    return found
  })
const posts = (sent: Sent[]) => sent.filter((one) => one.method === 'POST')
const puts = (sent: Sent[]) => sent.filter((one) => one.method === 'PUT')
const lastElements = (sent: Sent[]) => puts(sent).at(-1)!.body!.elements as Record<string, unknown>[]
const wait = (ms: number) => act(async () => new Promise((resolve) => window.setTimeout(resolve, ms)))

// ---------------------------------------------------------------------------
// One cover
// ---------------------------------------------------------------------------

it('says where a cover stands, that it moves, that it is offline or gone, with no controls', async () => {
  show(page([
    at('t', 16, { type: 'cover', ...ref(TERRACE), style: 'pill' }), at('k', 64, { type: 'cover', ...ref(KITCHEN), style: 'pill' }),
    at('b', 112, { type: 'cover', ...ref(BEDROOM), style: 'pill' }), at('o', 160, { type: 'cover', ...ref(OFFICE), style: 'tile' }),
    at('g', 300, { type: 'cover', ...ref(GUEST), style: 'chip' }), at('x', 360, { type: 'cover', ...GONE, style: 'pill' }),
  ]))
  const text = async (id: string) => (await spot(id)).querySelector('[data-state]')!.textContent
  expect(await text('t')).toBe('closed')
  expect(await text('k')).toBe('45 %')
  expect(await text('b')).toBe('closing · 70 %')
  expect(await text('o')).toBe('Open')
  expect(await text('g')).toBe('offline')
  expect(await text('x')).toBe('gone')
  const bedroom = await spot('b')
  expect(within(bedroom).queryByRole('button', { name: /Stop Bedroom|Open Bedroom|Close Bedroom/ })).not.toBeInTheDocument()
  expect(within(await spot('t')).queryByRole('button', { name: /Open Terrace|Close Terrace|Stop Terrace/ })).not.toBeInTheDocument()
  expect(await spot('t')).not.toHaveAttribute('role')
  expect((await spot('t')).querySelector('[data-main]')).toHaveAttribute('role', 'button')
})

it('opens read-only details on a tap and sends no mutation on arrows, drags or keys', async () => {
  const sent = show(page([at('k', 16, { type: 'cover', ...ref(KITCHEN), style: 'pill' }), at('w', 64, { type: 'cover', ...ref(TERRACE), style: 'window' }), at('b', 140, { type: 'cover', ...ref(BEDROOM), style: 'tile' })]))
  const kitchen = await spot('k')
  const pill = kitchen.querySelector('[data-main]') as HTMLElement
  expect(within(kitchen).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  fireEvent.pointerDown(pill, { pointerId: 1, button: 0, clientX: 30, clientY: 20 })
  fireEvent.pointerMove(pill, { pointerId: 1, clientX: 180, clientY: 20 })
  fireEvent.pointerUp(pill, { pointerId: 1, clientX: 180, clientY: 20 })
  expect(kitchen.querySelector('[data-state]')).toHaveTextContent('45 %')
  fireEvent.keyDown(pill, { key: 'ArrowUp' })
  fireEvent.click(pill)
  const details = await screen.findByRole('dialog')
  expect(details).toHaveTextContent('Kitchen')
  expect(within(details).queryByRole('slider')).not.toBeInTheDocument()
  expect(within(details).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  fireEvent.keyDown(details, { key: 'Escape' })
  const window_ = (await spot('w')).querySelector('[data-main]') as HTMLElement
  fireEvent.pointerDown(window_, { pointerId: 2, button: 0, clientX: 50, clientY: 90 })
  fireEvent.pointerMove(window_, { pointerId: 2, clientX: 50, clientY: 60 })
  fireEvent.pointerUp(window_, { pointerId: 2, clientX: 50, clientY: 26 })
  fireEvent.keyDown(window_, { key: 'ArrowDown' })
  await wait(700)
  expect(posts(sent)).toEqual([])
  expect((await spot('k')).querySelector('[data-state]')).toHaveTextContent('45 %')
  expect((await spot('w')).querySelector('[data-state]')).toHaveTextContent('closed')
  expect(within(await spot('b')).queryByRole('button', { name: /Stop Bedroom/ })).not.toBeInTheDocument()
})

it('opens the details at a tap, with only what the cover has, read-only', async () => {
  const sent = show(page([at('g', 16, { type: 'cover', ...ref(GARAGE), style: 'chip' }), at('o', 64, { type: 'cover', ...ref(OFFICE), style: 'pill' })]))
  fireEvent.click((await spot('g')).querySelector('[data-main]')!)
  let details = await screen.findByRole('dialog')
  expect(within(details).queryByRole('slider')).not.toBeInTheDocument()
  expect(within(details).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  fireEvent.keyDown(details, { key: 'Escape' })
  fireEvent.contextMenu((await spot('o')).querySelector('[data-main]')!)
  details = await screen.findByRole('dialog')
  expect(details).toHaveTextContent('Office blind')
  expect(within(details).queryByRole('slider')).not.toBeInTheDocument()
  expect(details.querySelector('[data-tilt]')).toHaveTextContent('45 %')
  await wait(50)
  expect(posts(sent)).toEqual([])
})

it('shows the slats of a blind under its pill read-only, and says a shutter has none', async () => {
  const sent = show(page([at('o', 16, { type: 'cover', ...ref(OFFICE), style: 'tilt' }), at('t', 120, { type: 'cover', ...ref(TERRACE), style: 'tilt' })]))
  const office = await spot('o')
  const slats = within(office).getByLabelText('Slats of Office blind')
  expect(slats).toHaveTextContent('45 %')
  expect(within(office).queryByRole('slider')).not.toBeInTheDocument()
  fireEvent.click(slats)
  await wait(50)
  expect(posts(sent)).toEqual([])
  expect((await spot('o')).querySelector('[data-tilt]')).toHaveTextContent('45 %')
  expect((await spot('t')).querySelector('[data-no-slats]')).toHaveTextContent('No slats')
})

it('gives who may only look the same read-only cover state and details', async () => {
  const sent = show(page([at('k', 16, { type: 'cover', ...ref(KITCHEN), style: 'pill' })]), { canAct: false, canEdit: false })
  const kitchen = await spot('k')
  expect(within(kitchen).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  const pill = kitchen.querySelector('[data-main]') as HTMLElement
  fireEvent.pointerDown(pill, { pointerId: 1, button: 0, clientX: 30, clientY: 20 })
  fireEvent.pointerMove(pill, { pointerId: 1, clientX: 200, clientY: 20 })
  fireEvent.pointerUp(pill, { pointerId: 1, clientX: 200, clientY: 20 })
  expect(kitchen.querySelector('[data-state]')).toHaveTextContent('45 %')
  fireEvent.click(pill)
  const details = await screen.findByRole('dialog')
  expect(within(details).queryByRole('slider')).not.toBeInTheDocument()
  expect(within(details).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  expect(posts(sent)).toEqual([])
})

it('takes a press that hardly moved for a tap, and keeps the arrow keys from changing anything', async () => {
  const sent = show(page([at('k', 16, { type: 'cover', ...ref(KITCHEN), style: 'pill' }), at('t', 64, { type: 'cover', ...ref(TERRACE), style: 'pill' })]))
  const pill = (await spot('k')).querySelector('[data-main]') as HTMLElement
  fireEvent.pointerDown(pill, { pointerId: 1, button: 0, clientX: 30, clientY: 20 })
  fireEvent.pointerMove(pill, { pointerId: 1, clientX: 33, clientY: 21 })
  fireEvent.pointerUp(pill, { pointerId: 1, clientX: 33, clientY: 21 })
  fireEvent.click(pill)
  expect(await screen.findByRole('dialog')).toHaveTextContent('Kitchen')
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
  const terrace = (await spot('t')).querySelector('[data-main]') as HTMLElement
  fireEvent.keyDown(terrace, { key: 'ArrowDown' })
  await wait(700)
  expect(posts(sent)).toEqual([])
  expect((await spot('t')).querySelector('[data-state]')).toHaveTextContent('closed')
})

// ---------------------------------------------------------------------------
// Several
// ---------------------------------------------------------------------------

it('shows a group read-only, with member details read-only and no group controls', async () => {
  const sent = show(page([at('f', 16, { type: 'covers', style: 'group', title: 'Downstairs', sensors: [ref(TERRACE), ref(KITCHEN), ref(GUEST), GONE] })]))
  const card = await spot('f')
  expect(card).toHaveTextContent('Downstairs')
  expect(card.querySelector('[data-member="cover.thrown_away"]')).toHaveTextContent('gone')
  expect(card.querySelector('[data-member="cover.guest"]')).toHaveTextContent('offline')
  expect(within(card).queryByRole('button', { name: /Open all|Close all|Stop all/ })).not.toBeInTheDocument()
  fireEvent.click(card.querySelector('[data-member="cover.kitchen"]')!)
  const details = await screen.findByRole('dialog')
  expect(details).toHaveTextContent('Kitchen')
  expect(within(details).queryByRole('button', { name: /^(Open|Close|Stop) / })).not.toBeInTheDocument()
  await wait(50)
  expect(posts(sent)).toEqual([])
})

it('lights the position a card of positions stands at without moving anything', async () => {
  const sent = show(page([at('g', 16, { type: 'covers', style: 'scenes', title: '', sensors: [ref(TERRACE), ref(GARAGE)],
    scenes: [{ name: 'Morning', position: 100 }, { name: 'Night', position: 0 }] })]))
  const card = await spot('g')
  expect(card).toHaveTextContent('All covers')
  expect(card.querySelector('[data-scene="1"]')).toHaveClass('is-on')
  expect(card.querySelector('[data-scene="1"]')).toHaveAttribute('data-on')
  expect(card.querySelector('[data-scene="0"]')).not.toHaveClass('is-on')
  expect(within(card).queryByRole('button', { name: /Morning|Night/ })).not.toBeInTheDocument()
  fireEvent.click(card.querySelector('[data-scene="0"]')!)
  await wait(50)
  expect(posts(sent)).toEqual([])
  expect(card.querySelector('[data-scene="0"]')).not.toHaveClass('is-on')
})

// ---------------------------------------------------------------------------
// Picking and arranging
// ---------------------------------------------------------------------------

it('adds a card of positions with its own names, or one cover each', async () => {
  const sent = show(page([]), { editing: true })
  fireEvent.click((await screen.findAllByRole('button', { name: 'Cover' }))[0])
  let dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Kitchen')
  fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'scenes' } })
  const names = within(dialog).getAllByRole('textbox', { name: 'Name of the position' })
  expect(names.map((one) => (one as HTMLInputElement).value)).toEqual(['Morning', 'Shade', 'Night'])
  fireEvent.change(names[1], { target: { value: 'Sun' } })
  fireEvent.change(within(dialog).getAllByRole('spinbutton', { name: 'Position in percent' })[1], { target: { value: '20' } })
  fireEvent.click(within(dialog).getAllByRole('button', { name: 'Remove position' })[2])
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Terrace' }))
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Kitchen' }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect(lastElements(sent)[0]).toMatchObject({ type: 'covers', style: 'scenes', scenes: [{ name: 'Morning', position: 100 }, { name: 'Sun', position: 20 }],
    sensors: [expect.objectContaining({ entity_id: TERRACE.entity_id }), expect.objectContaining({ entity_id: KITCHEN.entity_id })] })

  fireEvent.click(screen.getByRole('button', { name: 'Cover' }))
  dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Kitchen')
  fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'window' } })
  expect(within(dialog).queryByRole('textbox', { name: 'Name of the position' })).not.toBeInTheDocument()
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Kitchen' }))
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Bedroom' }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add 2' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(2))
  expect(lastElements(sent).slice(1).map((one) => [one.type, one.style, one.entity_id])).toEqual([['cover', 'window', KITCHEN.entity_id], ['cover', 'window', BEDROOM.entity_id]])
})

it('turns a group into positions with the defaults of the page\'s language, and keeps a cover that is gone', async () => {
  const sent = show(page([at('f', 16, { type: 'covers', style: 'group', title: '', sensors: [ref(TERRACE), GONE] })]), { editing: true })
  const card = await spot('f')
  fireEvent.click(within(card).getByRole('button', { name: 'Choose a style' }))
  fireEvent.click(within(card).getByRole('menuitemradio', { name: 'Positions' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(1))
  expect(lastElements(sent)[0]).toMatchObject({ style: 'scenes', scenes: [{ name: 'Morning', position: 100 }, { name: 'Shade', position: 30 }, { name: 'Night', position: 0 }] })
  fireEvent.click(within(await spot('f')).getByRole('button', { name: 'Choose sensors' }))
  const dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Kitchen')
  fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Kitchen' }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply' }))
  await waitFor(() => expect(puts(sent)).toHaveLength(2))
  expect((lastElements(sent)[0].sensors as { entity_id: string }[]).map((one) => one.entity_id)).toEqual([TERRACE.entity_id, KITCHEN.entity_id, GONE.entity_id])
  await wait(0)
})

// ---------------------------------------------------------------------------
// The arithmetic
// ---------------------------------------------------------------------------

it('steps a dragged position by five, keeps the name of a cover when the stream tells it moved, and lights a position all stand at', () => {
  expect([positionAt(-0.2), positionAt(0.43), positionAt(0.6), positionAt(1.4)]).toEqual([0, 45, 60, 100])
  const before = page([at('k', 16, { type: 'cover', ...ref(KITCHEN), style: 'pill' })])
  const after = withNews(before, { page_id: 9, covers: { [KITCHEN.entity_id]: { missing: false, position: 52, moving: 'up' } } })
  expect(after.covers![KITCHEN.entity_id]).toMatchObject({ position: 52, moving: 'up', name: 'Kitchen', settable: true })
  const night = { name: 'Night', position: 0 }
  expect(sceneHolds(night, [STATES[TERRACE.entity_id], STATES[GARAGE.entity_id], STATES[GUEST.entity_id]])).toBe(true)
  expect(sceneHolds(night, [STATES[TERRACE.entity_id], STATES[KITCHEN.entity_id]])).toBe(false)
  expect(sceneHolds(night, [STATES[GUEST.entity_id]])).toBe(false)
})