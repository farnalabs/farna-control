/**
 * Navigation-sink guards.
 *
 * Every value that reaches an `href` or `window.open` must be scheme-checked
 * before it is used. `javascript:`, `data:`, `vbscript:` and their
 * whitespace-/case-obfuscated variants all execute script when navigated to, so
 * a field the backend merely stores (a run's `trace_url`, a preset's
 * `api_key_docs_url`, a lifecycle stage's `external_url`) cannot be trusted to
 * be an ordinary web link.
 *
 * `safeExternalUrl` parses the value with the WHATWG URL parser (the same
 * parser the browser uses, which strips leading C0 controls/whitespace and
 * ASCII tab/newline inside the scheme before resolving the protocol) and
 * returns it only when the resolved protocol is exactly `http:` or `https:`.
 * Anything else — a rejected scheme, an unparseable string, an empty value —
 * yields `null`, and the caller must not navigate.
 *
 * The allow-list matches the backend's redirect policy: outbound redirects are
 * restricted to http(s), so a value that could never be a legitimate redirect
 * target is also never a legitimate link target here.
 */

/** Protocols a user-authored link may use. Everything else is refused. */
const ALLOWED_EXTERNAL_PROTOCOLS = new Set(['http:', 'https:'])

/** Base used only to resolve internal paths; never navigated to. */
const INTERNAL_BASE = 'http://internal.invalid'
const INTERNAL_ORIGIN = new URL(INTERNAL_BASE).origin

/** Leading C0 controls and space are ignored by the URL parser; reject any
 *  other control character outright so nothing is silently normalised away. */
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/

/**
 * Return `value` (trimmed) when it is a valid `http`/`https` URL, else `null`.
 *
 * The returned string is the trimmed input, not the parser's re-serialisation:
 * legitimate links keep exactly the value they were configured with.
 */
export function safeExternalUrl(value: string | null | undefined): string | null {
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
 * the URL parser treats as slashes) and control characters.
 */
export function safeInternalPath(value: string | null | undefined): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed.startsWith('/')) return null
  if (trimmed.startsWith('//')) return null
  if (trimmed.includes('\\')) return null
  if (CONTROL_CHARS.test(trimmed)) return null

  let parsed: URL
  try {
    parsed = new URL(trimmed, INTERNAL_BASE)
  } catch {
    return null
  }

  if (parsed.origin !== INTERNAL_ORIGIN) return null
  return trimmed
}
