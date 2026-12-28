# Design: Feature enablement and personal sidebar visibility – FAR-3310

**Status:** Draft. Governs the enablement model, the admin and personal Features pages, the disabled-state copy, the advanced disclosure pattern, and the demo treatment.
**Related:** FAR-3310 (this note) · FAR-3298 (reason-carrying flag state) · FAR-3311 (per-flag provenance in the plan payload) · FAR-3312 (one flag resolver).
**Scope:** feature availability, organisation enablement, personal sidebar visibility, the disabled surfaces, the admin Features page, the personal Features page, and the demo treatment of all of the above.
**Non-goals:** entitlement and licence mechanics, the flag registry contents, feature dependency enforcement, per-team enablement.

---

## 1. The model

Five layers, evaluated in order. The first decisive layer wins.

| Layer | Owner | Values | Enforced by | Question it answers |
|---|---|---|---|---|
| L1 Licence | the licence | granted, not granted | server | Did we buy this capability? |
| L2 Hard-disabled | the build | off, unset | server | Is this switched off in this build? |
| L3 Instance availability | system admin | available, not available | server | May any organisation use this on this instance? |
| L4 Organisation enablement | org admin | Off, Available, On | server | Is it permitted here, and does it start in the sidebar? |
| L5 Personal visibility | the person | hide, inherit, show | client | Is it in my sidebar? |

A feature is allowed when the licence grants its capability, the build has not hard-disabled it, the instance has not killed it, and the organisation position is not Off. A feature appears in a person's sidebar when it is allowed and either the person has expressed no preference and the organisation position is On, or the person has chosen to show it.

The personal layer never changes whether a feature is allowed, only whether the person sees it. That is deliberate on two counts. It keeps a personal preference from ever widening access. It also keeps server enforcement at organisation level, so the work needs no per-user enforcement path and no new dependency in any existing gate.

A person may hide anything allowed and may show anything allowed. When the organisation position is Off the feature is not allowed, so no personal control is offered at all.

The code-level registry default (`currently_active`) is the rollout decision and is not a switch. The instance level therefore exposes only a kill switch.

## 2. The organisation control

One control, three positions.

| Position | Server flag | In the default sidebar | The person may show it |
|---|---|---|---|
| Off | false | no | no |
| Available | true | no | yes |
| On | true | yes | yes, and may hide it |

Off is the only position that refuses the server call. Available and On both set the server flag true and differ only in the default sidebar, which is a client concern. This is why the work does not touch any existing feature gate.

## 3. The disabled states

Five states. Three are lock surfaces, one is a banner, one is an error. Each names a different remedy, so none may be merged.

State A, not in the licence. Heading: `{feature} needs the {capability} capability`. Body: `Your organisation's licence does not include {capability}. Adding it unlocks this for everyone on this instance.` Primary: `View plans`, to `https://farna.dev/control/pricing/`, new tab. Secondary, administrators only: `Licence settings`, to `/settings/license`, same tab. Always: `Back to the Dashboard`.

State B, not available on this instance. Heading: `{feature} is turned off on this instance`. Body: `An instance system administrator has turned it off for every organisation. Your organisation administrator cannot turn it on.` Primary, system administrators only: `Manage features`, to `/admin/features`. Always: `Back to the Dashboard`.

State C, off for the organisation. Heading: `{feature} is turned off for your organisation`. Body: `An organisation administrator has turned it off. Only an administrator can turn it on.` Primary, administrators only: `Manage features`, to `/admin/features`. Always: `Back to the Dashboard`.

State D, hidden by the person. This is not a lock. The feature renders normally, with one line above the content, `Hidden from your sidebar.` and a button `Show it`. The button writes the preference and does not navigate. A person who hid a feature and then reached it by URL or by the command palette keeps working, which is what preserves palette reachability.

State E, settings unknown. Heading: `We could not load your feature settings`. Body: `Whether {feature} is available depends on your organisation's settings, which did not load.` Primary: `Retry`, inline, never a redirect. Always: `Back to the Dashboard`.

