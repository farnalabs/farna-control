/**
 * Bombadil specification for the READ-ONLY demo at https://control.farna.dev/demo
 *
 * Trial scope (FAR-3256): find out whether cheap, non-LLM, repeatable UI
 * fuzzing surfaces defects our Playwright/BDD/Vitest suites and the agentic
 * browser explorers miss. Nightly only, never a PR gate - see README.md.
 *
 * FAR-3335: a change to this file triggers the pre-push vue-tsc gate.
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
 * THE THREE DEMO-SPECIFIC GUARDS, AND WHY THEY EXIST
 * --------------------------------------------------
 * All three were added after measured runs, never speculatively:
 *
 *  1. The sign-out trap. The demo sidebar's Sign out control is a one-way
 *     door: it clears the token, reloads, and lands on `/login`, which has no
 *     route back to the demo. A run that clicks it spends the rest of its
 *     time-limit on a login form. Measured on the unfiltered action set: 1008
 *     of 1040 captured states on login paths (719 `/login` plus 289
 *     `/login/<slug>`), across 55 URLs, in a 2-minute run - caused by exactly
 *     one sign-out click. The exported action set is therefore Bombadil's
 *     defaults with exactly that one click filtered out
 *     (`actionsWithoutSignOut`), matched on the control's accessible name /
 *     text so it is caught wherever it lives (expanded sidebar, collapsed
 *     rail, forced-password-change view). Every other clickable element stays
 *     in scope.
 *  2. Mid-run demo exhaustion. `/api/v1/auth/demo` allows 10 logins per hour
 *     per IP. When that budget runs out mid-run the SPA falls back to
 *     `/login`; Bombadil would then fuzz the login form and exit 0, which is a
 *     false green. `noReturnToLoginAfterAuthenticated` (below) turns that into
 *     a loud violation. It is a *guarantee*, not a global ban on `/login`:
 *     before an authenticated surface has rendered, a `/login` state is
 *     legitimate (the auto-login handshake may pass through it), so the
 *     property only constrains the run after authentication has been
 *     observed.
 *  3. A silent filter failure. The filter matches a UI label, so a wrong or
 *     stale predicate would quietly stop removing the click and the run would
 *     still exit 0. `noSignOutClicks` (below) reads the *executed* action
 *     (`state.lastAction`) through the same fingerprint predicate, so any
 *     sign-out click that gets past the filter fails the run and names the
 *     control. It is a guard for the filter's wiring, not for the label: both
 *     share one predicate, so renaming the control blinds both, and that case
 *     is caught one step later by guard 2 when the page lands on `/login`.
 *
 * KNOWN LIMITATION: the browser keeps at most ~250 resource-timing entries per
 * document (Chrome's default `resource_timing_buffer_size`), so a long run can
 * drop early entries from the buffer. That degrades detection, never produces
 * a false positive.
 *
 * No custom actions are defined. A generator for the pipeline drag-and-drop
 * editor is explicitly a follow-up decision, only if the trial shows the tool
 * earns its place. Filtering a stock generator is not a custom action.
 */
import { always, now } from "@antithesishq/bombadil";
import {
    actions,
    extract,
    type ActionTemplate,
    type State,
} from "@antithesishq/bombadil/browser";
import { isAction } from "@antithesishq/bombadil/actions";
import { defaultActions } from "@antithesishq/bombadil/browser/defaults";

// Bombadil's stock browser properties: noHttpErrorCodes,
// noUncaughtExceptions, noUnhandledPromiseRejections and noConsoleErrors.
// Re-exported explicitly (rather than `export *`) because the stock action
// generator below is NOT re-exported here: it is filtered first, and exporting
// both would leave the unfiltered clicks in play (see the manual's
// "Transforming action generators"). Only `noHttpErrorCodes` is discussed
// above because it is the one whose meaning changes against a read-only demo.
export {
    noConsoleErrors,
    noHttpErrorCodes,
    noUncaughtExceptions,
    noUnhandledPromiseRejections,
} from "@antithesishq/bombadil/browser/defaults";

/**
 * Normalise an accessible name / text content for comparison: collapse all
 * whitespace (the expanded footer renders the label with layout whitespace)
 * and lower-case it. Returns null for a blank value, matching Bombadil's own
 * fingerprint convention that string fields are either non-blank or null.
 */
function normaliseLabel(value: string | null): string | null {
    if (value === null) {
        return null;
    }
    const collapsed = value.replace(/\s+/g, " ").trim().toLowerCase();
    return collapsed === "" ? null : collapsed;
}

/**
 * Whether a label names the demo's Sign out control.
 *
 * Deliberately narrow: exactly "Sign out" (or "Signout") after normalisation.
 * The control renders its label as visible text when the sidebar is expanded
 * (`SidebarFooter.vue`: "Sign out") and as `aria-label` when it is collapsed
 * to the rail, so reading both the accessible-name and the text-content field
 * (in either spelling; see `RuntimeClickFingerprint`) catches it in every
 * layout without touching any other clickable element.
 */
function isSignOutLabel(value: string | null): boolean {
    const label = normaliseLabel(value);
    return label === "sign out" || label === "signout";
}

/**
 * The click fingerprint as the runtime actually delivers it.
 *
 * The package's TypeScript declaration describes `accessibleName` and
 * `textContent` (camelCase), but Bombadil 0.8.1 serialises the fingerprint
 * with snake_case keys and omits null fields - a diagnostic property that
 * printed the last click's fingerprint keys on the live demo returned
 * `["tag","input_type","text_content"]` for a button, while `accessibleName`
 * and `textContent` read null. Both spellings are read here so the filter
 * cannot silently become a no-op on either shape.
 */
