"""
Farna Control API Example: Complete Workflow

Demonstrates a full end-to-end workflow:
  1. Login with email/password
  2. Create a pipeline
  3. Create input and output schemas
  4. Create an agent bound to those schemas
  5. Configure a connector binding
  6. Add the agent as a node to the pipeline graph
  7. Trigger a run
  8. Monitor via WebSocket
  9. Handle any HITL gates that arise
  10. View run results

Fully runnable with environment variable config.

Usage:
  export FARNA_CONTROL_URL=http://localhost:8000
  export FARNA_CONTROL_EMAIL=admin@example.com
  export FARNA_CONTROL_PASSWORD=changeme
  python full-workflow.py

Requires: httpx (pip install httpx)
"""

import json
import os
import sys
import time
import uuid
from urllib.parse import urlparse

import httpx

BASE_URL = os.getenv("FARNA_CONTROL_URL", "http://localhost:8000").rstrip("/")
EMAIL = os.getenv("FARNA_CONTROL_EMAIL")
PASSWORD = os.getenv("FARNA_CONTROL_PASSWORD")
POLL_INTERVAL = float(os.getenv("FARNA_CONTROL_POLL_INTERVAL", "2"))
MAX_POLLS = int(os.getenv("FARNA_CONTROL_MAX_POLLS", "30"))
SCHEMAS_PATH = "/api/v1/schemas"


def bail(msg: str):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def login(client: httpx.Client) -> tuple[str, str]:
    """Authenticate and return (access_token, user_id).

    The refresh token is not returned here: since FAR-1197 it is set only as
    the httpOnly ``modulo_refresh`` cookie, which this ``httpx.Client`` keeps
    in its cookie jar for any later refresh or logout call.
    """
    resp = client.post(
        "/api/v1/auth/login",
        json={
            "email": EMAIL,
            "password": PASSWORD,
        },
    )
    if resp.status_code != 200:
        bail(f"Login failed: {resp.status_code} {resp.text}")
    data = resp.json()
    print(f"✓ Logged in as {EMAIL}")

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {data['access_token']}"}).json()
    return data["access_token"], me["id"]


def step(label: str):
    print(f"\n─── {label} {'─' * max(0, 60 - len(label))}")


def create_pipeline(client: httpx.Client, headers: dict) -> str:
    """Step 2: create a pipeline and return its id."""
    resp = client.post(
        "/api/v1/pipelines",
        json={
            "name": f"Full Workflow Demo {uuid.uuid4().hex[:8]}",
            "description": "Created by full-workflow.py example",
            "visibility": "org",
            "max_concurrent_runs": 3,
        },
        headers=headers,
    )
    if resp.status_code != 201:
        bail(f"Create pipeline failed: {resp.status_code} {resp.text}")
    pipeline = resp.json()
    print(f"  Pipeline: {pipeline['name']} ({pipeline['id']})")
    return pipeline["id"]


def post_schema_version(
    client: httpx.Client,
    headers: dict,
    schema_id: str,
    definition_json: dict,
    failure_label: str,
):
    """Publish version 1.0.0 for a schema, shared by both schema steps."""
    resp = client.post(
        f"{SCHEMAS_PATH}/{schema_id}/versions",
        json={
            "version": "1.0.0",
            "version_number": 1,
            "definition_json": definition_json,
            "published": True,
        },
        headers=headers,
    )
    if resp.status_code != 201:
        bail(f"{failure_label}: {resp.status_code} {resp.text}")


def find_existing_schema(client: httpx.Client, headers: dict) -> str | None:
    """Return the id of the first existing schema, or None when there is none."""
    resp = client.get(SCHEMAS_PATH, params={"page": 1, "page_size": 1}, headers=headers)
    if resp.status_code == 200 and resp.json()["items"]:
        return resp.json()["items"][0]["id"]
    return None


