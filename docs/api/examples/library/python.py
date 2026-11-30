"""
Farna Control API Example: Library Primitive Management

Demonstrates:
  - Browse library primitives (list with type/search filters)
  - Get primitive detail / preview
  - Create a library primitive
  - Copy a primitive to adapt (clone)
  - Submit a rating

Usage:
  export FARNA_CONTROL_URL=http://localhost:8000
  export FARNA_CONTROL_EMAIL=admin@example.com
  export FARNA_CONTROL_PASSWORD=changeme
  python library/python.py
"""

import os
import sys
import uuid

import httpx

BASE_URL = os.getenv("FARNA_CONTROL_URL", "http://localhost:8000").rstrip("/")
EMAIL = os.getenv("FARNA_CONTROL_EMAIL")
PASSWORD = os.getenv("FARNA_CONTROL_PASSWORD")
LIBRARIES_PATH = "/api/v1/libraries"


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


def browse_library(client: httpx.Client, headers: dict) -> dict:
    """Step 1: list every primitive in the library."""
    print("Browsing library ...")
    resp = client.get(
        LIBRARIES_PATH,
        params={
            "page": 1,
            "page_size": 20,
        },
        headers=headers,
    )
    if resp.status_code != 200:
        bail(f"browse failed: {resp.status_code} {resp.text}")
    data = resp.json()
    print(f"  Found {data['total']} primitive(s)")
    for p in data["items"]:
        print(f"    - {p['id']}: {p['name']} (type={p.get('primitive_type', 'N/A')})")
    return data


def search_library(client: httpx.Client, headers: dict):
    """Step 2: search for a specific primitive type."""
    print("\nSearching for 'agent' type primitives ...")
    resp = client.get(
        LIBRARIES_PATH,
        params={
            "primitive_type": "agent",
            "search": "review",
            "page": 1,
            "page_size": 10,
        },
        headers=headers,
    )
    if resp.status_code == 200:
        results = resp.json()
        print(f"  Found {results['total']} matching primitive(s)")
        for p in results["items"]:
            print(f"    - {p['name']} ({p['id']})")
    else:
        print(f"  Search failed ({resp.status_code})")


def preview_primitive(client: httpx.Client, headers: dict, prim: dict):
    """Step 3: fetch and print one primitive's detail."""
    prim_id = prim["id"]
    print(f"\nPreviewing primitive '{prim['name']}' ({prim_id}) ...")
    resp = client.get(f"{LIBRARIES_PATH}/{prim_id}", headers=headers)
    if resp.status_code == 200:
        detail = resp.json()
        print(f"  Name:        {detail['name']}")
        print(f"  Type:        {detail.get('primitive_type', 'N/A')}")
        print(f"  Description: {detail.get('description', 'N/A')}")
        print(f"  Content:     {str(detail.get('content_json', {}))[:200]}...")
    else:
        print(f"  Preview failed ({resp.status_code})")


def copy_primitive(client: httpx.Client, headers: dict, prim: dict):
    """Step 4: copy a primitive to adapt (clone it)."""
    prim_id = prim["id"]
    print(f"\nCopying primitive '{prim['name']}' to adapt ...")
    resp = client.post(
        f"{LIBRARIES_PATH}/{prim_id}/adapt",
        json={
            # Optionally specify a target team; omit for personal copy
        },
        headers=headers,
    )
    if resp.status_code in {201, 200}:
        cloned = resp.json()
        print(f"  Cloned! New primitive: {cloned['name']} ({cloned['id']})")
    else:
        print(f"  Copy-to-adapt failed ({resp.status_code}): {resp.text}")


def rate_primitive(client: httpx.Client, headers: dict, prim: dict):
    """Step 5: submit a rating for a primitive."""
    prim_id = prim["id"]
    print(f"\nSubmitting rating for '{prim['name']}' ...")
    resp = client.post(
        f"{LIBRARIES_PATH}/{prim_id}/ratings",
        json={
            "thumbs_up": True,
            "comment": "Great primitive, very useful!",
        },
        headers=headers,
    )
    if resp.status_code == 201:
        rating = resp.json()
        print(f"  Rated! ID: {rating.get('id', 'N/A')}")
    else:
        print(f"  Rating failed ({resp.status_code}): {resp.text}")


def create_primitive(client: httpx.Client, headers: dict):
    """Step 3b: create a primitive when the library is empty."""
    print("\nNo primitives found. Creating one ...")
    resp = client.post(
        LIBRARIES_PATH,
        json={
            "name": "Code Review Agent",
            "primitive_type": "agent",
            "slug": f"code-review-agent-{uuid.uuid4().hex[:8]}",
            "description": "An agent that reviews pull request code changes",
            "content_json": {
                "prompt_template": "Review the following PR diff: {{diff}}",
                "input_schema": {"type": "object", "properties": {"diff": {"type": "string"}}},
                "output_schema": {"type": "object", "properties": {"comment": {"type": "string"}}},
            },
        },
        headers=headers,
    )
    if resp.status_code == 201:
        created = resp.json()
        print(f"  Created: {created['name']} ({created['id']})")
    else:
        print(f"  Create failed ({resp.status_code}): {resp.text}")


def main():
    if not EMAIL or not PASSWORD:
        bail("FARNA_CONTROL_EMAIL and FARNA_CONTROL_PASSWORD must be set")

    client = httpx.Client(base_url=BASE_URL, timeout=30)
    token = login(client)
    headers = {"Authorization": f"Bearer {token}"}

    data = browse_library(client, headers)
    search_library(client, headers)

    if data["items"]:
        prim = data["items"][0]
        preview_primitive(client, headers, prim)
        copy_primitive(client, headers, prim)
        rate_primitive(client, headers, prim)
    else:
        create_primitive(client, headers)

    print("\nDone.")


if __name__ == "__main__":
    main()
