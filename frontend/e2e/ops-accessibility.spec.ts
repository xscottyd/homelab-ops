/**
 * Responsive and accessibility closure for the Ops layout, page preferences and
 * top bar (master-plan Task 49).
 *
 * The matrix is four viewports in both themes: 1920x1080, 1440x900, 768x1024
 * and 390x844 in dark and light. Every cell is a test of its own so its result
 * is recorded separately; no cell is allowed to stand in for another.
 *
 * Named to sort after `first-start.spec.ts`: the first file of the run is the
 * only one that sees the setup wizard, and that file tests it. Every test here
 * signs in and leaves the demo board as it found it.
 */
import { expect, test, type Page } from '@playwright/test'

const ACCOUNT = { username: 'e2e-admin', password: 'A-long-enough-password-1' }
const CSRF = { 'X-Nexdeck-Request': '1' }
const VIEWPORTS = [
  { width: 1920, height: 1080 },
  { width: 1440, height: 900 },
  { width: 768, height: 1024 },
  { width: 390, height: 844 },
] as const
const MODES = ['dark', 'light'] as const

type BoardPage = { id: number; name: string; slug: string; position: number; kind?: string; widgets: { id: number; title: string }[] }
type BoardInfo = { id: number; slug: string; pages: BoardPage[] }
type Prefs = { overview_layout: 'signal' | 'focus' | 'topology'; page_order: number[]; hidden_pages: number[]; landing_page_id: number | null }

async function signIn(page: Page) {
  await page.goto('/')
  await expect(page.getByLabel('User name')).toBeVisible()
  await page.getByLabel('User name').fill(ACCOUNT.username)
  await page.getByLabel('Password', { exact: true }).fill(ACCOUNT.password)
  const confirm = page.getByLabel('Confirm password')
  if (await confirm.isVisible()) {
    await confirm.fill(ACCOUNT.password)
    await page.getByRole('button', { name: 'Next' }).click()
    await page.getByRole('button', { name: 'Next' }).click()
    await page.getByRole('button', { name: 'Finish' }).click()
  } else {
    await page.getByRole('button', { name: 'Sign in' }).click()
  }
  await expect(page).toHaveURL(/\/b\//)
}

async function setTheme(page: Page, theme: 'dark' | 'light') {
  const answer = await page.request.patch('/api/v1/auth/me', { headers: CSRF, data: { theme } })
  expect(answer.ok()).toBe(true)
}

async function boardOf(page: Page, slug = 'home'): Promise<BoardInfo> {
  const answer = await page.request.get(`/api/v1/boards/${slug}`)
  expect(answer.ok()).toBe(true)
  return answer.json() as Promise<BoardInfo>
}

async function readPreferences(page: Page, slug = 'home'): Promise<Prefs> {
  const answer = await page.request.get(`/api/v1/boards/${slug}/preferences`)
  expect(answer.ok()).toBe(true)
  return answer.json() as Promise<Prefs>
}

async function writePreferences(page: Page, preferences: Prefs, slug = 'home'): Promise<void> {
  const answer = await page.request.put(`/api/v1/boards/${slug}/preferences`, { headers: CSRF, data: preferences })
  if (!answer.ok()) throw new Error(`preferences refused: ${answer.status()} ${await answer.text()}`)
}

function defaultsFor(board: BoardInfo, overview: BoardPage): Prefs {
  return {
    overview_layout: 'signal',
    page_order: [...board.pages].sort((a, b) => a.position - b.position || a.id - b.id).map((one) => one.id),
    hidden_pages: [],
    landing_page_id: overview.id,
  }
}

async function expectNoOverflow(page: Page, where: string) {
  // The grid draws at its assumed width before the ResizeObserver reports the
  // real one, so wait until every card lies inside the board first (phone.spec.ts).
  await expect
    .poll(() =>
      page.evaluate(() => {
        const grid = document.querySelector('.board')
        if (!grid) return true
        const right = grid.getBoundingClientRect().right
        return [...grid.querySelectorAll(':scope > .react-grid-item')].every((element) => element.getBoundingClientRect().right <= right + 1)
      }),
    )
    .toBe(true)
  const widths = await page.evaluate(() => {
    const width = window.innerWidth
    const offenders = [...document.querySelectorAll<HTMLElement>('body *')]
      .map((element) => {
        const box = element.getBoundingClientRect()
        return { name: `${element.tagName.toLowerCase()}.${String(element.className).slice(0, 60)}`, right: Math.round(box.right), width: Math.round(box.width) }
      })
      .filter((one) => one.width > 0 && one.right > width + 1)
      .sort((a, b) => b.right - a.right)
      .slice(0, 6)
      .map((one) => `${one.name} right=${one.right} width=${one.width}`)
    return { document: document.documentElement.scrollWidth, window: width, offenders }
  })
  expect(widths.document, `horizontal overflow on ${where} at ${widths.window}px: ${widths.offenders.join('; ')}`).toBeLessThanOrEqual(widths.window)
}

async function navigationNames(page: Page, width: number): Promise<string[]> {
  if (width >= 768) {
    return page.getByRole('navigation', { name: 'Pages' }).getByRole('button').allTextContents()
  }
  return page.getByRole('navigation', { name: 'Boards' }).getByRole('combobox', { name: 'Pages' }).locator('option').allTextContents()
}

async function expectFocusVisible(page: Page) {
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur())
  await page.keyboard.press('Tab')
  const focused = await page.evaluate(() => {
    const element = document.activeElement as HTMLElement | null
    if (!element) return null
    const style = getComputedStyle(element)
    return {
      tag: element.tagName,
      focusVisible: element.matches(':focus-visible'),
      outline: style.outlineStyle,
      outlineWidth: parseFloat(style.outlineWidth),
      shadow: style.boxShadow,
    }
  })
  expect(focused, 'nothing took the keyboard focus').not.toBeNull()
  expect(focused!.focusVisible, `the focused ${focused!.tag} does not match :focus-visible`).toBe(true)
  expect(
    (focused!.outline !== 'none' && focused!.outlineWidth > 0) || focused!.shadow !== 'none',
    `the focused ${focused!.tag} shows no focus ring`,
  ).toBe(true)
}

