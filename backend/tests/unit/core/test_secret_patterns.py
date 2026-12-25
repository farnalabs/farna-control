"""Unit tests for farna.core.secret_patterns — the secret-VALUE redaction
patterns (re-exported from the canonical :mod:`farna.credential_redaction` leaf)
and the ReDoS-bounded masking helper.

The canonical pattern definitions and scrubbers live in
``farna.credential_redaction`` (a dependency-free leaf); this module re-exports
the historical names for ``farna.core`` and API callers and owns the
corrupted-mask detection and trigger-config key vocabulary. The masking helper
carries two safety-critical properties this file locks in:

* non-secret content is NEVER truncated (the earlier 5000-char cap silently
  dropped long benign strings such as LLM answers, code blocks or log tails);
* the nested-quantifier patterns (private-key blocks, connection strings) are
  only ever fed ReDoS-bounded windows of :data:`SECRET_VALUE_REDACT_CHAR_CAP`
  chars, anchored at the secret's start so a secret straddling a fixed slice
  boundary is still masked in full.

Indirect callers (runs masking, error-code sanitisation, the API-layer
``sensitive_mask`` middleware) import these names directly, so regressions here
would silently leak secrets on every read surface.
"""

import time

import pytest

from farna.core.secret_patterns import (
    CONNECTION_STRING_PATTERN,
    CORRUPTED_MASK_RUN_FLOOR,
    MASK_BULLET,
    MASK_MOJIBAKE_SEQUENCES,
    MASK_REPLACEMENT_CHAR,
    PRIVATE_KEY_PATTERN,
    SECRET_VALUE_PATTERNS,
    SECRET_VALUE_REDACT_CHAR_CAP,
    SENSITIVE_VALUE_MASK,
    _close_marker_end,
    is_corrupted_mask_echo,
    mask_config_json,
    mask_secret_values_in_text,
)
from farna.credential_redaction import _resolve_overlaps

MASK = SENSITIVE_VALUE_MASK


