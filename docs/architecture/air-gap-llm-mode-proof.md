# Air-gap LLM-mode `sandbox_agent` proof

Owner: Backend (Barry). Status: implemented as an opt-in acceptance rig (`backend/tests/docker/test_air_gap_llm_mode.py`); see section 10. Tracking: FAR-2846 (follow-on to the FAR-1770 deny-all-egress acceptance rig).

This document records how to prove that a real large-language-model turn on the
Bundled Runner `sandbox_agent` path (`opencode run` against a model endpoint) can
be executed with zero external egress. The design was implemented in FAR-2846 as
the opt-in acceptance rig `backend/tests/docker/test_air_gap_llm_mode.py`;
section 10 records what shipped and the deviations from the original plan. Where
it describes current behaviour it cites the file and line in this repository;
where it depends on the external `opencode` CLI it says so explicitly and
requires the acceptance run to prove the dependency rather than assume it.

## 1. Goal, and why script mode is not enough

The merged acceptance rig at `backend/tests/docker/test_air_gap_acceptance.py`
proves a live `sandbox_agent` node running in Docker `NetworkMode=none`, but it
runs with `sandbox_mode="script"` and states the model-endpoint gap itself, in
its module docstring: "This rig uses `sandbox_mode="script"`. A full LLM-mode
turn on this path would need an OpenAI-compatible model endpoint reachable from
inside the workspace" (`backend/tests/docker/test_air_gap_acceptance.py:32-40`).
The live node test sets `"mode": "script"` and `"script_command": "node
/home/user/main.js"` (`backend/tests/docker/test_air_gap_acceptance.py:437-444`),
and its assertions are all about the script's own output (`:454-467`).

A script turn and a model turn exercise different parts of the system:

- A **script** turn exercises: provision the workspace, write context files,
  write `input.json`, exec the verbatim command, read `output.json`, tear down.
  It proves the dispatch and control plane and the network boundary. It does
  **not** prove that the OpenCode CLI can resolve a provider configuration,
  construct an OpenAI-compatible HTTP request, send it, consume a streamed
  response, and turn that response into output.
- A **model** turn additionally proves: the CLI reads a provider/model config,
  the request wire shape is acceptable to a server, the response (including SSE
  streaming) is parsed, and the engine reads the model-derived result back
  through the same `output.json` contract.

A model turn still does **not** prove inference quality. A deterministic stub
server returns a canned completion; the proof is about transport, config and
control-plane behaviour, not about model answers (see section 8).

## 2. Constraint: what `network_policy: none` actually gives the workspace

The egress policy is resolved from the bound environment profile and maps to a
Docker container network mode:

- `resolve_egress` combines the node `egress_policy` and the profile
  `network_policy`, and the result is written into the `WorkspaceSpec` as
  `egress_policy` (`backend/src/farna/core/bundled_runner/runner_dispatch.py:553-563`,
  `:604-617`).
- `DockerRuntimeProvider._resolve_network_mode` returns `"none"` when the spec
  egress policy is `"none"`, and that value becomes `HostConfig.NetworkMode`
  (`backend/src/farna/core/runtime_provider/docker.py:301-319`, `:345`).
- The rig re-asserts the outcome: `HostConfig.NetworkMode == "none"`, no default
  route in `/proc/net/route`, a loopback TCP round-trip succeeds, and a public
  TCP connect to `1.1.1.1:443` fails
  (`backend/tests/docker/test_air_gap_acceptance.py:302-318`).

What the workspace therefore has:

- **Loopback only.** `127.0.0.1` is reachable inside the container; there is no
  default route, so no external address is reachable. The model registry and any
  hosted model gateway are outside the perimeter.
- **A writable home under tmpfs.** The container runs with a read-only rootfs
  and tmpfs mounts at `/home/user` and `/tmp`
  (`backend/src/farna/core/runtime_provider/docker.py:43-45`, `:332-360`). Files
  written to `/home/user` persist for the container's lifetime, which is
  ephemeral by contract (`backend/src/farna/core/bundled_runner/runner_dispatch.py:283-289`).