async function expectReducedMotion(page: Page) {
  const moved = await page.evaluate(() => {
    const long: string[] = []
    const toMs = (value: string) =>
      value.split(',').map((part) => {
        const text = part.trim()
        if (text.endsWith('ms')) return parseFloat(text)
        if (text.endsWith('s')) return parseFloat(text) * 1000
        return 0
      })
    for (const element of document.querySelectorAll<HTMLElement>('*')) {
      const style = getComputedStyle(element)
      const animations = style.animationName === 'none' ? [0] : toMs(style.animationDuration)
      const transitions = toMs(style.transitionDuration)
      if (animations.some((ms) => ms > 0.1)) long.push(`animation ${element.className || element.tagName}: ${style.animationDuration}`)
      if (transitions.some((ms) => ms > 0.1)) long.push(`transition ${element.className || element.tagName}: ${style.transitionDuration}`)
      if (long.length >= 5) break
    }
    const running = document
      .getAnimations()
      .filter((animation) => animation.playState === 'running')
      .map((animation) => {
        const effect = animation.effect as KeyframeEffect | null
        const timing = effect?.getComputedTiming()
        const duration = Number(timing?.duration ?? 0)
        return { duration, text: `${effect?.target?.className || effect?.target?.tagName || 'unknown'}:${duration}:${timing?.iterations}` }
      })
      .filter((one) => one.duration > 0.1)
      .map((one) => one.text)
    const blob = document.querySelector<HTMLElement>('.nd-blob')
    return { long, running, blob: blob ? getComputedStyle(blob).animationName : 'absent' }
  })
  expect(moved.long, 'motion still runs with prefers-reduced-motion').toEqual([])
  expect(moved.running, 'an animation is still playing with prefers-reduced-motion').toEqual([])
  if (moved.blob !== 'absent') expect(moved.blob, 'the aurora still moves').toBe('none')
}

