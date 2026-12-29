---
id: feat-core-sandbox-floor
prd: 7.6
adr: []
code:
  - backend/src/farna/core/sandbox_floor.py
unit-tests:
  - backend/tests/unit/core/test_sandbox_floor.py
  - backend/tests/integration/test_sandbox_floor_base_cell.py
bdd: []
depends-on:
  - feat-core-policy-decision-boundary
status: partial
---

# Out-of-Process Sandbox Enforcement Floor

The out-of-process sandbox floor contract defines the six-property target for a
governed run: an immutable, digest-pinned image; a read-only policy (read-only
root filesystem and the baked control-plane policy bundle mounted read-only with
its pinned digest); non-root execution as uid/gid 1001:1001; no ambient
provider credentials; mediated egress (the job container and the enforcement
sidecar share only the internal per-run network, so the job container has no
direct outside route and the sidecar is its only peer); and restricted mounts
(the only host-backed mount is the single read-only policy bundle file and tmpfs
is limited to the fixed `/tmp` and `/home/user` workdirs, with no Docker socket
and no host root). `backend/src/farna/core/sandbox_floor.py` owns the closed
six-property vocabulary, the per-run job container and enforcement sidecar
specs, the policy bundle host-file check, start-time refusal of a violating
spec, the launcher for the internal per-run network, job container and sidecar,
and live inspection of Docker inspect snapshots plus in-container probe outputs.
A missing property fails closed with the named `sandbox.floor_violation` error
naming the missing property. The live base-cell proof in
`backend/tests/integration/test_sandbox_floor_base_cell.py` starts the job
container and the enforcement sidecar on a live Docker engine and asserts each
property in both containers, with a plain-container negative control. Its
read-only-root proof checks the root mount is `ro` in `/proc/self/mountinfo`
(not only a uid-1001 write denial, which a root-owned 0755 `/` also produces on
a writable rootfs). Its mediated-egress probe targets a TCP listener on the
Docker host's default-route address: a control container on a separate
non-internal bridge reaches it through its default route, while the internal-only
floor network configures no default route and cannot route to that off-subnet
host address (the bridge gateway itself would not discriminate, because Docker
allows internal containers to reach it), so the blocked result is not ordinary
unreachability and a missing probe tool is reported as a probe error rather than
a blocked connection.

What ships today is this contract module, its start-time refusal and the live
base-cell proof. Per-run sandbox dispatch wiring is not built yet: a governed
run does not start its job container and enforcement sidecar through
`start_sandbox_floor`, validate the spec through `validate_sandbox_floor_spec`
or inspect the started containers through `inspect_sandbox_floor`, and no
governed-run dispatch calls the module. That wiring lands with EXEC-04
(FAR-3403).

Scope limit: the enforcement boundary claim is limited to these six listed
properties on the job container and the enforcement sidecar. It is not a claim
about host compromise or escape. This infra-only surface has no UI route.

## Known Gaps

- Shipped today: the out-of-process sandbox floor contract module, its start-time refusal of a violating spec and the live base-cell proof. Not yet shipped: per-run sandbox dispatch wiring; no governed-run dispatch starts the job container and enforcement sidecar through `start_sandbox_floor`, validates the spec through `validate_sandbox_floor_spec`, or inspects the started containers through `inspect_sandbox_floor`. The wiring lands with EXEC-04 (FAR-3403).

## Behaviors

- [x] The floor vocabulary is the closed six out-of-process sandbox properties
      (immutable_image, read_only_policy, non_root_execution,
      no_ambient_provider_credentials, mediated_egress, restricted_mounts) and
      the claim is explicitly scoped to those properties, not host compromise or
      escape
      <!-- behaviour: sandbox-floor-01 | tests: backend/tests/unit/core/test_sandbox_floor.py::test_vocabulary_is_the_closed_six_property_floor_and_scope_is_limited -->