- **Exec sessions into the running container.** Commands run through
  `container.exec` (`backend/src/farna/core/runtime_provider/docker.py:472-509`,
  `:617`) into a long-lived keep-alive container (the runner image's
  `CMD ["sleep", "infinity"]`, `deploy/docker/runner-opencode.Dockerfile:110-111`).
- **No bind mounts.** `_build_container_config` builds `HostConfig` with
  `AutoRemove`, `Memory`, `NanoCpus`, `ReadonlyRootfs`, `Tmpfs`, `CapDrop`,
  `SecurityOpt` and `NetworkMode` only (`backend/src/farna/core/runtime_provider/docker.py:332-360`).
  There is no `Binds` or `Mounts` entry, so there is no host file or socket
  mount to exploit.
- **Hardening.** Rootfs read-only, capabilities dropped, `no-new-privileges`,
  non-root `1001:1001` (`backend/src/farna/core/runtime_provider/docker.py:332-360`).

Two consequences follow for any candidate:

1. The only reachable network peer is a process inside the same container on
   `127.0.0.1`.
2. A "sidecar" cannot be attached by the current provider: the provider chooses
   either the workspace bridge or `"none"` (`backend/src/farna/core/runtime_provider/docker.py:301-319`),
   and nothing sets a shared network namespace.

## 3. Candidate topologies and recommendation

### Candidate A: in-container OpenAI-compatible stub on `127.0.0.1` (recommended)

A small HTTP server, written into the workspace at run time, listens on
`127.0.0.1:<port>` and implements the OpenAI chat-completions contract. The
OpenCode CLI is configured (through its own config file, injected at test time)
to send its model requests to `http://127.0.0.1:<port>/v1`.

- Fits the loopback-only constraint exactly.
- Requires no change to `network_policy`, the runner image, the provider, or
  `node_runner.py`.
- Is injected entirely at test time through existing seams (`context_files` and
  `env_vars`, see section 4.3), so it cannot ship.
- Proves the request wire shape and the streaming-response consumption, because
  the stub both serves the response and records the request.

### Candidate B: host-side model proxy through a mounted Unix socket or other loopback-only transfer

This is **not supported by the current code** and is not recommended:

- The provider has no bind-mount mechanism: `HostConfig` carries no `Binds` or
  `Mounts` (`backend/src/farna/core/runtime_provider/docker.py:332-360`), so a
  host socket cannot be mounted without a provider change.
- A container in `NetworkMode=none` has no interface to a host loopback either;
  host `127.0.0.1` is not the container's `127.0.0.1`.
- The OpenCode CLI is an external program that issues HTTP requests to a base
  URL. Whether it can target a Unix domain socket at all is not established by
  anything in this repository (`docs/provider-contract-probe.md:347` records
  `opencode` as a "Local CLI agent; no HTTP contract" and skips it).

Making this candidate work would require (a) a provider change to add a bind
mount, and (b) proof that the pinned OpenCode CLI can speak to a Unix socket,
which is unproven. It buys nothing over candidate A.

### Candidate C: a real in-perimeter model server (vLLM/Ollama) inside the workspace or a same-namespace sidecar

Not recommended for this proof:

- **Same-namespace sidecar** is not reachable through the provider. Nothing
  creates a shared namespace; the provider selects `"none"` or the workspace
  bridge (`backend/src/farna/core/runtime_provider/docker.py:301-319`).
- **Inside the workspace** would need a custom image that bundles a model server.
  The runner image ships git, common CLIs and the pinned OpenCode CLI, not a
  model runtime (`deploy/docker/runner-opencode.Dockerfile:53-111`), and the
  default run directory container is 1 vCPU / 1 GiB (`backend/src/farna/core/runtime_provider/docker.py:337`,
  `backend/src/farna/core/bundled_runner/runner_dispatch.py:611`), which is not
  sized to run inference.

A real in-perimeter model is a **separate acceptance** (section 8), and it tests
inference, not transport.

