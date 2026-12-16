/**
 * Control actions before and after the step-up (Packet P4.5 / master-plan Task 22):
 * a read-only viewer sees no action on a Docker card, an administrator is asked
 * for the password before a container action, a wrong password is refused
 * inline, the retry runs once with the same Idempotency-Key, replaying that key
 * returns the stored job without a second run, and the job records the actor.
 */
import { expect, test, type Page } from '@playwright/test'

const ACCOUNT = { username: 'e2e-admin', password: 'A-long-enough-password-1' }
const VIEWER = { username: 'e2e-stepup-viewer', password: 'A-long-enough-password-2' }
const CSRF = { 'X-Nexdeck-Request': '1' }
const SLUG = 'action-step-up'
const TITLE = 'Action Containers'

interface Job {
  id: number
  actor: string
  action: string
  state: string
  message: string
}

async function signIn(page: Page, account = ACCOUNT) {
  await page.goto('/')
  await expect(page.getByLabel('User name')).toBeVisible()
  await page.getByLabel('User name').fill(account.username)
  await page.getByLabel('Password', { exact: true }).fill(account.password)
  const confirm = page.getByLabel('Confirm password')
  if (await confirm.isVisible()) {
    await confirm.fill(account.password)
    await page.getByRole('button', { name: 'Next' }).click()
    await page.getByRole('button', { name: 'Next' }).click()
    await page.getByRole('button', { name: 'Finish' }).click()
  } else {
    await page.getByRole('button', { name: 'Sign in' }).click()
  }
  await expect(page).toHaveURL(/\/b\//)
}

async function jobs(page: Page): Promise<Job[]> {
  const answer = await page.request.get('/api/v1/action-jobs')
  expect(answer.ok()).toBe(true)
  return ((await answer.json()) as { jobs: Job[] }).jobs
}

test('read-only viewers see no action; admins step up, retry once and the job keeps the actor', async ({ page, browser }) => {
  const trouble: string[] = []
  page.on('pageerror', (error) => trouble.push(String(error)))
  await signIn(page)

  // A board of this test's own with one real Docker card (the demo integration offers actions).
  const existing = await page.request.get(`/api/v1/boards/${SLUG}`)
  if (existing.ok()) await page.request.delete(`/api/v1/boards/${SLUG}`, { headers: CSRF })
  const made = await page.request.post('/api/v1/boards', { data: { name: 'Action step-up', slug: SLUG }, headers: CSRF })
  expect(made.status(), await made.text()).toBe(201)
  const board = (await (await page.request.get(`/api/v1/boards/${SLUG}`)).json()) as { pages: { id: number }[] }
  const pageId = board.pages[0].id

  const integrations = (await (await page.request.get('/api/v1/integrations')).json()) as { id: number; kind: string }[]
  let docker = integrations.find((one) => one.kind === 'docker')
  if (!docker) {
    const added = await page.request.post('/api/v1/integrations', {
      data: { kind: 'docker', name: 'Docker action e2e', config: { host: 'unix:///var/run/docker.sock' }, demo: true },
      headers: CSRF,
    })
    expect(added.status(), await added.text()).toBe(201)
    docker = (await added.json()) as { id: number; kind: string }
  }
  const card = await page.request.post(`/api/v1/pages/${pageId}/widgets`, {
    data: { kind: 'docker.containers', title: TITLE, link: 'https://docker.example.com', options: {}, integration_id: docker.id },
    headers: CSRF,
  })
  expect(card.status(), await card.text()).toBe(201)
  const widget = ((await card.json()) as { widget: { id: number } }).widget

  // One read of the card so its offered containers exist before anybody presses.
  const refreshed = await page.request.post(`/api/v1/widgets/${widget.id}/refresh`, { headers: CSRF })
  expect(refreshed.ok(), await refreshed.text()).toBe(true)

  const people = (await (await page.request.get('/api/v1/users')).json()) as { id: number; username: string }[]
  for (const person of people.filter((one) => one.username === VIEWER.username)) {
    await page.request.delete(`/api/v1/users/${person.id}`, { headers: CSRF })
  }
  const created = await page.request.post('/api/v1/users', { data: { ...VIEWER, role: 'user' }, headers: CSRF })
  expect(created.status(), await created.text()).toBe(201)
  const viewer = (await created.json()) as { id: number }
  const shared = await page.request.put(`/api/v1/boards/${SLUG}/shares`, {
    data: { shares: [{ user_id: viewer.id, level: 'view' }] },
    headers: CSRF,
  })
  expect(shared.ok(), await shared.text()).toBe(true)

  // (a) The read-only viewer sees the containers and no action button at all.
  const viewerContext = await browser.newContext()
  const viewerPage = await viewerContext.newPage()
  await signIn(viewerPage, VIEWER)
  await viewerPage.goto(`/b/${SLUG}`)
  const viewerCard = viewerPage.locator(`section[aria-label="${TITLE}"]`)
  await expect(viewerCard).toBeVisible({ timeout: 15_000 })
  await expect(viewerCard.getByText('jellyfin')).toBeVisible({ timeout: 15_000 })
  for (const name of ['Restart', 'Stop', 'Pause', 'Start']) {
    expect(await viewerCard.getByRole('button', { name }).count(), `${name} is visible to a viewer`).toBe(0)
  }
  await viewerContext.close()

  // (b) The administrator presses a container action and is asked for step-up.
  const actionRequests: { url: string; body: string; key: string }[] = []
  page.on('request', (request) => {
    if (request.method() !== 'POST') return
    const pathname = new URL(request.url()).pathname
    if (/\/api\/v1\/widgets\/\d+\/actions\/restart$/.test(pathname)) {
      actionRequests.push({
        url: pathname,
        body: request.postData() ?? '{}',
        key: request.headers()['idempotency-key'] ?? '',
      })
    }
  })
  await page.goto(`/b/${SLUG}`)
  const adminCard = page.locator(`section[aria-label="${TITLE}"]`)
  await expect(adminCard).toBeVisible({ timeout: 15_000 })
  const row = adminCard.locator('li').filter({ hasText: 'jellyfin' }).first()
  await expect(row).toBeVisible({ timeout: 15_000 })
  await row.hover()
  await row.getByRole('button', { name: 'Restart' }).click()
  const question = page.getByRole('dialog', { name: 'Restart?' })
  await expect(question).toBeVisible()
  await question.getByRole('button', { name: 'Confirm' }).click()

  const stepUp = page.getByRole('dialog', { name: 'Confirm your password' })
  await expect(stepUp).toBeVisible()
  await stepUp.getByLabel('Password').fill('not-the-password')
  await stepUp.getByRole('button', { name: 'Confirm' }).click()
  await expect(stepUp.getByTestId('step-up-error')).toHaveText('User name or password is wrong.')

  await stepUp.getByLabel('Password').fill(ACCOUNT.password)
  await stepUp.getByRole('button', { name: 'Confirm' }).click()
  const jobView = page.getByTestId('action-job')
  await expect(jobView).toBeVisible({ timeout: 15_000 })
  await expect(jobView).toHaveAttribute('data-state', 'succeeded')
  await expect(page.getByTestId('action-job-state')).toHaveText('Succeeded')
  await expect(page.getByTestId('action-job-message')).toContainText('Demo mode: restart would have run now.')
  await expect(page.getByTestId('action-job-actor')).toContainText(ACCOUNT.username)
  await expect(page.getByTestId('action-native-link')).toHaveAttribute('href', 'https://docker.example.com')

  // The press before step-up and the retry after it carry the same Idempotency-Key.
  expect(actionRequests).toHaveLength(2)
  expect(actionRequests[0].key).toMatch(/^action-[A-Za-z0-9-]+$/)
  expect(actionRequests[1].key).toBe(actionRequests[0].key)
  expect(JSON.parse(actionRequests[1].body).params).toEqual(JSON.parse(actionRequests[0].body).params)

  // (c) Replaying the same key from the page context returns the earlier job and runs nothing twice.
  const before = await jobs(page)
  const earlier = before.find((one) => one.action === 'restart' && one.actor === ACCOUNT.username)
  expect(earlier, 'no job was recorded for the action').toBeTruthy()
  expect(earlier!.state).toBe('succeeded')
  const replay = await page.request.post(actionRequests[1].url, {
    headers: { ...CSRF, 'Idempotency-Key': actionRequests[1].key },
    data: JSON.parse(actionRequests[1].body),
  })
  expect(replay.status(), await replay.text()).toBe(200)
  const replayAnswer = (await replay.json()) as { ok: boolean; message: string; job: Job }
  expect(replayAnswer.ok).toBe(true)
  expect(replayAnswer.job.id).toBe(earlier!.id)
  expect(replayAnswer.job.state).toBe('succeeded')
  const after = await jobs(page)
  expect(after.filter((one) => one.action === 'restart').length).toBe(before.filter((one) => one.action === 'restart').length)

  // (d) The job record names the administrator who stepped up.
  expect(replayAnswer.job.actor).toBe(ACCOUNT.username)
  const stored = after.find((one) => one.id === earlier!.id)
  expect(stored?.actor).toBe(ACCOUNT.username)

  expect(trouble, `the browser reported: ${trouble.join(' | ')}`).toEqual([])
})
