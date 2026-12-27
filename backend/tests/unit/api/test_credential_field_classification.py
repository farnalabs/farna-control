"""FAR-3207: every credential field the connector-type registry declares is
either classified as sensitive by the shared key classifier, or explicitly
proven to be an identifier (not a secret) that must stay readable.

The connector-type registry (``core.library.integrations.definitions``) is the
single source of truth for the credential keys a connector type consumes. The
shared key classifier (:func:`farna.core.secret_patterns.is_sensitive_key`) is
the key tier every read masker uses — the graph read, the run snapshot, the
node-output read, the connector config read, the workflow export and the CLI
plan all gate on it. If a credential-bearing field name is NOT classified, its
value is masked only when the VALUE matches a secret-format pattern, so an
opaque credential blob (a base64 kubeconfig / docker config / client
certificate, a service-account JSON with a private key) survives unmasked.

This module pins both directions so the gap cannot silently reopen as connectors
are added:

- every registry credential field is either ``is_sensitive_key``-True or on the
  identifier allowlist (:data:`_IDENTIFIER_CREDENTIAL_FIELDS`) — a new opaque
  credential field fails here until it is classified;
- the identifier fields stay UNclassified (masking a username / email / header
  name would break usability).
"""

from __future__ import annotations

import pytest

from farna.api.middleware.sensitive_mask import mask_config_json, mask_pipeline_graph_node
from farna.core.library.integrations import __all__ as _integration_exports
from farna.core.library.integrations import definitions
from farna.core.secret_patterns import (
    SENSITIVE_CREDENTIAL_FIELD_NAMES,
    SENSITIVE_VALUE_MASK,
    is_sensitive_key,
)

# Credential-field names the registry declares that are IDENTIFIERS, not secrets:
# a username / email / auth-mode / placement / name, never a credential value.
# They are deliberately left unmasked — masking them would hide non-secret data
# an operator needs to read (e.g. the basic-auth username, the API-key header
# name). This is the "proven opaque-safe" side of the FAR-3207 decision; a new
# credential field that is NOT listed here and is NOT classified fails the
# load-bearing test below.
_IDENTIFIER_CREDENTIAL_FIELDS = frozenset(
    {
        "username",  # basic-auth / Confluence / Jenkins account name
        "email",  # Jira account email
        "auth_mode",  # enum: bearer | api_key | basic
        "in",  # enum: header | query (API-key placement)
        "header_name",  # the header NAME an API key is sent under, not the key
        "query_param_name",  # the query-param NAME an API key is sent under, not the key
        "registry_username",  # container-registry account name
        "basic_auth_user",  # Prometheus basic-auth username
    }
)

# An opaque credential value with NO recognisable secret format — exactly the
# shape the value-pattern tier cannot catch (a base64 kubeconfig / docker config
# / client certificate). Only the key tier can mask it.
_OPAQUE_BLOB = "eyJhdXRocyI6eyJyZWdpc3RyeSI6eyJhdXRoIjoiYWRtaW46aHVudGVyMiJ9fX0="


def _registry_credential_field_names() -> list[str]:
    """Every distinct credential-field name the registry declares, sorted.

    Enumerated from the canonical integration definitions (never a hard-coded
    list) so a newly registered connector's credential fields are swept
    automatically.
    """
    names: set[str] = set()
    for export_name in _integration_exports:
        definition = getattr(definitions, export_name)
        names.update((definition.get("credential_fields") or {}).keys())
    return sorted(names)


_ALL_FIELD_NAMES = _registry_credential_field_names()


def test_registry_declares_credentials() -> None:
    """Guard: the registry is enumerable and non-empty, so the sweep below cannot
    pass vacuously over an empty (or accidentally unimportable) registry."""
    assert _ALL_FIELD_NAMES
    # A floor keeps a registry regression from turning the sweep into a no-op
    # (the registry declares 26 distinct credential names at the time of FAR-3207).
    assert len(_ALL_FIELD_NAMES) >= 20


@pytest.mark.parametrize("field_name", _ALL_FIELD_NAMES)
def test_every_credential_field_is_classified_sensitive_or_proven_identifier(field_name: str) -> None:
    """LOAD-BEARING (FAR-3207): a connector type that declares a credential field
    which is neither sensitive-classified nor a proven identifier fails here — the
    gap cannot silently reopen as connectors are added.

    Remediation on failure: if the field carries an opaque credential blob, add
    it to ``SENSITIVE_CREDENTIAL_FIELD_NAMES`` in
    ``farna/credential_redaction.py`` (re-exported by
    ``farna/core/secret_patterns.py``); if it is genuinely an identifier, add it
    to ``_IDENTIFIER_CREDENTIAL_FIELDS`` with a one-line reason.
    """
    assert is_sensitive_key(field_name) or field_name in _IDENTIFIER_CREDENTIAL_FIELDS, f"registry credential field {field_name!r} is neither sensitive-classified nor a proven identifier. Classify it as a sensitive credential field, or add it to _IDENTIFIER_CREDENTIAL_FIELDS with a reason."


@pytest.mark.parametrize("field_name", sorted(_IDENTIFIER_CREDENTIAL_FIELDS))
def test_identifier_credential_fields_are_not_classified_sensitive(field_name: str) -> None:
    """The identifier allowlist must stay out of the sensitive classifier: masking
    a username / email / header name would hide non-secret data and break usability."""
    assert is_sensitive_key(field_name) is False


@pytest.mark.parametrize("field_name", sorted(SENSITIVE_CREDENTIAL_FIELD_NAMES))
def test_opaque_credential_blob_is_masked_in_a_config_read(field_name: str) -> None:
    """Prove-the-fix: an opaque credential blob under one of the registry's blob
    field names is masked by the key tier — before FAR-3207 the value survived
    unmasked because no substring pattern matched the field name."""
    assert mask_config_json({field_name: _OPAQUE_BLOB}) == {field_name: SENSITIVE_VALUE_MASK}


@pytest.mark.parametrize("field_name", sorted(SENSITIVE_CREDENTIAL_FIELD_NAMES))
def test_opaque_credential_blob_is_masked_in_a_graph_read(field_name: str) -> None:
    """The graph-read masker (env_vars key tier) masks the same opaque blob — the
    surface a pipeline author would hit configuring a k8s / docker / gcp
    integration inline on a node."""
    masked = mask_pipeline_graph_node({"id": "n1", "env_vars": {field_name: _OPAQUE_BLOB}})
    assert masked["env_vars"] == {field_name: SENSITIVE_VALUE_MASK}


@pytest.mark.parametrize("variant", ["DOCKER_CONFIG", "docker-config", "docker config", "Kubeconfig_Data"])
def test_blob_key_classification_is_case_and_separator_insensitive(variant: str) -> None:
    """The canonical classifier normalises case and dash/space separators before
    the exact-name match, so every spelling of a blob field is masked."""
    assert is_sensitive_key(variant) is True


@pytest.mark.parametrize("field_name", sorted(_IDENTIFIER_CREDENTIAL_FIELDS))
def test_identifier_value_is_not_masked_in_a_config_read(field_name: str) -> None:
    """Usability guard: an identifier value stays readable (not masked)."""
    value = "example-identifier"
    assert mask_config_json({field_name: value}) == {field_name: value}