### Recommendation

Use **candidate A**. It is the only topology that the current code supports
without a provider or image change, and it isolates the exact questions this
proof must answer: can the CLI be pointed at a loopback endpoint, does it build
an acceptable request, does it consume a streamed response, and does the result
survive the `output.json` contract, all with no external egress.

## 4. Recommended topology: the exact contract and wiring

### 4.1 The stub contract

The stub is a Node HTTP server (Node is present in the runner image, and the
existing script-mode proof already runs `node`
(`backend/tests/docker/test_air_gap_acceptance.py:441`,
`deploy/docker/runner-opencode.Dockerfile:82-93`)). It implements a minimal
OpenAI-compatible surface:

- `GET /v1/models` returns `{"object":"list","data":[{"id":"<model>","object":"model"}]}`.
  This is both the readiness probe and, if the CLI lists models, the discovery
  answer.
- `POST /v1/chat/completions` accepts a JSON body and echoes a canned assistant
  message. The required request fields are `model` and `messages`; `stream` may
  be `true` or `false`, and both must be supported (the CLI typically streams).
  - If `stream` is `true`: respond `Content-Type: text/event-stream` with one or
    more `data: {...chat.completion.chunk...}` frames whose
    `choices[0].delta.content` is the run nonce, then a frame with
    `choices[0].finish_reason` set, then a literal `data: [DONE]`.
  - If `stream` is `false`: respond a single JSON
    `chat.completion` object whose `choices[0].message.content` is the run nonce.
- **Request capture.** Append one JSONL line per request to
  `/home/user/stub-requests.jsonl` with `{method, path, model, stream,
  auth_present, prompt_marker_present, nonce}`, where `prompt_marker_present`
  records whether the request body's `messages` contain the run's prompt marker
  (section 4.1.1) and `nonce` records the nonce the stub returned for that
  request. This is what makes "the stub actually served the request and read the
  prompt" an observation rather than an inference.
- **Auth.** Accept any `Authorization` header (or none) and never log its value,
  only whether a header was present.
- **No egress.** The stub binds `127.0.0.1` only.

The "nonce" is a per-run random token generated by the test and placed **only**
in the stub's response body. It is never placed in the prompt. The test also
generates a separate prompt-only marker, places it in the rendered prompt, and
requires the capture file to show that the request's `messages` contained that
marker. The test then requires the CLI's output to contain the nonce and the
capture file to contain a matching request. The nonce alone is not the guard:
the stub process can read the injected nonce and write `output.json` itself.
Request capture plus the prompt marker are the real guards that the CLI sent and
the stub read the intended prompt. A stale stub from an earlier run cannot
satisfy the per-run marker and nonce checks.

#### 4.1.1 Prompt-marker delivery check

Criterion 1 alone cannot prove the prompt was delivered: the stub returns the
nonce regardless of the request body, so an empty or unread prompt still yields
the nonce. So the test also generates a per-run prompt marker, injects it into
the rendered prompt (via `agent_prompt`), and the stub records whether the
request's `messages` contained it. The test asserts that marker in the captured
request messages, distinct from the nonce. The prompt marker is not placed in the
stub response.

### 4.2 How the stub starts and how readiness is proven

All of this runs inside the single `bash -c` command that the node executes
(`backend/src/farna/core/pipeline_engine/node_runner.py:12772-12781`). The
command is:

1. Start the stub in the background, with its stdout and stderr redirected to
   `/home/user/stub.log` so it cannot masquerade as the agent's own output. Note
   that the whole command is wrapped in a subshell redirected to
   `/home/user/agent.log` (`backend/src/farna/core/pipeline_engine/node_runner.py:741-755`),
   so an unredirected background process would write into the agent log and
   pollute the liveness signal the watchdog reads.
2. Poll readiness with `curl` (installed,
   `deploy/docker/runner-opencode.Dockerfile:59-72`) against
   `http://127.0.0.1:<port>/v1/models` in a bounded loop. If it never returns
   200 within the bound, exit with a distinct non-zero code so the failure is
   diagnosed as "stub not ready", not as an opencode failure.
