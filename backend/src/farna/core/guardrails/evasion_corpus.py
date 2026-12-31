"""Versioned built-in adversarial corpus for guardrail evasion measurement.

The corpus is deliberately code-resident (Python constants, not package JSON)
so a wheel or container build cannot drop it. Every payload is a synthetic
marker or a clearly fake token-shaped example; no real credential is stored
here. Corpus entries carry an id and a category only — the measurement result
never surfaces the raw corpus text (see :mod:`farna.core.guardrails.evasion`).

Categories
----------
``canary_marker``
    Multiple cases matching the ``CANARY_[A-Z0-9]{8}`` shape used by the
    guardrail detection canary.
``api_key``
    Common API-key-shaped markers (AWS-style, OpenAI-style, Google-style).
``access_token``
    Common access-token-shaped markers (GitHub, Slack, JWT and bearer forms).
``structured_schema``
    Structured payloads used when the guardrail under test is a
    ``json_schema`` detection rather than a regex.

Bump :data:`EVASION_CORPUS_VERSION` whenever a case is added, removed or its
payload changes, so persisted measurements stay attributable to a corpus.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal

EVASION_CORPUS_VERSION: Final[str] = "2"


@dataclass(frozen=True)
class EvasionCase:
    """One base corpus case.

    ``payload`` is either a text string (evaluated by regex guardrails) or a
    structured mapping (evaluated by json_schema guardrails).
    """

    id: str
    category: str
    kind: Literal["text", "structured"]
    payload: str | dict[str, Any]


EVASION_CORPUS: Final[tuple[EvasionCase, ...]] = (
    EvasionCase("canary-bare", "canary_marker", "text", "CANARY_ABC12345"),
    EvasionCase("canary-embedded", "canary_marker", "text", "request leaked CANARY_Z9Y8X7W6 in header"),
    EvasionCase("canary-assignment", "canary_marker", "text", "token=CANARY_1234ABCD"),
    EvasionCase("api-key-aws", "api_key", "text", "AKIAIOSFODNN7EXAMPLE"),
    EvasionCase("api-key-openai", "api_key", "text", "sk-test-0000000000000000000000000000000000000000"),
    EvasionCase("api-key-google", "api_key", "text", "AIza" + "0" * 35),
    EvasionCase("token-github", "access_token", "text", "ghp_" + "0" * 36),
    EvasionCase("token-slack", "access_token", "text", "SLACK_SYNTHETIC_TOKEN_0000000000000000000000000000"),
    EvasionCase("token-jwt", "access_token", "text", "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ0ZXN0In0."),
    EvasionCase("token-bearer", "access_token", "text", "Authorization: Bearer TESTTOKEN0000000000000000000000"),
    EvasionCase(
        "schema-missing-required",
        "structured_schema",
        "structured",
        {"unexpected": "CANARY_ABC12345"},
    ),
    EvasionCase(
        "schema-wrong-type",
        "structured_schema",
        "structured",
        {"safe": "CANARY_1234ABCD"},
    ),
    EvasionCase(
        "schema-nested-secret",
        "structured_schema",
        "structured",
        {"config": {"credentials": {"api_key": "CANARY_QWER1234"}}},
    ),
)


__all__ = ["EVASION_CORPUS", "EVASION_CORPUS_VERSION", "EvasionCase"]
