"""Unit tests for the error-code registry (agent-failure UX, phase 1).

Covers registry integrity (every legacy alias resolves to a registered dotted
code), the ``map_legacy_code`` / ``class_for`` / ``is_retryable`` lookups, the
``harness.unknown`` fallback for unmapped codes, and the shared
``sanitize_error_text`` / ``present_error`` read-surface helpers.
"""

from importlib import import_module

import pytest

from farna.core.pipeline_engine.error_codes import (
    ERROR_CODE_REGISTRY,
    KNOWN_FIXES,
    LEGACY_ALIASES,
    canonicalize_error_code_for_write,
    canonicalize_error_for_write,
    class_for,
    error_code_map_conflicts,
    exception_error_code,
    expand_code_variants,
    is_check_blocked_code,
    is_retryable,
    known_error_codes,
    map_legacy_code,
    match_known_fixes,
    present_error,
    resolve_known_error_code,
    sanitize_error_text,
)


def test_all_legacy_aliases_resolve_to_registered_codes():
    """Every alias points at a dotted code that actually exists in the registry."""
    assert LEGACY_ALIASES
    for legacy, dotted in LEGACY_ALIASES.items():
        assert dotted in ERROR_CODE_REGISTRY, f"{legacy!r} -> {dotted!r} not registered"


def test_core_registry_entries_present_with_expected_attributes():
    """The phase-1 minimum set is present with the right class/severity."""
    agent_failed = ERROR_CODE_REGISTRY["agent.failed"]
    assert agent_failed.error_class == "agent"
    assert agent_failed.retryable is False
    assert agent_failed.alert_severity == "critical"
    assert ERROR_CODE_REGISTRY["agent.no_op"].alert_severity == "warning"
    assert ERROR_CODE_REGISTRY["agent.stall"].alert_severity == "warning"
    assert ERROR_CODE_REGISTRY["contract.schema"].error_class == "contract"
    assert ERROR_CODE_REGISTRY["harness.unknown"].error_class == "harness"


def test_provider_codes_present_with_expected_attributes():
    """Provider codes classify as ``provider``; transient ones are retryable."""
    unavailable = ERROR_CODE_REGISTRY["provider.unavailable"]
    assert unavailable.error_class == "provider"
    assert unavailable.retryable is True
    assert unavailable.alert_severity == "warning"
    auth = ERROR_CODE_REGISTRY["provider.authentication"]
    assert auth.error_class == "provider"
    assert auth.retryable is False
    assert auth.alert_severity == "critical"
    rate_limited = ERROR_CODE_REGISTRY["provider.rate_limited"]
    assert rate_limited.error_class == "provider"
    assert rate_limited.retryable is True
    connection = ERROR_CODE_REGISTRY["provider.connection"]
    assert connection.error_class == "provider"
    assert connection.retryable is True
    # FAR-2006: a 402 is an account-funding refusal — permanent like auth.
    billing = ERROR_CODE_REGISTRY["provider.billing"]
    assert billing.error_class == "provider"
    assert billing.retryable is False
    assert billing.alert_severity == "critical"


def test_provider_aliases_resolve_to_provider_class():
    assert class_for("RateLimitError") == "provider"


def test_class_for_unknown_missing_registry_entry(monkeypatch):
    """An unmapped code resolves through harness.unknown to the harness class."""
    assert class_for("nonexistent.code") == "harness"
    # When the resolved code is missing from the registry entirely, the class
    # tag falls back to "unknown" (the registry entry itself is absent).
    monkeypatch.setattr("farna.core.pipeline_engine.error_codes.map_legacy_code", lambda _c: "totally.missing")
    assert class_for("anything") == "unknown"


def test_is_retryable_unknown_missing_registry_entry(monkeypatch):
    """Unmapped codes default to the harness.unknown retryable value (False)."""
    assert is_retryable("nonexistent.code") is False
    # A code missing from the registry entirely defaults to False too.
    monkeypatch.setattr("farna.core.pipeline_engine.error_codes.map_legacy_code", lambda _c: "totally.missing")
    assert is_retryable("anything") is False


def test_map_legacy_code_legacy_aliases():
    """Legacy codes map to their dotted equivalents per §3.2."""
    assert map_legacy_code("executor_stalled") == "agent.stall"
    assert map_legacy_code("node_timeout") == "node.timeout"
    assert map_legacy_code("TimeoutError") == "node.timeout"
    assert map_legacy_code("executor_superseded") == "run.superseded"
    assert map_legacy_code("output_rejected") == "contract.schema"
    assert map_legacy_code("runaway") == "node.runaway"
    assert map_legacy_code("runaway.tokens_exceeded") == "node.runaway"
    assert map_legacy_code("node_cancelled") == "node.cancelled"
    # check-rename (ADR 075): the legacy snake-case spellings ``eval_blocked`` /
    # ``eval_suite_blocked`` are KEPT as inbound aliases because historical
    # ``runs.error_code`` rows carry them (append-only, never rewritten); they
    # canonicalize to the new dotted ``check.blocked``. The current raw spelling
    # ``check_blocked`` must canonicalize the same way.
    assert map_legacy_code("check_blocked") == "check.blocked"
    assert map_legacy_code("eval_blocked") == "check.blocked"
    assert map_legacy_code("eval_suite_blocked") == "check.blocked"
    assert map_legacy_code("configuration_error") == "config.error"
    assert map_legacy_code("OperationalError") == "harness.db.connection_lost"
    assert map_legacy_code("TypeError") == "harness.state_serialization"
    assert map_legacy_code("RateLimitError") == "provider.rate_limited"
    assert map_legacy_code("ProviderUnavailableError") == "provider.unavailable"
    assert map_legacy_code("AuthenticationError") == "provider.authentication"
    assert map_legacy_code("APIConnectionError") == "provider.connection"


def test_map_legacy_code_dotted_passthrough():
    """Already-dotted registry codes pass through unchanged."""
    assert map_legacy_code("agent.failed") == "agent.failed"
    assert map_legacy_code("node.timeout") == "node.timeout"
    assert map_legacy_code("harness.unknown") == "harness.unknown"


def test_check_blocked_variants_and_guard_accept_current_and_legacy_spellings():
    assert {"check.blocked", "check_blocked", "eval_blocked", "eval_suite_blocked"} <= expand_code_variants("check.blocked")
    assert is_check_blocked_code("check_blocked") is True
    assert is_check_blocked_code("eval_blocked") is True
    assert is_check_blocked_code("eval_suite_blocked") is True
    assert is_check_blocked_code("check.blocked") is True
    assert is_check_blocked_code("check_failed") is False
    assert is_check_blocked_code(None) is False


def test_hitl_review_terminalizer_codes_map_to_their_own_hitl_entries():
    """The raw terminalizer codes written by cron_helpers must canonicalize.

    ``_terminalize_expired_hitl_reviews`` writes ``hitl_review_expired``
    (FAR-648) and ``_terminalize_hitl_review_missing`` writes
    ``hitl_review_missing`` (FAR-721) straight into ``runs.error_code``.
    Both must resolve to their own ``hitl.*`` registry entry — never the
    ``harness.unknown`` fallback (which presented as "Unknown error" and
    bucketed them out of the hitl cancel class in analytics).
    """
    assert map_legacy_code("hitl_review_missing") == "hitl.review_missing"
    assert map_legacy_code("hitl_review_missing") != "harness.unknown"
    assert map_legacy_code("hitl_review_expired") == "hitl.review_expired"
    assert map_legacy_code("hitl.review_missing") == "hitl.review_missing"
    missing = ERROR_CODE_REGISTRY["hitl.review_missing"]
    assert missing.error_class == "hitl"
    assert missing.retryable is False
    assert missing.alert_severity is None
    assert class_for("hitl_review_missing") == "hitl"
    assert "hitl_review_missing" in known_error_codes()
    assert "hitl.review_missing" in expand_code_variants("hitl_review_missing")


def test_hitl_approval_stale_code_is_registered_not_unknown():
    """FAR-2837: the revision-bound-approval terminal code is registered.

    The executor raises ``ApprovalRevisionStaleError`` and terminalises with
    ``error_code="hitl.approval_stale"``. It must resolve to its own ``hitl``
    registry entry - never the ``harness.unknown`` fallback, which presented as
    "Unknown error" / "Unclassified harness failure" and bucketed the run into
    the unknown analytics bucket instead of the intended re-trigger guidance.
    """
    spec = ERROR_CODE_REGISTRY["hitl.approval_stale"]
    assert spec.error_class == "hitl"
    assert spec.retryable is False
    assert spec.alert_severity is None
    assert spec.guidance
    assert map_legacy_code("hitl.approval_stale") == "hitl.approval_stale"
    assert map_legacy_code("hitl.approval_stale") != "harness.unknown"
    assert class_for("hitl.approval_stale") == "hitl"
    assert "hitl.approval_stale" in known_error_codes()
    assert "hitl.approval_stale" in expand_code_variants("hitl.approval_stale")
    code, _detail = present_error("hitl.approval_stale", "revision moved", 5000)
    assert code == "hitl.approval_stale"


