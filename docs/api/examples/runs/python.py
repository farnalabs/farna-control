"""
Farna Control API Example: Run Lifecycle

Demonstrates:
  - Trigger a pipeline run
  - Poll run status
  - Get run detail with IO
  - Cancel a running run
  - List pending HITL gates for a run
  - Get a WebSocket token for real-time event streaming

Usage:
  export FARNA_CONTROL_URL=http://localhost:8000
  export FARNA_CONTROL_EMAIL=admin@example.com
  export FARNA_CONTROL_PASSWORD=changeme
  python runs/python.py
"""

import os
import sys
import time

import httpx

BASE_URL = os.getenv("FARNA_CONTROL_URL", "http://localhost:8000").rstrip("/")
EMAIL = os.getenv("FARNA_CONTROL_EMAIL")
PASSWORD = os.getenv("FARNA_CONTROL_PASSWORD")


def bail(msg: str):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def login(client: httpx.Client) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={
            "email": EMAIL,
            "password": PASSWORD,
        },
    )
    if resp.status_code != 200:
        bail(f"login failed: {resp.status_code} {resp.text}")
    return resp.json()["access_token"]


def find_pipeline(client: httpx.Client, headers: dict) -> dict:
    """Pick the first pipeline the account can see, and print it."""
    resp = client.get("/api/v1/pipelines", params={"page": 1, "page_size": 5}, headers=headers)
    if resp.status_code != 200:
        bail(f"list pipelines failed: {resp.status_code} {resp.text}")
    pipelines = resp.json()["items"]
    if not pipelines:
        bail("No pipelines found. Create one first (see pipelines/ example).")
    pipeline = pipelines[0]
    print(f"Using pipeline: {pipeline['name']} ({pipeline['id']})")
    return pipeline


def trigger_run(client: httpx.Client, headers: dict, pipeline_id: str) -> str:
    """Step 1: trigger a run and return its id."""
    print("\nTriggering run ...")
    resp = client.post(
        "/api/v1/runs",
        json={
            "pipeline_id": pipeline_id,
            "input_payload": {"pr_url": "https://github.com/example/org/pull/42"},
        },
        headers=headers,
    )
    if resp.status_code != 202:
        bail(f"trigger run failed: {resp.status_code} {resp.text}")
    run = resp.json()
    print(f"  Run triggered: {run['run_id']}")
    print(f"  Status:        {run['status']}")
    print(f"  Thread ID:     {run.get('langgraph_thread_id', 'N/A')}")
    return run["run_id"]


def poll_run(client: httpx.Client, headers: dict, run_id: str):
    """Step 2: poll run status until terminal, cancelling on timeout."""
    print("\nPolling run status ...")
    terminal_states = {"completed", "failed", "cancelled"}
    for attempt in range(15):
        time.sleep(2)
        resp = client.get(f"/api/v1/runs/{run_id}", headers=headers)
        if resp.status_code != 200:
            bail(f"get run failed: {resp.status_code} {resp.text}")
        status = resp.json()["status"]
        print(f"  [{attempt + 1}] status = {status}")
        if status in terminal_states:
            return
    print("  Run did not reach terminal state - cancelling ...")
    resp = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    if resp.status_code != 202:
        bail(f"cancel failed: {resp.status_code} {resp.text}")
    cancel_body = resp.json()
    print(f"  Cancel accepted: {cancel_body}")


def fetch_run_io(client: httpx.Client, headers: dict, run_id: str):
    """Step 3: get the run detail with its per-node IO."""
    print(f"\nFetching run IO for {run_id} ...")
    resp = client.get(f"/api/v1/runs/{run_id}/io", headers=headers)
    if resp.status_code != 200:
        print(f"  IO not available ({resp.status_code})")
        return
    io = resp.json()
    print(f"  Run status: {io['status']}")
    print(f"  Input:      {io.get('input_payload', 'N/A')}")
    print(f"  Output:     {io.get('outputs_json', 'N/A')}")
    print(f"  Fixtures:   {len(io.get('fixture_map', {}))} fixture(s)")


def request_ws_token(client: httpx.Client, headers: dict, run_id: str):
    """Step 4: get a WebSocket token for real-time event streaming."""
    print("\nRequesting WebSocket token ...")
    resp = client.post("/api/v1/auth/ws-token", json={}, headers=headers)
    if resp.status_code != 200:
        print(f"  WS token not available ({resp.status_code})")
        return
    ws = resp.json()
    print(f"  WS token:    {ws['ws_token'][:20]}...")
    print(f"  Expires in:  {ws['expires_in_seconds']} seconds")
    ws_url = f"{BASE_URL}/api/v1/runs/{run_id}/ws?token={ws['ws_token']}"
    print(f"  Connect via: websocat {ws_url}")


def check_hitl_gates(client: httpx.Client, headers: dict, run_id: str):
    """Step 5: list any HITL gates waiting on this run."""
    print(f"\nChecking pending HITL gates for run {run_id} ...")
    resp = client.get(f"/api/v1/runs/{run_id}/hitl/pending", headers=headers)
    if resp.status_code != 200:
        print(f"  Could not fetch gates ({resp.status_code})")
        return
    gates = resp.json().get("reviews", [])
    print(f"  {len(gates)} pending gate(s)")
    for gate in gates:
        print(f"    - {gate['review_id']} (pipeline: {gate.get('pipeline_name', 'N/A')})")


def main():
    if not EMAIL or not PASSWORD:
        bail("FARNA_CONTROL_EMAIL and FARNA_CONTROL_PASSWORD must be set")

    client = httpx.Client(base_url=BASE_URL, timeout=30)
    token = login(client)
    headers = {"Authorization": f"Bearer {token}"}

    pipeline = find_pipeline(client, headers)
    run_id = trigger_run(client, headers, pipeline["id"])
    poll_run(client, headers, run_id)
    fetch_run_io(client, headers, run_id)
    request_ws_token(client, headers, run_id)
    check_hitl_gates(client, headers, run_id)

    print("\nDone.")


if __name__ == "__main__":
    main()