def ensure_input_schema(client: httpx.Client, headers: dict) -> str:
    """Step 3a: create the agent's input schema, reusing an existing one."""
    resp = client.post(
        SCHEMAS_PATH,
        json={
            "name": "PR Review Input",
            "description": "Input schema for code review agent",
        },
        headers=headers,
    )
    schema_id: str | None = None
    if resp.status_code != 201:
        print(f"  Schema creation skipped ({resp.status_code}): {resp.text}")
        # Use existing schema if available
        schema_id = find_existing_schema(client, headers)
        if schema_id:
            print(f"  Using existing input schema: {schema_id}")
    else:
        schema = resp.json()
        schema_id = schema["id"]
        post_schema_version(
            client,
            headers,
            schema_id,
            {
                "type": "object",
                "properties": {
                    "pr_url": {"type": "string", "description": "URL of the PR"},
                    "diff": {"type": "string", "description": "PR diff content"},
                },
                "required": ["pr_url"],
            },
            "Create input schema version failed",
        )
        print(f"  Input schema: {schema['name']} ({schema_id})")
    if not schema_id:
        bail("No input schema available; create one before running this example.")
    return schema_id


def create_output_schema(client: httpx.Client, headers: dict, fallback_schema_id: str) -> str:
    """Step 3b: create the permissive output schema the agent requires."""
    # The agent requires an output schema as well as an input schema. A
    # permissive object keeps the demo runnable against any model backend.
    resp = client.post(
        SCHEMAS_PATH,
        json={
            "name": "PR Review Output",
            "description": "Output schema for the code review agent",
        },
        headers=headers,
    )
    if resp.status_code != 201:
        # Reuse the input schema when output-schema creation is not allowed.
        print(f"  Output schema creation skipped ({resp.status_code}); reusing {fallback_schema_id}")
        return fallback_schema_id
    output_schema = resp.json()
    output_schema_id = output_schema["id"]
    post_schema_version(
        client,
        headers,
        output_schema_id,
        {"type": "object"},
        "Create output schema version failed",
    )
    print(f"  Output schema: {output_schema['name']} ({output_schema_id})")
    return output_schema_id


def create_agent(
    client: httpx.Client,
    headers: dict,
    input_schema_id: str,
    output_schema_id: str,
) -> str:
    """Step 4: create a code-review agent bound to the two schemas."""
    backends = client.get("/api/v1/model-backends", params={"page": 1, "page_size": 5}, headers=headers)
    backend_id = None
    if backends.status_code == 200 and backends.json()["items"]:
        backend_id = backends.json()["items"][0]["id"]
    if not backend_id:
        bail("No model backend is configured. Create one first (POST /api/v1/model-backends) and re-run this example.")

    agent_payload = {
        "name": "Code Reviewer",
        "description": "Reviews PR diffs for code quality and security",
        "prompt_template": ("You are a senior code reviewer. Review the following PR diff and provide feedback on:\n1. Code quality and style\n2. Security concerns\n3. Performance implications\n\nPR URL: {{pr_url}}\n\nDiff:\n{{diff}}"),
        "input_schema_id": input_schema_id,
        "output_schema_id": output_schema_id,
        "model_backend_id": backend_id,
        # Both fields are required by AgentCreate even when empty/null.
        "required_environment_capabilities": [],
        "template_id": None,
    }

    resp = client.post("/api/v1/agents", json=agent_payload, headers=headers)
    if resp.status_code != 201:
        bail(f"Create agent failed: {resp.status_code} {resp.text}")
    agent = resp.json()
    print(f"  Agent: {agent['name']} ({agent['id']})")
    return agent["id"]


def configure_connector(client: httpx.Client, headers: dict) -> str | None:
    """Step 5: reuse a connector, else create a filesystem one."""
    resp = client.get("/api/v1/connectors", params={"page": 1, "page_size": 5}, headers=headers)
    if resp.status_code == 200 and resp.json()["items"]:
        connector = resp.json()["items"][0]
        print(f"  Using existing connector: {connector['name']} ({connector['id']})")
        return connector["id"]
    # Create a filesystem connector (no external credentials needed)
    resp = client.post(
        "/api/v1/connectors",
        json={
            "name": "Demo Filesystem Connector",
            "connector_type_id": "filesystem",
            # ConnectorCreate requires a non-empty credentials string
            # even for the filesystem connector, which does not use it.
            "credentials": "unused-for-filesystem",
            "config_json": {"base_path": "/var/lib/modulo/connector-data/modulo-demo"},
        },
        headers=headers,
    )
    if resp.status_code != 201:
        print(f"  Connector creation skipped ({resp.status_code}) - continuing without")
        return None
    connector = resp.json()
    print(f"  Created connector: {connector.get('name', 'N/A')} ({connector['id']})")
    return connector["id"]