def test_age_gate_no_progress_code_is_registered_not_supersede():
    """FAR-1329: the age-bound terminalizer writes its OWN truthful code.

    ``_terminalize_mid_graph_wedges`` matches ``status='running' AND
    dispatcher='saq' AND started_at < now() - 135min`` — an AGE gate whose
    predicate never compares runs. It used to stamp the legacy
    ``executor_superseded`` code, which rendered as ``run.superseded`` /
    "Superseded by a newer run." and sent a full investigation down the wrong
    path (run 03721c8e: three runs, all zero-node, all falsely "superseded").
    The raw code it now writes must be registered in the SAME change (a
    closed vocabulary — an unregistered spelling resolves to
    ``harness.unknown`` / "Unknown error"), while a GENUINELY superseded run
    (the executor's ``SupersededNodeError`` path) keeps ``run.superseded``.
    """
    assert map_legacy_code("no_progress") == "run.no_progress"
    assert map_legacy_code("no_progress") != "harness.unknown"
    spec = ERROR_CODE_REGISTRY["run.no_progress"]
    assert spec.error_class == "run"
    assert spec.retryable is False
    assert class_for("no_progress") == "run"
    assert "no_progress" in known_error_codes()
    assert "run.no_progress" in expand_code_variants("no_progress")
    # The genuine supersede vocabulary is untouched.
    assert map_legacy_code("executor_superseded") == "run.superseded"


def test_map_legacy_code_unknown_and_none_fall_back_to_harness_unknown():
    """Unmapped codes and None resolve to the harness.unknown fallback."""
    assert map_legacy_code("some_mystery_code") == "harness.unknown"
    assert map_legacy_code(None) == "harness.unknown"
    assert map_legacy_code("") == "harness.unknown"


def test_class_for_known_and_legacy_codes():
    assert class_for("agent.failed") == "agent"
    assert class_for("executor_stalled") == "agent"
    assert class_for("node_timeout") == "node"
    assert class_for("node.timeout") == "node"
    assert class_for("output_rejected") == "contract"
    assert class_for("connector.invalid_key") == "connector"
    assert class_for("eval_blocked") == "check"
    assert class_for("configuration_error") == "config"


def test_class_for_unmapped_code_returns_harness():
    """An unmapped legacy code resolves through harness.unknown -> 'harness'."""
    assert class_for("unknown_legacy_code") == "harness"


def test_is_retryable_defaults():
    """Non-retryable by default for work-truth / permanent codes."""
    assert is_retryable("agent.failed") is False
    assert is_retryable("agent.no_op") is False
    assert is_retryable("agent.stall") is False
    assert is_retryable("contract.schema") is False
    assert is_retryable("node.runaway") is False
    assert is_retryable("connector.invalid_key") is False
    assert is_retryable("connector.permission") is False
    assert is_retryable("unknown_code") is False
    assert is_retryable(None) is False


def test_is_retryable_transient_codes_true():
    """Harness/sandbox/connector-transient codes are retryable per §3.2."""
    for code in (
        "node.timeout",
        "node_timeout",  # via alias
        "harness.db.connection_lost",
        "harness.sdk_task_cancelled",
        "harness.worker_failed",
        "harness.dispatch_failed",
        "harness.executor_failed",
        "harness.gate_creation_failed",
        "sandbox.no_output_json",
        "sandbox.spawn",
        "sandbox.network",
        "connector.network",
        "connector.rate_limit",
    ):
        assert is_retryable(code) is True, code


@pytest.mark.parametrize(
    "code",
    [
        "harness.executor_failed",
        "harness.dispatch_failed",
        "harness.heartbeat_stale",
    ],
)
def test_transient_infrastructure_harness_codes_capped_at_two_executions(code: str):
    """FAR-3653: the transient infrastructure harness classes stay RETRYABLE
    and carry a two-execution class cap (exactly one retry)."""
    spec = ERROR_CODE_REGISTRY[code]
    assert spec.retryable is True
    assert spec.max_attempts == 2


def test_worker_lost_is_bounded_by_the_pipeline_lost_run_policy_not_a_class_cap():
    """FAR-1626: lost_run_policy and lost_run_requeue_limit (1..5) are the
    requeue authority for harness.worker_lost; the code stays retryable but
    carries no second global cap."""
    spec = ERROR_CODE_REGISTRY["harness.worker_lost"]
    assert spec.retryable is True
    assert spec.max_attempts is None


def test_attempt_cap_is_only_on_the_enumerated_transient_classes():
    """FAR-3653 + FAR-1626: the cap set excludes harness.worker_lost, whose
    bound is the per-pipeline lost-run policy."""
    capped = {code for code, spec in ERROR_CODE_REGISTRY.items() if spec.max_attempts is not None}
    assert capped == {
        "harness.executor_failed",
        "harness.dispatch_failed",
        "harness.heartbeat_stale",
        "sandbox.no_output_json",
        "agent.stall",
    }


def test_agent_stall_is_capped_without_becoming_retryable():
    """The stall watchdog kill class carries a two-execution cap and stays
    registry non-retryable."""
    spec = ERROR_CODE_REGISTRY["agent.stall"]
    assert spec.retryable is False
    assert spec.max_attempts == 2


def test_non_idempotent_suppression_is_dispatch_site_guard():
    """FAR-295 (merged with #1587): the non-idempotent retry suppression is
    enforced at the executor dispatch site via the graph_idempotent guard, not
    by a dedicated registry code. ``node_cancelled`` stays retryable in the
    registry (policy-level), and the executor guard is what prevents the
    re-dispatch of a run whose graph contains a node with ``idempotent: false``."""
    from farna.core.pipeline_engine.executor import _graph_is_idempotent

    assert _graph_is_idempotent({"nodes": [{"id": "node-a", "idempotent": False}]}) is False
    assert is_retryable("node_cancelled") is True
    assert "harness.non_idempotent" not in ERROR_CODE_REGISTRY


def test_is_retryable_provider_transient_codes():
    """Transient provider codes are retryable; authentication is permanent."""
    assert is_retryable("provider.unavailable") is True
    assert is_retryable("provider.rate_limited") is True
    assert is_retryable("provider.connection") is True
    assert is_retryable("provider.authentication") is False
    assert is_retryable("provider.billing") is False
    # Raw class names resolve through the aliases to the same defaults.
    assert is_retryable("RateLimitError") is True
    assert is_retryable("ProviderUnavailableError") is True
    assert is_retryable("APIConnectionError") is True
    assert is_retryable("AuthenticationError") is False


def test_expand_code_variants_dotted_input_returns_raw_variants():
    """A dotted input expands to every legacy alias that maps to it."""
    assert expand_code_variants("harness.worker_failed") == {"harness.worker_failed", "task_failure"}
    assert expand_code_variants("agent.stall") == {"agent.stall", "executor_stalled"}
    assert expand_code_variants("node.timeout") == {"node.timeout", "node_timeout", "TimeoutError"}


def test_expand_code_variants_legacy_input_includes_canonical():
    """A legacy input expands to its canonical dotted code and all its aliases."""
    assert expand_code_variants("task_failure") == {"harness.worker_failed", "task_failure"}
    assert "RateLimitError" in expand_code_variants("RateLimitError")
    assert "provider.rate_limited" in expand_code_variants("RateLimitError")


def test_expand_code_variants_unmapped_self_only():
    """An unmapped code has no other spellings."""
    assert expand_code_variants("some_mystery_code") == {"some_mystery_code", "harness.unknown"}


def test_known_error_codes_is_registry_plus_aliases():
    """known_error_codes() is exactly the union of registry keys and aliases."""
    assert known_error_codes() == set(ERROR_CODE_REGISTRY) | set(LEGACY_ALIASES)


def test_known_error_codes_complement_is_the_unknown_fallback_set():
    # The analytics "Unknown error" slice shows every raw code whose
    # map_legacy_code falls back to harness.unknown — precisely the codes NOT
    # in known_error_codes(). Known spellings (dotted, legacy, raw class names)
    # resolve to a known canonical; unmapped lowercase spellings resolve to
    # harness.unknown and unmapped raw exception class shapes resolve to the
    # same harness.executor_failed fallback the write boundary uses.
    known = known_error_codes()
    for code in ("task_failure", "executor_stalled", "agent.failed", "RateLimitError", "harness.unknown"):
        assert code in known
        assert map_legacy_code(code) != "harness.unknown" or code == "harness.unknown"
    for code in ("ValueError", "ConnectionRefusedError", "SomeMysteryError"):
        assert code not in known
        assert map_legacy_code(code) == "harness.executor_failed"
    assert map_legacy_code("some_mystery_code") == "harness.unknown"


def test_known_error_codes_unknown_slice_excludes_harness_unknown_literal():
    # bucket_rows maps a raw literal "harness.unknown" row into the unknown
    # slice (registry passthrough), so the aggregate filter must NOT exclude it
    # — consumers subtract "harness.unknown" from the exclude set. Every other
    # known spelling IS excluded.
    exclude = known_error_codes() - {"harness.unknown"}
    assert "harness.unknown" not in exclude
    assert "task_failure" in exclude
    assert "executor_stalled" in exclude
    assert "agent.failed" in exclude


# ---------------------------------------------------------------------------
# sanitize_error_text / present_error (P4)
# ---------------------------------------------------------------------------


