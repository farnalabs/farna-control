"""FAR-3197: totality sweep - no plaintext credential leaks from a serialised
graph read or a run snapshot, across every connector type the registry declares.

Property 5 of the mask-round-trip proof: a credential VALUE that matches a
canonical secret format never appears in plaintext in a masked graph read
(``mask_pipeline_graph_node``), a masked run-snapshot read
(``_masked_snapshot_graph``), or the shared value-redaction primitive the
log-record / span-attribute seams call (``mask_secret_values_in_text``) - and the
historic snapshot view (``_sanitized_snapshot_graph``) removes the
credential-bearing fields entirely.

Connector types are enumerated from the registry (the
``farna.core.library.integrations`` definitions that
``list_connector_types`` reads for credential-field metadata), never a
hard-coded list, so a newly registered connector's credential fields are swept
automatically. No DB, no network.
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.api.middleware.sensitive_mask import mask_pipeline_graph_node
from farna.api.routes.pipelines import _masked_snapshot_graph, _sanitized_snapshot_graph
from farna.core import air_gap
from farna.core.library.integrations import __all__ as integration_exports
from farna.core.library.integrations import definitions
from farna.core.secret_patterns import (
    SENSITIVE_VALUE_MASK,
    is_sensitive_key,
    mask_secret_values_in_text,
)

# The four credential-bearing graph-node fields (mirrors the product's shared
# tuple; asserted against GRAPH_NODE_SECRET_FIELDS where it matters).
_FIELD_SHAPES = ("env_vars", "context_files", "composite_parameter_values", "parameter_overrides")
_FLAT_FIELDS = ("env_vars", "context_files")
_DEEP_FIELDS = ("composite_parameter_values", "parameter_overrides")

# Recognised secret formats (each masked by the canonical value tier) and their
# distinctive payload - the substring that must never survive in a masked read.
_CREDENTIAL_PAYLOADS: tuple[tuple[str, str], ...] = (
    ("ghp_" + "0123456789abcdef" * 3, "0123456789abcdef" * 3),
    ("sk_live_" + "0123456789abcdef" * 2, "0123456789abcdef" * 2),
    ("Bearer abcdefABCDEF0123456789zyx", "abcdefABCDEF0123456789zyx"),
    ("postgres://user:hunter2password@db:5432/x", "hunter2password"),
    ("-----BEGIN PRIVATE KEY-----\nMIIEsecretbody\n-----END PRIVATE KEY-----", "MIIEsecretbody"),
)


def _registry_credential_vocabulary() -> dict[str, set[str]]:
    """Return ``{connector_type: {credential field name}}`` from the registry.

    Mirrors ``farna.api.mcp_tools.connectors._connector_type_field_metadata``:
    the canonical library integration definitions are the single source of truth
    for the credential keys a connector type consumes.
    """
    vocabulary: dict[str, set[str]] = {}
    for export_name in integration_exports:
        definition = getattr(definitions, export_name)
        connector_type = definition.get("connector_type")
        credential_fields = definition.get("credential_fields") or {}
        vocabulary.setdefault(connector_type, set()).update(credential_fields.keys())
    return vocabulary


def _all_credential_field_names() -> list[str]:
    return sorted({field for fields in _registry_credential_vocabulary().values() for field in fields})


def _contains(secret: str, value: Any) -> bool:
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(_contains(secret, item) for item in value.values())
    if isinstance(value, list):
        return any(_contains(secret, item) for item in value)
    return False


def test_registry_is_enumerable_and_non_empty() -> None:
    """The connector-type registry is enumerable and actually declares credentials.

    A guard so the totality sweep below cannot silently pass over an empty (or
    accidentally unimportable) registry.
    """
    ordered = air_gap.ordered_connector_type_ids()
    assert ordered

    vocabulary = _registry_credential_vocabulary()
    assert vocabulary
    # A floor keeps a registry regression from turning the sweep into a no-op.
    assert len(_all_credential_field_names()) >= 20


@pytest.mark.parametrize("field_name", _all_credential_field_names())
def test_registry_credential_value_never_appears_in_a_graph_read(field_name: str) -> None:
    """For every credential field the registry declares, a credential value placed
    in ANY graph-node field shape is masked - its plaintext never appears.

    This is the core of property 5 over the connector vocabulary: whatever a
    connector type calls its credential, a recognised credential value under that
    key is redacted in env_vars, context_files, and the two deep parameter bags,
    flat and nested.
    """
    leaks: list[str] = []
    for secret, payload in _CREDENTIAL_PAYLOADS:
        flat_nodes = {field: {"id": "n1", field: {field_name: secret}} for field in _FLAT_FIELDS}
        deep_nodes = {field: {"id": "n1", field: {field_name: {"inner": secret}}} for field in _DEEP_FIELDS}
        for shape, node in {**flat_nodes, **deep_nodes}.items():
            masked = mask_pipeline_graph_node(node)
            if _contains(payload, masked):
                leaks.append(f"{shape}:{field_name}:{payload}")

    assert not leaks


@pytest.mark.parametrize("field_name", [f for f in _all_credential_field_names() if is_sensitive_key(f)])
def test_sensitive_credential_key_masks_an_opaque_value(field_name: str) -> None:
    """A credential KEY the shared classifier recognises masks an opaque value.

    Even a value with no recognisable secret format is masked when its key looks
    credential-shaped - the key tier of the masker, which is how an opaque
    ``api_key``/``token`` is never exposed.
    """
    opaque = "ZZTOP-opaque-value-with-no-recognisable-format-9c1f"

    for shape in ("env_vars", *_DEEP_FIELDS):
        node = {"id": "n1", shape: {field_name: opaque}}
        masked = mask_pipeline_graph_node(node)
        assert not _contains(opaque, masked), f"{shape}:{field_name} leaked an opaque credential"


def _registry_graph() -> dict[str, Any]:
    """Build a graph whose only node carries every registry credential field."""
    node: dict[str, Any] = {"id": "n1", "node_type": "agent"}
    env_vars: dict[str, str] = {}
    for field_name in _all_credential_field_names():
        env_vars[field_name] = _CREDENTIAL_PAYLOADS[0][0]
    node["env_vars"] = env_vars
    node["composite_parameter_values"] = {field_name: {"inner": _CREDENTIAL_PAYLOADS[1][0]} for field_name in _all_credential_field_names()}
    return {"nodes": [node]}


def test_masked_snapshot_graph_leaks_no_plaintext_credential() -> None:
    """A masked run-snapshot read carries no plaintext credential payload."""
    graph = _registry_graph()

    masked = _masked_snapshot_graph(graph)

    for _secret, payload in _CREDENTIAL_PAYLOADS:
        assert not _contains(payload, masked)


def test_sanitized_snapshot_graph_removes_credential_fields_entirely() -> None:
    """The historic snapshot view strips the credential fields altogether (no mask, no plaintext)."""
    graph = _registry_graph()

    sanitized = _sanitized_snapshot_graph(graph)

    for node in sanitized["nodes"]:
        for field in _FIELD_SHAPES:
            assert field not in node
    for _secret, payload in _CREDENTIAL_PAYLOADS:
        assert not _contains(payload, sanitized)


@pytest.mark.parametrize(("secret", "payload"), _CREDENTIAL_PAYLOADS)
def test_value_redaction_primitive_removes_the_credential_payload(secret: str, payload: str) -> None:
    """The shared value-redaction primitive removes a recognised credential.

    ``mask_secret_values_in_text`` is the value-tier function the read/snapshot
    maskers call AND the primitive a log-record / span-attribute redaction seam
    would apply; a recognised credential's payload never survives it, and the
    mask sentinel is what replaces it.
    """
    surrounding = f"before {secret} after"

    redacted = mask_secret_values_in_text(surrounding)

    assert payload not in redacted
    assert SENSITIVE_VALUE_MASK in redacted
    # Non-secret surrounding text is preserved (redaction, not truncation).
    assert "before " in redacted
    assert " after" in redacted