type RuntimeClickFingerprint = {
    accessible_name?: string | null;
    accessibleName?: string | null;
    text_content?: string | null;
    textContent?: string | null;
};

/**
 * Whether a click fingerprint names the demo's Sign out control.
 *
 * One predicate, used by both the action filter and the `noSignOutClicks`
 * property, so the two can never drift apart: a click the filter fails to
 * remove is exactly a click the property sees.
 */
function isSignOutFingerprint(
    fingerprint: RuntimeClickFingerprint,
): boolean {
    return (
        isSignOutLabel(fingerprint.accessible_name ?? null) ||
        isSignOutLabel(fingerprint.accessibleName ?? null) ||
        isSignOutLabel(fingerprint.text_content ?? null) ||
        isSignOutLabel(fingerprint.textContent ?? null)
    );
}

/**
 * Whether a generated action would click the demo's Sign out control.
 *
 * Bombadil fingerprints every clickable element with (among other fields) its
 * accessible name and text content, so the filter can identify the control
 * from the action template itself - no DOM lookup at generation time.
 */
function isSignOutClick(action: ActionTemplate): boolean {
    if (!isAction(action, "Click")) {
        return false;
    }
    const fingerprint = action.Click.fingerprint as unknown as
        RuntimeClickFingerprint;
    return isSignOutFingerprint(fingerprint);
}

/**
 * Bombadil's default action set (clicks, text input, scrolling, back/forward,
 * reload, wait) with exactly one leaf removed: a click on the demo's Sign out
 * control. Weights are preserved for every other action, so the fuzzer's
 * behaviour is unchanged except that it can no longer walk through the
 * one-way door into `/login`.
 */
export const actionsWithoutSignOut = defaultActions.filter(
    (action) => !isSignOutClick(action),
);

/**
 * The label of the sign-out click the runtime last performed, or null when the
 * last action was not a click on the sign-out control.
 *
 * This reads `state.lastAction` - the action the browser actually executed -
 * rather than a template from a generator, so it observes what happened rather
 * than what was offered. It reuses `isSignOutFingerprint`, the same predicate
 * the filter above uses.
 */
const observedSignOutClick = extract((state: State) => {
    const action = state.lastAction;
    if (action === null || !isAction(action, "Click")) {
        return null;
    }
    const fingerprint = action.Click.fingerprint as unknown as
        RuntimeClickFingerprint;
    if (!isSignOutFingerprint(fingerprint)) {
        return null;
    }
    return (
        fingerprint.text_content ??
        fingerprint.textContent ??
        fingerprint.accessible_name ??
        fingerprint.accessibleName ??
        "(unlabelled)"
    );
});

/**
 * Guard for the action filter: the run must never observe a click on the
 * demo's Sign out control.
 *
 * `actionsWithoutSignOut` removes that click from the generator, so under
 * normal operation this property is inert. It exists so a filter failure is
 * loud instead of silent. If the click is offered anyway - the generator is
 * swapped for the unfiltered defaults, the filter's predicate stops matching
 * the generated template while the executed action still matches, or another
 * action source is added - the run fails on the next state, naming the control
 * it clicked, rather than quietly spending the night on the login form.
 *
 * Residual risk, stated plainly: the filter and this property share one label
 * predicate, so renaming the control in the UI blinds both at once. That case
 * is still loud one step later, through `noReturnToLoginAfterAuthenticated` -
 * a sign-out click lands on `/login`. This property shortens the path from
 * "a wasted night" to "a named violation", it does not widen what the label
 * predicate can recognise.
 */
export const noSignOutClicks = always(
    () => observedSignOutClick.current === null,
);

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
 * Whether an authenticated surface is on screen.
 *
 * `AppLayout` (which owns this `<aside>`) mounts only once the app considers
 * the visitor authenticated - `App.vue` renders `LoginView` instead while
 * `isAuthenticated` is false. The aside is present in every authenticated
 * layout (expanded sidebar, collapsed rail, mobile rail), so keying on its
 * `aria-labelledby` id avoids depending on any one breakpoint or on
 * translated chrome. `/login` renders no such element.
 */
const authenticatedSurfaceVisible = extract(
    (state: State) =>
        state.document.querySelector(
            'aside[aria-labelledby$="navigation-heading"]',
        ) !== null,
);

/**
 * Whether the browser is on the login path. Covers `/login` and the
 * multi-org `/login/:slug` form.
 */
const onLoginPath = extract((state: State) => {
    const { pathname } = state.window.location;
    return pathname === "/login" || pathname.startsWith("/login/");
});

/**
 * Guarantee: once an authenticated surface has rendered, the run must never
 * come back to `/login`.
 *
 * On the demo that can only happen when the session is gone - a mid-run
 * rate-limit exhaustion, a dead token, or a sign-out that slipped past the
 * click filter - and each of those makes the rest of the run worthless, so it
 * must be loud instead of a green pass. Stated as an implication so the
 * pre-authentication handshake is untouched: a `/login` state before any
 * authenticated surface is legitimate and never fires this property.
 */
export const noReturnToLoginAfterAuthenticated = always(
    now(() => authenticatedSurfaceVisible.current).implies(
        always(() => !onLoginPath.current),
    ),
);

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