async function compositionColumns(page: Page, layout: 'signal' | 'focus' | 'topology'): Promise<number> {
  return page.evaluate((which) => {
    const section = document.querySelector<HTMLElement>(
      which === 'signal' ? '[data-ops-slot="activity"]' : which === 'focus' ? '[data-ops-slot="network"]' : '[data-ops-slot="map"]',
    )
    const grid = which === 'topology' ? section?.parentElement?.parentElement : section?.parentElement
    if (!grid) return 0
    return getComputedStyle(grid).gridTemplateColumns.split(' ').filter((track) => track && track !== 'none').length
  }, layout)
}

test.describe.configure({ mode: 'serial' })

for (const viewport of VIEWPORTS) {
  for (const mode of MODES) {
    test(`${viewport.width}x${viewport.height} ${mode}: Ops, navigation and settings are responsive and accessible`, async ({ page }) => {
      const trouble: string[] = []
      page.on('pageerror', (error) => trouble.push(String(error)))
      await page.setViewportSize(viewport)
      await page.emulateMedia({ colorScheme: mode, reducedMotion: 'reduce' })
      await signIn(page)
      await setTheme(page, mode)
      const board = await boardOf(page)
      const overview = board.pages.find((one) => one.slug === 'overview')!
      const media = board.pages.find((one) => one.slug === 'media')!
      const network = board.pages.find((one) => one.slug === 'network')!
      const defaults = defaultsFor(board, overview)
      const expectedIds = [...overview.widgets.map((one) => one.id)].sort((a, b) => a - b)

      try {
        // Theme really followed the account, not just the query.
        await page.goto('/b/home')
        await expect(page.locator('html')).toHaveAttribute('data-theme', mode)
        await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
        await expectNoOverflow(page, 'landing overview')

        // All three compositions render every widget once on the expected column grid.
        for (const layout of ['signal', 'focus', 'topology'] as const) {
          await writePreferences(page, { ...defaults, overview_layout: layout })
          await page.goto('/b/home/overview')
          await expect(page.locator(`[data-ops-layout="${layout}"]`)).toBeVisible()
          await expectNoOverflow(page, `${layout} overview`)
          const rendered = await page
            .locator('[data-ops-widget]')
            .evaluateAll((elements) => elements.map((element) => Number(element.getAttribute('data-ops-widget'))).sort((a, b) => a - b))
          expect(rendered, `every widget renders exactly once in ${layout}`).toEqual(expectedIds)
          const expectedColumns = viewport.width >= 1280 ? 12 : viewport.width >= 768 ? 6 : 1
          expect(await compositionColumns(page, layout), `${layout} grid columns at ${viewport.width}`).toBe(expectedColumns)
        }
        await writePreferences(page, defaults)

        // Every seeded page route is reachable, rendered and free of sideways overflow.
        await page.goto('/b/home')
        await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
        expect((await navigationNames(page, viewport.width)).map((name) => name.trim())).toEqual(['Overview', 'Media', 'Network'])
        await expectNoOverflow(page, 'home landing')
        await page.goto('/b/home/media')
        await expect(page.locator('section[aria-label="Plex"]')).toBeVisible()
        await expectNoOverflow(page, 'media page')
        await page.goto('/b/home/network')
        await expect(page.locator('section[aria-label="UniFi"]')).toBeVisible()
        await expectNoOverflow(page, 'network page')
        await page.goto('/settings')
        await expect(page).toHaveURL(/\/settings/)
        await expect(page.getByRole('link', { name: 'Profile' }).first()).toBeVisible()
        await expectNoOverflow(page, 'settings page')

        // A hidden page leaves navigation, yet its direct route still opens.
        await writePreferences(page, { ...defaults, hidden_pages: [media.id] })
        await page.goto('/b/home/overview')
        await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
        expect((await navigationNames(page, viewport.width)).map((name) => name.trim())).toEqual(['Overview', 'Network'])
        await page.goto('/b/home/media')
        await expect(page.locator('section[aria-label="Plex"]')).toBeVisible()
        await expectNoOverflow(page, 'hidden media deep link')
        await writePreferences(page, defaults)
        await page.goto('/b/home/overview')
        await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()

        // Status is never colour alone: every status dot carries words.
        const dots = await page
          .locator('.dot[role="img"]')
          .evaluateAll((elements) => elements.map((element) => ({ label: element.getAttribute('aria-label') ?? '', title: element.getAttribute('title') ?? '' })))
        expect(dots.length).toBeGreaterThan(0)
        for (const dot of dots) {
          expect(dot.label.trim().length, 'a status dot has no accessible status text').toBeGreaterThan(0)
        }
        // Cards and their chip footers stay inside the viewport.
        const clipped = await page.evaluate(() => {
          const out: string[] = []
          for (const card of document.querySelectorAll<HTMLElement>('section.card')) {
            const box = card.getBoundingClientRect()
            if (box.width > 0 && (box.left < -1 || box.right > window.innerWidth + 1)) out.push(`card ${card.getAttribute('aria-label')}`)
            for (const footer of card.querySelectorAll<HTMLElement>('.chips')) {
              const inner = footer.getBoundingClientRect()
              if (inner.width > 0 && (inner.right > box.right + 1 || inner.left < box.left - 1)) out.push(`footer of ${card.getAttribute('aria-label')}`)
            }
          }
          return out.slice(0, 5)
        })
        expect(clipped, 'a card or card footer is clipped sideways').toEqual([])

        // Touch layouts keep 44px targets in the top bar too.
        if (viewport.width < 1024) {
          for (const name of ['Edit board']) {
            const box = await page.getByRole('button', { name }).first().boundingBox()
            expect(box, `${name} has no box`).not.toBeNull()
            expect(box!.width, `${name} touch target width`).toBeGreaterThanOrEqual(44)
            expect(box!.height, `${name} touch target height`).toBeGreaterThanOrEqual(44)
          }
        }
        if (viewport.width >= 768 && viewport.width < 1024) {
          for (const box of await page.getByRole('navigation', { name: 'Pages' }).getByRole('button').evaluateAll((elements) =>
            elements.map((element) => ({ width: element.getBoundingClientRect().width, height: element.getBoundingClientRect().height })),
          )) {
            expect(box.height, 'a page tab is shorter than 44px on a touch layout').toBeGreaterThanOrEqual(44)
            expect(box.width, 'a page tab is narrower than 44px on a touch layout').toBeGreaterThanOrEqual(44)
          }
        }

        // Settings sheet: fully on screen, footer not clipped, reachable and recoverable.
        const manager = page.getByRole('button', { name: 'Pages and layout' }).first()
        const managerBox = await manager.boundingBox()
        expect(managerBox, 'the Pages and layout button is missing').not.toBeNull()
        if (viewport.width < 1024) {
          expect(managerBox!.width, 'Pages and layout touch target width').toBeGreaterThanOrEqual(44)
          expect(managerBox!.height, 'Pages and layout touch target height').toBeGreaterThanOrEqual(44)
        }
        await manager.click()
        const dialog = page.getByRole('dialog', { name: 'Pages and Overview layout' })
        await expect(dialog).toBeVisible()
        const panel = dialog.locator('.glass-strong').first()
        const panelBox = await panel.boundingBox()
        expect(panelBox, 'the preferences dialog has no box').not.toBeNull()
        expect(panelBox!.x, 'the dialog starts off screen').toBeGreaterThanOrEqual(-1)
        expect(panelBox!.y, 'the dialog starts off screen').toBeGreaterThanOrEqual(-1)
        expect(panelBox!.x + panelBox!.width, 'the dialog runs past the right edge').toBeLessThanOrEqual(viewport.width + 1)
        expect(panelBox!.y + panelBox!.height, 'the dialog runs past the bottom edge').toBeLessThanOrEqual(viewport.height + 1)

        const footer = panel.locator('footer')
        for (const name of ['Reset defaults', 'Cancel', 'Save']) {
          const button = footer.getByRole('button', { name, exact: true })
          await expect(button, `${name} is clipped out of the settings footer`).toBeVisible()
          const box = await button.boundingBox()
          expect(box, `${name} has no box`).not.toBeNull()
          expect(box!.x, `${name} starts off screen`).toBeGreaterThanOrEqual(-1)
          expect(box!.x + box!.width, `${name} runs past the right edge`).toBeLessThanOrEqual(viewport.width + 1)
          expect(box!.y + box!.height, `${name} runs past the bottom edge`).toBeLessThanOrEqual(viewport.height + 1)
        }

        // Reorder rows: 44px controls, keyboard Up, desktop drag, handles hidden on touch layouts.
        const rows = dialog.locator('li[data-page-preference]')
        const rowIds = () => rows.evaluateAll((elements) => elements.map((element) => Number(element.getAttribute('data-page-preference'))))
        expect(await rowIds()).toEqual([overview.id, media.id, network.id])
        const moveNetworkUp = dialog.getByRole('button', { name: 'Move Network up' })
        const moveBox = await moveNetworkUp.boundingBox()
        expect(moveBox!.width, 'Move up touch target width').toBeGreaterThanOrEqual(44)
        expect(moveBox!.height, 'Move up touch target height').toBeGreaterThanOrEqual(44)
        await moveNetworkUp.focus()
        await page.keyboard.press('Enter')
        expect(await rowIds()).toEqual([overview.id, network.id, media.id])

        const grips = dialog.locator('svg.lucide-grip-vertical')
        if (viewport.width >= 1024) {
          await expect(grips.first(), 'desktop drag handle is hidden').toBeVisible()
          const source = dialog.locator(`li[data-page-preference="${network.id}"]`)
          const target = dialog.locator(`li[data-page-preference="${overview.id}"]`)
          await source.dragTo(target)
          await expect.poll(rowIds).toEqual([network.id, overview.id, media.id])
        } else {
          await expect(grips.first(), 'a drag handle is shown on a touch layout').toBeHidden()
        }
        await footer.getByRole('button', { name: 'Cancel', exact: true }).click()
        await expect(dialog).toBeHidden()

        // Visible keyboard focus and reduced motion.
        await expectFocusVisible(page)
        await expectReducedMotion(page)

        expect(trouble, `the browser reported: ${trouble.join(' | ')}`).toEqual([])
      } finally {
        await writePreferences(page, defaults)
        await setTheme(page, 'dark')
      }
    })
  }
}