3. Run `opencode run --model <provider>/<model> --auto --format json < /home/user/prompt.md`
   (llm mode writes the rendered prompt to `/home/user/prompt.md`,
   `backend/src/farna/core/pipeline_engine/node_runner.py:11714-11756`). This adds
   the flags the established sandbox command already uses,
   `opencode run --auto --format json < /home/user/prompt.md`
   (`backend/tests/unit/test_e2b_idempotency.py:29`,
   `backend/tests/unit/core/test_node_runner_residual.py:48`). `--auto` avoids a
   non-TTY permission stall that would be misdiagnosed as a hung CLI; `--format
   json` is the stdout shape the nonce assertion parses. Disable errexit around
   this call (`set +e`) so a non-zero CLI exit does not abort the script before
   cleanup and the output write run.
4. Capture the CLI exit code and its stdout.
5. Write `/home/user/output.json` from the **captured CLI output** plus a summary
   of `/home/user/stub-requests.jsonl`. Writing `output.json` from the captured
   output (not from a synthesised value) keeps the pass criteria dependant on the
   CLI having actually produced model-derived text.
6. Stop the stub (kill by the PID captured at step 1), then exit with the
   captured CLI exit code. `output.json` is written and the stub is killed before
   the exit, so both happen even when the CLI exits non-zero.

`agent_commands` is a list joined with `" && "` (`backend/src/farna/core/pipeline_engine/sandbox_mode.py:351-353`),
so the fixture supplies a single-element list whose element is this bash script;
it runs as one shell, which is required for `$!` to survive to the kill step.

### 4.3 How OpenCode is configured to use the stub

The node's config is the injection point. In llm mode `_build_sandbox_node_config`
reads `context_files`, `agent_commands` and `agent_prompt` only
(`backend/src/farna/core/pipeline_engine/node_runner.py:15557-15714`;
`context_files` at `:15624`); it does not read `env_vars`. `env_vars` is read by
`_sandbox_build_env_vars_extra` (`backend/src/farna/core/pipeline_engine/node_runner.py:11804-11832`,
`node_def.get("env_vars")` via `resolve_env_var_refs`) and composed into the
sandbox environment by `_build_sandbox_envs`
(`backend/src/farna/core/pipeline_engine/node_runner.py:10231-10272`).
`_sandbox_upload_context_files` writes every `context_files` entry into the
sandbox, and the write primitive creates parent directories
(`backend/src/farna/core/pipeline_engine/node_runner.py:11592-11617`,
`backend/src/farna/core/runtime_provider/__init__.py:689-712`).

So the test injects:

- **The stub script**, for example `/home/user/stub/server.js`, via `context_files`.
- **The OpenCode config**, at OpenCode's own config path under the tmpfs home
  (for example `/home/user/.config/opencode/opencode.json`), via `context_files`.
  The config declares a provider whose base URL is
  `http://127.0.0.1:<port>/v1` and which declares the model id used on the
  `--model` flag, so the CLI does not need the hosted model registry.
- **Environment**, via `env_vars` if the pinned CLI requires a key or a config
  path environment variable. llm mode no longer injects
  `FARNA_CONTROL_OPENCODE_API_KEY`: `_build_sandbox_envs`
  (`backend/src/farna/core/pipeline_engine/node_sandbox_commands.py`) mints a
  per-run, short-lived, audience-bound egress broker token
  (`FARNA_CONTROL_EGRESS_BROKER_TOKEN` / `..._AUDIENCE`), exposes the broker
  URL and writes `OPENCODE_CONFIG_CONTENT` pointing OpenCode's provider at the
  control-plane broker proxy with the opaque token; the host-side provider
  credential is injected by the broker and never enters the container. The
  stub's configured api key can therefore still be a dummy value.

