/**
 * Navigation-sink URL guards.
 *
 * Every value that reaches an `href` or `window.open` must be scheme-checked
 * before it is used: an `href` is a script-execution sink, so `javascript:`
 * executes in the app origin on click, and `data:`/`vbscript:` are the
 * historical equivalents. Nothing in the frontend hands a raw wire string to
 * `:href`, even when today's producer is trusted - the trust boundary is the
 * wire, not the endpoint. Values arrive from run payloads, curated server
 * config and assistant tool results (a run's `trace_url`, a preset's
 * `api_key_docs_url`, a lifecycle stage's `external_url`), so none can be
 * assumed to be an ordinary web link.
 *
 * `safeExternalUrl` parses the value with the WHATWG URL parser (the same
 * parser the browser uses, which strips leading C0 controls/whitespace and
 * ASCII tab/newline inside the scheme before resolving the protocol) and
 * returns it only when the resolved protocol is exactly `http:` or `https:`.
 * Anything else - a rejected scheme, an unparseable string, an empty value -
 * yields `null`, and the caller must not navigate.
 *
 * The allow-list matches the backend's redirect policy
 * (`farna/auth/oauth.py::ALLOWED_REDIRECT_SCHEMES`): outbound redirects are
 * restricted to http(s), so a value that could never be a legitimate redirect
 * target is also never a legitimate link target here.
 */

/** Protocols a user-authored link may use. Everything else is refused. */
const ALLOWED_EXTERNAL_PROTOCOLS = new Set(['http:', 'https:'])

/**
 * A fixed, inert origin used to resolve a site-absolute path. It is never
 * fetched or navigated to - it only gives `new URL` a base so the parsed
 * origin can be compared against it.
 */
const INTERNAL_BASE = 'https://internal.invalid'
const INTERNAL_ORIGIN = new URL(INTERNAL_BASE).origin

/**
 * Characters that the WHATWG URL parser strips or rewrites inside a path, so a
 * value that looks site-relative to a naive string check can resolve off-site.
 * Backslash is a path separator in "special" URLs (`/\evil.com` -> `//evil.com`
 * -> `https://evil.com/`), and tab/newline/C0-C1 control characters are removed
 * before parsing (`/<tab>/evil.com` -> `//evil.com`). Refuse them outright.
 */
const URL_PATH_HAZARD_RE = /[\\\u0000-\u001f\u007f-\u009f]/

/**
 * Return `value` (trimmed) when it is a valid `http`/`https` URL, else `null`.
 *
 * The value is treated as untrusted: it is parsed (rejecting relative/invalid
 * input) and the protocol is allow-listed, so `JaVaScRiPt:` and whitespace- or
 * control-obfuscated variants are refused too. The returned string is the
 * trimmed input, not the parser's re-serialisation: legitimate links keep
 * exactly the value they were configured with.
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

  if (!ALLOWED_EXTERNAL_PROTOCOLS.has(parsed.protocol.toLowerCase())) return null
  return trimmed
}

/**
 * Return `value` (trimmed) when it is a same-origin, rooted path such as
 * `/runs/abc`, else `null`.
 *
 * A rooted path cannot carry a scheme, but `//host` is protocol-relative and
 * resolves to another origin, so it is refused along with backslashes (which
 * the URL parser treats as slashes) and C0-C1 control characters (which the
 * parser strips before resolving). The value is then resolved against a fixed
 * inert origin and required to stay there with an absolute pathname, catching
 * any future parser normalisation the character check does not anticipate.
 */
export function safeInternalPath(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed.startsWith('/') || trimmed.startsWith('//')) return null
  // Reject before parsing: the URL parser would silently repair these into an
  // off-site URL (see URL_PATH_HAZARD_RE), so a string that "starts with / but
  // not //" is not sufficient to prove it stays on this origin.
  if (URL_PATH_HAZARD_RE.test(trimmed)) return null

  let parsed: URL
  try {
    parsed = new URL(trimmed, INTERNAL_BASE)
  } catch {
    return null
  }

  if (parsed.origin !== INTERNAL_ORIGIN || !parsed.pathname.startsWith('/')) {
    return null
  }
  return trimmed
}