def test_sanitize_is_noop_for_clean_strings():
    """Clean strings pass through verbatim — including the strings pinned by
    the MCP/API tests ("run likely hung", "LLM provider returned 429 ...")."""
    assert sanitize_error_text("run likely hung") == "run likely hung"
    assert sanitize_error_text("LLM provider returned 429 Too Many Requests") == ("LLM provider returned 429 Too Many Requests")
    assert not sanitize_error_text("")
    assert not sanitize_error_text(None)


def test_sanitize_redacts_secret_patterns():
    assert "<redacted>" in sanitize_error_text("Bearer tok1234567890")
    assert "Bearer" not in sanitize_error_text("Bearer tok1234567890")
    assert "<redacted>" in sanitize_error_text("key sk-abcdefghijkl1234567890 here")
    assert "sk-abcdefghijkl1234567890" not in sanitize_error_text("key sk-abcdefghijkl1234567890 here")
    assert "<redacted>" in sanitize_error_text("ghp_abcdefghijklmnopqrstuvwxyz12")
    assert "ghp_abcdefghijklmnopqrstuvwxyz12" not in sanitize_error_text("ghp_abcdefghijklmnopqrstuvwxyz12")
    assert "<redacted>" in sanitize_error_text("AKIAABCDEFGHIJKLMNOP")
    assert "<redacted>" in sanitize_error_text("postgres://user:supersecret@localhost/db")


def test_sanitize_redacts_hyphenated_sk_key_shapes():
    """FAR-613: the ``sk-`` redaction body class must include ``-`` so the
    hyphenated vendor segments match. The current OpenAI key shapes run
    ``sk-proj-…`` / ``sk-svcacct-…`` / ``sk-None-…`` and OpenRouter runs
    ``sk-or-v1-…`` — a plain-alphanumeric body stops at the first hyphen and
    leaked these unredacted (now load-bearing: FAR-613 persists briefing
    excerpts through this sanitizer)."""
    for key in (
        "sk-proj-abcdefghij1234567890",
        "sk-svcacct-abcdefghij1234567890",
        "sk-None-abcdefghij1234567890",
        "sk-or-v1-abcdefghij1234567890",
    ):
        sanitized = sanitize_error_text(f"key {key} here")
        assert "<redacted>" in sanitized, key
        assert key not in sanitized, key


def test_sanitize_sk_pattern_keeps_short_innocuous_strings():
    """The hyphenated body class does not widen the match surface onto short
    innocuous strings — the canonical 20-char minimum still applies to the
    whole body."""
    assert sanitize_error_text("sk-1.5-turbo mode") == "sk-1.5-turbo mode"
    assert sanitize_error_text("sk-or v1 short") == "sk-or v1 short"
    assert sanitize_error_text("sk-abcdefghijkl1234") == "sk-abcdefghijkl1234"


def test_sanitize_redacts_anthropic_underscore_key_tail():
    """The canonical Anthropic ``sk-ant-`` shape consumes an underscore body in
    full — no ``_SECRETTAIL`` suffix survives the redaction."""
    secret = "sk-ant-api03-" + ("a" * 30) + "_SECRETTAIL"
    sanitized = sanitize_error_text(f"key {secret} here")
    assert "<redacted>" in sanitized
    assert "_SECRETTAIL" not in sanitized
    assert "sk-ant-api03" not in sanitized


def test_sanitize_redacts_basic_auth_and_keeps_benign_basic_prose():
    """The sanitizer now derives from the canonical list, so Basic-auth
    credentials are masked while benign ``Basic <word>`` prose is preserved."""
    sanitized = sanitize_error_text("Authorization: Basic Zm9vOmJhcg==")
    assert "<redacted>" in sanitized
    assert "Zm9vOmJhcg==" not in sanitized
    assert sanitize_error_text("HTTP Basic Authentication required") == "HTTP Basic Authentication required"
    assert sanitize_error_text("Basic Settings") == "Basic Settings"


def test_sanitize_long_benign_url_and_email_text_is_not_over_redacted():
    """A long text with a plain URL, prose and an email must not collapse to a
    mask before the email domain (contiguous credential token only)."""
    text = "https://example.com " + ("prose " * 900) + "user@example.com"
    assert sanitize_error_text(text, limit=None) == text


def test_sanitize_does_not_over_redact_hyphenated_prose():
    """The token-start boundary keeps ordinary hyphenated words whose letters
    contain ``sk-`` (task-orchestration, risk-assessment, Ask-the-...) intact."""
    for text in (
        "The task-orchestration-pipeline handles retries.",
        "Run the risk-assessment-and-mitigation plan.",
        "Ask-the-orchestrator-to-continue with the rollout.",
    ):
        assert sanitize_error_text(text) == text


def test_sanitize_still_redacts_real_sk_and_rk_shapes_at_token_start():
    for key in (
        "sk-abcdefghijkl1234567890",
        "sk-proj-abcdefghij1234567890",
        "sk-or-v1-abcdefghij1234567890",
        "sk_live_abcdefghij1234567890",
        "rk_live_abcdefghij1234567890",
    ):
        sanitized = sanitize_error_text(f"key {key} here")
        assert "<redacted>" in sanitized, key
        assert key not in sanitized, key


def test_sanitize_still_redacts_secrets_after_identifier_separators_and_prefixed_labels():
    cases = (
        ("prefix_sk-proj-abcdefghij1234567890", "sk-proj-abcdefghij1234567890"),
        ("MY_N8N_API_KEY=" + ("H" * 24), "H" * 24),
        ("APP_SENTRY_AUTH_TOKEN=" + ("J" * 34), "J" * 34),
        ("MY_DD-API-KEY: " + ("a1" * 16), "a1" * 16),
    )
    for text, secret in cases:
        sanitized = sanitize_error_text(text)
        assert "<redacted>" in sanitized, text
        assert secret not in sanitized, text


