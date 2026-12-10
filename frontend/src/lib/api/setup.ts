/**
 * First-run admin setup API (FAR-3038).
 *
 * `GET /api/v1/setup/status` is public and is fetched once per unauthenticated
 * bootstrap, then cached for the life of the tab: the router guard and the
 * login hint must agree on one answer, and every navigation must not re-query
 * the account table. `POST /api/v1/setup/admin` is public but opt-in
 * (`FARNA_CONTROL_FIRST_RUN_SETUP`) and server-gated to a loopback or RFC1918
 * client; the client does not decide the security policy, it only reports the
 * server's verdict.
 */

export interface SetupStatus {
  requires_setup: boolean
  setup_allowed: boolean
}

export interface SetupAdminRequest {
  email: string
  password: string
  display_name?: string | null
}

export interface SetupAdminResponse {
  account_id: string
  email: string
  organisation_id: string
}

const NOT_REQUIRED: SetupStatus = { requires_setup: false, setup_allowed: false }

let cachedStatus: SetupStatus | null = null
let inflightStatus: Promise<SetupStatus> | null = null

/** The last fetched status, or null before the first fetch. */
export function getCachedSetupStatus(): SetupStatus | null {
  return cachedStatus
}

/** Drop the cached status (after the first admin is created, or in tests). */
export function resetSetupStatusCache(): void {
  cachedStatus = null
  inflightStatus = null
}

/**
 * Fetch the setup status once and cache it.
 *
 * A failed request resolves to "no setup required" so a setup-service problem
 * can never redirect the whole app away from a working login page: the normal
 * login route is the safe fallback.
 */
export async function fetchSetupStatus(): Promise<SetupStatus> {
  if (cachedStatus) return cachedStatus
  if (inflightStatus) return inflightStatus

  inflightStatus = (async (): Promise<SetupStatus> => {
    try {
      const res = await fetch('/api/v1/setup/status')
      if (!res.ok) return NOT_REQUIRED
      const body = (await res.json()) as Partial<SetupStatus>
      cachedStatus = {
        requires_setup: body.requires_setup === true,
        setup_allowed: body.setup_allowed === true,
      }
      return cachedStatus
    } catch {
      return NOT_REQUIRED
    } finally {
      inflightStatus = null
    }
  })()

  return inflightStatus
}

/** A setup failure that keeps the HTTP status so the view can react to 409. */
export class SetupRequestError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'SetupRequestError'
    this.status = status
  }
}

/** Create the first admin. Throws `SetupRequestError` on any non-2xx. */
export async function createFirstAdmin(payload: SetupAdminRequest): Promise<SetupAdminResponse> {
  const res = await fetch('/api/v1/setup/admin', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = (await res.json()) as { detail?: string }
      if (body.detail) detail = body.detail
    } catch (err) {
      // Keep the status text when the body is not JSON.
      console.warn('[setup] could not parse the error body', err)
    }
    throw new SetupRequestError(detail || `Setup failed (HTTP ${res.status})`, res.status)
  }
  // The instance now has a human account; stop advertising setup to this tab.
  resetSetupStatusCache()
  return (await res.json()) as SetupAdminResponse
}