class TestFlatPatternFamilies:
    """One test per SECRET_VALUE_PATTERNS family — each must fully mask a
    well-formed secret and leave a benign near-miss untouched."""

    def test_masks_aws_access_key_classic(self) -> None:
        text = "creds AKIAIOSFODNN7EXAMPLE leaked"
        masked = mask_secret_values_in_text(text)
        assert "AKIAIOSFODNN7EXAMPLE" not in masked
        assert MASK in masked

    def test_masks_aws_session_key_asia(self) -> None:
        masked = mask_secret_values_in_text("token ASIAABCDEFGHIJKLMNOP")
        assert "ASIAABCDEFGHIJKLMNOP" not in masked
        assert MASK in masked

    def test_does_not_mask_short_aws_like_string(self) -> None:
        assert mask_secret_values_in_text("AKIA") == "AKIA"
        assert mask_secret_values_in_text("AKIASMALLLEN") == "AKIASMALLLEN"

    def test_masks_google_api_key(self) -> None:
        secret = "AIza" + ("A" * 35)
        masked = mask_secret_values_in_text(f"key {secret}")
        assert secret not in masked
        assert MASK in masked

    def test_masks_github_classic_tokens(self) -> None:
        for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
            secret = prefix + ("a" * 40)
            masked = mask_secret_values_in_text(f"token {secret}")
            assert secret not in masked
            assert MASK in masked

    def test_masks_github_fine_grained_pat(self) -> None:
        secret = "github_pat_" + ("A" * 60)
        masked = mask_secret_values_in_text(secret)
        assert secret not in masked
        assert MASK in masked

    def test_does_not_mask_short_github_pat(self) -> None:
        # The fine-grained pattern requires 50+ chars after the prefix.
        assert mask_secret_values_in_text("github_pat_11ABC") == "github_pat_11ABC"

    def test_masks_github_fine_grained_pat_after_filler_text(self) -> None:
        # FAR-3421: a token adjacent to filler alphanumerics -- including in a
        # long string past the 5000-char bounded-window threshold -- must still
        # be masked (the flat patterns run over the whole text, no truncation).
        secret = "github_pat_" + ("A" * 60)
        for text in (("x" * 10) + secret, ("x" * 4990) + secret):
            masked = mask_secret_values_in_text(text)
            assert secret not in masked
            assert MASK in masked

    @pytest.mark.parametrize(
        "secret",
        [
            "AKIAIOSFODNN7EXAMPLE",
            "AIza" + ("B" * 35),
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature",
            "glpat-" + ("c" * 20),
            "lin_api_" + ("d" * 24),
            "npm_" + ("e" * 24),
            "secret_" + ("f" * 20),
            "xapp-" + ("g" * 14),
            "xoxb-1234567890-abcdefghij",
            "sk_live_" + ("a" * 24),
            "rk_live_" + ("a" * 24),
            "u+" + ("1" * 24),
        ],
        ids=[
            "aws",
            "google",
            "jwt",
            "glpat",
            "lin-api",
            "npm",
            "secret",
            "xapp",
            "slack",
            "sk-live",
            "rk-live",
            "u-plus",
        ],
    )
    def test_masks_non_sk_prefixes_after_filler_text(self, secret: str) -> None:
        text = ("x" * 4990) + secret
        masked = mask_secret_values_in_text(text)
        assert secret not in masked
        assert MASK in masked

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
        ids=[
            "risk-live-snake",
            "desk-live-snake",
            "risk-live-long-snake",
            "monkey-json-dotted",
            "api-key-json-dotted",
            "survey-json-dotted",
        ],
    )
    def test_does_not_mask_clean_snake_case_and_camel_case_identifiers(self, text: str) -> None:
        assert mask_secret_values_in_text(text) == text

    def test_masks_slack_tokens(self) -> None:
        for prefix in ("xoxb", "xoxa", "xoxp", "xoxr", "xoxs"):
            secret = f"{prefix}-1234567890-abcdefghij"
            masked = mask_secret_values_in_text(secret)
            assert secret not in masked
            assert MASK in masked

    def test_does_not_mask_short_slack_token(self) -> None:
        assert mask_secret_values_in_text("sent from xoxb-123") == "sent from xoxb-123"

    def test_masks_stripe_live_keys(self) -> None:
        for prefix in ("sk_live_", "rk_live_"):
            secret = prefix + ("a" * 24)
            masked = mask_secret_values_in_text(secret)
            assert secret not in masked
            assert MASK in masked

    def test_masks_openai_key(self) -> None:
        secret = "sk-" + ("A" * 24)
        masked = mask_secret_values_in_text(f"key {secret}")
        assert secret not in masked
        assert MASK in masked

    def test_does_not_mask_short_openai_key(self) -> None:
        assert mask_secret_values_in_text("sk-1234567890123456789") == "sk-1234567890123456789"

    def test_masks_anthropic_key(self) -> None:
        secret = "sk-ant-" + ("A" * 24)
        masked = mask_secret_values_in_text(secret)
        assert secret not in masked
        assert MASK in masked

    def test_masks_anthropic_key_with_underscore_body_in_full(self) -> None:
        # The generic ``sk-`` pattern used to run first with a body class that
        # excluded ``_``, leaving the tail after the first underscore exposed.
        secret = "sk-ant-api03-" + ("a" * 30) + "_SECRETTAIL"
        masked = mask_secret_values_in_text(secret)
        assert "_SECRETTAIL" not in masked
        assert "sk-ant-api03" not in masked
        assert MASK in masked

    def test_masks_openai_style_key_with_underscore_body_in_full(self) -> None:
        secret = "sk-proj-" + ("a" * 24) + "_tailvalue"
        masked = mask_secret_values_in_text(secret)
        assert "_tailvalue" not in masked
        assert "sk-proj" not in masked
        assert MASK in masked

    def test_masks_jwt(self) -> None:
        secret = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature"
        masked = mask_secret_values_in_text(secret)
        assert secret not in masked
        assert MASK in masked

    def test_masks_bearer_token(self) -> None:
        masked = mask_secret_values_in_text("Authorization: Bearer tok1234567890")
        assert "tok1234567890" not in masked
        assert MASK in masked

    def test_masks_basic_auth_bare_and_quoted(self) -> None:
        for text in (
            "Authorization: Basic Zm9vOmJhcg==",
            'Authorization: "Basic Zm9vOmJhcg=="',
            '{"Authorization": "Basic Zm9vOmJhcg=="}',
            "Basic Zm9vOmJhcg==",
            "Authorization: Basic Og==",
            "Basic YTpi",
            "Authorization: Basic QTpB",
            "Basic YTpB",
            "Basic cjph",
            "Basic YWI6Yw",
            "Authorization: Basic YWRtaW46cMOkc3N3b3Jk",
        ):
            masked = mask_secret_values_in_text(text)
            assert "Zm9vOmJhcg==" not in masked
            assert "Og==" not in masked
            assert "YTpi" not in masked
            assert "QTpB" not in masked
            assert "YTpB" not in masked
            assert "cjph" not in masked
            assert "YWI6Yw" not in masked
            assert "YWRtaW46cMOkc3N3b3Jk" not in masked
            assert MASK in masked
        structured = mask_config_json({"Authorization": "Basic Zm9vOmJhcg=="})
        assert "Zm9vOmJhcg==" not in str(structured)
        nested = mask_config_json({"headers": [{"Authorization": "Basic Zm9vOmJhcg=="}]})
        assert "Zm9vOmJhcg==" not in str(nested)
        assert mask_secret_values_in_text("HTTP Basic Authentication required") == "HTTP Basic Authentication required"
        assert mask_secret_values_in_text("Basic Settings") == "Basic Settings"
        assert mask_secret_values_in_text("Basic API usage") == "Basic API usage"
        assert mask_secret_values_in_text("Basic HTTP auth") == "Basic HTTP auth"
        assert mask_secret_values_in_text("Basic 2024 release") == "Basic 2024 release"
        assert mask_secret_values_in_text("Basic 2FA required") == "Basic 2FA required"
        assert mask_secret_values_in_text("Basic dGVzdA==") == "Basic dGVzdA=="
        assert mask_secret_values_in_text("Basic AA==") == "Basic AA=="


