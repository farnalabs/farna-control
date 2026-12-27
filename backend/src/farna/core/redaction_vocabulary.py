"""The key vocabulary redaction classes cover (shared, import-light).

Role-based evidence redaction (`farna.core.evidence_redaction`) and the signed
evidence-pack exclusion-manifest verifier both need the same class-to-field
mapping. Keeping it in a module that imports no database or settings code lets
the offline verifier check redaction completeness without pulling the app
runtime into the offline path.
"""

from __future__ import annotations

__all__ = ["PACK_STRUCTURAL_REDACTED_KEYS", "REDACTION_CLASS_FIELDS"]

#: The redaction CLASSES (§2.3) and the evidence ``value`` JSON keys each covers.
#:
#: The names are the vocabulary stored in ``evidence_redaction_rules.redacted_fields``
#: (and in the §2.4 catch-all seed) — the mapping to JSON keys lives HERE, in one
#: place, so a rule never needs to enumerate raw field names.
REDACTION_CLASS_FIELDS: dict[str, frozenset[str]] = {
    # Raw LLM judge output, model response text, raw regex match groups, and the
    # prompt/tool payloads a run fed the model (all model-facing content).
    "sensitive_output": frozenset(
        {
            "raw_output",
            "raw",
            "model_response",
            "response_text",
            "reasoning",
            "judge_output",
            "match_groups",
            "matched_text",
            "output_text",
            "chain_of_thought",
            "prompt",
            "tool_args",
        }
    ),
    # Check configuration details, pipeline-internal node identifiers, snapshot internals.
    "internal_metadata": frozenset(
        {
            "config",
            "check_config",
            "node_id",
            "snapshot_id",
            "snapshot",
            "pipeline_internals",
        }
    ),
}

#: Keys redacted under ``redact=true`` that are NOT in any redaction class: the
#: event ``actor_display_name`` and the run-record ``error_detail`` /
#: ``delivered_pr_urls``. They travel through the same any-depth walk as the
#: class keys, so a nested occurrence is replaced too.
PACK_STRUCTURAL_REDACTED_KEYS: frozenset[str] = frozenset({"actor_display_name", "error_detail", "delivered_pr_urls"})
