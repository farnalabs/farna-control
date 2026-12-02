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
 * A fixed, inert origin used to resolve a site-absolute path. It is never
 * fetched or navigated to - it only gives `new URL` a base so the parsed
 * origin can be compared against it.
 */
const INTERNAL_PATH_ORIGIN = 'https://internal.invalid'

/**
 * Characters that the WHATWG URL parser strips or rewrites inside a path, so a
 * value that looks site-relative to a naive string check can resolve off-site.
 * Backslash is a path separator in "special" URLs (`/\evil.com` -> `//evil.com`
 * -> `https://evil.com/`), and tab/newline/control characters are removed
 * before parsing (`/<tab>/evil.com` -> `//evil.com`). Refuse them outright.
 */
const URL_PATH_HAZARD_RE = /[\\\u0000-\u001f\u007f-\u009f]/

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
  // Reject before parsing: the URL parser would silently repair these into an
  // off-site URL (see URL_PATH_HAZARD_RE), so a string that "starts with / but
  // not //" is not sufficient to prove it stays on this origin.
  if (URL_PATH_HAZARD_RE.test(trimmed)) return null
  // Belt-and-braces: resolve against a fixed origin and require the result to
  // stay there with an absolute pathname. This catches any future parser
  // normalisation the character check does not anticipate.
  let parsed: URL
  try {
    parsed = new URL(trimmed, INTERNAL_PATH_ORIGIN)
  } catch {
    return null
  }
  if (parsed.origin !== INTERNAL_PATH_ORIGIN || !parsed.pathname.startsWith('/')) {
    return null
  }
  return trimmed
}
