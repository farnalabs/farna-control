/**
 * Bombadil specification for the READ-ONLY demo at https://control.farna.dev/demo
 *
 * Trial scope (FAR-3256): find out whether cheap, non-LLM, repeatable UI
 * fuzzing surfaces defects our Playwright/BDD/Vitest suites and the agentic
 * browser explorers miss. Nightly only, never a PR gate - see README.md.
 *
 * The target is the public demo, which auto-logs-in a viewer-scoped user and
 * needs no credentials. Every mutation it attempts is *expected* to return
 * 403, so a bare "no 4xx" property is pure noise here.
 *
 * WHICH RESPONSE-STATUS PROPERTY WE CHOSE, AND WHY
 * ------------------------------------------------
 * The ticket allowed either an explicit allowlist of expected demo 403s, or
 * restricting the response property to 5xx plus 4xx on non-mutating GET.
 * We chose the second, because it needs no enumeration of endpoints that a
 * future change would silently invalidate:
 *
 *   - `noHttpErrorCodes` (Bombadil's stock property) reads ONLY the
 *     `responseStatus` of the top-level document navigation, and a document
 *     navigation is always a GET. It therefore flags exactly "4xx or 5xx on a
 *     non-mutating GET" and never sees the demo's expected 403 on an API
 *     mutation, because those are fetch/XHR resource requests, not
 *     navigations.
 *   - `noServerErrorResponses` (ours, below) covers the other half: any
 *     resource request - including an XHR mutation - that returned 5xx. A
 *     server error is never an expected answer for the read-only demo, so no
 *     allowlist is needed.
 *
 * Together: 5xx anywhere, 4xx on GET navigations only. A 4xx from an API
 * request this fuzzer chose to mutate is deliberately NOT a violation.
 *
 * KNOWN LIMITATION: the browser keeps at most ~250 resource-timing entries per
 * document (Chrome's default `resource_timing_buffer_size`), so a long run can
 * drop early entries from the buffer. That degrades detection, never produces
 * a false positive.
 *
 * No custom actions are defined in this ticket. A generator for the pipeline
 * drag-and-drop editor is explicitly a follow-up decision, only if the trial
 * shows the tool earns its place.
 */
import { always } from "@antithesishq/bombadil";
import {
    actions,
    extract,
    type ActionTemplate,
    type State,
} from "@antithesishq/bombadil/browser";

// Bombadil's stock browser defaults: `defaultActions` (clicks, text inputs,
// scrolling, back/forward, reload, wait) plus its four default properties
// (noHttpErrorCodes, noUncaughtExceptions, noUnhandledPromiseRejections,
// noConsoleErrors). Re-exporting the module keeps the action set whole; only
// `noHttpErrorCodes` is discussed above because it is the one whose meaning
// changes against a read-only demo.
export * from "@antithesishq/bombadil/browser/defaults";

/**
 * Whether the page still has no interactive element at all - i.e. the SPA has
 * not finished booting.
 *
 * This exists because of an observed failure, not a guess: the demo route
 * spends its first moments on a session check before it mounts anything, and
 * Bombadil's stock `waitOnce` generator allows a single `Wait`. A run started
 * against `/demo` therefore burned Reload and Wait on the empty shell and then
 * aborted with `Error: no actions available` before the app ever rendered.
 */
const booting = extract(
    (state: State) =>
        state.document.querySelector("a,button,input,select,textarea") === null,
);

/**
 * Keep offering a Wait while the page is empty, so the fuzzer waits for the
 * app instead of dying. It disappears the moment any interactive element
 * exists, so a booted page is fuzzed with real actions only.
 *
 * This is a generator over the built-in `Wait` action, not a
 * `registerCustomAction`; the ticket's "no custom actions" limit is about
 * domain-specific workflows (the pipeline drag-and-drop editor).
 */
export const waitWhileBooting = actions((): ActionTemplate[] => [
    "Wait",
]).when(() => booting.current);

/**
 * Every resource request (fetch/XHR/script/stylesheet/image) that answered
 * with a server error, as "`<status>` `<url>`" strings.
 *
 * A cross-origin entry may report `responseStatus` 0 when the response is not
 * timing-allow-origin readable, and an unpopulated field is undefined; the
 * `>= 500` test below ignores both rather than treating them as failures.
 *
 * Verified live, not assumed: against a fixture page whose script answers 503
 * this property fires (`noServerErrorResponses was violated … serverErrorResponses
 * = - 503 …`), so Chrome does populate `responseStatus` for this build; and
 * against a fixture page whose only traffic is a 403 on a POST it stays silent.
 */
const serverErrorResponses = extract((state: State) => {
    const failures: string[] = [];
    for (const entry of state.window.performance.getEntriesByType(
        "resource",
    )) {
        if (!(entry instanceof PerformanceResourceTiming)) {
            continue;
        }
        if (entry.responseStatus >= 500) {
            failures.push(`${entry.responseStatus} ${entry.name}`);
        }
    }
    return failures;
});

/**
 * No request may answer 5xx. This is the half of the response-status check
 * that `noHttpErrorCodes` cannot see, because it only inspects document
 * navigations.
 */
export const noServerErrorResponses = always(
    () => serverErrorResponses.current.length === 0,
);