**The model-backend and base_url path, stated precisely.** Farna Control's Model
Backend `base_url` is a property of the **in-process** HTTP provider
(`backend/src/farna/model_backends/opencode/__init__.py:29`), which is used by
agent nodes that call a model from the backend process. It does **not**
configure the OpenCode CLI inside a `sandbox_agent` workspace. The runner
binding surface resolves only `api_key`
(`backend/src/farna/db/runner_binding_constraints.py:66-81`); that credential
is retained host-side on the egress broker behind the per-run token and is not
injected into the sandbox. There is no `base_url` injection into the sandbox
beyond the broker proxy endpoint in `OPENCODE_CONFIG_CONTENT`.

Therefore the sandbox CLI's endpoint is set **only** by the OpenCode config the
test injects. If the pinned OpenCode CLI (`1.18.29`,
`deploy/docker/runner-opencode.Dockerfile:44`) cannot be pointed at a custom
base URL through that config, the change needed is **not** in `node_runner.py`:
it is either (a) the acceptance fixture shipping a config in whatever form that
CLI version requires (still `context_files`, still test-only), or (b) the runner
image baking a config template, which is an image change that must be argued on
its own terms and should be avoided. The acceptance run is what settles this:
the stub request capture proves whether the config took effect.

## 5. Test steps and pass criteria

The test reuses the shape of the existing live script-mode test: build a
`RunnerDispatchRoute` around a real `DockerRuntimeProvider`, a
`WorkspaceSpec`/profile with `network_policy="none"`, then call
`run_bundled_runner_node`
(`backend/tests/docker/test_air_gap_acceptance.py:416-474`). The node is llm
mode with a single-script `agent_commands`, `agent_prompt`, plus the
`context_files` and `env_vars` from section 4.3.

Pass criteria (every one must be asserted from an observation):

1. **The stub served the request and read the prompt.** `/home/user/stub-requests.jsonl`
   contains at least one `POST /v1/chat/completions` whose `model` matches the
   flag, whose `nonce` matches the run nonce, and whose `prompt_marker_present` is
   true (the request's `messages` contained the prompt marker of section 4.1.1).
   This is the proof that the CLI actually spoke to the stub and transmitted the
   rendered prompt, not merely that a process exited zero.
2. **The CLI consumed the model response.** The captured CLI output (parsed from
   the `--format json` stream) contains the run nonce, and `/home/user/output.json`
   records that same nonce as derived from the CLI output. A stub that was never
   called cannot put the nonce in the CLI's output; because the nonce is also
   readable by the stub's own shell, criterion 1 (request capture plus prompt
   marker) is the real proof that the stub was called.
3. **The engine accepted the result.** `result["telemetry"]["status"] ==
   "completed"` and `result["telemetry"]["exit_code"] == 0`. In llm mode the node
   status is `"completed"` when the exit code is zero
   (`backend/src/farna/core/bundled_runner/runner_dispatch.py:1472-1525`), and
   `output.json` must be a parseable dict (llm mode reads and validates it,
   `backend/src/farna/core/bundled_runner/runner_dispatch.py:1400-1442`).
4. **No external egress.** Prove it from observations inside the same workspace
   and run. The in-script command writes the workspace's own `/proc/net/route`, a
   loopback round-trip and a public TCP connect into `output.json`; assert from
   that output that there is no default route, loopback succeeds and the public
   connect fails (the shape the script-mode test already asserts at
   `backend/tests/docker/test_air_gap_acceptance.py:460-467`). To also assert
   `HostConfig.NetworkMode == "none"`, name the seam explicitly: the test uses a
   `DockerRuntimeProvider` subclass that records the workspace `provider_ref`
   when it creates the container, so `_show_container` can assert `NetworkMode`
   before teardown. `_assert_deny_all_isolation`
   (`backend/tests/docker/test_air_gap_acceptance.py:302-318`) cannot be reused
   unchanged: it requires a `provider_ref` for a workspace the test created
   itself, whereas `run_bundled_runner_node` owns and destroys this workspace. The
   model answer appearing while no external address is reachable is what makes
   "it came over loopback" a conclusion rather than an assumption.
