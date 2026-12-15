---
id: feat-core-egress-broker
prd: 7.7
adr: []
code:
  - backend/src/farna/core/egress_broker.py
  - backend/src/farna/core/egress_metrics.py
  - backend/src/farna/core/pipeline_engine/node_sandbox_commands.py
  - backend/src/farna/core/pipeline_engine/node_runner.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/runtime_provider/docker.py
  - backend/src/farna/core/runtime_provider/k8s.py
unit-tests:
  - backend/tests/unit/core/test_egress_broker.py
  - backend/tests/unit/core/test_egress_metrics.py
  - backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py
  - backend/tests/integration/test_egress_broker_base_cell.py
bdd: []
depends-on: []
status: covered
---

# Egress Broker Tokens

The control-plane egress broker mints an opaque, short-lived, audience-bound
token for each run. The job container receives only that token; provider
credentials stay host-side on the broker and never enter the container
environment, mounted files or visible configuration. Token verification denies
reuse from another run, from the wrong audience and after expiry, recording
each denial in the broker ledger, the structured log and the denied-token
metric.

## Behaviors

- [x] The job container receives a per-run opaque short-lived audience-bound
      broker token and no provider credential in its environment, mounted files
      or visible configuration; provider credentials are retained host-side and
      a seeded provider key fails closed
      <!-- behaviour: egress-broker-01 | tests: backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py::test_build_sandbox_envs_issues_broker_token_instead_of_runner_bindings, backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py::test_build_sandbox_envs_rejects_provider_key_in_node_env_vars, backend/tests/integration/test_egress_broker_base_cell.py::test_live_base_cell_carries_broker_token_and_no_provider_credential, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_bundled_runner_node_rejects_seeded_provider_key_before_exec -->
- [x] Broker tokens are scoped to run and audience, expire, and cannot be
      replayed by another run or audience; each denial is recorded
      <!-- behaviour: egress-broker-02 | tests: backend/tests/unit/core/test_egress_broker.py::test_broker_token_replay_is_denied_and_recorded_for_run_audience_and_expiry -->