class TestPrivateKeys:
    def test_masks_multiline_private_key(self) -> None:
        key = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD\n-----END RSA PRIVATE KEY-----"
        masked = mask_secret_values_in_text(key)
        assert "BEGIN RSA PRIVATE KEY" not in masked
        assert "END RSA PRIVATE KEY" not in masked
        assert MASK in masked

    def test_masks_openssh_ec_and_pgp_flavours(self) -> None:
        for flavour in ("OPENSSH ", "EC ", "DSA ", "PGP ", ""):
            block = f"-----BEGIN {flavour}PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD\n-----END {flavour}PRIVATE KEY-----"
            masked = mask_secret_values_in_text(block)
            assert "PRIVATE KEY-----" not in masked
            assert MASK in masked

    def test_masks_encrypted_private_key_and_real_pgp_armor(self) -> None:
        body = "MIIBOgIBAAJBAKj34GkxFhD"
        for label in ("ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            block = f"-----BEGIN {label}-----\n{body}\n-----END {label}-----"
            masked = mask_secret_values_in_text(f"key: {block} tail")
            assert body not in masked, label
            assert f"-----END {label}-----" not in masked, label
            assert MASK in masked, label

    def test_masks_long_encrypted_and_pgp_private_key_blocks(self) -> None:
        long_body = "MIIBOgIBAAJBAKj34GkxFhD" * 300
        for label in ("ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            block = f"-----BEGIN {label}-----\n{long_body}\n-----END {label}-----"
            masked = mask_secret_values_in_text(f"prefix {block} suffix")
            assert "MIIBOgIBAAJBAKj34GkxFhD" not in masked, label
            assert f"-----END {label}-----" not in masked, label
            assert masked.endswith("suffix"), label

    def test_masks_truncated_private_key_fragments(self) -> None:
        body = "MIIBOgIBAAJBAKj34GkxFhD"
        for label in (
            "PRIVATE KEY",
            "RSA PRIVATE KEY",
            "EC PRIVATE KEY",
            "OPENSSH PRIVATE KEY",
            "DSA PRIVATE KEY",
            "ENCRYPTED PRIVATE KEY",
            "PGP PRIVATE KEY BLOCK",
        ):
            truncated = f"-----BEGIN {label}-----\n{body}"
            masked = mask_secret_values_in_text(truncated)
            assert body not in masked, label
            assert "-----BEGIN" not in masked, label
            long_truncated = f"-----BEGIN {label}-----\n" + (body * 300)
            assert body not in mask_secret_values_in_text(long_truncated), label

    def test_masks_malformed_private_key_end_without_swallowing_trailing_prose(self) -> None:
        body = "MIIBOgIBAAJBAKj34GkxFhD" * 300
        for label in ("PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            text = f"-----BEGIN {label}-----\n{body}\n-----END {label}\n" + "legitimate audit note line. " * 220 + "\n-----\n" + "final line " * 30
            masked = mask_secret_values_in_text(text)
            assert "MIIBOgIBAAJBAKj34GkxFhD" not in masked, label
            assert "legitimate audit note line." in masked, label
            assert "final line" in masked, label

    def test_does_not_mask_plain_text_mentioning_key(self) -> None:
        text = "the private key is stored in a vault, not inline"
        assert mask_secret_values_in_text(text) == text


class TestConnectionStrings:
    def test_masks_credentials_in_connection_string(self) -> None:
        text = "postgres://admin:secret@db.host:5432/x"
        masked = mask_secret_values_in_text(text)
        assert "secret" not in masked
        assert masked == f"postgres://admin:{MASK}@db.host:5432/x"

    def test_masks_empty_username_connection_string(self) -> None:
        masked = mask_secret_values_in_text("redis://:secretpass@host:6379")
        assert "secretpass" not in masked
        assert MASK in masked

    def test_masks_password_containing_at_to_final_at(self) -> None:
        # The bounded window must span to the FINAL ``@`` (the host separator),
        # or the password tail after the first ``@`` leaks.
        text = "https://user:pa@ss@host:8080/path"
        masked = mask_secret_values_in_text(text)
        assert "pa@ss" not in masked
        assert masked == f"https://user:{MASK}@host:8080/path"

    def test_does_not_mask_user_without_password(self) -> None:
        assert mask_secret_values_in_text("http://user@host:8080/path") == "http://user@host:8080/path"

    def test_does_not_mask_email_address(self) -> None:
        assert mask_secret_values_in_text("contact admin@example.com now") == "contact admin@example.com now"

    def test_does_not_mask_plain_url(self) -> None:
        url = "ticket #123 https://github.com/org/repo/pull/45"
        assert mask_secret_values_in_text(url) == url


class TestPassthroughSafeGuards:
    def test_non_str_passthrough_unchanged(self) -> None:
        assert mask_secret_values_in_text(None) is None
        assert mask_secret_values_in_text(12345) == 12345
        assert mask_secret_values_in_text(b"AKIAIOSFODNN7EXAMPLE") == b"AKIAIOSFODNN7EXAMPLE"

    def test_empty_string_passthrough(self) -> None:
        assert not mask_secret_values_in_text("")

    def test_clean_text_passthrough(self) -> None:
        text = "run likely hung — no output produced within 60s"
        assert mask_secret_values_in_text(text) == text

    def test_is_idempotent(self) -> None:
        sample = "boom: Bearer tok1234567890, key sk-ABCDEFGHIJKLMNOPQRST"
        once = mask_secret_values_in_text(sample)
        assert mask_secret_values_in_text(once) == once

    def test_does_not_truncate_long_benign_string(self) -> None:
        long_plain = "plain " + "x" * 8000
        masked = mask_secret_values_in_text(long_plain)
        assert masked == long_plain
        assert len(masked) == len(long_plain)

    def test_masks_secret_in_long_string_without_truncating_tail(self) -> None:
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.sig"
        long_value = f"token {token} leaked " + ("y" * 8000)
        masked = mask_secret_values_in_text(long_value)
        assert token not in masked
        assert masked.endswith("y" * 8000)
        # Only the secret's slot is replaced by the mask — the rest is intact.
        assert len(masked) == len(long_value) - len(token) + len(MASK)


class TestReDoSBoundedMasking:
    def test_masks_connection_string_straddling_slice_boundary(self) -> None:
        conn = "postgresql://admin:super%40secret%2Fpass@db.host:5432/x"
        straddle = ("w" * 4995) + conn + ("e" * 50)
        masked = mask_secret_values_in_text(straddle)
        assert "super%40secret" not in masked
        assert MASK in masked

    def test_masks_private_key_straddling_slice_boundary(self) -> None:
        key = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD\n-----END RSA PRIVATE KEY-----"
        straddle = ("z" * 4990) + key + ("q" * 100)
        masked = mask_secret_values_in_text(straddle)
        assert "BEGIN RSA PRIVATE KEY" not in masked
        assert "END RSA PRIVATE KEY" not in masked

    def test_masks_private_key_body_longer_than_cap(self) -> None:
        # A private-key block whose body exceeds the ReDoS cap must still be
        # masked in full — its close delimiter falls outside any 5000-char
        # window, so the direct span masking must kick in.
        block = "-----BEGIN RSA PRIVATE KEY-----\n" + ("MIIBOgIBAAJBAKj34GkxFhD" * 300) + "\n-----END RSA PRIVATE KEY-----"
        assert len(block) > SECRET_VALUE_REDACT_CHAR_CAP
        text = ("a" * 100) + block + ("b" * 100)
        masked = mask_secret_values_in_text(text)
        assert "BEGIN RSA PRIVATE KEY" not in masked
        assert "END RSA PRIVATE KEY" not in masked

    def test_masks_password_with_at_in_over_cap_connection_string(self) -> None:
        conn = "postgres://u:pa@ss@host:5432/db"
        straddle = ("w" * 4995) + conn + ("e" * 100)
        masked = mask_secret_values_in_text(straddle)
        assert "pa@ss" not in masked
        assert "ss@host" not in masked
        assert MASK in masked

    def test_masks_two_connection_strings_in_long_text_without_double_masking(self) -> None:
        # Two credentials in one long string: each secret's bounded window can
        # span the other, so the scan emits overlapping candidate spans and the
        # assembly must skip the already-covered one — masking each secret
        # exactly once, leaking neither password and leaving the tail intact.
        first = "postgresql://alice:s3cr3tpass@db1.internal:5432/app"
        second = "mysql://bob:an0therpw@db2.internal:3306/other"
        text = ("x" * 100) + first + " " + second + ("y" * 6000)
        masked = mask_secret_values_in_text(text)
        assert "s3cr3tpass" not in masked
        assert "an0therpw" not in masked
        assert masked.count(MASK) == 2
        assert masked.endswith("y" * 6000)

    def test_conn_anchor_without_close_at_is_skipped(self) -> None:
        # A ``://`` with no ``@`` after it carries no inline credential, so the
        # bounded window scan must skip the anchor and leave the text intact
        # (long input — the >cap windowed path, not the short-circuit sub).
        text = "https://host/path" + ("y" * 6000)
        assert mask_secret_values_in_text(text) == text

    def test_conn_anchor_without_close_at_in_over_cap_token_is_skipped(self) -> None:
        # A userinfo colon with no closing ``@`` inside the contiguous token is
        # not a connection string either; the bounded scan must skip it.
        text = "postgres://user:pass/path" + ("y" * 6000)
        assert mask_secret_values_in_text(text) == text

    def test_conn_close_beyond_bounded_region_leaves_benign_text_intact(self) -> None:
        # A ``://`` URL whose token has no userinfo colon before the path is
        # not a connection string. A distant ``@`` in the same token must not
        # pull the fail-closed span across the intervening benign text.
        text = "https://host/path" + ("y" * 6000) + "@elsewhere"
        assert mask_secret_values_in_text(text) == text

    def test_conn_anchor_does_not_swallow_prose_to_a_later_email(self) -> None:
        # Regression: a long text with a plain URL, prose and an email
        # collapsed to ``<mask>example.com`` because the fail-closed span ran
        # from the URL through the email's ``@``. Only contiguous credential
        # tokens may be masked.
        text = "https://example.com " + ("prose " * 900) + "user@example.com"
        assert mask_secret_values_in_text(text) == text

    def test_masks_over_cap_connection_string_credential_token(self) -> None:
        # A genuine connection-string token whose password exceeds the ReDoS
        # cap is still masked, bounded to that contiguous credential token.
        password = "p" * (SECRET_VALUE_REDACT_CHAR_CAP + 200)
        text = f"postgres://user:{password}@host:5432/db"
        masked = mask_secret_values_in_text(text)
        assert password not in masked
        assert masked.endswith("host:5432/db")
        assert MASK in masked

    def test_masks_connection_string_without_path_in_over_cap_text(self) -> None:
        # No ``/`` after ``://`` → the authority runs to the token end.
        text = ("x" * 6000) + " postgres://user:secretpass@host"
        masked = mask_secret_values_in_text(text)
        assert "secretpass" not in masked
        assert masked.endswith("postgres://user:" + MASK + "@host")

    def test_masks_connection_string_after_invalid_anchor_in_same_token(self) -> None:
        # The first ``://`` has no userinfo colon (not a connection string)
        # but the later anchor in the same whitespace-free token does.
        text = ("x" * 6000) + " https://host/path,postgres://u:secretpass@h"
        masked = mask_secret_values_in_text(text)
        assert "secretpass" not in masked
        assert MASK in masked

    def test_repeated_anchor_token_is_linear(self) -> None:
        # Repeated ``://`` anchors in one whitespace-free token must not
        # rescan the token per anchor (was quadratic: 32KB took ~12s).
        text = "a://" * 8000
        started = time.perf_counter()
        masked = mask_secret_values_in_text(text)
        elapsed = time.perf_counter() - started
        assert masked == text
        assert elapsed < 1.0, f"repeated-anchor masking took {elapsed:.2f}s"


class TestWindowHelpers:
    def test_resolve_overlaps_skips_already_covered_match(self) -> None:
        text = "abcdefgh"
        assert _resolve_overlaps(text, [(0, 5, "X"), (3, 8, "Y")]) == "Xfgh"

    def test_close_marker_end_connection_string_is_single_char(self) -> None:
        # Connection strings close on ``@`` (one character) — no extension.
        assert _close_marker_end("xx@yy", CONNECTION_STRING_PATTERN, 2, "@") == 3

    def test_close_marker_end_private_key_extends_past_full_marker(self) -> None:
        # Private keys close on the full ``-----END ... PRIVATE KEY-----`` tail,
        # not the short ``-----END `` anchor — otherwise the tail leaks.
        tail = "-----END RSA PRIVATE KEY-----"
        text = "z" + tail
        off = text.find("-----END ", 1)
        assert _close_marker_end(text, PRIVATE_KEY_PATTERN, off, "-----END ") == len(text)

    def test_close_marker_end_private_key_extends_past_block_suffix(self) -> None:
        tail = "-----END PGP PRIVATE KEY BLOCK-----"
        text = "z" + tail
        off = text.find("-----END ", 1)
        assert _close_marker_end(text, PRIVATE_KEY_PATTERN, off, "-----END ") == len(text)

    def test_close_marker_end_malformed_private_key_stops_at_label(self) -> None:
        # Missing trailing dashes: stop after the label rather than scanning to
        # an unrelated later ``-----`` (e.g. a markdown rule).
        tail = "-----END RSA PRIVATE KEY"
        text = "z" + tail + "\nprose ----- more prose"
        off = text.find("-----END ", 1)
        assert _close_marker_end(text, PRIVATE_KEY_PATTERN, off, "-----END ") == 1 + len(tail)

    def test_close_marker_end_private_key_without_tail_uses_anchor(self) -> None:
        text = "z-----END "
        off = text.find("-----END ", 1)
        assert _close_marker_end(text, PRIVATE_KEY_PATTERN, off, "-----END ") == off + len("-----END ")

    def test_every_pattern_entry_has_compiled_regex(self) -> None:
        for pattern, replacement in SECRET_VALUE_PATTERNS:
            assert pattern is not None
            assert replacement is not None


class TestMaskValue:
    def test_mask_is_dom_safe(self) -> None:
        # The mask is the DOM-safe bullet character, never the plain text.
        assert MASK == "\u2022\u2022\u2022\u2022\u2022\u2022"

    def test_redact_cap_is_positive(self) -> None:
        assert SECRET_VALUE_REDACT_CHAR_CAP > 0


def _cp1252_mojibake(run: str) -> str:
    """Reproduce the classic corruption: UTF-8 bytes read back through cp1252."""
    return run.encode("utf-8").decode("cp1252")


def _latin1_mojibake(run: str) -> str:
    """The same corruption through latin-1 (0x80 stays a C1 control byte)."""
    return run.encode("utf-8").decode("latin-1")


class TestCorruptedMaskEcho:
    """FAR-3206: recognise a corrupted credential mask without accepting garbage.

    The predicate must flag a value that is recognisably the mask but is not the
    exact six-bullet sentinel, while leaving the canonical sentinel, an embedded
    echo, and any bullet-free genuine value alone.
    """

    def test_mojibake_constants_match_the_real_decode(self) -> None:
        # The detection constants are the ACTUAL codepoints a legacy-code-page
        # re-decode of U+2022 produces, not hand-copied look-alikes.
        cp1252_run = _cp1252_mojibake(MASK_BULLET * 6)
        latin1_run = _latin1_mojibake(MASK_BULLET * 6)
        assert MASK_MOJIBAKE_SEQUENCES[0] in cp1252_run
        assert MASK_MOJIBAKE_SEQUENCES[1] in latin1_run

    def test_canonical_sentinel_is_not_corrupted(self) -> None:
        assert not is_corrupted_mask_echo(MASK)

    def test_embedded_canonical_sentinel_is_not_corrupted(self) -> None:
        # The masker embeds the sentinel in wider strings (e.g. ``Bearer ......``);
        # a value carrying the EXACT sentinel is a legitimate echo, not corruption.
        assert not is_corrupted_mask_echo(f"Bearer {MASK}")

    def test_five_bullets_is_corrupted(self) -> None:
        assert is_corrupted_mask_echo(MASK_BULLET * 5)

    def test_seven_bullets_contains_the_sentinel_so_is_not_corrupted(self) -> None:
        # A seven-bullet run still contains the canonical six, so it resolves as an
        # echo (the resolve path drops/restores it) rather than being rejected.
        assert not is_corrupted_mask_echo(MASK_BULLET * 7)

    def test_wrong_codepoint_in_a_bullet_run_is_corrupted(self) -> None:
        # Five bullets then a MIDDLE DOT (U+00B7) — a run with one altered glyph.
        assert is_corrupted_mask_echo(MASK_BULLET * 5 + "\u00b7")

    def test_u_fffd_substitution_run_is_corrupted(self) -> None:
        assert is_corrupted_mask_echo(MASK_REPLACEMENT_CHAR * 6)
        assert is_corrupted_mask_echo(MASK_BULLET * 5 + MASK_REPLACEMENT_CHAR)

    def test_cp1252_mojibake_is_corrupted(self) -> None:
        assert is_corrupted_mask_echo(_cp1252_mojibake(MASK_BULLET * 6))

    def test_latin1_mojibake_is_corrupted(self) -> None:
        assert is_corrupted_mask_echo(_latin1_mojibake(MASK_BULLET * 6))

    def test_empty_string_is_a_genuine_value_not_a_mask(self) -> None:
        # Empty carries no mask glyph; it round-trips as a legitimate (empty) value.
        assert not is_corrupted_mask_echo("")

    def test_single_and_double_bullets_are_not_corrupted(self) -> None:
        # Below the run floor: ordinary prose (a markdown list marker) is preserved.
        assert not is_corrupted_mask_echo(MASK_BULLET)
        assert not is_corrupted_mask_echo(MASK_BULLET * 2)

    def test_run_floor_boundary_is_exact(self) -> None:
        assert CORRUPTED_MASK_RUN_FLOOR == 3
        assert is_corrupted_mask_echo(MASK_BULLET * CORRUPTED_MASK_RUN_FLOOR)
        assert not is_corrupted_mask_echo(MASK_BULLET * (CORRUPTED_MASK_RUN_FLOOR - 1))

    def test_single_u_fffd_is_not_a_corrupted_mask(self) -> None:
        # One replacement char is not a corrupted six-glyph mask (run floor).
        assert not is_corrupted_mask_echo(MASK_REPLACEMENT_CHAR)

    def test_markdown_bullet_list_is_not_corrupted(self) -> None:
        text = "\u2022 item one\n\u2022 item two\n\u2022 item three"
        assert not is_corrupted_mask_echo(text)

    def test_bullet_run_inside_prose_is_not_corrupted(self) -> None:
        # A legitimate contiguous run inside surrounding text (a context file) is
        # a text value, not a WHOLE-value mask, and must be preserved - the guard
        # must never break a read -> write round-trip of an ordinary field.
        assert not is_corrupted_mask_echo("Intro\n\u2022\u2022\u2022\nOutro")

    def test_replacement_char_run_inside_prose_is_not_corrupted(self) -> None:
        # The same whole-value rule applies to a U+FFFD run embedded in prose.
        assert not is_corrupted_mask_echo("Intro\n\ufffd\ufffd\ufffd\nOutro")

    def test_bullet_free_secret_is_not_corrupted(self) -> None:
        assert not is_corrupted_mask_echo("ghp_" + "a" * 40)

    def test_non_string_is_not_corrupted(self) -> None:
        assert not is_corrupted_mask_echo(123)
        assert not is_corrupted_mask_echo(None)
        assert not is_corrupted_mask_echo([MASK_BULLET * 5])