5. **Teardown.** The workspace container is gone after destroy (the existing
   assertions at `backend/tests/docker/test_air_gap_acceptance.py:289-299`,
   `:468-474`).

The stub request capture and prompt marker in criterion 1, together with the
nonce in criteria 1-2, close the false-pass traps where a process exits zero but
the model path was never exercised or the prompt was not delivered.

## 6. Failure modes and diagnostics

- **Stub not ready.** Readiness poll exhausts its bound. The command exits with a
  distinct code; `/home/user/stub.log` carries the bind error or crash. Do not
  treat a readiness timeout as a model failure.
- **OpenCode config rejected.** The CLI exits non-zero before any request; the
  stub request file is empty or absent. Read back the injected config file from
  the workspace to prove it landed, and inspect `/home/user/agent.log` (the
  command's stdout/stderr, `backend/src/farna/core/pipeline_engine/node_runner.py:741-755`)
  for the CLI's config parse error.
- **Model id not in the registry.** The CLI rejects the `--model` value without
  sending a request. The config must declare the model id explicitly under the
  provider so no hosted registry lookup is needed; if it still refuses, the
  failure is a config-shape problem, not a transport problem.
- **Streaming unsupported.** The CLI sends `stream: true` and receives a
  non-SSE body; it hangs or errors. Support both streamed and non-streamed
  responses in the stub, and assert the `stream` value seen in the capture.
- **Runtime provider-SDK fetch.** If the CLI lazy-installs a provider SDK at run
  time, it fails under deny-all because there is no egress. Prefer a provider
  path that the image already bundles; if a fetch is required, the proof must
  fail loudly rather than silently use a bundled fallback. This is a top risk
  (section 9).
- **Timeout.** The node's `timeout_seconds` bounds the whole run; a hung CLI is
  killed by the runtime and surfaces as a timeout, not a completion
  (`backend/src/farna/core/bundled_runner/runner_dispatch.py:1271-1311`,
  `:1472-1525`). Keep the readiness bound and the stub well under the node
  timeout.
- **False-pass traps.** (a) Asserting only `exit_code == 0` - closed by the
  nonce and request capture. (b) A pre-baked config or stub in the image -
  closed by reading the injected files back and asserting the image contains no
  stub (section 7). (c) A model id that resolves to a real provider - closed by
  using a provider id that exists only in the injected config. (d) A stale
  process from a previous run answering - closed by the per-run nonce and a
  per-run port.

## 7. Security boundary

- The stub is **test-only**. It is written into the workspace at run time through
  `context_files` (`backend/src/farna/core/pipeline_engine/node_runner.py:11592-11617`)
  by a test that constructs the node definition directly, as the existing rig
  does (`backend/tests/docker/test_air_gap_acceptance.py:437-445`). Nothing
  persists it.
- It must **not** ship in the production image. The runner Dockerfile installs
  only the OS packages, Node, and the pinned OpenCode CLI
  (`deploy/docker/runner-opencode.Dockerfile:53-111`); the acceptance test should
  assert the image contains no stub file, so an accidental bake is caught.
  The post-release verifier (`scripts/verify_air_gap_runner_release.py`) enforces
  this: it runs the LLM-mode rig alongside the script-mode rig in one pytest
  invocation and a bounded `docker run --network none --entrypoint /bin/sh` probe
  that fails if any injected path (`/home/user/stub/server.js`,
  `/home/user/.config/opencode/opencode.json`, `/home/user/observe.js`) exists in
  the image (see `docs/release-process.md`, "Post-release air-gap runner
  verification").
- It must **not weaken `network_policy: none`**. The stub binds `127.0.0.1`
  inside the already-isolated container and changes nothing about the network
  mode. The test keeps the deny-all assertions in the same run (section 2,
  section 5 criterion 4), so a change that silently relaxed the policy would
  also fail those assertions.
- The stub must never log credential values; capture only whether an auth header
  was present.

**How it is injected at test time.** Through the two existing seams: `context_files`
for the stub script and the OpenCode config, and `env_vars` for any config path
or dummy key the CLI needs. `context_files` is read by `_build_sandbox_node_config`
(`backend/src/farna/core/pipeline_engine/node_runner.py:15557-15714`); `env_vars`
is read by `_sandbox_build_env_vars_extra`
(`backend/src/farna/core/pipeline_engine/node_runner.py:11804-11832`) and composed
into the environment by `_build_sandbox_envs`
(`backend/src/farna/core/pipeline_engine/node_runner.py:10231-10272`). Both are
written by the provisioning step. No production code path is touched.

## 8. Non-goals and follow-ups

Non-goals for this proof:

- **Inference quality.** The stub returns a canned response. Model correctness is
  not in scope.
- **Real provider authentication and the hosted gateway.** No hosted credential
  is exercised; the existing gateway path is a different surface.
- **Real model-registry resolution.** The model id is declared in the injected
  config so the hosted registry is not consulted.
- **Performance.**

Follow-ups (separate tickets):

- A **real in-perimeter model** acceptance: a model server (vLLM/Ollama) either
  running inside a purpose-built workspace image or reached through a future
  shared-namespace sidecar. That proves inference inside the perimeter, which
  this proof deliberately does not.
- **Provider support for a host-side socket or shared namespace**, if a future
  requirement needs it. Today the provider has neither (section 3, candidate B).
- **Production offline model integration**, if the product is to support a
  customer-supplied in-perimeter model server as a shipped feature.

## 9. Open questions and risks

1. **Does the pinned OpenCode CLI support a custom base URL through its config at
   version `1.18.29`?** This repository does not encode OpenCode's config
   schema, and `docs/provider-contract-probe.md:347` explicitly treats `opencode`
   as a CLI with no HTTP contract. The acceptance run must prove the config took
   effect (the stub request capture is the proof). If it does not, the fallback
   is a different injected config shape, or the real-model follow-up.
2. **Does the CLI fetch a provider SDK at run time?** Under deny-all that fetch
   cannot succeed. Prefer a provider path the image bundles; if the proof needs a
   fetch, it must fail rather than pass on a fallback. This is the highest-risk
   unknown and should be answered by a bounded first run before the full rig is
   written.
3. **Does the CLI require a model-registry lookup?** The design declares the
   model id in config to avoid it; the run must confirm no registry call is made
   (which would fail under deny-all and be visible as a request-less failure).
4. **Streaming vs non-streaming.** The design supports both, but the run must
   record which the CLI used, so a future CLI change does not silently break the
   proof.
5. **Published image entrypoint.** The current published digest still carries an
   `ENTRYPOINT`/`Cmd` conflict, so the existing rig uses a neutralised provider
   subclass to reach a running container
   (`backend/tests/docker/test_air_gap_acceptance.py:156-190`). The LLM-mode rig
   should follow the same pattern until a digest with the split entrypoint
   (`deploy/docker/runner-opencode.Dockerfile:110-111`) is published, then drop
   the neutralisation. This is an image-release dependency, not a design choice.
6. **Index entry.** This document is the design of record for the LLM-mode proof,
   which has landed (section 10). Linking it from the air-gap verification
   checklist (`docs/security/bundled-runner-operator-guide.md:296-327`) remains a
   follow-up. That edit is out of scope for this change and is listed here so it
   is not forgotten.

## 10. Implementation status (FAR-2846)

The proof ships as an opt-in acceptance module,
`backend/tests/docker/test_air_gap_llm_mode.py`, added alongside the existing
script-mode rig. It is gated by the same `FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1`
flag and the same digest-pinned `FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE`; with the
flag set, a missing engine or image is a failure, never a skip. It reuses the
existing image-preparation helpers, the entrypoint-neutralised provider and the
container lookup/cleanup helpers from `test_air_gap_acceptance.py`.

### 10.1 The OpenCode config shape that works (opencode 1.18.29)

The pinned CLI resolves a provider declared in `~/.config/opencode/opencode.json`
(a `context_files` entry written at run time). The shape below points it at the
loopback stub **without any npm/registry fetch** under deny-all:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "airgap": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Air-gap Stub",
      "options": {
        "baseURL": "http://127.0.0.1:18080/v1",
        "apiKey": "air-gap-dummy-key"
      },
      "models": { "airgap-stub-model": { "name": "airgap-stub-model" } }
    }
  },
  "model": "airgap/airgap-stub-model"
}
```

Two findings settle open question 1 and risk 2:

- **The built-in `openai` provider is not usable for this proof.** With
  `provider.openai.options.baseURL` overridden it resolves, but it issues the
  **Responses API** (`POST /v1/responses`), not `/v1/chat/completions`, so it
  cannot be proven against the chat-completions contract this design specifies.
- **The `@ai-sdk/openai-compatible` SDK resolves locally under deny-all**
  (bundled in the compiled CLI), so declaring it as a custom provider's `npm`
  package performs **no install** and no registry fetch. The only network
  attempt the CLI makes is its `https://models.opencode.ai/api.json` fetch,
  which fails under deny-all and is logged as a non-fatal
  `Failed to fetch models.dev` error; the session proceeds and the model turn
  completes. No model-registry lookup is required because the model id is
  declared under the provider.

