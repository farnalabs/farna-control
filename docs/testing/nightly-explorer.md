# Nightly read-only explorer (FAR-2707)

The nightly explorer walks the live product as a dedicated **read-only**
account and turns whatever it sees into evidence. It performs no write of its
own: the only non-`GET`/`HEAD`/`OPTIONS` requests it lets through are the auth
calls it needs to sign in and the app's own save of the signed-in user's UI
preference (described below) - a write that can update that viewer's own
preference row and nothing else. It never spends sandbox or model budget in the
target app: no run is triggered, no assistant is invoked, no model is called.

The workflow is `.github/workflows/nightly-explorer.yml`. It runs at 03:30 UTC
and by manual dispatch, against one target (`https://control.farna.dev`).

## What runs

```
configs/nightly-explorer.json
        |
        v
scripts/explorer/drive.mjs      Node + Playwright: log in once, prove the
        |                       session is read-only, discover the viewer's
        |                       navigation, visit each route, click only what
        |                       safety.py allows, capture errors, write redacted
        |                       raw JSONL
        v
scripts/explorer/safety.py      the deny list; drive.mjs asks for a plan per
                                page and clicks ONLY plan.click
        |
        v
scripts/explorer/evidence.py    schema intake, second redaction pass,
                                fingerprints, findings store
        |
        v
scripts/explorer/triage.py      new vs recurring findings, false-positive
                                rate, issue body capped at 10 new findings
        |
        v
scripts/explorer/main.py        wires the steps, writes the artifact, opens
                                or refreshes ONE de-duplicated issue
```

## The read-only guarantee

The guarantee is enforced in five independent places, so no single bug can
widen the one declared write into anything else:

1. **Startup route validation.** Every configured route is checked against the
   deny list (`billing`, `integrations`, `admin`) before the browser opens. A
   denied route fails the run loudly.
2. **Read-only verification after login.** `GET /api/v1/auth/me` must report
   `org_role: viewer` (the configured `auth.read_only_role`) **and**
   `is_system_admin: false` (`auth.require_not_system_admin`). A system admin
   can write independently of `org_role`, so a viewer role alone is not
   read-only. An unreadable body, a non-2xx response, a different role, or an
   `is_system_admin` that is missing/true/non-boolean **fails closed**. The
   same probe runs again after the crawl, so a session that dies mid-run cannot
   leave every route recorded as a clean `ok`.