- [x] Live base-cell runtime inspection asserts every floor property in the
      started job container and the started enforcement sidecar, reports every
      property met, and proves mediated egress by blocking a target listener
      that a non-internal control container reaches
      <!-- behaviour: sandbox-floor-02 | tests: backend/tests/integration/test_sandbox_floor_base_cell.py::test_live_base_cell_floor_properties_hold_for_job_container_and_sidecar, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_reports_every_property_met_for_both_containers, backend/tests/unit/core/test_sandbox_floor.py::test_parse_direct_egress_probe_output_distinguishes_blocked_allowed_and_probe_error -->
- [x] A missing floor property fails inspection and raises the named
      `sandbox.floor_violation` error naming that property: one negative case
      per property from mutated inspect snapshots and probe outputs, plus a live
      plain-container negative control that fails the live inspector and names
      the missing property
      <!-- behaviour: sandbox-floor-03 | tests: backend/tests/integration/test_sandbox_floor_base_cell.py::test_live_plain_container_fails_floor_inspection_with_named_property, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_immutable_image_for_each_mismatch, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_read_only_policy_for_each_mismatch, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_non_root_execution_for_config_and_probe_mismatches, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_no_ambient_credentials_for_env_and_probe_leaks, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_mediated_egress_for_network_and_probe_mismatches, backend/tests/unit/core/test_sandbox_floor.py::test_inspect_fails_restricted_mounts_for_extra_and_misconfigured_mounts -->
- [x] A floor-protected job container or enforcement sidecar spec that violates
      a property is refused before any container starts: non-digest image,
      writable root or policy bundle, root user execution, ambient provider
      credentials, non-internal network or network mismatch, host mounts beyond
      the single read-only policy bundle file, and tmpfs outside the fixed
      `/tmp` and `/home/user` workdirs
      <!-- behaviour: sandbox-floor-04 | tests: backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_immutable_image_violations, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_read_only_policy_violations, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_non_root_execution_violations, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_ambient_provider_credentials, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_a_non_internal_network, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_a_container_on_a_different_network, backend/tests/unit/core/test_sandbox_floor.py::test_validation_refuses_restricted_mounts_violations, backend/tests/unit/core/test_sandbox_floor.py::test_start_sandbox_floor_refuses_a_violating_spec_before_touching_docker, backend/tests/unit/core/test_sandbox_floor.py::test_start_sandbox_floor_refuses_unreadable_or_mismatched_bundle_file -->
- [x] The enforcement-sidecar spec and launcher start the digest-pinned,
      read-only, non-root sidecar alongside the job container on the single
      internal per-run network with the read-only baked control-plane policy
      bundle mounted and no ambient provider credentials, and cleanup removes
      the exact containers and network it started
      <!-- behaviour: sandbox-floor-05 | tests: backend/tests/unit/core/test_sandbox_floor.py::test_build_specs_produce_floor_compliant_create_configs, backend/tests/unit/core/test_sandbox_floor.py::test_start_sandbox_floor_starts_internal_network_job_and_sidecar, backend/tests/unit/core/test_sandbox_floor.py::test_start_sandbox_floor_cleans_up_created_job_when_sidecar_creation_fails, backend/tests/unit/core/test_sandbox_floor.py::test_start_sandbox_floor_cleans_up_both_containers_when_sidecar_start_fails, backend/tests/unit/core/test_sandbox_floor.py::test_stop_sandbox_floor_removes_exact_containers_and_network -->
- [ ] A governed run's job container and enforcement sidecar are started
      through `start_sandbox_floor`, validated through
      `validate_sandbox_floor_spec` and inspected through `inspect_sandbox_floor`
      so the six-property floor enforces a governed run; the per-run sandbox
      dispatch wiring lands with EXEC-04 (FAR-3403)
      <!-- behaviour: sandbox-floor-06 | tests: none -->

## QA History

- 2026-12-28: Added the out-of-process sandbox floor contract module, the job container and enforcement sidecar specs with start-time refusal, live inspection with per-property negative cases, and the live base-cell integration proof (job container + sidecar positive inspection and plain-container negative control), with unit tests covering every property and scope limit.