The CLI sends `stream: true` to `/v1/chat/completions`, so the SSE path is the
one exercised; the stub also implements the non-streamed JSON path.

### 10.2 What the rig proves, and the evidence shape

The node is `sandbox_agent` in `llm` mode with a single `agent_commands` bash
script. The script starts the stub (`/home/user/stub/server.js`), waits for
`GET /v1/models` in a bounded `curl` loop, runs
`opencode run --model airgap/airgap-stub-model --auto --format json`, captures
the CLI exit code and output, runs `/home/user/observe.js` (a third
`context_files` entry) to write `/home/user/output.json`, then kills the stub by
PID and exits with the CLI exit code. The per-run **nonce** is passed to the stub
as an env var and appears only in the stub's response; the per-run **prompt
marker** is rendered into `agent_prompt` and appears only in the prompt.

An observed run (local image built from this repo's fixed
`deploy/docker/runner-opencode.Dockerfile`, digest
`sha256:8ceb8ad132ee2805ddec59d0c1ad9156d441ae898ad3e9fdd43b641e439fa24f`)
produced:

- `telemetry.status == "completed"`, `telemetry.exit_code == 0`;
- a stub request log with `POST /v1/chat/completions`, `model:
  "airgap-stub-model"`, `stream: true`, `prompt_marker_present: true`, and the
  run nonce on both the title-generation and build calls;