def save_pipeline_graph(client: httpx.Client, headers: dict, pipeline_id: str, agent_id: str):
    """Step 6: put one agent node on the pipeline graph."""
    # The graph body must round-trip the API's own node shape: a real UUID
    # ``id`` (PipelineGraphNode.id is uuid.UUID), ``node_type`` and a
    # position - anything else is a 422 printed below instead of a save.
    graph = {
        "nodes": [
            {
                "id": str(uuid.uuid4()),
                "node_type": "agent",
                "agent_id": agent_id,
                "label": "Code Review Step",
                "position": {"x": 200, "y": 200},
            },
        ],
        "edges": [],
    }
    resp = client.put(f"/api/v1/pipelines/{pipeline_id}/graph", json=graph, headers=headers)
    if resp.status_code == 200:
        print(f"  Graph saved with 1 node (agent: {agent_id})")
    else:
        print(f"  Graph update: {resp.status_code} - {resp.text}")


def trigger_run(client: httpx.Client, headers: dict, pipeline_id: str) -> str:
    """Step 7: trigger a run and return its id."""
    resp = client.post(
        "/api/v1/runs",
        json={
            "pipeline_id": pipeline_id,
            "input_payload": {
                "pr_url": "https://github.com/example/org/pull/42",
                "diff": ("diff --git a/src/main.py b/src/main.py\nindex abc..def 100644\n--- a/src/main.py\n+++ b/src/main.py\n@@ -10,6 +10,8 @@\n def process(data):\n+    # TODO: validate input\n     result = execute(data)\n     return result\n"),
            },
        },
        headers=headers,
    )
    if resp.status_code != 202:
        bail(f"Trigger run failed: {resp.status_code} {resp.text}")
    run = resp.json()
    print(f"  Run triggered: {run['run_id']}")
    print(f"  Initial status: {run['status']}")
    return run["run_id"]


def announce_websocket(client: httpx.Client, headers: dict, run_id: str):
    """Step 8a: show the WebSocket endpoint when a token is available."""
    resp = client.post("/api/v1/auth/ws-token", json={}, headers=headers)
    if resp.status_code != 200:
        print("  WebSocket token not available - falling back to polling")
        return
    ws_token = resp.json()["ws_token"]
    ws_scheme = "wss" if BASE_URL.startswith("https") else "ws"
    ws_url = f"{ws_scheme}://{urlparse(BASE_URL).netloc}"
    print(f"  WebSocket available: {ws_url}/api/v1/runs/{run_id}/ws?token={ws_token[:20]}...")


def poll_run(client: httpx.Client, headers: dict, run_id: str) -> str:
    """Step 8b: poll until terminal (cancelling on timeout), return the status."""
    terminal = {"completed", "failed", "cancelled"}
    for i in range(MAX_POLLS):
        time.sleep(POLL_INTERVAL)
        resp = client.get(f"/api/v1/runs/{run_id}", headers=headers)
        if resp.status_code != 200:
            print(f"  [poll {i + 1}] Error: {resp.status_code}")
            continue
        status = resp.json()["status"]
        print(f"  [{i + 1}] status = {status}")
        if status in terminal:
            return status
    print(f"  Run did not complete in {MAX_POLLS * POLL_INTERVAL}s - cancelling")
    client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    return "cancelled"


