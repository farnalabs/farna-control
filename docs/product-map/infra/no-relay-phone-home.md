---
id: feat-no-relay-phone-home
prd: N/A
adr: []
code:
  - backend/src/farna/settings.py
  - backend/src/farna/core/product_analytics
  - backend/src/farna/core/update_check
  - backend/src/farna/otel_bridge
  - backend/src/farna/core/runtime_config/telemetry_bridge.py
unit-tests:
  - backend/tests/unit/packaging/test_no_relay_phone_home.py
  - backend/tests/integration/test_offline_single_org.py
bdd:
depends-on: []
status: covered
---

# No Relay or Phone-Home

Farna Control is self-hosted and single-organisation. A default install makes
no call to any Farnalabs-operated service: there is no relay and no telemetry
phone-home. The shipped telemetry/relay surfaces are opt-in and default off:
OTel export (`FARNA_CONTROL_TELEMETRY_ENABLED` false, OTLP endpoint empty), the
opt-in update check (enabled false, feed URL empty), and product analytics
(endpoint URL and instance secret empty, instance switch off without an
operator/licence setting, org consent level off). A single-organisation run
completes with every non-loopback destination refused.

## Behaviors

- [x] Configuration defaults keep external telemetry off: OTel export is
      disabled with no collector endpoint, product analytics has no endpoint,
      secret, instance switch or org consent, the update check is disabled with
      no feed URL (no stored admin config and every telemetry/update-check env
      knob absent)
      (`backend/src/farna/settings.py`,
      `backend/src/farna/core/product_analytics/constants.py`,
      `backend/src/farna/core/runtime_config/telemetry_bridge.py`,
      `backend/src/farna/core/update_check/models.py`)
      <!-- behaviour: no-relay-phone-home-01 | tests: backend/tests/unit/packaging/test_no_relay_phone_home.py::test_default_configuration_keeps_external_telemetry_off, backend/tests/unit/packaging/test_no_relay_phone_home.py::test_default_instance_analytics_switch_and_egress_are_off -->
- [x] A default run makes no relay or telemetry call: OTel setup registers no
      exporter, the update check constructs no HTTP client, and the product
      analytics dump stops at the OFF instance switch before collecting or
      sending; a socket-level observer records and blocks every DNS/connect
      attempt and a negative control proves the observer catches a real outbound
      attempt (`backend/src/farna/otel_bridge/export.py`,
      `backend/src/farna/core/update_check/service.py`,
      `backend/src/farna/core/product_analytics/metrics_dump.py`)
      <!-- behaviour: no-relay-phone-home-02 | tests: backend/tests/unit/packaging/test_no_relay_phone_home.py::test_default_run_makes_no_outbound_relay_or_telemetry_call, backend/tests/unit/packaging/test_no_relay_phone_home.py::test_network_observer_blocks_an_outbound_attempt -->
- [x] A single-organisation run completes offline from Farnalabs services: a
      one-organisation pipeline run through the real executor against Postgres
      completes with every non-loopback DNS resolution and socket connection
      refused, and records zero external attempts
      (`backend/tests/integration/test_offline_single_org.py`)
      <!-- behaviour: no-relay-phone-home-03 | tests: backend/tests/integration/test_offline_single_org.py::test_single_organisation_run_completes_offline_from_farnalabs_services -->

## QA History

- 2026-12-19: Added packaging network-egress proof and single-organisation
  offline integration run.
