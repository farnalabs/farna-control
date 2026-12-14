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
`/admin/update-check`, reports the running version, whether the check is
enabled, the configured feed URL and interval, the last check time and result,
the latest known release version, and the security advisories for the running
version. The state headline is the server's own message rendered verbatim, so a
disabled or never-run (unknown) check reads exactly as the server intends and is
never presented as up to date.

The mutating controls enable or disable the check, set the feed URL and
interval, run a check now, and import a signed manifest (with an optional
signature and optional artefact files) for an air-gapped instance. The status
read uses the org-config viewer floor; the mutating endpoints are gated on the
system-admin `system.config.manage` permission, and a 403 renders a clear
permission state rather than an error toast. Every action reports its result
through a persistent polite (success) or assertive (failure) live region, and a
failed check surfaces the server error.

## Behaviors

- [x] The page reports the running version, enabled state, feed URL and interval, last-check time and result, latest known version, and advisories (identifier, severity, fixed-in, an affected or not-affected badge for the running version, summary and link), reading the server's state headline verbatim so the disabled and never-run states never read as up to date and update-available or up-to-date are shown only when the server says so.
      <!-- behaviour: update-check-01 | tests: frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the never-run (unknown) state without implying up to date, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the up-to-date state from a verified result, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the update-available state with the newer version, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::lists advisories sorted by severity with affected and not-affected rows, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::does not create a link for an advisory whose URL is not http(s) -->
- [x] The controls enable or disable the check, set the feed URL and interval, run a check now, and import a signed manifest from a file; they are gated on the system-admin permission the routes enforce and a 403 renders a clear permission state rather than an error toast; every action announces its result through a persistent polite (success) or assertive (failure) live region and a failed check surfaces the server error.
      <!-- behaviour: update-check-02 | tests: frontend/src/__tests__/AdminUpdateCheckView.spec.ts::announces a successful check in the polite live region and updates the status, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the permission state (not an error toast) when the status read is refused 403, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::renders the permission state when a control action is refused 403, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::accepts an imported manifest file and reports success, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::reports a rejected import with the server error in the assertive live region, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::refuses an import with no files selected without calling the API, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::announces settings saved in the polite live region after a successful save, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::returns to disabled / latest unknown after a previously successful check is switched off, frontend/src/__tests__/AdminUpdateCheckView.spec.ts::sends optional artifact files under the artifacts field of the multipart import -->