def claim_and_approve_gate(client: httpx.Client, headers: dict, run_id: str, review_id: str):
    """Claim one HITL gate and approve it."""
    claim = client.post(
        f"/api/v1/runs/{run_id}/hitl/{review_id}/claim",
        json={"expiry_minutes": 5},
        headers=headers,
    )
    if claim.status_code != 200:
        print(f"      Claim failed: {claim.status_code}")
        return
    claim_token = claim.json()["claim_token"]
    print(f"      Claimed! Token: {claim_token[:20]}...")
    approve = client.post(
        f"/api/v1/runs/{run_id}/hitl/{review_id}/approve",
        json={"claim_token": claim_token, "notes": "Approved by full-workflow.py"},
        headers=headers,
    )
    if approve.status_code == 200:
        print(f"      Approved! ({approve.json()['status']})")
    else:
        print(f"      Approve failed: {approve.status_code}")


def handle_hitl_gates(client: httpx.Client, headers: dict, run_id: str):
    """Step 9: list any HITL gates on the run and approve them."""
    resp = client.get(f"/api/v1/runs/{run_id}/hitl/pending", headers=headers)
    if resp.status_code != 200:
        print(f"  Could not check gates ({resp.status_code})")
        return
    gates = resp.json().get("reviews", [])
    if not gates:
        print("  No pending HITL gates")
        return
    print(f"  {len(gates)} HITL gate(s) to review:")
    for gate in gates:
        print(f"    Gate {gate['review_id']} (pipeline: {gate.get('pipeline_name', 'N/A')})")
        claim_and_approve_gate(client, headers, run_id, gate["review_id"])


def print_run_results(client: httpx.Client, headers: dict, run_id: str):
    """Step 10: print the final status and per-node IO."""
    resp = client.get(f"/api/v1/runs/{run_id}", headers=headers)
    if resp.status_code == 200:
        print(f"  Final status: {resp.json()['status']}")

    resp = client.get(f"/api/v1/runs/{run_id}/io", headers=headers)
    if resp.status_code != 200:
        print(f"  IO not available ({resp.status_code})")
        return
    io = resp.json()
    print(f"  Run status:  {io.get('status', 'N/A')}")
    print(f"  Input:       {json.dumps(io.get('input_payload', {}), indent=2)[:200]}")
    outputs = io.get("outputs_json")
    if outputs:
        print(f"  Output:      {json.dumps(outputs, indent=2)[:300]}")
    fixtures = io.get("fixture_map", {})
    if fixtures:
        print(f"  Fixtures:    {len(fixtures)} available")


def main():
    if not EMAIL or not PASSWORD:
        bail("Set FARNA_CONTROL_EMAIL and FARNA_CONTROL_PASSWORD")

    # httpx supports both sync and async; we use sync for simplicity
    # and only use asyncio for the WebSocket monitor.
    client = httpx.Client(base_url=BASE_URL, timeout=30)

    try:
        step("1. Authentication")
        token, _ = login(client)
        headers = {"Authorization": f"Bearer {token}"}

        step("2. Create Pipeline")
        pipeline_id = create_pipeline(client, headers)

        step("3. Create Schema")
        input_schema_id = ensure_input_schema(client, headers)
        output_schema_id = create_output_schema(client, headers, input_schema_id)

        step("4. Create Agent")
        agent_id = create_agent(client, headers, input_schema_id, output_schema_id)

        step("5. Configure Connector")
        configure_connector(client, headers)

        step("6. Set Pipeline Graph")
        save_pipeline_graph(client, headers, pipeline_id, agent_id)

        step("7. Trigger Run")
        run_id = trigger_run(client, headers, pipeline_id)

        step("8. Monitor Run")
        announce_websocket(client, headers, run_id)
        final_status = poll_run(client, headers, run_id)

        step("9. Handle HITL Gates")
        handle_hitl_gates(client, headers, run_id)

        step("10. View Run Results")
        print_run_results(client, headers, run_id)

        step("Complete")
        print(f"  Pipeline: {pipeline_id}")
        print(f"  Agent:    {agent_id}")
        print(f"  Run:      {run_id}")
        print(f"  Status:   {final_status}")

    finally:
        client.close()

    print("\n✓ Full workflow complete.")


if __name__ == "__main__":
    main()
