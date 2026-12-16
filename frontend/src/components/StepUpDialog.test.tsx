/**
 * The step-up modal: a password field (and an optional authenticator code),
 * the note that neither is logged, a single request in flight, inline errors
 * for the server's refusals, and the remaining time of the confirmation.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { StepUpDialog } from './StepUpDialog'

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } })
const ANSWER = { expires_at: new Date(Date.now() + 300_000).toISOString(), seconds: 300 }

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('StepUpDialog', () => {
  it('shows a password field, an optional authenticator code and the logging note', () => {
    render(<StepUpDialog open onConfirmed={vi.fn()} onCancel={vi.fn()} />)
    const password = screen.getByLabelText('Password') as HTMLInputElement
    expect(password.type).toBe('password')
    expect(password.autocomplete).toBe('current-password')
    expect(password).not.toHaveAttribute('autofocus')
    const code = screen.getByLabelText(/Authenticator code \(optional\)/) as HTMLInputElement
    expect(code.type).toBe('text')
    expect(code).toHaveAttribute('inputmode', 'numeric')
    expect(screen.getByText(/Neither it nor the code is written to the logs/i)).toBeInTheDocument()
  })

  it('posts the password and optional code, then shows the remaining time', async () => {
    const sent: { url: string; body: unknown }[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        sent.push({ url: String(input), body: JSON.parse(String(init?.body ?? '{}')) })
        return json(ANSWER)
      }),
    )
    const confirmed = vi.fn()
    render(<StepUpDialog open onConfirmed={confirmed} onCancel={vi.fn()} />)
    await userEvent.type(screen.getByLabelText('Password'), 'the-password')
    await userEvent.type(screen.getByLabelText(/Authenticator code \(optional\)/), '123456')
    await userEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(confirmed).toHaveBeenCalledWith(ANSWER))
    expect(sent).toHaveLength(1)
    expect(sent[0].url).toBe('/api/v1/auth/step-up')
    expect(sent[0].body).toEqual({ password: 'the-password', code: '123456' })
    expect(await screen.findByTestId('step-up-confirmed')).toHaveTextContent(/Confirmed\. Valid for 5:00|Confirmed\. Valid for 4:5\d/)
  })

  it.each([
    ['bad_credentials', 401, 'User name or password is wrong.'],
    ['bad_code', 401, 'That code is not right.'],
    ['too_many_attempts', 429, 'Too many attempts. Wait a few minutes.'],
  ])('shows the inline error for %s', async (code, status, wording) => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ detail: { code, message: 'refused' } }, status)))
    render(<StepUpDialog open onConfirmed={vi.fn()} onCancel={vi.fn()} />)
    await userEvent.type(screen.getByLabelText('Password'), 'wrong')
    await userEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    const error = await screen.findByTestId('step-up-error')
    expect(error).toHaveAttribute('role', 'alert')
    expect(error).toHaveTextContent(wording)
  })

  it('lets only one request go out while it is in flight', async () => {
    let release!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => {
      release = resolve
    })
    const fetchMock = vi.fn(() => pending)
    vi.stubGlobal('fetch', fetchMock)
    render(<StepUpDialog open onConfirmed={vi.fn()} onCancel={vi.fn()} />)
    await userEvent.type(screen.getByLabelText('Password'), 'the-password')
    const submit = screen.getByRole('button', { name: 'Confirm' })
    await userEvent.click(submit)
    expect(submit).toBeDisabled()
    fireEvent.click(submit)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    release(json(ANSWER))
    await screen.findByTestId('step-up-confirmed')
  })

  it('can be cancelled', async () => {
    const cancel = vi.fn()
    render(<StepUpDialog open onConfirmed={vi.fn()} onCancel={cancel} />)
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(cancel).toHaveBeenCalledTimes(1)
  })
})
