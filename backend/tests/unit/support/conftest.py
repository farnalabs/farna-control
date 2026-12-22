"""Hermetic licence-key signing fixture for the support-bundle tests.

Each test gets its own Ed25519 authority keypair, is installed as the active
public key for the test, and leaves the in-memory licence store and public key
restored afterwards — so the support-bundle licence readout is exercised
against a real, signed key without touching production keys or process state.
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
    original_public_key = license_module._LICENSE_PUBLIC_KEY_HEX
    generated = generate_keypair()
    set_public_key(generated["public_key"])
    clear_license()

    def _sign(payload: dict[str, Any]) -> str:
        payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
        signature_hex = sign_primitive(payload, generated["private_key"])
        signature_b64 = base64.urlsafe_b64encode(bytes.fromhex(signature_hex)).decode().rstrip("=")
        return f"{payload_b64}.{signature_b64}"

    yield _sign
    clear_license()
    set_public_key(original_public_key)
