---
id: feat-update-check
prd: N/A
adr: []
code:
  - frontend/src/views/AdminUpdateCheckView.vue
  - frontend/src/components/ui/FileInput.vue
  - frontend/src/config/navigation.ts
  - frontend/src/router/index.ts
unit-tests:
  - frontend/src/__tests__/AdminUpdateCheckView.spec.ts
status: covered
---

# Update check (admin)

The opt-in version-notification update check admin surface, at
`/admin/update-check`, reports the running version, whether outbound egress is
allowed (`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`), whether automatic checks
are enabled, the configured feed URL and interval, the last check time and
result, the latest known release version, and the security advisories for the
running version. The state headline is the server's own message rendered
verbatim, so an egress-blocked (`disabled`) or never-run (`unknown`) check reads
exactly as the server intends and is never presented as up to date.

The mutating controls save the stored automatic-check toggle
(`auto_check_enabled`), feed URL and interval, run a manual check ("Check for
updates"), and import a signed manifest (with an optional signature and optional
artefact files) for an air-gapped instance. The manual check button is visible
to system administrators only and is disabled, with copy naming
`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`, while egress is blocked. The status
read uses the org-config viewer floor; the mutating endpoints are gated on the
system-admin `system.config.manage` permission, and a 403 renders a clear
permission state rather than an error toast. Every action reports its result
through a persistent polite (success) or assertive (failure) live region, and a
failed check surfaces the server error.

## Behaviors

- [x] The page reports the running version, egress allowed and automatic-check flags, feed URL and interval, last-check time and result, latest known version, and advisories (identifier, severity, fixed-in, an affected or not-affected badge for the running version, summary and link), reading the server's state headline verbatim so the egress-blocked (disabled) and never-run (unknown) states never read as up to date and update-available or up-to-date are shown only when the server says so.
      <!-- behaviour: update-check-01 | tests: frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the egress-blocked disabled state without implying up to date, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the never-run (unknown) state without implying up to date, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the up-to-date state from a verified result, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the update-available state with the newer version, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::lists advisories sorted by severity with affected and not-affected rows, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::does not create a link for an advisory whose URL is not http(s) -->
- [x] The controls save the automatic-check toggle, feed URL and interval, run a manual check, and import a signed manifest from a file; the Check for updates button is visible to system administrators only and is disabled with copy naming FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED when egress is blocked; they are gated on the system-admin permission the routes enforce and a 403 renders a clear permission state rather than an error toast; every action announces its result through a persistent polite (success) or assertive (failure) live region and a failed check surfaces the server error.
      <!-- behaviour: update-check-02 | tests: frontend/src/__tests__/AdminUpdateCheckView.spec.ts::announces a successful check in the polite live region and updates the status, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::keeps the last verified result when automatic checks are switched off, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::disables the check button with copy naming the env var when egress is blocked, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::hides the manual check button from a non-system-admin, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::labels the stored toggle as automatic checks and saves auto_check_enabled, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the permission state (not an error toast) when the status read is refused 403, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the permission state when a control action is refused 403, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::accepts an imported manifest file and reports success, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::reports a rejected import with the server error in the assertive live region, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::refuses an import with no files selected without calling the API, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::announces settings saved in the polite live region after a successful save, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::sends optional artifact files under the artifacts field of the multipart import -->
