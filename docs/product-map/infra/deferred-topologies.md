---
id: feat-deferred-topologies
prd: 7.10
adr: []
code:
  - backend/src/farna/topology_support.py
  - backend/src/farna/version_manifest/__init__.py
unit-tests:
  - backend/tests/unit/test_topology_support.py
  - backend/tests/architecture/test_high_availability_copy.py
bdd: []
depends-on: []
status: covered
---

# Deferred Topologies

Higher-availability and multi-host topologies are deferred design work with
named requirements and a trigger to specify them, not implied by the
single-host Beta shape. The Beta proven support shape is Linux amd64, Docker
Engine, Compose v2, one host, one runner.

The machine-readable register lives in `farna.topology_support`. No topology is
listed as supported today. No Beta or v1 surface or claim states high
availability: `backend/tests/architecture/test_high_availability_copy.py` scans
the documentation (`docs`), buyer-facing frontend copy, the full deployment tree
(`deploy`, including the Helm chart, Compose files and kind rehearsal
entrypoints) and the root Compose files, operational scripts (`scripts`), CI
configuration (`.github`, including workflows, scripts and the pipeline
heartbeat manifest) and the shipped Claude Code plugin (`plugins`), and allows
only explicitly deferred or negated wording. `farna.topology_support`
rejects a declared packaging shape that claims availability beyond the
single-host shape, and a later topology ships with its own support entry and
its own recorded proof cell reference that resolves to a passing proof cell
declared in the version manifest.

## Deferred higher-availability topology (`higher_availability`)

**Higher-availability topology** (`higher_availability`) is deferred design
work at the Later milestone.

Why deferred: The Beta support contract is the single-host shape: Linux amd64,
Docker Engine, Compose v2, one host, one runner. This topology changes the
failure model and is not implied by that shape.

Named requirements:

- `ha-failure-model`: A named failure model stating which component and node failures the topology covers and its recovery targets.
- `ha-topology-shape`: A named topology shape stating replica counts, node placement and which dependencies the customer operates.
- `ha-data-store-ownership`: How PostgreSQL and Redis stay durable and consistent, including standby promotion and split-brain prevention.
- `ha-traffic-and-readiness`: How traffic leaves an unhealthy node and how readiness gates a replacement node.
- `ha-upgrade-coexistence`: How an old and a new release coexist and roll back while a replacement runs.
- `ha-support-entry-and-proof`: Its own support entry and a passing proof cell for the named topology.

Trigger to specify: A named customer or operator records a deferred higher-availability
requirement as a tracker ticket. The requirement records the failure model
naming which component and node failures the topology must cover; a failover
test matrix that exercises each covered failure; the capacity and SLO targets
the topology must meet; a named owner is assigned before the topology is
specified.

Support entry: When specified, the topology ships with its own support entry in
the support contract and its own recorded proof; it is never implied by the
single-host Beta shape.

Proof: A ProofCellReference naming a proof cell declared in the version
manifest with status passed and recorded evidence; a failed, not_run, placeholder
or undeclared proof cell is rejected.

## Deferred multi-host topology (`multi_host`)

**Multi-host topology** (`multi_host`) is deferred design work at the Later
milestone.

Why deferred: The Beta support contract is the single-host shape: Linux amd64,
Docker Engine, Compose v2, one host, one runner. This topology adds host
boundaries and is not implied by that shape.

Named requirements:

- `mh-host-placement`: A named host and runner placement model for where runs execute.
- `mh-shared-services`: How the database, queue and artifact services are reached and trusted across hosts.
- `mh-identity-and-egress`: Per-host runner identity, credential scoping and mediated egress.
- `mh-workspace-ownership`: Workspace ownership and orphan reclamation when a workspace lives on another host.
- `mh-host-failure`: Failure handling and recovery when a host is lost.
- `mh-support-entry-and-proof`: Its own support entry and a passing proof cell for the named topology.

