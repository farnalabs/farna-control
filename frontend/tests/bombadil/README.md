# Bombadil property-based UI fuzzing (FAR-3256 trial)

A one-week, time-boxed trial of [Bombadil](https://antithesishq.github.io/bombadil/)
— a property-based UI fuzzer — run nightly against the read-only demo at
<https://control.farna.dev/demo>.

**This is not a PR gate.** It runs on a nightly cron and by manual dispatch only. It
has no `pull_request` trigger and is not a required status check, so it can never
block a merge. At the end of the week the trial is decided on evidence: keep, extend
with custom actions, or drop.

## What it is for

Our browser coverage is Playwright/BDD code written against scenarios we thought of,
plus agentic explorers that read the page and decide what to do. Bombadil is
neither: it presses buttons and types text at random and checks properties on every
state it captures. The question the trial answers is whether that cheap, non-LLM,
repeatable chaos finds defects the other three miss.

## Running it locally

Bombadil ships prebuilt binaries for **Linux x64/arm64 and macOS arm64 only**. There
is no Windows binary — `pnpm exec bombadil` on Windows fails with
`bombadil: unsupported platform win32-x64`. Run it on Linux or macOS (a VM, WSL, or
the `antithesishq/bombadil` Docker image). The npm package still has to be
installed, because the specification imports it:

```bash
cd frontend
pnpm install --frozen-lockfile
```

### Type-checking the specification

`frontend/tests/bombadil` is part of the frontend TypeScript project, so
`pnpm run type-check` (CI's `vue-tsc --noEmit`, which runs on any change under
`frontend/`) checks `specification.ts` together with the app. A type error in the
specification fails CI instead of surfacing as a broken cron run. Run it by hand from
`frontend/` after editing the specification:

```bash
cd frontend
pnpm exec vue-tsc --noEmit
```

The pre-push `prepush-vue-tsc` hook is pattern-gated on `frontend/src/**` and
`frontend/tests/bombadil/**`, so a change that touches only the specification triggers
the same `vue-tsc` check locally as a change to product frontend code.

### Against the demo (the nightly target)

```bash
cd frontend
mkdir -p ../bombadil-trace
CHROME=/usr/bin/google-chrome pnpm exec bombadil browser test \
  --headless \
  --time-limit 12m \
  --exit-on-violation \
  --allow-url '*://control.farna.dev/*' \
  --output-path ../bombadil-trace/trace.bin \
  https://control.farna.dev/demo \
  tests/bombadil/specification.ts
```

`--output-path` names a trace **file**, not a directory, and its parent must already
exist.

Exit codes come from Bombadil: `0` the time limit expired with no violation, `2` a
property violation was found, `1` the run itself failed (for example
`no actions available`, or a launch problem).

### Inspecting and reproducing a violation

```bash
pnpm exec bombadil browser inspect ../bombadil-trace/trace.bin   # interactive viewer
pnpm exec bombadil browser test --reproduce ../bombadil-trace/trace.bin \
  --allow-url '*://control.farna.dev/*' --headless \
  https://control.farna.dev/demo tests/bombadil/specification.ts
```

Reuse the **same options** as the original run, or a reproduction will diverge.

### Inspecting the nightly's trace artifact

The nightly workflow uploads the trace on **every** run, including a failing one, as the
`bombadil-trace` artifact (`bombadil-nightly.yml`, `actions/upload-artifact`). Artifacts
are kept for **14 days**. A nightly trace is roughly 128 MB, so 14 days keeps about
1.8 GB of artifacts (30 days would be about 3.8 GB) while still covering a fortnight of
triage for a violation.

Download and unpack it for a failed run with the GitHub CLI, then inspect or replay it
exactly as for a local trace:

```bash
gh run download <run-id> -R farnalabs/farna-control -n bombadil-trace -D bombadil-trace
cd frontend
pnpm exec bombadil browser inspect ../bombadil-trace/trace.bin   # interactive viewer
pnpm exec bombadil browser test --reproduce ../bombadil-trace/trace.bin \
  --allow-url '*://control.farna.dev/*' --headless \
  https://control.farna.dev/demo tests/bombadil/specification.ts
```

Find `<run-id>` in the workflow's run list (`gh run list --workflow bombadil-nightly.yml`)
or on the run page under Actions. Reuse the same options as the nightly when
reproducing (see below).

### Against any other page

The origin is a command-line argument, so the same specification works against a
local dev server (`http://localhost:5173`) or staging. Swap the origin and the
`--allow-url` pattern to match.

## The properties

The specification exports Bombadil's stock browser properties plus two properties of
our own.

| Property | Source | What it asserts |
|---|---|---|
| `noHttpErrorCodes` | Bombadil default | The **top-level document navigation** did not answer 4xx/5xx. A document navigation is always a GET. |
| `noUncaughtExceptions` | Bombadil default | No `Uncaught …` exception reached the page (promise rejections are excluded — they have their own property). |
| `noUnhandledPromiseRejections` | Bombadil default | No `Uncaught (in promise)` rejection. |
| `noConsoleErrors` | Bombadil default | No `console.error` on any captured state. |
| `noServerErrorResponses` | **ours** | No resource request (fetch/XHR/script/stylesheet/image) answered **5xx**. |
| `noReturnToLoginAfterAuthenticated` | **ours** | Once an authenticated surface has rendered, the run never returns to `/login`. |
| `noSignOutClicks` | **ours** | No click on the demo's Sign out control was ever observed. This is the guard for the click filter — see below. |

`noReturnToLoginAfterAuthenticated` is a guarantee, not a ban on `/login`. It is
stated as an implication so the auto-login handshake is untouched: a `/login` state
before any authenticated surface renders is legitimate and never fires it. After the
surface has been seen, any return to `/login` means the demo session is gone — a
mid-run rate-limit exhaustion, a dead token, or a sign-out — and the rest of the run
would prove nothing. Turning that into a violation is what stops a wasted night being
reported green.

Actions are Bombadil's defaults — clicks on semantic elements, text entry, scrolling,
back/forward, reload and wait — **minus one click**: the demo's own **Sign out**
control. The exported `actionsWithoutSignOut` filters exactly that action out of the
stock `defaultActions` generator, matched on the control's accessible name or text
content (see the next section for why). Every other clickable element stays in scope,
and weights are unchanged for everything else. Deliberately **no custom actions**: a
generator for the pipeline drag-and-drop editor is a follow-up decision that only
makes sense if the trial earns it.

There is one extra **action generator**, `waitWhileBooting`, and it exists because of
an observed failure rather than a preference. Bombadil's stock `waitOnce` generator
allows a single `Wait`, and the demo route spends its first moments on a session
check before it mounts anything. A run started against `/demo` therefore burned
`Reload` and `Wait` on the empty shell and aborted with
`Error: no actions available` before the app ever rendered. `waitWhileBooting` keeps
offering `Wait` **only while the page has no interactive element at all**, so the
fuzzer waits for the app and then fuzzes it with real actions only. It is a
generator over the built-in `Wait` action, not a `registerCustomAction`.

### Why the Sign out control is filtered out

The demo sidebar's **Sign out** button is a one-way door. It clears the token,
reloads, and lands on `/login`, which has no route back into the demo, so a run that
clicks it spends every remaining second on a login form. Measured on the action set
before the filter, on a 2-minute run: **1040 captured states, of which 719 were
`/login` and 289 more were `/login/<slug>`** — 1008 states (97%) on login paths, with
only 13 on `/demo`, 13 on the dashboard and 3 on `/library`. Exactly one sign-out
click caused it. With the filter, three further 2-minute runs (781, 715 and 860
states) captured **0 `/login` states in every one**, with product pages dominant
(dashboard, `/admin`, `/runs`, `/settings`, `/pipelines`, `/schemas`). Two of those
runs also carried an inert probe property that fails on a sign-out click, and never
fired.

The filter keys off the click fingerprint's `text_content` / `accessible_name`
(whitespace-normalised, matched against `Sign out`). Note that Bombadil 0.8.1
delivers the fingerprint with **snake_case** keys (`text_content`) even though the
package's TypeScript declaration says `textContent`; the filter reads both spellings
so it cannot silently become a no-op. Verified live: a probe that fails when the last
action is a sign-out click fires on the unfiltered action set
(`lastActionLabels = - Sign out`) and stays silent for a full run with the filter in
place.

### `noSignOutClicks` is the guard for that filter

The filter matches a **UI label**, so a stale predicate would stop removing the click
and the run would still exit 0 — a quiet, worthless night. `noSignOutClicks` closes
that hole. It reads the action the browser actually **executed** (`state.lastAction`)
rather than a template from a generator, and it reuses the filter's own fingerprint
predicate, so the two cannot drift apart: any sign-out click that gets past the filter
is exactly a click the property sees, and the run fails naming the control it clicked.

What it catches: the generator being swapped for the unfiltered defaults, the filter
being dropped or bypassed, a new action source that does not go through the filter, or
a fingerprint shape at execution time that differs from the one the filter saw at
generation time.

What it does **not** catch, stated plainly: the filter and the property share one label
predicate, so renaming the control in the UI blinds both at once. That case is still
loud one step later, through `noReturnToLoginAfterAuthenticated` — a sign-out click
lands on `/login` — but it is that property, not this one, that fires. Proved on a
fixture: with the control relabelled `Log out`, 440 clicks on it produced **no**
`noSignOutClicks` violation and exit 0.

We also considered making the property fail when the filter itself stops removing
anything (`actionsWithoutSignOut.length === defaultActions.length - 1`), which would
catch a rename at once. It was rejected after testing: that condition is false on the
very first captured state, because the demo route renders an empty shell before the
sidebar exists, so the run aborted at 8 seconds with a violation that named nothing
real. A guard whose false alarm is "the app had not booted yet" is noise, and this
trial is only worth keeping if its signal is clean.

## The nightly also checks the run reached the app

Exit code 0 from Bombadil means "the time limit expired and no property was violated".
It does **not** mean the fuzzer exercised the product: when the demo mint bucket
(10 per hour per IP) is dry, `/demo` renders `/login`, Bombadil explores a login form,
finds nothing wrong, and reports success. The workflow's preflight catches a bucket
that is already dry at start-up; the **Assert the run reached the app** step is a
second, independent check on the run's own output.

It reads the **trace**, not the run summary: a clean run prints only
`Test finished after time limit!` with no state or route counts, so the summary has
nothing to assert on. `bombadil trace <trace> --json` emits one JSON object per
captured state, and every state carries the property extractors' values — including
`authenticatedSurfaceVisible`, the same `aside` landmark `noReturnToLoginAfterAuthenticated`
keys on — plus the in-page location (`abstractLocation`). The step fails, with a
message naming the likely causes, unless the run saw:

- at least one captured state (otherwise nothing was exercised at all), **and**
- at least one state with the authenticated app shell, **and**
- at least one product route — an authenticated state whose path is neither `/demo`
  nor `/login*`.

It runs only when the fuzz step succeeded: a non-zero Bombadil exit is already loud,
and the false green it guards against only exists on an exit-0 run.

## The demo 403s, and why there is no allowlist

The demo auto-logs-in a viewer-scoped user. Every mutation it attempts is *meant* to
be refused with 403, so a naive "no 4xx" property would fire constantly and tell us
nothing.

We chose the ticket's second option — restrict the response check to 5xx anywhere
plus 4xx on non-mutating GET — rather than an allowlist of expected 403 paths,
because an allowlist is a list of endpoints that a future change silently
invalidates, whereas the restriction needs no enumeration:

- A document navigation is a GET, so the stock `noHttpErrorCodes` already means
  "4xx or 5xx on a non-mutating GET". It never sees a mutation's 403, because an
  XHR/fetch mutation is not a navigation.
- `noServerErrorResponses` covers the other half: a 5xx is never an expected answer
  for the read-only demo, so any request returning one is a violation, mutation or
  not.

A 4xx from an API request the fuzzer chose to mutate is therefore **not** a
violation, by design. The specification's own comment states this as well.

Known limitation: the browser keeps roughly 250 resource-timing entries per
document (Chrome's default `resource_timing_buffer_size`), so a long run can drop
early entries. That can only reduce detection; it cannot produce a false positive.
A cross-origin entry may report status `0` when the response is not
timing-allow-origin readable, and an unpopulated field is `undefined`; both are
ignored.

### Proving the properties are live

A property that can never fire is worse than no property, so each of ours was proven
against a local fixture server rather than assumed (`--exit-on-violation`, 20s each):

| Fixture page | What it does | Result |
|---|---|---|
| `/quiet` | POSTs to an endpoint that answers **403**, on load and on every button click | exit `0`, no violation — the demo's expected 403 produces no noise |
| `/loud` | loads a script the server answers with **503** | exit `2`, `noServerErrorResponses was violated … serverErrorResponses = - 503 http://127.0.0.1:8099/boom.js` |
| `/auth-then-login` | renders the same `<aside aria-labelledby="…navigation-heading">` the app shell owns, then sends the page to `/login` | exit `2`, `noReturnToLoginAfterAuthenticated was violated … authenticatedSurfaceVisible = true … onLoginPath = true` |
| `/login` → `/app` | starts on a login-shaped page, then reaches a page with the authenticated surface (the normal handshake) | exit `0`, no violation — a `/login` state **before** authentication is legitimate |
| `/signout` | an authenticated shell whose only control is a **Sign out** button, run with the filter removed | exit `2`, `noSignOutClicks was violated … observedSignOutClick = Sign out` |
| `/signout-renamed` | the same page with the control relabelled **Log out**, filter removed | exit `0`, no violation, with **440 clicks** on that control in the trace — the shared label predicate no longer matches, which is the documented residual |
| `/login-only` | a login form and nothing else (the dry-mint-budget shape) | run exits `0` — and the workflow's reachability assertion then exits `1` on its trace |
| `/app` | an authenticated shell with product-route links | run exits `0` and the reachability assertion exits `0` (`1` product route) |
| `/demo` | an authenticated shell at `/demo` only, no product route | the reachability assertion exits `1` on the third branch |

The `/loud` result also proves Chrome actually populates
`PerformanceResourceTiming.responseStatus` for this Bombadil build; without that the
property would silently never fire. The login-return, sign-out and reachability
fixtures are throwaway local pages, not committed: the first proves the guarantee
fires (it is not vacuous), the second proves it does not fire on the start-up
handshake, and the rest prove each new check both fires and stays quiet. Separately,
an inverted probe (fails the moment an authenticated surface is on screen) was run
against the real demo to confirm the extractor matches the shipped app shell, so a
silent guarantee on the nightly run is not mistaken for a vacuous one.

## The demo is rate limited — read this before debugging a quiet run

`/api/v1/auth/demo` allows **10 requests per hour per IP**
(`RateLimitMiddleware` in the backend). When the bucket is empty it answers `429`
with a `Retry-After`, and the SPA then renders the **login screen** (`/login`)
instead of the demo app. The same happens if the demo route is disabled on the
instance.

A run in that state is not a clean run — it fuzzed a login form and proved nothing
about the product. Observed on 2026-12-13 while building the trial: with the
endpoint answering `429` (`retry-after` ≈ 3000s), `/demo` redirected to
`/login`, and Bombadil happily fuzzed the login form for the whole time limit and
exited `0`. That is a false green, which is exactly why the nightly workflow POSTs to
the endpoint first and fails the job loudly when it does not get `200`.

Check it by hand the same way:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  -H 'Content-Type: application/json' -d '{}' \
  https://control.farna.dev/api/v1/auth/demo
```

How much of that budget a run needs: `/demo` mints **once per browser session**. The
entry decision (`resolveDemoEntry` in `frontend/src/lib/api/demo.ts`) keeps a stored
session that is still live and only runs the hand-off when there is none, explicitly
so that Back/Forward does not burn the budget; a demo access token is valid for
`demo_token_minutes` (120 minutes by default). So a quiet 12-minute run against a
fresh browser profile costs **one** mint.

The demo's own **Sign out** control used to be the mid-run budget burner: after a
sign-out the next `/demo` load mints again, and a fuzzer that signed out and reloaded
could exhaust the hourly budget. It is now filtered out of the action set (see
*Why the Sign out control is filtered out*), which closes that path.

What the filter cannot close is exhaustion from any other cause — a stale token, a
shared IP that spent the budget, or a `/demo` load after the session died. In that
state the SPA renders `/login` again and, without a guard, Bombadil would fuzz the
login form and exit `0`. Two things now catch that, at different moments:

- the workflow's **Assert the run reached the app** step, which reads the finished
  trace and fails unless the run saw the authenticated shell and a product route
  (see above). This is the only check that catches a run which was never
  authenticated at all;
- `noReturnToLoginAfterAuthenticated`, which makes a *mid-run* loss loud: once the run
  has seen the authenticated app shell, any later `/login` state is a property
  violation and the job exits `2` with a trace.

The preflight still has a job too — it catches a budget that is already gone at
start-up, before any run time is spent.

If you are iterating locally, remember every short run spends a mint; that is what
exhausts the budget, not the nightly job.

## Files

| Path | Purpose |
|---|---|
| `frontend/tests/bombadil/specification.ts` | The properties and the action set. |
| `frontend/tests/bombadil/README.md` | This file. |
| `.github/workflows/bombadil-nightly.yml` | Nightly cron + manual dispatch. |
