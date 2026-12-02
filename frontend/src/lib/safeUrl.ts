/**
 * URL-scheme safety for values that arrive from the wire (run payloads, curated
 * server config, assistant tool results) and are bound to an `href`.
 *
 * A `href` is a script-execution sink: `javascript:` executes in the app origin
 * on click, `data:`/`vbscript:` are the historical equivalents. Nothing in the
 * frontend should ever hand a raw wire string to `:href`, even when today's
 * producer is trusted - the trust boundary is the wire, not the endpoint.
 *
 * This mirrors the backend's own redirect-URI allow-list
 * (`farna/auth/oauth.py::ALLOWED_REDIRECT_SCHEMES`, http/https only).
 */

const SAFE_EXTERNAL_PROTOCOLS = new Set(['http:', 'https:'])

/**
 * Return `value` only when it is an absolute http(s) URL, else null.
 * Treats the value as untrusted: parses it (rejecting relative/invalid input),
 * and allow-lists the protocol rather than blocking known-bad prefixes, so
 * `JaVaScRiPt:` and whitespace-padded variants are refused too.
 */
export function safeExternalUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  let parsed: URL
  try {
    parsed = new URL(trimmed)
  } catch {
    return null
  }
  return SAFE_EXTERNAL_PROTOCOLS.has(parsed.protocol) ? parsed.href : null
}

/**
 * Return `value` only when it is a site-absolute PATH ("/analytics?...", not
 * "//evil.example" and not a scheme). Used for in-app links that are later
 * handed to the router.
 */
export function safeInternalPath(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed.startsWith('/') || trimmed.startsWith('//')) return null
  return trimmed
}
