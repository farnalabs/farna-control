"""FAR-1770 / FAR-2846: LLM-mode ``sandbox_agent`` air-gap proof (opt-in).

Run with::

    FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1 \
    FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE='farna-runner-opencode@sha256:<local-digest>' \
    uv run --no-sync pytest tests/docker/test_air_gap_llm_mode.py -m docker -q --tb=short --timeout=900 -W error::pytest.PytestUnraisableExceptionWarning --disable-warnings

from ``backend/``.

The module is opt-in: without ``FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1`` it skips at
collection. With the flag set, a missing Docker engine or a missing
``FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE`` is a FAILURE, never a skip - the same
contract as ``test_air_gap_acceptance.py``. The image reference must be
digest-pinned; a locally built image resolves as ``<repo>@sha256:<digest>``.

What this proves (design: ``docs/architecture/air-gap-llm-mode-proof.md``)
--------------------------------------------------------------------------
The merged acceptance rig proves a live ``sandbox_agent`` in ``script`` mode
under ``NetworkMode=none``. This module proves the harder half: a real
**LLM-mode** turn on the same Bundled Runner path with deny-all egress. The
model endpoint is an in-container OpenAI-compatible stub bound to
``127.0.0.1`` (the only reachable peer under ``network_policy: none``), and the
pinned OpenCode CLI is pointed at it through an injected OpenCode config. Both
the stub and the config are written into the workspace at run time through
``context_files``; nothing ships in the image and no production code is
touched.

Every pass criterion is an observation, not an inference:

1. the stub request log contains a ``POST /v1/chat/completions`` carrying the
   model id, the run nonce and the run's prompt marker;
2. the CLI output contains the nonce, and ``output.json`` records that fact;
3. the engine accepted the result (``status == "completed"``, ``exit_code == 0``);
4. from inside the same workspace there is no default route, loopback works,
   and a public TCP connect fails;
5. the workspace container is gone after teardown.

A stub that is never called cannot satisfy (1) or (2), so the test fails even
if the CLI exits zero. The per-run nonce and prompt marker (distinct values,
nonce only in the stub's response and marker only in the prompt) close the
stale-process and empty-prompt false passes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import aiodocker
import pytest

from farna.core.bundled_runner.runner_dispatch import RunnerDispatchRoute, run_bundled_runner_node
from farna.core.pipeline_engine.node_runner import _build_sandbox_node_config

pytestmark = [pytest.mark.docker]

_AIRGAP_FLAG = "FARNA_CONTROL_AIR_GAP_ACCEPTANCE"
_IMAGE_ENV = "FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE"
_PUBLISHED_IMAGE_EXAMPLE = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:7c6fc4dea44fed37a1e7194a364ae2e513929e67b61384c76f26f441d486e147"

if os.environ.get(_AIRGAP_FLAG) != "1":
    pytest.skip(
        f"LLM-mode air-gap proof is opt-in; set {_AIRGAP_FLAG}=1 to run it",
        allow_module_level=True,
    )

_IMAGE = (os.environ.get(_IMAGE_ENV) or "").strip()
if not _IMAGE:
    pytest.fail(
        f"{_IMAGE_ENV} is required when {_AIRGAP_FLAG}=1; use the published digest, for example {_PUBLISHED_IMAGE_EXAMPLE}",
        pytrace=False,
    )
if re.fullmatch(r".+@sha256:[0-9a-f]{64}", _IMAGE) is None:
    pytest.fail(
        f"{_IMAGE_ENV} must be digest-pinned (got {_IMAGE!r}); use the published digest, for example {_PUBLISHED_IMAGE_EXAMPLE}",
        pytrace=False,
    )

# The acceptance rig owns the shared helpers (image preparation, the
# entrypoint-neutralised provider, container lookup/cleanup and the
# engine-reachability probe). Importing it AFTER the opt-in gate above keeps its
# own module-level gate from short-circuiting this module's collection. The
# `runner_image` fixture is re-created locally below (from these same helpers)
# rather than imported, because importing a fixture and then naming the test
# parameter the same trips ruff's F811.
from tests.docker.test_air_gap_acceptance import (  # noqa: E402
    _AIRGAP_IMAGE,
    _SYNTHETIC_IMAGE,
    _containers_for_run,
    _delete_container,
    _engine_reachable,
    _ensure_image,
    _EntrypointNeutralisedProvider,
)

# The stub's provider/model/port are fixed by the injected config. Each run is a
# fresh container, so a fixed loopback port cannot collide with another run; the
# per-run nonce and prompt marker (below) are what make a stale process or an
# empty prompt impossible to pass.
_PROVIDER_ID = "airgap"
_STUB_MODEL = "airgap-stub-model"
_STUB_PORT = 18080
_STUB_PATH = "/home/user/stub/server.js"
_CONFIG_PATH = "/home/user/.config/opencode/opencode.json"
_OBSERVER_PATH = "/home/user/observe.js"

_STUB_SERVER_JS = r"""
const http = require("http");
const fs = require("fs");