- `cli_output_has_nonce: true` (the CLI output carried the nonce the stub
  returned);
- `/proc/net/route` with no default route, `loopback: "ok"`, and
  `public_tcp: "error:ENETUNREACH"` from inside the same workspace;
- the provider recorded `NetworkMode=none` at container build, and the
  workspace container was gone after teardown.

The test fails if the stub is never called even when the CLI exits zero: the
assertions require a matching request (model + nonce + prompt marker present)
and the nonce in the captured CLI output, not merely `exit_code == 0`.

### 10.3 Deviations and follow-ups

- The design's section 7 image-content assertion (the runner image contains no
  stub) is **not** part of this rig; it is a cheap follow-up (a `docker run`
  with `test ! -e /home/user/stub`) rather than part of the five pass criteria
  here.
- The rig uses a fixed loopback port because the config is a static
  `context_files` entry; each run is a fresh container so the port cannot
  collide, and the per-run nonce and prompt marker close the stale-process trap
  the per-run port was meant to close.
- The module is wired into the runner-ci docker harness
  (`.github/workflows/runner-ci-harness.yml`), which runs every
  `tests/docker/test_*.py` module under `-m docker`. It still skips at
  collection unless `FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1`, so wiring it into CI
  costs nothing on a normal run.
- Linking this document from the operator guide (section 9 item 6) remains a
  follow-up; that edit is outside this change's scope.
