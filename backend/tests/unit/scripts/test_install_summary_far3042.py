"""FAR-3042: the Linux console's installed summary and the .deb postinst layout.

Two console-UX defects from the rc1 terminal run:

* ``scripts/install.sh`` printed its next steps out of order (the "if this
  install has already been started" paragraph and a standalone service line sat
  between the steps they belong to), and the product-analytics prompt interrupted
  the "installed" moment.
* ``scripts/linux/build-deb.sh``'s postinst echoed its next steps straight into
  dpkg's own output with no visual separation.

These are text pins on the shipped scripts; the execution proofs live in
``test_install_activation_file.py`` (Linux-only) and ``test_linux_deb_contract.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
BUILD_DEB = REPO_ROOT / "scripts" / "linux" / "build-deb.sh"

_HEREDOC_RE = re.compile(
    r"cat > \"(?P<target>[^\"]+)\" <<'(?P<tag>[A-Z_]+)'\n(?P<body>.*?)\n(?P=tag)\n",
    re.DOTALL,
)


def _install_text() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def _postinst_body() -> str:
    matches = [m.group("body") for m in _HEREDOC_RE.finditer(BUILD_DEB.read_text(encoding="utf-8")) if m.group("target").endswith("/DEBIAN/postinst")]
    assert len(matches) == 1, "expected exactly one heredoc writing the .deb postinst"
    return matches[0]


# ---------------------------------------------------------------------------
# install.sh — the installed summary
# ---------------------------------------------------------------------------


def test_summary_labels_the_command_path() -> None:
    text = _install_text()
    assert 'info "  Bundle:  ${INSTALL_ROOT}/current"' in text
    assert 'info "  Command: ${shim}"' in text


def test_summary_states_the_two_ways_to_run_it_in_order() -> None:
    text = _install_text()
    next_steps = text.index('info "Next steps (as your normal user). Run it one of these two ways:"')
    foreground = text.index('info "    farna-control start --detach        # prints the UI URL when ready"')
    service = text.index('info "    farna-control service install"')
    admin = text.index('info "  (Prefer the CLI? Seed one instead: farna-control users add you@example.com --admin)"')
    assert next_steps < foreground
    assert foreground < service
    assert service < admin


def test_summary_drops_the_out_of_order_paragraphs() -> None:
    text = _install_text()
    assert "If this install has already been started" not in text
    assert "The install creates no login account" not in text


def test_analytics_opt_in_runs_after_the_installed_summary() -> None:
    text = _install_text()
    summary = text.index('info "Farna Control bundle ${VERSION_NUM} installed."')
    call = text.index('apply_product_analytics_optin "${DATA_DIR}/config.env" "${config_env_preexisted}"')
    assert call > summary


def test_analytics_opt_in_still_treats_an_existing_config_as_already_answered() -> None:
    """Moving the ask must not make an upgrade re-prompt (FAR-2741 semantics)."""
    text = _install_text()
    assert "config_env_preexisted=1" in text
    assert '[[ "${existed_before}" -eq 1 ]]' in text


def test_analytics_secret_failure_warns_instead_of_aborting_after_consent() -> None:
    """FAR-3042 residual 3: a missing openssl after consent must not fail the install."""
    text = _install_text()
    start = text.index("configure_product_analytics_optin() {")
    end = text.index("\n}\n", start)
    helper = text[start:end]
    assert 'die "could not generate the product-analytics instance secret' not in helper
    warning = helper.index("WARNING: product analytics could not be enabled")
    blocked = helper.index("printf -v product_analytics_block")
    assert warning < blocked, "the warning must guard the write, and return before it"
    assert "return 0" in helper[warning:blocked]


# ---------------------------------------------------------------------------
# build-deb.sh — the postinst block delimiter
# ---------------------------------------------------------------------------


def test_postinst_separates_its_block_from_dpkg_output() -> None:
    lines = _postinst_body().splitlines()
    first_echo = next(index for index, line in enumerate(lines) if line.startswith("echo "))
    assert lines[first_echo] == 'echo ""'
    assert lines[first_echo + 1] == 'echo "---"'


def test_postinst_ends_with_a_blank_line_before_success() -> None:
    lines = _postinst_body().splitlines()
    assert lines[-1] == "exit 0"
    assert lines[-2] == 'echo ""'