const PORT = Number(process.env.STUB_PORT || 18080);
const NONCE = process.env.STUB_NONCE || "";
const MARKER = process.env.STUB_PROMPT_MARKER || "";
const MODEL = process.env.STUB_MODEL || "airgap-stub-model";
const LOG = process.env.STUB_LOG || "/home/user/stub-requests.jsonl";

function record(entry) {
  fs.appendFileSync(LOG, JSON.stringify(entry) + "\n");
}

function readBody(req) {
  return new Promise((resolve) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => resolve(body));
  });
}

const server = http.createServer(async (req, res) => {
  const url = req.url || "";
  if (req.method === "GET" && url.endsWith("/v1/models")) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ object: "list", data: [{ id: MODEL, object: "model" }] }));
    return;
  }
  if (req.method === "POST" && url.endsWith("/v1/chat/completions")) {
    const raw = await readBody(req);
    let body = {};
    try {
      body = JSON.parse(raw);
    } catch (error) {
      body = {};
    }
    const messagesText = JSON.stringify(body.messages || []);
    const stream = body.stream === true;
    record({
      method: req.method,
      path: url,
      model: body.model || null,
      stream: stream,
      auth_present: Boolean(req.headers["authorization"]),
      prompt_marker_present: messagesText.includes(MARKER),
      nonce: NONCE,
    });
    const now = Math.floor(Date.now() / 1000);
    if (stream) {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });
      const chunk = (delta, finish) => ({
        id: "chatcmpl-stub",
        object: "chat.completion.chunk",
        created: now,
        model: body.model || MODEL,
        choices: [{ index: 0, delta: delta, finish_reason: finish || null }],
      });
      res.write("data: " + JSON.stringify(chunk({ role: "assistant", content: "" }, null)) + "\n\n");
      res.write("data: " + JSON.stringify(chunk({ content: NONCE }, null)) + "\n\n");
      res.write("data: " + JSON.stringify(chunk({}, "stop")) + "\n\n");
      res.write("data: [DONE]\n\n");
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        id: "chatcmpl-stub",
        object: "chat.completion",
        created: now,
        model: body.model || MODEL,
        choices: [{ index: 0, message: { role: "assistant", content: NONCE }, finish_reason: "stop" }],
        usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
      }),
    );
    return;
  }
  res.writeHead(404, { "Content-Type": "text/plain" });
  res.end("not found");
});

server.listen(PORT, "127.0.0.1", () => {
  console.log("STUB_READY " + PORT);
});
"""

# Written into the workspace at OpenCode's own config path. It declares a
# provider that resolves to the bundled ``@ai-sdk/openai-compatible`` package
# (so no npm/registry fetch is attempted under deny-all) and points its base URL
# at the loopback stub. ``models`` declares the model id explicitly so no
# hosted registry lookup is needed.
_OPENCODE_CONFIG = json.dumps(
    {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            _PROVIDER_ID: {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Air-gap Stub",
                "options": {
                    "baseURL": f"http://127.0.0.1:{_STUB_PORT}/v1",
                    "apiKey": "air-gap-dummy-key",
                },
                "models": {_STUB_MODEL: {"name": _STUB_MODEL}},
            }
        },
        "model": f"{_PROVIDER_ID}/{_STUB_MODEL}",
    },
    indent=2,
)

# Runs after OpenCode exits. It reads the captured CLI output and the stub
# request log, observes the network from inside the workspace, and writes
# ``output.json`` from those observations (never from a synthesised value). It
# always runs before the script kills the stub, so output.json is written even
# when the CLI exits non-zero.
_OBSERVER_JS = r"""
const fs = require("fs");
const net = require("net");