3. **Default-deny control policy.** `safety.py` is the single source of truth.
   A control is clicked only when ALL of these hold:
   - the current route's path contains none of `billing`, `integrations`,
     `admin`, checked after percent-decoding and dot-segment normalisation, so
     `/%61dmin` and `/x/../admin` are denied exactly like `/admin`;
   - the action is `click` (page visits are performed directly, not decided here);
   - the accessible name - built from **every** source concatenated
     (`aria-label`, inner text, `title`, image `alt`, SVG `<title>`, form
     `value`) - is non-empty, so an `aria-label` of "Options" cannot shadow
     visible text that says "Delete";
   - the name contains no destructive verb (Run, Delete, Archive, Save, Invite,
     Connect, Disconnect, Rotate, Disable, Enable, Approve, Reject, Submit,
     Send, plus Create, Update, Edit, Add, Remove, Confirm, Reset, Start, Stop,
     Pause, Resume, Retry, Requeue, Execute, Upload, Import, Sync, Merge,
     Deploy, Logout, Toggle, Apply, Install, Uninstall, Revoke, Grant, Assign,
     Unassign, Purge, Rename, Discard, Deactivate, Terminate, Wipe, Clear,
     Publish, Rollback, Promote - and their common inflections) and no denied
     multi-word phrase ("sign out", "log out", "sign off", "turn off", "generate
     api key", "generate token", "reveal secret", "show token", "roll back");
   - the href, if present, is in-app, is not on a denied route, contains no
     backslash, is not an absolute/`mailto:`/`tel:` URL, and its **path** is not
     a write/session/SSO side effect: `/logout`, `/sign-in`, `/signin`,
     `/api/v1/auth/oidc/...`, `/api/v1/auth/saml/...`, or a path segment that
     is a destructive action (`/api/v1/runs/42/delete`). A safe navigation route
     such as `/runs` is not denied;
   - **the control has an href**. A button, tab, menu item, summary or an `a`
     with no href is `unsafe_no_href` and is skipped: a click on it may submit
     a form, toggle state or fire a request that is invisible from the DOM.

   A plain in-app link is navigation. Nothing else is. Over-denying is
   deliberate: a link labelled "Runs" is skipped because "runs" is a required
   destructive-verb inflection.

4. **The HTTP request guard.** The browser context routes every request **before
   login**, so a landing/login page cannot POST in the window before the guard
   is live. `GET`, `HEAD` and `OPTIONS` pass, except a mutation-shaped GET
   (the admin API `/api/v1/admin/`, the SSO initiation endpoints
   `/api/v1/auth/oidc/` and `/api/v1/auth/saml/`, or a path segment that names a
   destructive action), which is aborted. A `POST` to the exact auth endpoints
   the session needs (`/api/v1/auth/login`, `/api/v1/auth/refresh`, and the
   org-slug `/api/v1/auth/org-login/` endpoint) passes, and so does exactly one
   other non-safe request: the **exact** `PUT /api/v1/me/settings` declared
   under `guard.allowed_write_paths`. That one is the signed-in user's own UI
   preference, which the app saves on route load: it is not org data and not
   another user's, and the only row it can touch is the signed-in viewer's own
   preference - it creates no resource and cannot reach any other record - but
   without the exemption the guard aborts it and no page can be crawled. The
   exemption is matched on **both** halves: `POST /api/v1/me/settings` and
   `PUT /api/v1/runs/x` are still aborted, and a malformed entry (unknown
   method, relative path, wildcard or dot-segment) fails the run when the config
   is loaded. Every allowed instance is recorded as an `ok` record named
   `allowed_write_request PUT /api/v1/me/settings`. **Every other method and
   path is aborted with `blockedbyclient`**, recorded as an `error` record with
   its screenshot, and fails the run. Service workers and WebSockets are denied,
   and both denials **fail closed**: the context blocks service workers
   (`serviceWorkers: 'block'`) *and* an init script rejects
   `navigator.serviceWorker.register()`, every WebSocket is closed before a
   frame is exchanged, and a Playwright missing `addInitScript` or
   `routeWebSocket` refuses to crawl (exit `2`) rather than crawling without
   the guarantee.

5. **Every navigation is re-checked.** After every `goto` and every click the
   driver reads `page.url()`. A denied marker (decoded by the policy, so
   percent-encoding cannot hide it), a bounce to `/login`, or a path that is
   neither in the crawl set (the configured routes **plus** the routes
   discovered from the viewer's navigation) nor a dynamic descendant of one
   (`/runs` allows `/runs/<id>`, `/variants/compare` allows
   `/variants/compare/<id>`) is recorded as `denied_route_reached` /
   `unexpected_redirect <expected> -> <actual>` and fails the run. The
   denied-marker check runs first, so a descendant escape such as
   `/variants/compare/../../admin` is still denied. `/` is exact-only: every
   path descends from it.

Nothing captured is ever discarded. Whatever is pending when a step ends - the
login step included - is flushed into records for the route it belongs to
(only a `login.ignore` pattern drops a known noise event), and a login page
that throws fails the run. A navigation-cancelled request
(`net::ERR_ABORTED`) is the one built-in noise case: the server never
answered, so it is not a defect.

`drive.mjs` does not re-implement the policy. It sends the page's candidate
controls to `python scripts/explorer/safety.py --plan`, clicks only the entries
in the plan's `click` array (asserting `allowed === true` first), and re-asks
the policy (`--decide`) about the fresh node after the reload that resets the
page. The denied-route check and the encoded-path decoding are the Python
predicate too (`--check-path`), not a local substring. At click time the vetted
control is re-located by its key (`tag|role|label|href`), stamped with
`data-explorer-target`, and the stamped key is asserted to equal the vetted one
before the click - a re-render that moves a different node into the old index
can no longer be clicked. Everything else is recorded as `skipped` with its
reason and `skipped_by: policy`.

If the plan allowed controls across the run but the driver clicked none, the
driver exits non-zero: silence is never reported as a clean crawl.

## Routes: the configured seed plus what the viewer can see

The explorer crawls the **viewer-visible navigation plus the configured seed**.
The route list in `configs/nightly-explorer.json` is a seed, not the whole
crawl: it covers surfaces the navigation does not link (a settings page behind
a menu button, for example), but the nightly walk follows what the signed-in
account can actually reach.

After login and the read-only verification the driver reads every same-origin
root-relative link in the rendered app shell (`a[href^="/"]`), not only the
ones inside `nav`/`aside`/`[role="navigation"]`: the real sidebar is not always
marked that way, and binding discovery to those containers found nothing and
silently left the configured seed as the whole crawl. It normalises each href
to a pathname, and drops:

- anything on another origin (an absolute URL, or a protocol-relative
  `//host/path`, which also starts with `/`) and anything containing a
  backslash;
- the login page, so a discovered link can never bounce the session;
- an `/api/` path, and any path the safety policy rejects: a denied-route
  marker (`billing`, `integrations`, `admin`), a session/SSO href (`logout`,
  `signout`, `signin`, `oidc`, `saml`) or a mutation-shaped API path.

What survives is deduped on its canonical path (so `/runs` and `/runs/` are one
route), kept in discovery order and capped at 40. The crawl list is the union:
the configured routes first, then the discovered routes. Both are recorded:
the discovered list is written to the evidence (`discovered_routes` on the
`navigation-discovery` record) and printed on stdout, so a run states exactly
what it crawled beyond the seed. Discovery finding **nothing** is stated too,
never left implicit: stdout reads `discovered routes (0): (none) - discovery
found no same-origin navigation links; crawling the configured seed only`, and
the record carries the same text under a `navigation-discovery-empty` selector.

A route a **viewer cannot open is never treated as a failure**. When navigating
to a configured or discovered route lands on the app's access-denied page
(`/locked`) or on a *different* route the viewer can open - the app's own access
control, e.g. `/risk-assessment` redirecting to `/` for a viewer - the driver
records `skipped: viewer_inaccessible_redirect <route> -> <landing>` with
`skipped_by: driver` and moves on. The tolerance is narrow: a bounce to
`/login`, a denied marker, or any other landing outside the crawl set is still
recorded as `unexpected_redirect` / `denied_route_reached` and still fails the
run, and a configured route that *does* load is still crawled. The tolerance
applies to the entry navigation of a route only; after a click the navigation
check stays strict, with the discovered routes added to its allowed set.

Admin- and system-admin-only pages (`/settings/monitoring`,
`/settings/rate-limits`, `/settings/license`, …) are not crawled at all, and
redirecting legacy aliases (`/dashboard`) are not configured: a configured
alias would only ever produce one recorded skip per night.

A handful of reads inside an otherwise viewer-reachable page legitimately
answer `403` for a viewer (for example `GET /api/v1/api-keys` on
`/settings/mcp`, which the page renders as a restricted state). Those exact
`<status> <method> <path>` patterns are listed per route under `ignore`. Events
are matched after the scheme and host are stripped and `http_403` is collapsed
to `403`, because an event carries the full URL while a pattern is a host-less
path; the paired console entry (`... status of 403`) for the same matched
request is dropped too. Matched events are dropped before a record is written,
so a legitimate 403 is not a nightly false positive. Ignore patterns are scoped
to 403s on those endpoints by a test.

The login page has the same escape hatch under `login.ignore` (an array of the
same host-less `<status> <method> <path>` patterns), for a genuinely expected
error before authentication. The shipped `configs/nightly-explorer.json` does
**not** set `login.ignore` (the driver treats an absent key as an empty list),
so no login-page error is ignored by default. The one pre-auth read that needs
an explicit exemption is `GET /api/v1/admin/tiers` - the public tiers/pricing
read the login page performs before authentication - and it is exempted from
the mutation-shaped-GET deny through `guard.allowed_get_paths`, not through
`login.ignore`. Other anonymous reads (`/api/v1/auth/login-context`,
`/api/v1/auth/sso/providers`) are ordinary safe-method requests the guard
already lets through; any error on them is a real finding and fails the run.

## The evidence schema

Every record must carry all of these fields, or it is rejected:

| field | meaning |
| --- | --- |
| `run_id` | the run identifier |
| `build_sha` | the build under test |
| `environment` | the target (`control.farna.dev`) |
| `route` | the route being visited |
| `action` | `navigate`, `click` or `skipped` |
| `selector` | the control or route that produced the record |
| `step` | a non-negative integer, monotonic within the run |
| `timestamp` | ISO-8601 |
| `error_signature` | non-empty for an `error` record |
| `screenshot` | path to the captured screenshot, or empty |
| `console` | console excerpt (redacted) |
| `network` | network excerpt (redacted) |

`kind` is `ok`, `error` or `skipped`. An `error` record additionally needs a
**non-empty `screenshot` (or `video`)** and at least one non-empty
`console`/`network` observation: an error with no artifact and no observation
is a claim, not evidence. A `skipped` record needs `skipped_by` (`policy` or
`driver`). The driver takes a screenshot whenever a step has anything to
report, not only when login fails.

Records that fail the schema are written to `rejected.jsonl` with their
reasons, their source line, and the record's `kind` and `route`; they never
reach the findings store. A **rejected `error` record fails the run**: the
store would otherwise see no error, `has_new` would be false and a broken run
would look like an all-clear. The driver fails too when it captures an error it
cannot screenshot, so an error record is never emitted without its artifact. A
run where no record is valid fails loudly rather than reporting a clean crawl.

Cookies, `Authorization` / `Set-Cookie` headers, Bearer and JWT tokens, URL
userinfo, tokenised query parameters, credential-shaped JSON/assignment keys
in any casing (`accessToken`, `refreshToken`, `idToken`, `apiKey`,
`clientSecret`, `privateKey`, `sessionId`, `authToken`) and one-time path
tokens (`/reset/<token>`, `/invite/<token>`, `/verify/<token>`,
`/accept/<token>`) are redacted before a record is written, then redacted again
at intake. The `route` field is redacted too: a navigation link the crawler
discovers can be `/verify/<token>`, and that token must never reach the
evidence file, the findings store or the issue body. Password and
api-key/token/secret inputs are masked before any screenshot is taken.

Each record carries `schema_version`. `scripts/explorer/evidence.py` owns the
authoritative `SCHEMA_VERSION`, and `main.py` passes it to the driver; the
intake rejects a record whose `schema_version` is newer than it understands
(a lower version is a legacy record still validated field by field).

## Fingerprints and the findings store

The fingerprint is `sha256(route + action + normalised error signature)`. The
query string is dropped, the signature is lower-cased, ISO-8601 date-times and
13-digit epoch-millisecond stamps become `<ts>`, UUIDs, long hex ids and any
alphanumeric run of 6+ containing a digit become `<id>`, bare numbers become
`<n>`, whitespace is collapsed and the result is capped at 200 characters
before hashing - so the same defect seen twice, including two cache-buster
values or two observation timestamps, collapses to one fingerprint.

The store (`.nightly-explorer/findings-store.json`) keeps, per fingerprint:

- `first_seen` / `last_seen` (ISO-8601);
- `count` (occurrences) and `run_count` (distinct runs);
- `accepted` - a human judgement that the finding is noise;
- `confirmed` - a human judgement that the finding is real.

The store is the only cross-run state. The workflow restores and saves it with
`actions/cache`; it is also in the uploaded artifact.

## Triage and the issue

- **New findings**: fingerprints not present in the store before this run.
- **Repeat counts**: findings already in the store, with their occurrence and
  run counts.
- **False-positive rate**: `accepted / triaged`, where `triaged` is the number
  of findings a human has judged. It is `None` - rendered `untriaged (N
  findings, 0 triaged)` - until something is actually triaged. A zero-finding
  or unjudged store never prints a measured-looking `0.0%`.
- **Actions skipped**: only `skipped_by: policy` skips are counted as safety
  skips; driver skips (a control that vanished on reload, a route the viewer
  cannot open) are reported apart.
- **Issue body cap**: at most the top 10 new findings are listed; the rest are
  summarised as "N more, see the artifact". Every free-text value is escaped
  for Markdown.

The run opens or refreshes **one** issue, found by its `[nightly-explorer]`
title prefix **across all states** (so an issue a human closed last night is
reopened, not duplicated) and narrowed server-side by the prefix so the
1000-row page cannot truncate the match. An all-clear run opens nothing; a run
whose findings are all recurring still reports. Raw JSONL, valid evidence,
rejected records, the summary and screenshots are uploaded as an artifact on
every run, including failures.

To record a verdict:

```bash
python scripts/explorer/main.py --stage triage --list
python scripts/explorer/main.py --stage triage --accept <fingerprint>
python scripts/explorer/main.py --stage triage --confirm <fingerprint>
```

## Running it locally

```bash
# Requires a read-only account; the driver refuses to start without one.
export EXPLORER_EMAIL=...
export EXPLORER_PASSWORD=...

pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend exec playwright install chromium

# Crawl, triage, and print the capped issue body without touching GitHub.
python scripts/explorer/main.py --stage run --report-only --print-issue-body

# Replay existing evidence (no browser, no credentials) through the same intake.
python scripts/explorer/main.py --raw-jsonl scripts/explorer/fixtures/raw-evidence.jsonl --report-only --print-issue-body
```

The shipped fixture deliberately ends with a malformed **error** record, so the
replay above exits `2` and writes that record to `rejected.jsonl` with its kind
and route: that is the guard working, not a broken demo. Point `--raw-jsonl` at
a workflow artifact to replay a real run.

`EVIDENCE_DIR` (default `.nightly-explorer`) is the artifact directory, and the
store defaults to `<EVIDENCE_DIR>/findings-store.json`. `main.py` exits `0` on
a completed run, `2` when it cannot run (missing credentials, Playwright,
driver failure, a safety violation, a rejected error record, or no valid
evidence), and `3` with `--fail-on-new` when new findings exist. The driver
exits `2` on any safety violation, on a login step that captured an error, and
when it captures an error it cannot screenshot.

## Proofs

`scripts/explorer/proof/drive-proof.mjs` drives the real driver against a local
stub app and asserts the runtime behaviours unit tests cannot see: a POST is
aborted and fails the run, a **landing-page POST before login** is blocked, a
**percent-encoded admin route** fails at startup, a redirect to `/login` fails
the run, a denied route fails the run, an admin route fails at startup, a
viewer with `is_system_admin: true` fails read-only verification, a real `403`
matched by an `ignore` pattern does not fail (and the same 403 un-ignored does),
an unlabelled control and a "Sign out" link are skipped, an aria-label cannot
hide "Delete", and a vetted control is clicked by key after a re-render that
moves denied decoys into its old index.

It also pins the guarantees that used to be best-effort: a page's
`new WebSocket()` is closed before it opens, a context without
`routeWebSocket` refuses to crawl, `navigator.serviceWorker.register()` is
refused (and a context without `addInitScript` refuses to crawl), a
page-issued `GET /api/v1/admin/users` is aborted as `blocked_get_request` and
fails the run, a link to `/runs/123` from the configured `/runs` route is
allowed and crawled while `/admin` stays denied, a throwing login page yields
an error record and a non-zero exit, and a captured error whose screenshot
cannot be written fails the run.

It also pins the write exemption: the one declared `PUT /api/v1/me/settings`
passes, reaches the stub and is recorded as an allowed self-preference write,
while `POST /api/v1/me/settings` (method-exact) and `PUT /api/v1/runs/x`
(path-exact) are still aborted and fail the run, and a malformed allowlist
entry fails the run when the config is loaded. A config that omits
`guard.allowed_write_paths` resolves to an EMPTY write allowlist (fail closed),
and a config that *declares* `PUT /api/v1/runs/x` still cannot reach the
server: the plural `runs` is an inflected destructive verb, so the write gate
refuses it.

It also pins route discovery: a plain `a[href^="/"]` link anywhere in the shell
(not only inside `nav`/`aside`/`[role="navigation"]`) is discovered and crawled,
a shell navigation link to `/extra` (not a configured route) is crawled and
accepted by the post-click allowlist while a nav link to `/admin`, a
protocol-relative link to another origin and `/logout` stay out of the crawl,
and a configured route the viewer cannot open is recorded as a
`viewer_inaccessible_redirect` driver skip rather than failing the run - both
when it lands on another open route and when it lands on the app's
access-denied page `/locked` - while the configured route that does load is
still crawled and a `/login` bounce still fails the run.

```bash
node scripts/explorer/proof/drive-proof.mjs
```

The proof runs in CI on every pull request that changes `scripts/explorer/**`,
`frontend/pnpm-lock.yaml` or the proof workflow itself
(`.github/workflows/explorer-proof.yml`), and by manual dispatch. Its runtime
behaviour cannot regress while only the unit tests stay green.

## The agent-driver seam

The deterministic Playwright driver is what ships. `--driver agent` raises a
clear "agent driver not configured" error unless `EXPLORER_AGENT_CMD` names a
command that writes redacted evidence JSONL to `$EXPLORER_RAW_JSONL` and exits
0. The command runs with a bounded `EXPLORER_AGENT_TIMEOUT` (seconds, default
3600). An LLM-driven exploration driver is a documented follow-up; it is not
faked here.

## Tests

- `backend/tests/unit/scripts/test_explorer_evidence.py` - schema (including
  the error-record artifact rule), redaction (camelCase keys, path tokens),
  fingerprint dedupe (cache busters, short ids, cap), store and triage.
- `backend/tests/unit/scripts/test_explorer_safety.py` - the pinned fourteen
  verbs, the phrase map, default-deny for unlabelled/href-less controls, the
  plan/driver key contract, route validation.
- `backend/tests/unit/scripts/test_explorer_triage.py` - new/repeat counts,
  policy-only skip counting, the untriaged rate, Markdown escaping, the cap.
- `backend/tests/unit/scripts/test_explorer_main.py` - `has_new` only on
  success, issue de-duplication across states, the config wiring and the agent
  seam.
- `backend/tests/architecture/test_nightly_explorer_workflow.py` - no
  `pull_request`, the cron, the credential preflight, `issues: write` and no
  broader permission, the guarded issue step, the artifact upload, and the
  read-only route audit.