test('page preferences persist order, visibility and landing; last page is protected and reset restores Signal', async ({ page }) => {
  const trouble: string[] = []
  page.on('pageerror', (error) => trouble.push(String(error)))
  await page.setViewportSize({ width: 1440, height: 900 })
  await signIn(page)
  await setTheme(page, 'dark')
  const board = await boardOf(page)
  const overview = board.pages.find((one) => one.slug === 'overview')!
  const media = board.pages.find((one) => one.slug === 'media')!
  const network = board.pages.find((one) => one.slug === 'network')!
  const defaults = defaultsFor(board, overview)
  try {
    await writePreferences(page, defaults)
    await page.goto('/b/home/overview')
    await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
    await page.getByRole('button', { name: 'Pages and layout' }).first().click()
    const dialog = page.getByRole('dialog', { name: 'Pages and Overview layout' })
    await dialog.getByRole('radio', { name: /Map/ }).click()
    await dialog.getByRole('checkbox', { name: 'Media' }).click()
    await dialog.getByRole('button', { name: 'Move Network up' }).click()
    await dialog.locator(`[data-page-preference="${network.id}"]`).getByRole('radio').click()
    await dialog.getByRole('button', { name: 'Save' }).click()
    await expect(dialog).toBeHidden()

    await expect.poll(async () => readPreferences(page)).toEqual({
      overview_layout: 'topology',
      page_order: [overview.id, network.id, media.id],
      hidden_pages: [media.id],
      landing_page_id: network.id,
    })
    await page.goto('/b/home')
    await expect(page).toHaveURL(/\/b\/home$/)
    await expect(page.locator('section[aria-label="UniFi"]')).toBeVisible()
    expect((await navigationNames(page, 1440)).map((name) => name.trim())).toEqual(['Overview', 'Network'])
    await page.goto('/b/home/media')
    await expect(page.locator('section[aria-label="Plex"]')).toBeVisible()
    await page.goto('/b/home/overview')
    await page.reload()
    await expect(page.locator('[data-ops-layout="topology"]')).toBeVisible()

    // Last visible page protection keeps the sheet open and says why.
    await page.getByRole('button', { name: 'Pages and layout' }).first().click()
    await dialog.getByRole('checkbox', { name: 'Overview' }).click()
    await dialog.getByRole('checkbox', { name: 'Network' }).click()
    await expect(dialog.getByRole('alert')).toHaveText('Keep at least one page visible.')
    await expect(dialog.getByRole('checkbox', { name: 'Network' })).toBeChecked()

    // Reset restores Signal, global order, every page visible and first page as landing.
    await dialog.getByRole('button', { name: 'Reset defaults' }).click()
    await dialog.getByRole('button', { name: 'Save' }).click()
    await expect(dialog).toBeHidden()
    await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
    await expect.poll(async () => readPreferences(page)).toEqual(defaults)
    expect((await navigationNames(page, 1440)).map((name) => name.trim())).toEqual(['Overview', 'Media', 'Network'])

    // Settings remains recoverable outside the removable content pages.
    await page.getByRole('button', { name: ACCOUNT.username, exact: true }).click()
    await page.getByRole('menuitem', { name: 'My settings' }).click()
    await expect(page).toHaveURL(/\/settings/)
    await expect(page.getByRole('link', { name: 'Profile' }).first()).toBeVisible()
    await page.goto('/b/home/overview')
    await expect(page.getByRole('button', { name: 'Pages and layout' }).first()).toBeVisible()
    expect(trouble, `the browser reported: ${trouble.join(' | ')}`).toEqual([])
  } finally {
    await writePreferences(page, defaults)
  }
})