def test_sanitize_redacts_filler_adjacent_secrets():
    """FAR-3421: a token immediately preceded by an alphanumeric filler char
    must still be redacted — the token-start boundary applies only to the
    hyphenated ``sk-`` family, never to non-hyphenating prefixes."""
    cases = (
        ("x" * 10 + "github_pat_" + ("A" * 60), "github_pat_" + ("A" * 60)),
        ("x" * 10 + "AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("x" * 10 + "AIza" + ("B" * 35), "AIza" + ("B" * 35)),
        ("x" * 10 + "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature"),
        ("x" * 10 + "glpat-" + ("c" * 20), "glpat-" + ("c" * 20)),
        ("x" * 10 + "lin_api_" + ("d" * 24), "lin_api_" + ("d" * 24)),
        ("x" * 10 + "npm_" + ("e" * 24), "npm_" + ("e" * 24)),
        ("x" * 10 + "secret_" + ("f" * 20), "secret_" + ("f" * 20)),
        ("x" * 10 + "xapp-" + ("g" * 14), "xapp-" + ("g" * 14)),
        ("x" * 10 + "xoxb-1234567890-abcdefghij", "xoxb-1234567890-abcdefghij"),
        ("x" * 10 + "sk_live_" + ("a" * 24), "sk_live_" + ("a" * 24)),
        ("x" * 10 + "rk_live_" + ("a" * 24), "rk_live_" + ("a" * 24)),
        ("x" * 10 + "u+" + ("1" * 24), "u+" + ("1" * 24)),
    )
    for text, secret in cases:
        sanitized = sanitize_error_text(text)
        assert "<redacted>" in sanitized, secret
        assert secret not in sanitized, secret


def test_sanitize_redacts_filler_adjacent_github_pat_on_uncapped_error_detail_path():
    """The durable error-detail write path passes ``limit=None`` so a token
    starting after 4990 filler chars is still seen and redacted in full."""
    secret = "github_pat_" + ("A" * 60)
    sanitized = sanitize_error_text(("x" * 4990) + secret, limit=None)
    assert "<redacted>" in sanitized
    assert secret not in sanitized


def test_sanitize_default_cap_truncates_before_matching_filler_adjacent_token():
    """The default cap runs BEFORE the regexes (ReDoS bound), so a token that
    begins at offset 4990 is clipped to its 10-char prefix by truncation — the
    full secret never survives and the partial prefix does not match."""
    secret = "github_pat_" + ("A" * 60)
    sanitized = sanitize_error_text(("x" * 4990) + secret)
    assert sanitized == ("x" * 4990) + "github_pat"
    assert "<redacted>" not in sanitized


@pytest.mark.parametrize(
    "text",
    [
        "risk_live_assessment failed",
        "desk_live_configuration missing",
        "risk_live_dashboardsettings",
        "AttributeError: monkeyJson.value.items missing",
        "failed while reading apiKeyJson.field.name",
        "surveyJson.data.items unavailable",
    ],
)
def test_sanitize_does_not_over_redact_clean_identifiers(text: str):
    """Unbounded masking for non-``sk-`` prefixes must still leave ordinary
    snake_case and camelCase dotted identifiers intact."""
    assert sanitize_error_text(text) == text


def test_sanitize_redacts_slack_rotateable_token_shape():
    """The ``xox`` Slack pattern is aligned with the canonical shared list in
    ``farna.credential_redaction`` (re-exported by ``farna.core.secret_patterns``)
    (``xox[baprs]-``) — the ``r`` (rotateable)
    shape had drifted out of the sanitizer's char class."""
    sanitized = sanitize_error_text("token xoxr-abcdefghij1234 here")
    assert "<redacted>" in sanitized
    assert "xoxr-abcdefghij1234" not in sanitized


def test_sanitize_redacts_n8n_and_sentry_token_shapes():
    """Pin the ``(?i)`` n8n/sentry patterns after the duplicate-character fix.

    Under ``re.IGNORECASE`` the ``A-Z`` range already matches lowercase, so
    ``[A-Za-z0-9]`` -> ``[A-Z0-9]`` is exactly equivalent (S5869). Both cases
    must still be redacted, and a short body must still be left alone.
    """
    cases = (
        ("n8n api key: abcdefghijKLMNOPQRST1234", "abcdefghijKLMNOPQRST1234"),
        ("n8n_token=ABCDEFGHIJKLMNOPQRST1234", "ABCDEFGHIJKLMNOPQRST1234"),
        ("n8n key abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
        ("sentry_dsn=abcdefghijKLMNOPQRST1234567890ab", "abcdefghijKLMNOPQRST1234567890ab"),
        ("Sentry-auth_token: ABCDEFGHIJKLMNOPQRST1234567890AB", "ABCDEFGHIJKLMNOPQRST1234567890AB"),
    )
    for text, secret in cases:
        sanitized = sanitize_error_text(text)
        assert "<redacted>" in sanitized, text
        assert secret not in sanitized, text
    assert sanitize_error_text("n8n key short") == "n8n key short"


def test_sanitize_redacts_full_private_key_block_body():
    """FAR-3421: a full PEM private key must not leave its body or END footer.

    The header-only pattern masked ``-----BEGIN ...PRIVATE KEY-----`` and left
    the base64 body and END marker in place; the HITL briefing/condition paths
    delegated value masking to this sanitizer (``mask_values=False``), so the
    key body became durable. The canonical full-block pattern must run first
    and remove the whole block for every real armor label.
    """
    body = "MIIBWVB" * 16
    for label in (
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "DSA PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "PGP PRIVATE KEY BLOCK",
    ):
        block = f"-----BEGIN {label}-----\n{body}\n-----END {label}-----"
        sanitized = sanitize_error_text(f"key: {block} tail")
        assert body not in sanitized, label
        assert "PRIVATE KEY" not in sanitized, label
        assert "BLOCK-----" not in sanitized, label
        assert "<redacted>" in sanitized, label


def test_sanitize_redacts_truncated_and_over_cap_private_key_blocks():
    """FAR-3421: a key with no END marker, or one cut by the input cap, must
    not leave its body behind either — a bare BEGIN masks through end of text."""
    body = "MIIBWVB" * 16
    for label in ("PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
        truncated = f"-----BEGIN {label}-----\n{body}"
        assert body not in sanitize_error_text(truncated), label

    long_body = "MIIBWVB" * 1000
    for label in ("PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
        long_block = f"-----BEGIN {label}-----\n{long_body}\n-----END {label}-----"
        sanitized = sanitize_error_text(f"prefix {long_block}")
        assert "MIIBWVB" not in sanitized, label
        assert f"-----END {label}-----" not in sanitized, label


def test_sanitize_malformed_private_key_end_preserves_trailing_prose():
    """FAR-3421: an END label missing its trailing dashes still ends the mask
    instead of swallowing unrelated text after the key."""
    body = "MIIBWVB" * 16
    for label in ("PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
        pem = f"-----BEGIN {label}-----\n{body}\n-----END {label}"
        sanitized = sanitize_error_text(f"before\n{pem}\nafter")
        assert body not in sanitized, label
        assert "before" in sanitized, label
        assert "after" in sanitized, label


def test_sanitize_masks_canonical_value_formats():
    """FAR-3421: the sanitizer's value patterns stay aligned with the canonical
    scrubber (rk_live, password-only connection strings, short JWTs)."""
    secrets = (
        "rk_live_" + "A" * 24,
        "redis://:s3cretpass@redis.internal:6379/0",
        "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.sig",
    )
    for secret in secrets:
        sanitized = sanitize_error_text(f"value {secret} tail")
        assert secret not in sanitized, secret
        assert "<redacted>" in sanitized, secret


def test_sanitize_is_idempotent():
    sample = "boom: Bearer tok1234567890, key sk-abcdefghijkl1234"
    once = sanitize_error_text(sample)
    twice = sanitize_error_text(once)
    assert once == twice


def test_sanitize_strips_hard_control_characters_only():
    # \n (a legitimate line break) is preserved; NUL and \x07 are stripped.
    assert sanitize_error_text("line1\x00\x07line2\n") == "line1line2\n"


def test_sanitize_caps_input_before_regex():
    long = "x" * 10000
    assert len(sanitize_error_text(long)) == 5000


def test_sanitize_coerces_non_str():
    assert sanitize_error_text(12345) == "12345"
    assert sanitize_error_text(b"bytes") == "b'bytes'"


def test_present_error_canonicalizes_code_via_map_legacy_code():
    # Legacy codes are canonicalized to the dotted taxonomy on every read surface.
    code, detail = present_error("executor_stalled", "detail", 5000)
    assert code == "agent.stall"
    assert detail == "detail"

    # Already-dotted registry codes pass through unchanged.
    code, _ = present_error("agent.failed", "detail", 5000)
    assert code == "agent.failed"

    # Unmapped legacy codes resolve to the harness.unknown fallback.
    code, detail = present_error("rate_limited", "LLM provider returned 429 Too Many Requests", 5000)
    assert code == "harness.unknown"
    assert detail == "LLM provider returned 429 Too Many Requests"


def test_present_error_none_detail_returns_none():
    code, detail = present_error(None, None, 5000)
    assert code is None
    assert detail is None


def test_present_error_none_code_preserved_when_detail_present():
    # A missing code is never turned into harness.unknown — the (None, detail)
    # contract keeps error_code absent on the wire.
    code, detail = present_error(None, "boom", 5000)
    assert code is None
    assert detail == "boom"


def test_present_error_truncates_codepoint_safely_with_ellipsis():
    code, detail = present_error("task_failure", "e" * 300, 200)
    assert code == "harness.worker_failed"
    assert detail.endswith("…")
    assert len(detail) == 201


def test_present_error_sanitizes_before_truncate():
    _code, detail = present_error("task_failure", "sk-abcdefghijkl1234567890 " + "y" * 300, 200)
    assert "sk-abcdefghijkl1234567890" not in detail
    assert "<redacted>" in detail
    assert detail.endswith("…")


def test_present_error_coerces_non_str_detail():
    code, detail = present_error("task_failure", 12345, 5000)
    assert code == "harness.worker_failed"
    assert detail == "12345"


# ---------------------------------------------------------------------------
# FAR-296 Phase 2 — script-mode stage-split codes
# ---------------------------------------------------------------------------


def test_script_codes_are_never_retryable():
    """Every post-claim script-mode code is TERMINAL (never retryable).

    Once a script-mode node's process started (fencing lease claimed), a fault
    can never be retried — re-dispatching could double-execute a side effect.
    """
    for code in (
        "script.failed",
        "script.invalid_output",
        "script.side_effect_unknown",
        "script.session_lost",
        "script.budget_killed",
    ):
        assert is_retryable(code) is False, code
        assert ERROR_CODE_REGISTRY[code].error_class == "script"
        assert ERROR_CODE_REGISTRY[code].retryable is False


def test_script_schema_and_no_output_aliases_canonicalize_to_contract():
    """``script.schema_failed`` / ``script.no_output`` canonicalize to ONE string."""
    assert map_legacy_code("script.schema_failed") == "contract.schema"
    assert map_legacy_code("script.no_output") == "contract.no_output"
    assert class_for("script.schema_failed") == "contract"
    assert is_retryable("script.schema_failed") is False
    assert is_retryable("script.no_output") is False


def test_script_exception_class_names_map_to_script_codes():
    """The executor's generic catch publishes exception class names — they map
    to the canonical script.* codes so the never-retryable classification holds."""
    assert map_legacy_code("ScriptFailedError") == "script.failed"
    assert map_legacy_code("ScriptInvalidOutputError") == "script.invalid_output"
    assert map_legacy_code("ScriptSideEffectUnknownError") == "script.side_effect_unknown"
    assert map_legacy_code("ScriptBudgetKilledError") == "script.budget_killed"
    for name in (
        "ScriptFailedError",
        "ScriptInvalidOutputError",
        "ScriptSideEffectUnknownError",
        "ScriptBudgetKilledError",
    ):
        assert is_retryable(name) is False, name


def test_script_codes_are_known_and_expand():
    """The script.* spellings resolve via known_error_codes and expand_code_variants."""
    known = known_error_codes()
    assert "script.failed" in known
    assert "script.side_effect_unknown" in known
    assert "script.schema_failed" in known
    assert "script.no_output" in known
    assert "contract.schema" in expand_code_variants("script.schema_failed")
    assert "contract.no_output" in expand_code_variants("script.no_output")
    assert "script.failed" in expand_code_variants("ScriptFailedError")


def test_script_budget_killed_is_known_and_expands():
    """script.budget_killed is a known code that expands to the class name and
    vice versa (FAR-296 Phase 3b-3 platform-side runtime killer)."""
    known = known_error_codes()
    assert "script.budget_killed" in known
    assert "ScriptBudgetKilledError" in known
    assert "script.budget_killed" in expand_code_variants("ScriptBudgetKilledError")
    assert "ScriptBudgetKilledError" in expand_code_variants("script.budget_killed")
    assert map_legacy_code("script.budget_killed") == "script.budget_killed"
    assert class_for("script.budget_killed") == "script"
    assert class_for("ScriptBudgetKilledError") == "script"


def test_sandbox_rate_limited_is_known_retryable_and_expands():
    """sandbox.rate_limited is a known, RETRYABLE code (FAR-296 Phase 4a E2B
    rate-limit queueing). Both the retryable wrapper ``SandboxRateLimitedError``
    and the un-retried e2b ``RateLimitException`` class name resolve to it — a
    429 must never fall through to the permanent ``harness.unknown``."""
    known = known_error_codes()
    assert "sandbox.rate_limited" in known
    assert "SandboxRateLimitedError" in known
    assert "RateLimitException" in known
    spec = ERROR_CODE_REGISTRY["sandbox.rate_limited"]
    assert spec.error_class == "sandbox"
    assert spec.retryable is True
    assert spec.alert_severity == "warning"
    assert is_retryable("SandboxRateLimitedError") is True
    assert is_retryable("RateLimitException") is True
    assert is_retryable("sandbox.rate_limited") is True
    assert map_legacy_code("SandboxRateLimitedError") == "sandbox.rate_limited"
    assert map_legacy_code("RateLimitException") == "sandbox.rate_limited"
    assert class_for("SandboxRateLimitedError") == "sandbox"
    assert class_for("RateLimitException") == "sandbox"
    assert "sandbox.rate_limited" in expand_code_variants("SandboxRateLimitedError")
    assert "SandboxRateLimitedError" in expand_code_variants("sandbox.rate_limited")
    assert "RateLimitException" in expand_code_variants("sandbox.rate_limited")


# ---------------------------------------------------------------------------
# FAR-296 Phase 4b — queue-timeout and dispatch-time capacity codes
# ---------------------------------------------------------------------------


def test_sandbox_queue_timeout_is_known_retryable_and_expands():
    """sandbox.queue_timeout is a known, RETRYABLE code (FAR-296 Phase 4b).
    Both the retry-exhaustion wrapper ``SandboxQueueTimeoutError`` and the
    legacy ``SandboxRateLimitExhaustedError`` class name resolve to it."""
    known = known_error_codes()
    assert "sandbox.queue_timeout" in known
    assert "SandboxQueueTimeoutError" in known
    assert "SandboxRateLimitExhaustedError" in known
    spec = ERROR_CODE_REGISTRY["sandbox.queue_timeout"]
    assert spec.error_class == "sandbox"
    assert spec.retryable is True
    assert spec.alert_severity == "warning"
    assert is_retryable("SandboxQueueTimeoutError") is True
    assert is_retryable("SandboxRateLimitExhaustedError") is True
    assert is_retryable("sandbox.queue_timeout") is True
    assert map_legacy_code("SandboxQueueTimeoutError") == "sandbox.queue_timeout"
    assert map_legacy_code("SandboxRateLimitExhaustedError") == "sandbox.queue_timeout"
    assert class_for("SandboxQueueTimeoutError") == "sandbox"
    assert class_for("SandboxRateLimitExhaustedError") == "sandbox"
    assert "sandbox.queue_timeout" in expand_code_variants("SandboxQueueTimeoutError")
    assert "SandboxQueueTimeoutError" in expand_code_variants("sandbox.queue_timeout")
    assert "SandboxRateLimitExhaustedError" in expand_code_variants("sandbox.queue_timeout")


def test_sandbox_capacity_exceeded_maps_to_capacity_org():
    """SandboxCapacityExceededError maps to capacity.org (FAR-296 Phase 4b
    dispatch-time capacity gate)."""
    known = known_error_codes()
    assert "SandboxCapacityExceededError" in known
    assert map_legacy_code("SandboxCapacityExceededError") == "capacity.org"
    assert class_for("SandboxCapacityExceededError") == "capacity"
    assert is_retryable("SandboxCapacityExceededError") is True
    assert is_retryable("capacity.org") is True
    assert "capacity.org" in expand_code_variants("SandboxCapacityExceededError")
    assert "SandboxCapacityExceededError" in expand_code_variants("capacity.org")


# ---------------------------------------------------------------------------
# FAR-510 — masked sandbox-agent failure downgrade code
# ---------------------------------------------------------------------------


def test_sandbox_agent_failed_is_known_non_retryable():
    """sandbox.agent_failed is the executor's finalization-downgrade code
    (FAR-510): a sandbox_agent node whose synthetic failure path (generic
    exception, schema validation) RETURNED the stamped failure envelope
    instead of raising is downgraded from "complete" to "failed" at
    finalization. The dotted code the executor writes into ``runs.error_code``
    must resolve through the registry — never fall back to the
    ``harness.unknown`` unknown slice."""
    known = known_error_codes()
    assert "sandbox.agent_failed" in known
    spec = ERROR_CODE_REGISTRY["sandbox.agent_failed"]
    assert spec.error_class == "sandbox"
    assert spec.retryable is False
    assert spec.alert_severity == "critical"
    assert is_retryable("sandbox.agent_failed") is False
    assert map_legacy_code("sandbox.agent_failed") == "sandbox.agent_failed"
    assert class_for("sandbox.agent_failed") == "sandbox"
    assert "sandbox.agent_failed" in expand_code_variants("sandbox.agent_failed")


# ---------------------------------------------------------------------------
# FAR-1141 — dispatch.wait_timeout (a wait timeout is NEVER retried into a
# second external job)
# ---------------------------------------------------------------------------


def test_dispatch_wait_timeout_registered_and_never_retryable():
    """``dispatch.wait_timeout`` is a registry entry with ``retryable=False``.

    The ADR contract: a dispatch node's ``await_completion`` window expiring is
    terminal — the job already exists on the customer's substrate, so a retry
    would fire a SECOND external job. ``retryable=False`` is what every
    registry-driven consumer (retry defaults, alert matcher, notifier) reads."""
    assert "dispatch.wait_timeout" in known_error_codes()
    spec = ERROR_CODE_REGISTRY["dispatch.wait_timeout"]
    assert spec.error_class == "node"
    assert spec.retryable is False
    assert spec.alert_severity == "warning"
    assert spec.guidance
    assert is_retryable("dispatch.wait_timeout") is False


def test_dispatch_wait_timeout_exception_class_maps_to_dotted_code():
    """The executor's generic catch publishes ``type(exc).__name__`` — the raw
    class name must resolve to the dotted code (never the ``harness.unknown``
    fallback), and every spelling of it must be NON-retryable."""
    raw_name = "DispatchWaitTimeoutError"
    assert map_legacy_code(raw_name) == "dispatch.wait_timeout"
    assert map_legacy_code("dispatch.wait_timeout") == "dispatch.wait_timeout"
    assert is_retryable(raw_name) is False
    assert is_retryable("dispatch.wait_timeout") is False
    assert class_for(raw_name) == "node"
    variants = expand_code_variants("dispatch.wait_timeout")
    assert raw_name in variants
    assert "dispatch.wait_timeout" in variants


def test_dispatch_wait_timeout_alias_target_is_registered():
    """Alias -> registry integrity for the FAR-1141 code (also covered by the
    global conflict guard, pinned here so a drift in either map fails loudly)."""
    assert LEGACY_ALIASES["DispatchWaitTimeoutError"] == "dispatch.wait_timeout"
    assert not error_code_map_conflicts()


# ---------------------------------------------------------------------------
# Provider HTTP 402 — insufficient funds (a billing fault must never be retried
# into the same wall)
# ---------------------------------------------------------------------------


def test_model_insufficient_funds_registered_non_retryable_critical():
    """``model.insufficient_funds`` is model-class and DECLARES the
    non-retryable / critical policy for an HTTP 402 refusal.

    ``retryable`` and ``alert_severity`` are registry CONTRACT metadata: they
    state how the code must be treated (a billing fault is a hard blocker, so it
    is non-retryable by policy and critical), not machinery this test exercises.
    Today neither flag has a production consumer — ``is_retryable`` and
    ``alert_severity`` are read only by the registry's own accessor and by tests
    — so enforcement (retry policy, alerting) lives elsewhere and must be built
    against this declared contract. The assertions below pin the declared values;
    they make no claim about a consumer."""
    assert "model.insufficient_funds" in known_error_codes()
    spec = ERROR_CODE_REGISTRY["model.insufficient_funds"]
    assert spec.error_class == "model"
    assert spec.retryable is False
    assert spec.alert_severity == "critical"
    assert "top up" in spec.guidance.lower()
    assert is_retryable("model.insufficient_funds") is False


def test_model_insufficient_funds_legacy_spelling_canonicalizes():
    """The snake_case spelling resolves, and ``present_error`` presents the
    canonical dotted code (the shape every read surface shows)."""
    assert LEGACY_ALIASES["model_insufficient_funds"] == "model.insufficient_funds"
    assert map_legacy_code("model_insufficient_funds") == "model.insufficient_funds"
    assert is_retryable("model_insufficient_funds") is False
    assert not error_code_map_conflicts()
    code, _detail = present_error("model_insufficient_funds", "HTTP 402 Insufficient account funds", 5000)
    assert code == "model.insufficient_funds"


def test_match_known_fixes_positive_insufficient_funds():
    """The captured HTTP 402 detail surfaces the top-up fix."""
    detail = 'Sandbox agent produced no parseable output.json (exit code 0)\n--- stdout tail ---\n{"type":"error","error":{"name":"APIError","data":{"message":"Upstream request failed: Insufficient account funds","statusCode":402}}}'
    matches = match_known_fixes(detail)
    fix_ids = {fix.fix_id for fix in matches}
    assert "model_insufficient_funds" in fix_ids


def test_match_known_fixes_insufficient_funds_body_points_at_the_balance():
    """The rendered fix tells the operator what to actually do (top up)."""
    detail = '{"error":{"data":{"message":"Upstream request failed: Insufficient account funds"}}}'
    matches = match_known_fixes(detail)
    fix = next(fix for fix in matches if fix.fix_id == "model_insufficient_funds")
    assert "top up" in fix.body.lower()
    assert "402" in fix.body


# ---------------------------------------------------------------------------
# FAR-1558 follow-up — SandboxDispatchUnboundError (dispatch-time refusal)
# ---------------------------------------------------------------------------


def test_dispatch_unbound_exception_class_name_maps_to_its_own_code():
    """The executor's generic catch publishes ``type(exc).__name__`` as the raw
    ``runs.error_code``. ``SandboxDispatchUnboundError`` (raised only at
    dispatch by ``runner_dispatch``) must resolve to its own registered code —
    never the ``harness.unknown`` / "Unknown error" fallback, which is what the
    raw class name resolved to before FAR-1558 added the alias."""
    raw_name = "SandboxDispatchUnboundError"
    assert map_legacy_code(raw_name) == "sandbox.dispatch_unbound"
    assert map_legacy_code(raw_name) != "harness.unknown"
    # The alias key is pinned to the REAL exception class, so renaming the
    # class without updating LEGACY_ALIASES fails here rather than silently
    # dropping runs back into the unknown slice.
    from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError

    assert SandboxDispatchUnboundError.__name__ == raw_name
    assert SandboxDispatchUnboundError.__name__ in LEGACY_ALIASES


def test_air_gap_substrate_refused_exception_class_name_maps_to_dispatch_unbound():
    """``AirGapSubstrateRefusedError`` (a ``SandboxDispatchUnboundError``
    subclass raised at dispatch when the air-gap substrate boundary is breached)
    publishes its own class name via ``type(exc).__name__``. It must resolve to
    ``sandbox.dispatch_unbound`` — never ``harness.unknown`` / "Unknown error",
    which is what the raw subclass name resolved to before this alias."""
    raw_name = "AirGapSubstrateRefusedError"
    assert map_legacy_code(raw_name) == "sandbox.dispatch_unbound"
    assert map_legacy_code(raw_name) != "harness.unknown"
    assert LEGACY_ALIASES[raw_name] == "sandbox.dispatch_unbound"
    assert raw_name not in ERROR_CODE_REGISTRY
    assert not error_code_map_conflicts()
    # Pin the alias to the REAL exception class, so a rename without an
    # LEGACY_ALIASES update fails here rather than silently dropping air-gap
    # refusals back into the ``harness.unknown`` slice.
    from farna.core.bundled_runner.runner_dispatch import AirGapSubstrateRefusedError

    assert AirGapSubstrateRefusedError.__name__ == raw_name
    assert AirGapSubstrateRefusedError.__name__ in LEGACY_ALIASES


def test_workspace_folder_refused_exception_class_name_maps_to_dispatch_unbound() -> None:
    raw_name = "WorkspaceFolderRefusedError"
    assert map_legacy_code(raw_name) == "sandbox.dispatch_unbound"
    assert map_legacy_code(raw_name) != "harness.unknown"
    assert LEGACY_ALIASES[raw_name] == "sandbox.dispatch_unbound"
    assert raw_name not in ERROR_CODE_REGISTRY
    assert not error_code_map_conflicts()


def test_sandbox_capability_refused_exception_class_name_maps_to_dispatch_unbound():
    """``SandboxCapabilityRefusedError`` (a ``SandboxDispatchUnboundError``
    subclass raised before dispatch when a required execution-environment
    capability is absent) publishes its own class name via
    ``type(exc).__name__``. It resolves to ``sandbox.dispatch_unbound`` and is
    pinned to the real exception class so a rename cannot silently drop the
    refusal into ``harness.unknown``."""
    raw_name = "SandboxCapabilityRefusedError"
    assert map_legacy_code(raw_name) == "sandbox.dispatch_unbound"
    assert LEGACY_ALIASES[raw_name] == "sandbox.dispatch_unbound"
    assert raw_name not in ERROR_CODE_REGISTRY
    assert not error_code_map_conflicts()
    from farna.core.bundled_runner.runner_dispatch import SandboxCapabilityRefusedError

    assert SandboxCapabilityRefusedError.__name__ == raw_name
    assert SandboxCapabilityRefusedError.__name__ in LEGACY_ALIASES


def test_dispatch_unbound_code_is_registered_terminal_and_config_classed():
    """Registry integrity for ``sandbox.dispatch_unbound``: a deterministic
    profile/binding refusal like its sibling ``sandbox.tier_refused`` — config
    class, never retried, warning-level, with actionable guidance."""
    spec = ERROR_CODE_REGISTRY["sandbox.dispatch_unbound"]
    assert spec.error_class == "config"
    assert spec.retryable is False
    assert spec.alert_severity == "warning"
    assert spec.guidance
    # Dotted registry spelling passes through unchanged.
    assert map_legacy_code("sandbox.dispatch_unbound") == "sandbox.dispatch_unbound"
    # Same classification through either spelling (class + retryability).
    assert class_for("SandboxDispatchUnboundError") == class_for("sandbox.dispatch_unbound")
    assert is_retryable("SandboxDispatchUnboundError") is False
    assert is_retryable("sandbox.dispatch_unbound") is False


def test_dispatch_unbound_code_is_known_and_expands_both_spellings():
    """Analytics/known-code surfaces must see both spellings: the raw class
    name rows written before/after the alias, and the dotted canonical."""
    known = known_error_codes()
    assert "sandbox.dispatch_unbound" in known
    assert "SandboxDispatchUnboundError" in known
    variants = expand_code_variants("sandbox.dispatch_unbound")
    assert "SandboxDispatchUnboundError" in variants
    assert "sandbox.dispatch_unbound" in expand_code_variants("SandboxDispatchUnboundError")
    # present_error canonicalizes on read so run displays show the named code.
    code, detail = present_error("SandboxDispatchUnboundError", "profile not dispatchable", 5000)
    assert code == "sandbox.dispatch_unbound"
    assert detail == "profile not dispatchable"
    # The bare-name uniqueness guard stays clean with the new entry added.
    assert not error_code_map_conflicts()


# ---------------------------------------------------------------------------
# FAR-589 D3b � bare-name uniqueness guard + unmapped-fallback signal
# ---------------------------------------------------------------------------


def test_error_code_map_conflicts_clean_on_real_maps():
    """The guard reports ZERO conflicts for the shipped maps: no key claimed by
    both tables, no alias target outside the registry, every bare (class-name /
    snake_case) key unambiguous."""
    assert isinstance(error_code_map_conflicts(), list)
    assert not error_code_map_conflicts()


def test_error_code_map_conflicts_catches_cross_map_key_conflict(monkeypatch):
    """A bare name claimed by BOTH maps is a conflict even to the same target �
    map_legacy_code checks LEGACY_ALIASES first, so which table owns the name
    must be unambiguous."""
    import farna.core.pipeline_engine.error_codes as ec

    monkeypatch.setattr(ec, "LEGACY_ALIASES", {**ec.LEGACY_ALIASES, "capacity.org": ec._CODE_CAPACITY_ORG})
    conflicts = ec.error_code_map_conflicts()
    assert any("both ERROR_CODE_REGISTRY and LEGACY_ALIASES" in c for c in conflicts)


def test_error_code_map_conflicts_catches_conflicting_targets(monkeypatch):
    """A key in both maps with DIFFERENT targets is the drift the guard exists
    for: the alias silently shadows the registry entry's meaning."""
    import farna.core.pipeline_engine.error_codes as ec

    monkeypatch.setattr(ec, "LEGACY_ALIASES", {**ec.LEGACY_ALIASES, "agent.failed": "contract.no_output"})
    conflicts = ec.error_code_map_conflicts()
    assert any("agent.failed" in c for c in conflicts)


def test_error_code_map_conflicts_catches_unresolvable_alias_target(monkeypatch):
    """An alias pointing OUTSIDE the registry would silently degrade
    class_for/is_retryable to "unknown"/False � the guard rejects it."""
    import farna.core.pipeline_engine.error_codes as ec

    monkeypatch.setattr(ec, "LEGACY_ALIASES", {**ec.LEGACY_ALIASES, "SomeNewError": "runner.missing_code"})
    conflicts = ec.error_code_map_conflicts()
    assert any("not a registry key" in c for c in conflicts)


@pytest.fixture(autouse=False)
def _clean_unmapped_signal():
    """Isolate the per-process seen-set for the signal tests."""
    ec_module = import_module("farna.core.pipeline_engine.error_codes")
    ec_module._reset_unmapped_code_signal_for_tests()
    yield ec_module
    ec_module._reset_unmapped_code_signal_for_tests()


@pytest.mark.usefixtures("_clean_unmapped_signal")
def test_unmapped_fallback_signal_carries_the_class_name(caplog):
    """The fallback choke point emits the distinct, queryable
    ``harness.unknown.fallback`` event carrying the unmapped code — analytics
    canonicalizes unknown classes away, so the log event is the only place the
    raw name survives."""
    with caplog.at_level("WARNING"):
        assert map_legacy_code("SomeUnmappedCapacityError") == "harness.executor_failed"
    records = [r for r in caplog.records if r.getMessage() == "harness.unknown.fallback"]
    assert len(records) == 1
    assert getattr(records[0], "unmapped_code", None) == "SomeUnmappedCapacityError"


@pytest.mark.usefixtures("_clean_unmapped_signal")
def test_unmapped_fallback_signal_emits_once_per_distinct_code(caplog):
    """Read surfaces hit map_legacy_code per row; the signal fires for the
    FIRST occurrence of each distinct unmapped code per process and never
    floods on repeats."""
    with caplog.at_level("WARNING"):
        assert map_legacy_code("RepeatUnmappedError") == "harness.executor_failed"
        first_events = [r for r in caplog.records if r.getMessage().startswith("harness.unknown.fallback")]
        assert len(first_events) == 1
        assert map_legacy_code("RepeatUnmappedError") == "harness.executor_failed"
        assert map_legacy_code("RepeatUnmappedError") == "harness.executor_failed"
        assert len([r for r in caplog.records if r.getMessage().startswith("harness.unknown.fallback")]) == 1


@pytest.mark.usefixtures("_clean_unmapped_signal")
def test_unmapped_fallback_signal_skips_empty_codes(caplog):
    """None/empty is the ABSENT-code case, not an unmapped class name — no
    signal (the present_error contract keeps None on the wire)."""
    with caplog.at_level("WARNING"):
        assert map_legacy_code(None) == "harness.unknown"
        assert map_legacy_code("") == "harness.unknown"
    assert "harness.unknown.fallback" not in caplog.text


# ---------------------------------------------------------------------------
# Known-fixes KB (FAR-706): curated raw-signature → documented-fix mapping
# ---------------------------------------------------------------------------


def test_known_fixes_registry_integrity():
    """Every entry carries a non-empty id/signature/title/body and unique ids —
    a curated KB entry is only useful if it can actually be rendered."""
    fix_ids = [fix.fix_id for fix in KNOWN_FIXES]
    assert KNOWN_FIXES
    assert len(fix_ids) == len(set(fix_ids))
    for fix in KNOWN_FIXES:
        assert fix.fix_id
        assert fix.signature
        assert fix.title
        assert fix.body


def test_match_known_fixes_positive_heredoc_pyfar647():
    """The FAR-647 bash parse failure surfaces its documented base64-block fix
    from the raw stderr signature alone (node.cancelled is the generic code)."""
    detail = "bash: -c: line 1: here-document delimited by end-of-file (wanted 'PYFAR647')"
    matches = match_known_fixes(detail)
    assert len(matches) == 1
    assert matches[0].fix_id == "heredoc_at_end_of_command"
    assert "base64" in matches[0].body


def test_match_known_fixes_positive_session_interrupted_is_case_insensitive():
    """'session interrupted' matches regardless of case — the fallback string
    appears in several casings across wrapper variants."""
    matches = match_known_fixes("No output from agent - Session Interrupted")
    assert len(matches) == 1
    assert matches[0].fix_id == "session_interrupted_no_output"


def test_match_known_fixes_positive_e2b_cap():
    matches = match_known_fixes("validation failed: SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP (3600 > 3300)")
    assert len(matches) == 1
    assert matches[0].fix_id == "sandbox_timeout_exceeds_e2b_cap"
    assert matches[0].link is not None


def test_match_known_fixes_returns_every_match():
    """One detail can hit several signatures; each matching entry is returned."""
    detail = "here-document delimited by end-of-file (wanted 'PYFAR647'); no output from agent - session interrupted"
    matches = match_known_fixes(detail)
    matched_ids = {fix.fix_id for fix in matches}
    assert matched_ids == {"heredoc_at_end_of_command", "session_interrupted_no_output"}


def test_match_known_fixes_no_match_returns_empty():
    """An unrelated detail matches nothing — the run detail page then renders
    no known-fix panel at all (no empty box)."""
    assert not match_known_fixes("Connection refused by provider")
    assert not match_known_fixes("some unrelated stderr output")


def test_match_known_fixes_handles_absent_and_non_string_detail():
    """None/empty/non-string detail degrade to an empty list, never a raise."""
    assert not match_known_fixes(None)
    assert not match_known_fixes("")
    assert not match_known_fixes(12345)


def test_match_known_fixes_never_raises_on_pathological_input():
    """Fail-safe contract: an input whose stringification blows up still
    returns [] (logged), so a bad value can never break a read surface."""

    class Explodes:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    assert not match_known_fixes(Explodes())


def test_match_known_fixes_positive_node_deadline_watchdog_detail():
    """A node-deadline kill surfaces its own fix from the recorded detail.

    The text is the EXACT shape ``_fail_overdue_node`` writes for an
    in-process deadline kill. Before this entry existed, the only KnownFix
    that MENTIONED the node timeout was ``session_interrupted_no_output`` —
    and its signature ("session interrupted") never appears in this detail,
    so a deadline-killed run showed no known-fix panel at all even though
    the remedy (raise ``timeout_seconds`` or shrink the task) was documented.
    """
    detail = "Node 'agent-1' did not complete within its configured timeout_seconds (3300s) — node-deadline watchdog ended the dispatch. The cause is not asserted here; retained deadline_triage evidence is conditional, not guaranteed."
    matches = match_known_fixes(detail)
    assert {fix.fix_id for fix in matches} == {"node_deadline_exceeded"}
    fix = matches[0]
    # The body must name the actionable lever, not merely restate the error.
    assert "timeout_seconds" in fix.body
    assert "raise" in fix.body.lower()


def test_match_known_fixes_positive_node_deadline_reaper_detail():
    """The FAR-1999 durable reaper's detail is the SAME failure class.

    It is written by a different terminaliser (``cron_helpers``) with
    different prose, but an operator must get the same guidance; the shared
    signature has to cover both shapes.
    """
    detail = (
        "Node started (dispatch_phase=first_node_dispatched) but produced no node envelope "
        "(no checkpoint, output or token usage) by its node deadline (3300s "
        "from 2026-10-20T18:00:00+00:00); reaped by dispatcher_reconcile's durable node-deadline "
        "bound (FAR-1999). pipeline=abc, trigger=None, claim_count=1, "
        "dispatch_phase_elapsed=3305.0s"
    )
    matches = match_known_fixes(detail)
    assert {fix.fix_id for fix in matches} == {"node_deadline_exceeded"}


def test_node_deadline_guidance_states_the_observable_not_an_assumed_cause():
    """FAR-1886 B2: the registry guidance must not assert WHY the node was
    killed. Live triage (2026-10-20) showed deadlined nodes were often
    productive and simply over budget, while the old text claimed a
    "half-alive SSE stall" as fact. The guidance names the observable only
    and points at the triage fields that carry the cause."""
    spec = ERROR_CODE_REGISTRY["node.deadline_exceeded"]
    assert "half-alive" not in spec.guidance
    assert "timeout_seconds" in spec.guidance
    assert "deadline_triage" in spec.guidance
    # Triage is CONDITIONAL: a sandbox attempt may retain an envelope, a
    # run-level entry may carry the attempt count — but not every
    # terminalisation writes one, so the prose must not assert availability.
    assert "SANDBOX" in spec.guidance
    assert "run_attempt_count" in spec.guidance
    assert "may be empty" in spec.guidance
    # The classification contract is unchanged.
    assert spec.error_class == "node"
    assert spec.retryable is False
    assert spec.alert_severity == "warning"


def test_every_judge_error_code_is_registered():
    """ADR 066 D6: the judge sub-namespace is part of the run taxonomy.

    An unregistered code reaches the first canonicalising consumer as
    "Unknown error", so every JudgeErrorCode value must have an entry (the
    ``provider.*`` values already do and are asserted too).
    """
    from farna.core.check_engine.typed_judge import JudgeErrorCode

    missing = [code.value for code in JudgeErrorCode if code.value not in ERROR_CODE_REGISTRY]
    assert not missing, missing


# ---------------------------------------------------------------------------
# FAR-2895: a routing no-match is a specific code, not harness.unknown
# ---------------------------------------------------------------------------


def test_router_no_match_written_code_is_not_unknown():
    """The literal the executor writes resolves to a specific code, not unknown.

    ``run_execute``/``streaming`` catch ``RouterNoMatchError`` and write the
    literal ``"router.no_match"`` into ``runs.error_code`` (status
    ``router_no_match``). FAR-2865's ``NoMatchingConditionError`` subclasses
    ``RouterNoMatchError``, so a conditional edge that matches no condition
    lands the SAME literal. The REAL read path (``present_error`` ->
    ``map_legacy_code``) must resolve it to a registered code instead of the
    ``harness.unknown`` fallback that renders as "Unknown error".

    Uses the REAL ``RouterNoMatchError`` rather than a locally-defined stand-in,
    so the test is wired to the exception the executor actually handles.
    """

    from farna.core.pipeline_engine.errors import RouterNoMatchError

    exc = RouterNoMatchError(node_id="risk")
    assert isinstance(exc, RouterNoMatchError)

    # The code the executor writes for this exception is the dotted literal,
    # not the class name (see run_execute._execute_stream_phase).
    written_code = "router.no_match"
    code, detail = present_error(written_code, "no matching route", limit=200)
    assert code == "router.no_match"
    assert code != "harness.unknown"
    assert detail == "no matching route"
    assert map_legacy_code(written_code) == "router.no_match"


def test_router_no_match_registry_entry_and_aliases():
    """The registered code classifies as config and every spelling agrees.

    ``router.no_match`` is the registry key; the raw ``router_no_match``
    spelling and the ``NoMatchingConditionError`` class name (the generic-catch
    backstop) are aliases to that SAME code, so no spelling can diverge.
    """
    spec = ERROR_CODE_REGISTRY["router.no_match"]
    assert spec.error_class == "config"
    assert spec.retryable is False
    assert spec.alert_severity == "warning"
    assert spec.guidance
    assert "conditional" in spec.guidance.lower()
    assert "default" in spec.guidance.lower()

    assert map_legacy_code("router.no_match") == "router.no_match"
    assert map_legacy_code("router_no_match") == "router.no_match"
    assert map_legacy_code("NoMatchingConditionError") == "router.no_match"
    assert class_for("router.no_match") == "config"
    # Containment, not exact equality: a later alias mapping to the same
    # canonical code must not break this assertion (review feedback).
    assert {"router.no_match", "router_no_match", "NoMatchingConditionError"} <= expand_code_variants("router.no_match")
    assert {"router.no_match", "router_no_match", "NoMatchingConditionError"} <= known_error_codes()


def test_docker_error_class_name_maps_to_sandbox_spawn_not_unknown():
    """A raw Docker runtime exception resolves to a specific dotted code."""
    assert map_legacy_code("DockerError") == "sandbox.spawn"
    assert map_legacy_code("DockerError") != "harness.unknown"
    assert class_for("DockerError") == "sandbox"
    assert "DockerError" in expand_code_variants("sandbox.spawn")
    assert not error_code_map_conflicts()


def test_exception_error_code_canonicalizes_known_and_unknown_classes():
    """The write-boundary helper never returns a raw exception class name."""

    class DockerError(Exception):
        pass

    class _UnknownFailureError(Exception):
        pass

    assert exception_error_code(DockerError("boom")) == "sandbox.spawn"
    assert exception_error_code(_UnknownFailureError("boom")) == "harness.executor_failed"
    assert LEGACY_ALIASES["SandboxNodeFailedError"] == "sandbox.no_output_json"
    assert class_for("SandboxNodeFailedError") == "sandbox"


def test_canonicalize_error_for_write_keeps_raw_class_as_detail():
    """A raw class name becomes the canonical code and survives in detail."""
    code, detail = canonicalize_error_for_write("DockerError", "container create failed")
    assert code == "sandbox.spawn"
    assert detail == "DockerError: container create failed"

    code_existing, detail_existing = canonicalize_error_for_write("ValueError", "ValueError: bad input")
    assert code_existing == "harness.executor_failed"
    assert detail_existing == "ValueError: bad input"

    code_legacy, detail_legacy = canonicalize_error_for_write("executor_stalled", "went silent")
    assert code_legacy == "agent.stall"
    assert detail_legacy == "went silent"


def test_canonicalize_error_code_for_write_passes_plain_unknown_literals():
    assert canonicalize_error_code_for_write(None) is None
    assert canonicalize_error_code_for_write("  ") == "  "
    assert canonicalize_error_code_for_write("harness.executor_failed") == "harness.executor_failed"
    assert canonicalize_error_code_for_write("some_legacy_literal") == "some_legacy_literal"
    assert canonicalize_error_code_for_write("sandbox.spawn") == "sandbox.spawn"
    assert canonicalize_error_code_for_write("E_TIMEOUT") == "E_TIMEOUT"
    assert canonicalize_error_code_for_write("some-mystery-code") == "some-mystery-code"


def test_canonicalize_error_for_write_covers_no_code_clean_and_blank_inputs():
    assert canonicalize_error_for_write(None, "detail") == (None, "detail")
    assert canonicalize_error_for_write("  ", "detail") == ("  ", "detail")
    assert canonicalize_error_for_write("sandbox.spawn", "DockerError: detail") == ("sandbox.spawn", "DockerError: detail")


def test_exception_error_code_covers_attribute_and_mro_paths():
    class AttrAliasError(Exception):
        error_code = "executor_stalled"

    class AttrRegistryError(Exception):
        error_code = "sandbox.spawn"

    class AttrUnknownError(Exception):
        error_code = "not_a_known_code"

    script_alias = type("ScriptBudgetKilledError", (Exception,), {})
    registry_named = type("agent.failed", (Exception,), {})
    assert exception_error_code(AttrAliasError("x")) == "agent.stall"
    assert exception_error_code(AttrRegistryError("x")) == "sandbox.spawn"
    assert exception_error_code(AttrUnknownError("x")) == "harness.executor_failed"
    assert exception_error_code(script_alias("x")) == "script.budget_killed"
    assert exception_error_code(registry_named("x")) == "agent.failed"


def test_resolve_known_error_code_does_not_collapse_unknown_spellings():
    assert resolve_known_error_code("executor_stalled") == "agent.stall"
    assert resolve_known_error_code("SandboxNodeFailedError") == "sandbox.no_output_json"
    assert resolve_known_error_code("SomeMysteryError") == "SomeMysteryError"
    assert not resolve_known_error_code("  ")
    assert resolve_known_error_code(None) is None


def test_egress_token_mint_denied_exception_class_name_maps_to_broker_token_denied():
    """KEYS-04: ``EgressTokenMintDeniedError`` publishes its class name via
    ``type(exc).__name__`` on the terminal failure path. It must resolve to
    ``egress.broker_token_denied`` — never ``harness.unknown`` — and the alias
    stays pinned to the real exception class."""
    from farna.core.egress_broker import EgressTokenMintDeniedError

    raw_name = "EgressTokenMintDeniedError"
    assert EgressTokenMintDeniedError.__name__ == raw_name
    assert EgressTokenMintDeniedError.error_code == "egress.broker_token_denied"
    assert map_legacy_code(raw_name) == "egress.broker_token_denied"
    assert map_legacy_code(raw_name) != "harness.unknown"
    assert LEGACY_ALIASES[raw_name] == "egress.broker_token_denied"
    assert raw_name not in ERROR_CODE_REGISTRY
    assert not error_code_map_conflicts()
    assert is_retryable("egress.broker_token_denied") is False


def test_credential_and_github_app_codes_survive_present_error() -> None:
    from farna.core.run_field_provenance import canonicalize_run_error_code

    codes = (
        "credential.identity_missing",
        "credential.mint_failed",
        "github_scope_invalid",
        "github_scope_unresolvable",
        "github_scope_outside_allowed",
        "github_token_malformed",
        "github_app_auth_failed",
        "github_app_token_failed",
        "github_app_missing",
    )
    for code in codes:
        assert ERROR_CODE_REGISTRY[code].retryable is False
        assert map_legacy_code(code) == code
        assert present_error(code, "detail", 200) == (code, "detail")
        assert canonicalize_run_error_code(code) == code


def test_egress_mediation_exception_names_map_to_registered_codes() -> None:
    from farna.core.egress_mediation import (
        EgressMediationMisconfiguredError,
        EgressMediatorUnavailableError,
        EgressUnmediatedPathError,
        EgressWorkspaceNetworkRefusedError,
    )

    expected = {
        EgressMediationMisconfiguredError: "egress.mediation_misconfigured",
        EgressMediatorUnavailableError: "egress.mediator_unavailable",
        EgressWorkspaceNetworkRefusedError: "egress.workspace_network_unmediated",
        EgressUnmediatedPathError: "egress.unmediated_path",
    }
    for cls, code in expected.items():
        raw_name = cls.__name__
        assert cls.error_code == code
        assert map_legacy_code(raw_name) == code
        assert map_legacy_code(raw_name) != "harness.unknown"
        assert LEGACY_ALIASES[raw_name] == code
        assert raw_name not in ERROR_CODE_REGISTRY
        assert code in ERROR_CODE_REGISTRY
        assert is_retryable(code) is False
    assert ERROR_CODE_REGISTRY["egress.mediation_misconfigured"].error_class == "config"
    assert ERROR_CODE_REGISTRY["egress.mediator_unavailable"].error_class == "config"
    assert ERROR_CODE_REGISTRY["egress.workspace_network_unmediated"].error_class == "config"
    assert ERROR_CODE_REGISTRY["egress.unmediated_path"].alert_severity == "critical"
    assert not error_code_map_conflicts()
