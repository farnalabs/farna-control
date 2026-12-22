"""Hermetic licence-key signing fixture for the support-bundle tests.

Each test gets its own Ed25519 authority keypair, is installed as the active
public key for the test, and afterwards restores the exact configured anchor
override plus both in-memory licence slots to their prior values — so the
support-bundle licence readout is exercised against a real, signed key without
touching production keys or leaking process state into adjacent tests.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Generator
from typing import Any

import pytest

import farna.core.license as license_module
from farna.core.license import clear_license, set_public_key
from farna.core.registry.crypto import generate_keypair, sign_primitive


@pytest.fixture
def licence_signer() -> Generator[Callable[[dict[str, Any]], str], None, None]:
    """Yield a signer that turns a payload into a real signed licence key."""
    original_configured_public_key = license_module._configured_public_key_hex
    original_current_license = license_module._current_license
    original_parked_successor = license_module._parked_successor
    generated = generate_keypair()

    def _sign(payload: dict[str, Any]) -> str:
        payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
        signature_hex = sign_primitive(payload, generated["private_key"])
        signature_b64 = base64.urlsafe_b64encode(bytes.fromhex(signature_hex)).decode().rstrip("=")
        return f"{payload_b64}.{signature_b64}"

    try:
        set_public_key(generated["public_key"])
        clear_license()
        yield _sign
    finally:
        license_module._configured_public_key_hex = original_configured_public_key
        license_module._current_license = original_current_license
        license_module._parked_successor = original_parked_successor