function readText(path, fallback) {
  try {
    return fs.readFileSync(path, "utf8");
  } catch (error) {
    return fallback;
  }
}

function loopbackProbe() {
  return new Promise((resolve) => {
    const server = net.createServer((socket) => socket.end("ok"));
    server.on("error", (error) => resolve("error:" + error.code));
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      const client = net.connect(port, "127.0.0.1", () => {
        client.end();
        server.close();
        resolve("ok");
      });
      client.on("error", (error) => {
        server.close();
        resolve("error:" + error.code);
      });
    });
  });
}

function publicProbe() {
  return new Promise((resolve) => {
    const socket = net.connect({ host: "1.1.1.1", port: 443, timeout: 3000 });
    socket.on("connect", () => {
      socket.destroy();
      resolve("connected");
    });
    socket.on("timeout", () => {
      socket.destroy();
      resolve("timeout");
    });
    socket.on("error", (error) => resolve("error:" + error.code));
  });
}

(async () => {
  const nonce = process.env.STUB_NONCE || "";
  const marker = process.env.STUB_PROMPT_MARKER || "";
  const cli = readText("/home/user/cli.out", "");
  const route = readText("/proc/net/route", "");
  const requests = readText("/home/user/stub-requests.jsonl", "")
    .split("\n")
    .filter(Boolean)
    .map((line) => {
      try {
        return JSON.parse(line);
      } catch (error) {
        return null;
      }
    })
    .filter(Boolean);
  const loopback = await loopbackProbe();
  const publicTcp = await publicProbe();
  const output = {
    result: "air-gap-llm-ok",
    nonce: nonce,
    prompt_marker: marker,
    cli_exit: Number(process.env.CLI_RC),
    cli_output_has_nonce: cli.includes(nonce),
    config_injected: fs.existsSync("/home/user/.config/opencode/opencode.json"),
    stub_injected: fs.existsSync("/home/user/stub/server.js"),
    route: route,
    loopback: loopback,
    public_tcp: publicTcp,
    requests: requests,
    cli_output: cli.slice(0, 4000),
  };
  fs.writeFileSync("/home/user/output.json", JSON.stringify(output));
})();
"""

# The single agent_commands element. It runs as ONE bash process (the runner
# wraps it in a subshell and executes ``bash -c``), so ``$!`` survives to the
# kill step. It is Jinja-rendered against the run input, which is how the
# per-run nonce reaches the stub (as an env var, never the prompt) and the
# per-run prompt marker reaches the prompt (never the stub response).
_AGENT_COMMANDS = r"""
set -u
PORT=__STUB_PORT__
STUB_NONCE='{{ input.nonce }}'
STUB_PROMPT_MARKER='{{ input.prompt_marker }}'
STUB_MODEL='__STUB_MODEL__'
export STUB_NONCE STUB_PROMPT_MARKER STUB_MODEL
STUB_PORT="$PORT" node /home/user/stub/server.js > /home/user/stub.log 2>&1 &
STUB_PID=$!
ready=0
for ((attempt = 0; attempt < 100; attempt++)); do
  if curl -fsS "http://127.0.0.1:${PORT}/v1/models" > /dev/null 2>&1; then
    ready=1
    break
  fi
  if ! kill -0 "$STUB_PID" 2>/dev/null; then
    break
  fi
  sleep 0.1
done
if [ "$ready" != "1" ]; then
  printf '%s' '{"result":"stub-not-ready"}' > /home/user/output.json
  kill "$STUB_PID" 2>/dev/null
  exit 41
