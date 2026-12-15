/** Real-browser acceptance for Ops layouts, page preferences, deep links and kiosk. */
import { expect, test, type Page } from '@playwright/test'

const ACCOUNT = { username: 'e2e-admin', password: 'A-long-enough-password-1' }
const CSRF = { 'X-Nexdeck-Request': '1' }

test.describe.configure({ mode: 'serial' })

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

async function preferences(page: Page) {
  const answer = await page.request.get('/api/v1/boards/home/preferences')
  expect(answer.ok()).toBe(true)
  return answer.json() as Promise<{ overview_layout: string; page_order: number[]; hidden_pages: number[]; landing_page_id: number }>
}

test('Ops layouts and preferences persist, hidden pages deep-link, and kiosk stays Signal', async ({ page, browser }) => {
  const trouble: string[] = []
  page.on('pageerror', (error) => trouble.push(String(error)))
  await signIn(page)
  await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()

  const boardResponse = await page.request.get('/api/v1/boards/home')
  const board = await boardResponse.json() as { pages: { id: number; slug: string; widgets: { id: number }[] }[] }
  const overview = board.pages.find((one) => one.slug === 'overview')!
  const media = board.pages.find((one) => one.slug === 'media')!
  const network = board.pages.find((one) => one.slug === 'network')!
  const renderedIds = await page.locator('[data-ops-widget]').evaluateAll((elements) => elements.map((element) => Number(element.getAttribute('data-ops-widget'))))
  expect(renderedIds).toHaveLength(overview.widgets.length)
  expect(new Set(renderedIds).size).toBe(overview.widgets.length)

  // Ordinary boards do not pay for a preferences request they cannot use.
  const made = await page.request.post('/api/v1/boards', { data: { name: 'Plain board' }, headers: CSRF })
  expect(made.status()).toBe(201)
  let preferenceRequests = 0
  page.on('request', (request) => { if (request.url().includes('/boards/plain-board/preferences')) preferenceRequests += 1 })
  await page.goto('/b/plain-board')
  await expect(page.getByRole('button', { name: 'Edit board' })).toBeVisible()
  expect(preferenceRequests).toBe(0)

  await page.goto('/b/home/overview')
  await page.getByRole('button', { name: 'Pages and layout' }).first().click()
  const sheet = page.getByRole('dialog', { name: 'Pages and Overview layout' })
  await sheet.getByRole('radio', { name: /Map/ }).click()
  await sheet.getByRole('checkbox', { name: 'Media' }).click()
  await sheet.getByRole('button', { name: 'Move Network up' }).click()
  await sheet.locator(`[data-page-preference="${network.id}"]`).getByRole('radio').click()
  await sheet.getByRole('button', { name: 'Save' }).click()
  await expect(sheet).toBeHidden()

  const saved = await preferences(page)
  expect(saved.overview_layout).toBe('topology')
  expect(saved.page_order).toEqual([overview.id, network.id, media.id])
  expect(saved.hidden_pages).toEqual([media.id])
  expect(saved.landing_page_id).toBe(network.id)
  await expect(page.getByRole('button', { name: 'Media', exact: true })).toHaveCount(0)

  await page.goto('/b/home/media')
  await expect(page.locator('section[aria-label="Plex"]')).toBeVisible()
  await page.goto('/b/home/overview')
  await expect(page.locator('[data-ops-layout="topology"]')).toBeVisible()
  await page.reload()
  await expect(page.locator('[data-ops-layout="topology"]')).toBeVisible()

  // Kiosk deliberately ignores the account's Map choice.
  const kiosk = await page.request.post('/api/v1/boards/home/kiosk-tokens', { data: { name: 'Ops wall' }, headers: CSRF })
  expect(kiosk.ok()).toBe(true)
  const { url } = await kiosk.json() as { url: string }
  const display = await browser.newContext()
  const wall = await display.newPage()
  await wall.goto(url)
  await expect(wall.locator('[data-ops-layout="signal"]')).toBeVisible({ timeout: 15_000 })
  await display.close()

  // Reset, then create another integration-free Ops page through the real dialog.
  await page.getByRole('button', { name: 'Pages and layout' }).first().click()
  await page.getByRole('button', { name: 'Reset defaults' }).click()
  await page.getByRole('button', { name: 'Save' }).click()
  await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
  expect((await preferences(page)).hidden_pages).toEqual([])

  await page.getByRole('button', { name: 'Edit board' }).click()
  await page.getByRole('button', { name: 'Add page' }).click()
  const add = page.getByRole('dialog', { name: 'Add page' })
  await add.getByRole('radio', { name: /Operations Overview/ }).click()
  await add.getByLabel('Page name').fill('Second Ops')
  await add.getByRole('button', { name: 'Create' }).click()
  await expect(page).toHaveURL(/\/b\/home\/second-ops$/)
  await page.getByRole('button', { name: 'Done' }).click()
  await expect(page.locator('[data-ops-layout="signal"]')).toBeVisible()
  const after = await page.request.get('/api/v1/boards/home')
  const pages = (await after.json()).pages as { slug: string; kind: string }[]
  expect(pages.find((one) => one.slug === 'second-ops')?.kind).toBe('ops')
  expect(trouble, `the browser reported: ${trouble.join(' | ')}`).toEqual([])
})

test('last-page protection and mobile navigation survive a hidden direct URL', async ({ page }) => {
  await signIn(page)
  await page.goto('/b/home/overview')
  await page.getByRole('button', { name: 'Pages and layout' }).first().click()
  const sheet = page.getByRole('dialog', { name: 'Pages and Overview layout' })
  await sheet.getByRole('checkbox', { name: 'Overview' }).click()
  await sheet.getByRole('checkbox', { name: 'Media' }).click()
  await sheet.getByRole('checkbox', { name: 'Second Ops' }).click()
  await sheet.getByRole('checkbox', { name: 'Network' }).click()
  await expect(sheet.getByRole('alert')).toHaveText('Keep at least one page visible.')
  await expect(sheet.getByRole('checkbox', { name: 'Network' })).toBeChecked()
  await sheet.getByRole('button', { name: 'Cancel' }).click()

  const current = await preferences(page)
  const boardResponse = await page.request.get('/api/v1/boards/home')
  const board = await boardResponse.json() as { pages: { id: number; slug: string }[] }
  const media = board.pages.find((one) => one.slug === 'media')!
  const hidden = await page.request.put('/api/v1/boards/home/preferences', {
    data: { ...current, hidden_pages: [media.id], landing_page_id: board.pages.find((one) => one.slug === 'overview')!.id },
    headers: CSRF,
  })
  expect(hidden.ok()).toBe(true)

  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/b/home/media')
  await expect(page.locator('section[aria-label="Plex"]')).toBeVisible()
  const tabs = page.getByRole('navigation', { name: 'Boards' }).getByRole('combobox', { name: 'Pages' })
  await expect(tabs.locator('option')).toHaveText(['Overview', 'Network', 'Second Ops'])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  // Later phone suites use the demo's card pages; do not leak this hidden-page fixture.
  const restored = await page.request.put('/api/v1/boards/home/preferences', {
    data: { ...current, hidden_pages: [], landing_page_id: board.pages.find((one) => one.slug === 'overview')!.id },
    headers: CSRF,
  })
  expect(restored.ok()).toBe(true)
})