No state offers a call to action that cannot change the answer. A non-administrator never links to an administrator page.

## 4. The personal Features page

Route `/settings/features`. Title `Features`. Subtitle `Choose what appears in your sidebar.`

Rows are grouped by the sidebar group each feature reveals, in sidebar order, with a final group `Does not add a sidebar item`. Rows never move when toggled; state grouping would move a row out from under the pointer. A search field filters. Each row carries the feature name, one line of what you get, the control, and a caption naming the resolution.

The control is a toggle over the effective state plus a contextual text button `Reset to default`, which appears only when an explicit preference exists. A bare toggle is not acceptable: it destroys the inherited state on first touch, after which the organisation default never reaches that person again.

Captions, in full:

- Organisation On, no preference: `On. This is the default for your organisation.`
- Organisation On, person hid it: `Hidden from your sidebar. Reset to have it back.`
- Organisation Available, no preference: `Not in your sidebar. Turn it on to add it.`
- Organisation Available, person showed it: `On. Your organisation leaves this off by default.`
- Organisation Off, not available, or not licensed: no toggle. A status line naming the reason, plus `Your preference is remembered.` when an explicit preference exists but is inert.

A one-line note at the top states that the preference follows the account across organisations, because it is stored on the account rather than the membership.

The entry point is the sidebar identity block, directly under the user's email, not a navigation item and not a first-run affordance. The feature is deliberately for people who have already explored the product and want a smaller surface, so discoverability from a first login is not a goal. It must never live inside a configurable group, because a page that lets a person empty groups must not be hideable by emptying one.

## 5. The admin Features page

Route `/admin/features`. Title `Features`. Subtitle `Decide what your organisation can use, and what starts in everyone's sidebar.` This page replaces `/admin/feature-flags` and the org-flags card on `/admin/org`. Two pages with two vocabularies is what made availability, default and personal preference read as peers.

Header: search, a state filter (All, On, Available, Off, Not available, Not licensed), and a page-level `Advanced settings` disclosure.

Row: name and state chip; one line of what you get; a muted metadata line carrying `Reveals Runs > Webhook Deliveries` and, when anyone has overridden, `3 people turned this off, 1 turned it on`, or `Everyone is using the default` when nobody has; then the organisation control, labelled `For your organisation`, rendered as a native three-option select so each row costs one tab stop.

The instance kill switch lives behind the page-level Advanced reveal, labelled `Available on this instance`. It is an operational safety control, not an enablement choice, and its fact stays visible because the state chip reads `Not on this instance` whenever it is off.

No control renders when it cannot take effect. Adoption is aggregate only, never a per-person list. Destructive actions are never placed behind Advanced.

## 6. Progressive disclosure

A control goes behind Advanced only when all five hold. Any failure keeps it visible.

1. It is not needed to complete the page's stated job.
2. It has a safe default that most people never change.
3. It is reversible without data loss.
4. Its effect is explainable in one sentence that needs no other control's context.
5. Hiding it hides no fact the reader must know. Only controls may be hidden.

Placement is a page-level disclosure in the header, not a per-row disclosure and not a menu or popover. The trigger label reads `Advanced settings` with a second muted line naming the contents. The existing `Disclosure` primitive is used, so activation is a native button with `aria-expanded` and `aria-controls`. Expanding must not move focus. The panel renders after the trigger and is removed when collapsed, so Tab enters it naturally and no focus is ever stranded. No focus trap, no Escape handler. Any row with a non-default advanced value shows an `Advanced set` marker while collapsed. Existence never depends on opening anything.

The personal Features page has no advanced controls.

## 7. The demo

The demo principal is an organisation viewer by construction (`DEMO_ORG_ROLE`), and read-only is enforced by role: every route that changes organisation configuration or governance state requires runner or above. The viewer-floor writes that do exist are self-scoped preferences, frontend telemetry ingestion and a registry download into the local library; none of them is a governance or configuration change. No additional write-deny mechanism is needed and none should be added. The demo therefore shows exactly what a viewer sees, which is the honest surface and is not a defect.