fi
set +e
opencode run --model __PROVIDER__/__STUB_MODEL__ --auto --format json < /home/user/prompt.md > /home/user/cli.out 2> /home/user/cli.err
CLI_RC=$?
CLI_RC="$CLI_RC" node /home/user/observe.js
kill "$STUB_PID" 2>/dev/null
wait "$STUB_PID" 2>/dev/null
exit "$CLI_RC"
"""

_AGENT_PROMPT = "This is an air-gap LLM-mode transport proof. The message marker is {{ input.prompt_marker }}. Reply with the exact token returned by the model endpoint and nothing else."


@pytest.fixture(scope="module")
def runner_image() -> str:
    """Ensure the digest and its synthetic air-gap alias are present locally.

    Reuses the acceptance rig's helpers/constants (the image-preparation path is
    identical) so the two rigs resolve the same image. Defined locally rather
    than imported so the test parameter of the same name does not shadow an
    imported fixture binding (ruff F811).
    """

    async def prepare() -> None:
        async with aiodocker.Docker() as docker:
            await _ensure_image(docker, _AIRGAP_IMAGE)
            await docker.images.tag(
                _AIRGAP_IMAGE,
                repo="airgap.invalid/farnalabs/runner-opencode",
                tag="acceptance",
            )
            published = await docker.images.inspect(_AIRGAP_IMAGE)
            synthetic = await docker.images.inspect(_SYNTHETIC_IMAGE)
            assert published["Id"] == synthetic["Id"]

    asyncio.run(prepare())
    return _AIRGAP_IMAGE


@pytest.fixture(autouse=True)
def _require_engine() -> None:
    """Fail (never skip) when opted in but no engine is reachable.

    Shadows the conftest's skip-on-unreachable fixture for this module so the
    opt-in contract matches ``test_air_gap_acceptance.py``.
    """
    if not asyncio.run(_engine_reachable()):
        pytest.fail("a reachable Docker engine is required when the LLM-mode air-gap proof is enabled")


class _RecordingProvider(_EntrypointNeutralisedProvider):
    """Records the network mode used for each container it builds.

    ``run_bundled_runner_node`` owns and destroys the workspace internally, so
    the container cannot be inspected after the node returns. Capturing the
    ``HostConfig`` network mode at build time is the observable seam for "the
    workspace was created with ``NetworkMode=none``".
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.network_modes: list[str] = []

    def _build_container_config(  # type: ignore[override]
        self,
        image: str,
        memory_mb: int,
        env: list[str],
        network_mode: str,
        workspace_labels: dict[str, str],
        *,
        allow_root_user: bool = False,
        egress_broker_enabled: bool = False,
        host_workspace_path: str = "",
        host_workspace_read_only: bool = False,
        host_workspace_daemon_mapped: bool = False,
    ) -> dict[str, Any]:
        self.network_modes.append(network_mode)
        return super()._build_container_config(
            image,
            memory_mb,
            env,
            network_mode,
            workspace_labels,
            allow_root_user=allow_root_user,
            egress_broker_enabled=egress_broker_enabled,
            host_workspace_path=host_workspace_path,
            host_workspace_read_only=host_workspace_read_only,
            host_workspace_daemon_mapped=host_workspace_daemon_mapped,
        )


def _build_agent_commands() -> str:
    return _AGENT_COMMANDS.replace("__STUB_PORT__", str(_STUB_PORT)).replace("__STUB_MODEL__", _STUB_MODEL).replace("__PROVIDER__", _PROVIDER_ID)


def _default_routes(route_table: str) -> list[list[str]]:
    rows = [line.split() for line in route_table.splitlines()[1:] if line.strip()]
    return [row for row in rows if len(row) > 1 and row[1] == "00000000"]