test('a dense card switched off for the phone stays out of the Ops phone stack and appears wider', async ({ page }) => {
  await signIn(page)
  const made = await page.request.post('/api/v1/boards', { headers: CSRF, data: { name: 'Phone opt-in' } })
  expect(made.status()).toBe(201)
  const board = (await made.json()) as BoardInfo
  try {
    const created = await page.request.post(`/api/v1/boards/${board.slug}/pages`, { headers: CSRF, data: { name: 'Ops board', kind: 'ops' } })
    expect(created.status()).toBe(201)
    const after = await boardOf(page, board.slug)
    const ops = after.pages.find((one) => one.kind === 'ops')!
    const integrations = await page.request.get('/api/v1/integrations')
    expect(integrations.ok()).toBe(true)
    const list = (await integrations.json()) as { id: number; kind: string }[]
    const docker = list.find((one) => one.kind === 'docker')
    expect(docker, 'the demo board has a docker integration for the dense table').toBeTruthy()
    const dense = await page.request.post(`/api/v1/pages/${ops.id}/widgets`, {
      headers: CSRF,
      data: {
        kind: 'docker.containers',
        title: 'Dense containers',
        integration_id: docker!.id,
        options: { phone_hide: true, phone_show_red: false },
      },
    })
    expect(dense.status(), await dense.text()).toBe(201)
    const denseId = ((await dense.json()) as { widget: { id: number } }).widget.id
    const clock = await page.request.post(`/api/v1/pages/${ops.id}/widgets`, {
      headers: CSRF,
      data: { kind: 'core.clock', title: 'Clock', options: {} },
    })
    expect(clock.status()).toBe(201)

    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto(`/b/${board.slug}/${ops.slug}`)
    await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
    await expect(page.locator('[data-ops-widget]')).toHaveCount(1)
    await expect(page.locator(`[data-ops-widget="${denseId}"]`)).toHaveCount(0)
    await expectNoOverflow(page, 'phone ops stack with a hidden dense card')

    await page.setViewportSize({ width: 768, height: 1024 })
    await page.reload()
    await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
    await expect(page.locator(`[data-ops-widget="${denseId}"]`)).toBeVisible()
    await expectNoOverflow(page, 'tablet ops layout')

    await page.setViewportSize({ width: 1440, height: 900 })
    await page.reload()
    await expect(page.locator(`[data-ops-widget="${denseId}"]`)).toBeVisible()
  } finally {
    const removed = await page.request.delete(`/api/v1/boards/${board.slug}`, { headers: CSRF })
    expect(removed.ok()).toBe(true)
  }
})