Trigger to specify: A named customer or operator records a deferred multi-host
requirement as a tracker ticket. The requirement records the host and runner
placement model; how shared services are reached across host boundaries; a
host-loss test matrix that exercises each covered host failure; the capacity
and SLO targets the topology must meet; a named owner is assigned before the
topology is specified.

Support entry: When specified, the topology ships with its own support entry in
the support contract and its own recorded proof; it is never implied by the
single-host Beta shape.

Proof: A ProofCellReference naming a proof cell declared in the version
manifest with status passed and recorded evidence; a failed, not_run, placeholder
or undeclared proof cell is rejected.

## Behaviors

- [x] Higher-availability and multi-host topologies are recorded as deferred
      design work at the Later milestone with named requirements, an independent
      observable trigger to specify them, and a support-entry and proof
      requirement
      <!-- behaviour: deferred-topologies-01 | tests: backend/tests/unit/test_topology_support.py::test_deferred_register_records_named_requirements_and_trigger, backend/tests/unit/test_topology_support.py::test_deferred_topology_lookup_returns_the_recorded_entry, backend/tests/unit/test_topology_support.py::test_validate_deferred_topology_rejects_an_incomplete_entry, backend/tests/architecture/test_high_availability_copy.py::test_deferred_register_document_matches_the_module -->
- [x] The copy and claim check rejects a Beta or v1 surface or claim that states
      high availability across docs, frontend copy, deploy, root Compose files,
      scripts, .github and the plugins tree while allowing explicit deferral
      wording
      <!-- behaviour: deferred-topologies-02 | tests: backend/tests/architecture/test_high_availability_copy.py::test_no_beta_or_v1_surface_states_high_availability, backend/tests/architecture/test_high_availability_copy.py::test_injected_claim_is_caught_in_every_scanned_surface, backend/tests/architecture/test_high_availability_copy.py::test_copy_surfaces_include_the_shipped_chart_scripts_and_workflows, backend/tests/architecture/test_high_availability_copy.py::test_claim_detector_flags_high_availability_claims -->
- [x] A supported topology entry requires its own support entry and a
      ProofCellReference to a declared passing proof cell with recorded
      evidence, rejecting failed, not_run, placeholder or undeclared proofs,
      and the declared packaging shape cannot state high availability
      <!-- behaviour: deferred-topologies-03 | tests: backend/tests/unit/test_topology_support.py::test_supported_topology_entry_requires_support_entry_and_a_passing_proof_cell, backend/tests/unit/test_topology_support.py::test_supported_topology_entry_rejects_a_proof_that_is_not_a_declared_passing_proof_cell, backend/tests/unit/test_topology_support.py::test_validate_declared_packaging_shape_rejects_a_claim, backend/tests/unit/test_topology_support.py::test_manifest_rejects_high_availability_packaging_shape -->
- [x] No topology is supported today; a topology specified later ships with its
      own support entry and proof rather than being implied by the Beta shape
      <!-- behaviour: deferred-topologies-04 | tests: backend/tests/unit/test_topology_support.py::test_no_topology_is_supported_today -->

## QA History

- 2026-12-26: Higher-availability and multi-host topologies were recorded as
  deferred design work with named requirements and a trigger; the claim
  detector and document/copy scan were added, and the declared packaging shape
  and supported topology entries are gated. Follow-up: the trigger is an
  independent observable condition, proof references must resolve to a declared
  passing proof cell, and the claim scan covers deploy (Helm, Compose and kind
  entrypoints), scripts, .github (workflows, scripts and the pipeline heartbeat
  manifest) and plugins in addition to docs and frontend copy.
- 2026-12-26: Closed the pre-PR QA findings: the claim scan now covers the
  docs, deploy, root Compose and .github and plugins surfaces, and the detector
  enforces a positive availability predicate before any deferral wording while
  flagging scale-to-replicas and horizontal-scaling-across-hosts claims and
  treating factual separate-machines wording as a non-claim.