async def test_live_sandbox_agent_llm_mode_runs_under_deny_all(runner_image: str) -> None:
    """A real LLM-mode ``sandbox_agent`` turn completes against a loopback stub under deny-all."""
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node_id = f"air-gap-llm-node-{uuid.uuid4().hex[:8]}"
    nonce = f"nonce-{uuid.uuid4().hex}"
    prompt_marker = f"marker-{uuid.uuid4().hex}"

    provider = _RecordingProvider(default_image=runner_image)
    profile = SimpleNamespace(
        id=uuid.uuid4(),
        name="air-gap-llm-proof",
        provider_type="runner_docker",
        network_policy="none",
        image_ref=runner_image,
        capabilities_json=[],
        persistence_policy="ephemeral",
        config_json={"timeout_seconds": 180, "memory_mb": 1024},
        visibility="org",
        owner_team_id=None,
        max_node_seconds=300,
    )
    route = RunnerDispatchRoute(provider_type="runner_docker", profile=profile, provider=provider, hub=None)
    node_def = {
        "id": node_id,
        "node_type": "sandbox_agent",
        "mode": "llm",
        "agent_prompt": _AGENT_PROMPT,
        "agent_commands": [_build_agent_commands()],
        "context_files": {
            _STUB_PATH: _STUB_SERVER_JS,
            _CONFIG_PATH: _OPENCODE_CONFIG,
            _OBSERVER_PATH: _OBSERVER_JS,
        },
        "timeout_seconds": 180,
    }
    config = _build_sandbox_node_config(node_def, session_factory=None)
    state = {
        "run_context": {"input": {"nonce": nonce, "prompt_marker": prompt_marker}},
        "_run_id": str(run_id),
        "_pipeline_id": str(pipeline_id),
        "_org_id": str(org_id),
    }
    leftovers: list[str] = []
    try:
        # This live runtime harness runs without a control-plane database
        # (session_factory=None), so the policy gate must be stubbed to reach
        # the container. The production enforcement read path against a real
        # RLS/FORCE policy_decisions table is covered by
        # tests/integration/test_policy_decision_control_plane.py.
        with patch("farna.core.bundled_runner.policy_gate.enforce_runner_dispatch_policy", new=AsyncMock()):
            result = await asyncio.wait_for(run_bundled_runner_node(state, config, route), timeout=240)

        telemetry = result["telemetry"]
        assert telemetry["status"] == "completed", telemetry
        assert telemetry["exit_code"] == 0, telemetry

        output = result["output"]
        assert isinstance(output, dict), output
        assert output["result"] == "air-gap-llm-ok", output
        # Criterion 2: the CLI output carried the model-derived nonce, and
        # output.json records that fact from the captured output.
        assert output["nonce"] == nonce, output
        assert output["prompt_marker"] == prompt_marker, output
        assert output["cli_output_has_nonce"] is True, output.get("cli_output")
        # The stub and config really landed in the workspace (not baked in).
        assert output["config_injected"] is True, output
        assert output["stub_injected"] is True, output

        # Criterion 1: the stub actually served a chat-completions request for
        # this run's model, nonce and prompt marker. An empty/absent log fails.
        requests = output["requests"]
        assert isinstance(requests, list), requests
        matching = [entry for entry in requests if entry.get("method") == "POST" and str(entry.get("path", "")).endswith("/v1/chat/completions") and entry.get("model") == _STUB_MODEL and entry.get("nonce") == nonce and entry.get("prompt_marker_present") is True]
        assert matching, f"no matching chat-completions request in stub log: {requests!r}"

        # Criterion 4: deny-all holds from inside the same workspace.
        assert "Iface" in output["route"], output["route"]
        assert not _default_routes(output["route"]), f"workspace had a default route: {output['route']!r}"
        assert output["loopback"] == "ok", output
        assert output["public_tcp"] != "connected", output
        assert output["public_tcp"].startswith("error:") or output["public_tcp"] == "timeout", output

        # The provider observed the deny-all network mode at container build.
        assert provider.network_modes, "provider never built a container config"
        assert all(mode == "none" for mode in provider.network_modes), provider.network_modes
    finally:
        leftovers = await _containers_for_run(run_id)
        for container_id in leftovers:
            await _delete_container(container_id)
        with contextlib.suppress(Exception):
            await provider.close()
    # Criterion 5: teardown removed the workspace container.
    assert not leftovers, f"sandbox_agent teardown left workspace containers: {leftovers}"
