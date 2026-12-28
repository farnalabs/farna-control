import i18n from '../i18n'
import { formatApiError } from './api/formatError'

/**
 * FAR-3337: a frontend roll replaces every hashed asset filename. A tab that
 * loaded the previous `index.html` still requests the old chunk names; if the
 * server no longer has them (it retains one previous release window, but a
 * two-release-old tab or a broken deploy can still miss), the dynamic import
 * rejects. This module holds the shared detection, the one-shot reload guard
 * and the window-level listener that turns such a failure into a single
 * document reload without a loop.
 *
 * The route-level behavior in `router/index.ts` retries the
 * attempted destination once in-app and then does a full navigation to it with
 * its own per-destination guard. This module adds the non-navigation half —
 * a lazy component or dependency chunk failing outside a route change (e.g.
 * a chart renderer or a lazy panel) — and shares the chunk-error vocabulary
 * with the router.
 */

export const CHUNK_LOAD_ERROR = /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically|ChunkLoadError/i

export function isChunkLoadError(err: unknown): boolean {
  return CHUNK_LOAD_ERROR.test(formatApiError(err))
}

/** One-shot reload marker: a timestamp, honoured for a short window. */
export const CHUNK_RELOAD_GUARD_KEY = 'farna-control.chunk-reload-once'
export const CHUNK_RELOAD_TTL_MS = 60_000

/**
 * While the router is handling a route-chunk failure it owns recovery
 * (in-app retry, then a destination navigation). Window-level listeners ignore
 * chunk errors for this short window so the two paths cannot race and reload
 * the wrong location.
 */
const ROUTER_CHUNK_HANDLING_WINDOW_MS = 2_000
let _routerChunkHandledAt = -Infinity

export function noteRouterChunkHandling(now: number = Date.now()): void {
  _routerChunkHandledAt = now
}

export function routerChunkHandlingRecently(now: number = Date.now()): boolean {
  return now - _routerChunkHandledAt < ROUTER_CHUNK_HANDLING_WINDOW_MS
}

export interface LocationParts {
  pathname: string
  search: string
  hash: string
}

/**
 * The current document location including path, query string and fragment, so
 * a recovery reload lands the user exactly where they were.
 */
export function currentChunkRecoveryLocation(location: LocationParts): string {
  return `${location.pathname}${location.search}${location.hash}`
}

/**
 * Consume the one-shot reload allowance. Returns true when a reload is allowed
 * (and records it); false when this tab already reloaded within the TTL, so a
 * genuinely broken chunk does not reload forever. Storage being unavailable
 * fails open with a warning, matching the router's guard: the alternative is
 * no recovery at all.
 */
export function consumeChunkReloadGuard(now: number = Date.now()): boolean {
  try {
    const raw = sessionStorage.getItem(CHUNK_RELOAD_GUARD_KEY)
    if (raw !== null) {
      const previous = Number(raw)
      if (Number.isFinite(previous) && now - previous >= 0 && now - previous < CHUNK_RELOAD_TTL_MS) {
        return false
      }
    }
    sessionStorage.setItem(CHUNK_RELOAD_GUARD_KEY, String(now))
    return true
  } catch (err) {
    console.warn('[chunk-recovery] reload guard unavailable', err)
    return true
  }
}

/** Surface the existing chunk-recovery error state once the reload is spent. */
export function reportChunkReloadSpent(): void {
  const message = i18n.global.t('components.Router.chunk_recovery_reload_spent')
  console.error(`[chunk-recovery] ${message}`)
  try {
    window.alert(message)
  } catch (err) {
    console.warn('[chunk-recovery] could not show the chunk-recovery message', err)
  }
}

export interface ChunkRecoveryOptions {
  /** Window whose events are observed (default `window`). */
  win?: Window
  /** Document-navigation boundary (default `window.location.assign`). */
  assign?: (target: string) => void
  /** Clock used for the guard and router suppression (default `Date.now`). */
  now?: () => number
  /** Deferred scheduler (default `setTimeout(..., 0)`). */
  schedule?: (run: () => void, delayMs: number) => void
  /** Error state shown when the reload was already spent. */
  onReloadSpent?: () => void
}

/**
 * Install window-level chunk-load recovery. Returns a disposer for tests.
 *
 * Vite dispatches `vite:preloadError` as a plain cancelable Event carrying the
 * error on `.payload` when a dynamically imported module's preload fails;
 * `unhandledrejection` and `error` cover environments where the rejection
 * surfaces as a global error instead. The preload event is deliberately not
 * cancelled: Vite only rethrows the import rejection when `defaultPrevented`
 * is false, and that rejection is how vue-router's `onError` receives the
 * error and runs its destination-aware retry. Recovery is deferred one
 * macrotask so `onError` can claim a route-chunk failure first.
 */
export function installChunkLoadRecovery(options: ChunkRecoveryOptions = {}): () => void {
  const win = options.win ?? window
  const assign = options.assign ?? ((target: string) => win.location.assign(target))
  const now = options.now ?? (() => Date.now())
  const schedule = options.schedule ?? ((run: () => void, delayMs: number) => { setTimeout(run, delayMs) })
  const onReloadSpent = options.onReloadSpent ?? reportChunkReloadSpent
  let pending = false

  const queueRecovery = (error: unknown, event?: Event): void => {
    if (!isChunkLoadError(error)) return
    if (routerChunkHandlingRecently(now())) return
    if (pending) {
      event?.preventDefault()
      return
    }
    pending = true
    event?.preventDefault()
    schedule(() => {
      pending = false
      const currentNow = now()
      if (routerChunkHandlingRecently(currentNow)) return
      if (consumeChunkReloadGuard(currentNow)) {
        assign(currentChunkRecoveryLocation(win.location))
        return
      }
      onReloadSpent()
    }, 0)
  }

  const onPreloadError = (event: Event): void => {
    // Vite dispatches a plain Event (VitePreloadErrorEvent) whose `.payload`
    // carries the error, not a CustomEvent with `.detail`. Do not cancel the
    // event: Vite rethrows only when it is not cancelled, and that rethrow is
    // what lets vue-router's `onError` own a route-chunk destination retry.
    const payload = (event as Event & { payload?: unknown }).payload
    queueRecovery(payload)
  }
  const onUnhandledRejection = (event: PromiseRejectionEvent): void => {
    queueRecovery(event.reason, event)
  }
  const onError = (event: ErrorEvent): void => {
    queueRecovery(event.error ?? event.message, event)
  }

  win.addEventListener('vite:preloadError', onPreloadError)
  win.addEventListener('unhandledrejection', onUnhandledRejection)
  win.addEventListener('error', onError)

  return () => {
    win.removeEventListener('vite:preloadError', onPreloadError)
    win.removeEventListener('unhandledrejection', onUnhandledRejection)
    win.removeEventListener('error', onError)
  }
}
