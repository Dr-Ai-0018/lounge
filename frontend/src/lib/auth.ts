// Login endpoints: guide/auth.md. All calls are same-origin, so the session cookie rides along.

export type LoginResult = { ok: true } | { ok: false, locked: number | null }

/** in: signed in; out: the login page is needed; off: this server has no login. */
export async function sessionState(): Promise<'in' | 'out' | 'off'> {
  const response = await fetch('/api/session', { credentials: 'same-origin' })
  if (response.status === 401) return 'out'
  return response.ok ? 'in' : 'off'
}

export async function login(password: string, code: string): Promise<LoginResult> {
  const response = await fetch('/api/login', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password, code }),
  })
  if (response.ok) return { ok: true }
  if (response.status === 429) {
    const body = await response.json().catch(() => ({})) as { retry_after?: number }
    return { ok: false, locked: Math.max(1, Math.ceil(body.retry_after ?? 60)) }
  }
  if (response.status === 401) return { ok: false, locked: null }
  throw new Error(`login failed: ${response.status}`)
}

export async function logout(everywhere = false): Promise<void> {
  await fetch(everywhere ? '/api/logout-all' : '/api/logout', { method: 'POST', credentials: 'same-origin' })
}