A viewer's role admits the Dashboard, Pipelines, Runs, Library, Schemas, Analytics, Evidence and Governance, and refuses the admin-gated surfaces: the audit log, costs, run retention, users, organisation settings, connectors, model backends, runners, teams and SSO. The compliance evidence index and risk assessment carry `unreleased`, so they are unreachable outside developer mode and are not a demo-specific absence; the demo's sidebar hides them even when developer mode is on. If the demo must sell those, the honest route is marketing screenshots rather than a writable admin principal.

The demo organisation's state is curated so the advertised product is complete; every feature being sold is On. The Features page renders as a read-only catalogue with no controls, because a disabled control is not focusable and therefore unreachable for a keyboard user, and a control that persists nothing is a lie. One line at the top: `In your own instance, you choose which of these are in your sidebar.` A deliberately disabled feature is labelled `Turned off in this demo` and never `Your organisation turned this off`. Commercial locks remain visible and their call to action goes to the public pricing page, not to the fixture licence page. States B and E never appear. The admin Features page is unreachable from the demo principal.

The demo must not show the onboarding checklist. The backend computes `is_first_run` from the account's onboarding progress and its per-account `onboarding_dismissal` row and never checks whether the organisation already has pipelines, so sample data does not suppress the banner; the demo account's dismissal must be seeded in `onboarding_dismissal`.

## 8. Migration of the organisation override

The org override is a boolean today, stored in the organisation settings feature overrides. It becomes a three-value enum. Legacy mapping is total and lossless: `true` maps to On, `false` maps to Off, absent means inherit the registry default. Reads accept both shapes during the changeover and writes emit only the enum. No data migration is required; the mapping is applied at read.

Several readers answer this question today and they do not agree, so this change must name each one and reconcile them explicitly. The inventory FAR-3312 depends on:

- `resolve_flag` (`backend/src/farna/core/feature_flags.py`) resolves system override > org override > tier default. It returns a system override when one is set, otherwise it reads the organisation override, otherwise it falls through to the registry default. A hard-disabled flag short-circuits to false before any override is read.
- `PlanContext.feature_enabled`, used by `require_feature` (`backend/src/farna/api/dependencies.py`), reads the plan state only and ignores the organisation override entirely, so an organisation toggle is invisible to it.
- `require_org_feature` and its shared body `_enforce_org_feature` (same module) start from that plan value and then let an explicit organisation override win over it. This is the opposite precedence to `resolve_flag`: the organisation override beats the system value here, rather than losing to it.
- The org-flags admin list (`backend/src/farna/api/routes/admin_org_feature_flags.py`) and the feature-flag admin list (`admin_feature_flags.py` in the same package) report the organisation override falling back to the registry state (`org_overrides.get(name, flag.currently_active)`).
- The plan payload, `effective_feature_flags` (`backend/src/farna/core/feature_flags.py`, served by `viewmodel.py`), overlays the organisation override on the registry state, so the organisation value wins over a system override except for a `NON_ORG_OVERRIDABLE_FLAGS` member, which keeps its default.

The precedence is therefore not uniform. `resolve_flag` ranks the system override above the organisation override; `require_org_feature`, both admin lists and the plan payload rank the organisation override above the system value; `require_feature` ignores the organisation override. This work must leave exactly one resolver, and the kill switch must become a gate that composes with the organisation position rather than replacing it.

## 9. Known gaps this design does not close

- Feature dependency declaration exists on the model, is transported to three API surfaces, and is read by nothing. No flag declares one. Dependency user interface must not ship before enforcement does.
- Only two flags are referenced by manifest route entries, so the model affects the sidebar for two features until more routes declare a feature flag; the `assistant` routes are `unreleased`, so outside dev mode the only feature-gated sidebar item is the webhook delivery log. The value of the model depends on that declaration work.
- The flag cache is keyed by organisation, not account. Personal preferences must never be written into it.
