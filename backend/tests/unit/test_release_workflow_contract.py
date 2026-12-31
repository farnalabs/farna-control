"""Contract checks for the unified GitHub Release publication paths."""

import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
RC_VALIDATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "rc-validate.yml"
STAPLE_RETRY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "macos-staple-retry.yml"
MACOS_INSTALLER_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "macos-installer.yml"
STAPLE_HELPER = REPO_ROOT / "scripts" / "macos" / "staple-and-verify.sh"

_MATRIX_START = "docker-upgrade-rollback:"
# The fuzz leg is the job after the matrix (renamed from `pen-test` when it became
# a two-pass matrix job in FAR-2800); it is also the boundary of the matrix text.
_FUZZ_JOB_START = "rc-fuzz:"
_PREDECESSOR_START = "Resolve the previous published immutable bundle tag"
_MATRIX_RUN_START = "Run the Docker upgrade / failure / rollback matrix"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"{name} module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release_validator() -> Any:
    return _load_module("validate_release_tag", REPO_ROOT / "scripts" / "validate_release_tag.py")


def _render_helper() -> Any:
    return _load_module("render_validation_compose", REPO_ROOT / "scripts" / "render_validation_compose.py")


def _release_workflow_text() -> str:
    return RELEASE_WORKFLOW.read_text(encoding="utf-8")


def _rc_validate_text() -> str:
    return RC_VALIDATE_WORKFLOW.read_text(encoding="utf-8")


def _rc_validate_matrix_text() -> str:
    workflow = _rc_validate_text()
    return workflow[workflow.index(_MATRIX_START) : workflow.index(_FUZZ_JOB_START)]


def _rc_validate_step(step_name: str) -> dict[str, Any]:
    workflow = yaml.safe_load(_rc_validate_text())
    steps = workflow["jobs"]["docker-upgrade-rollback"]["steps"]
    matches = [step for step in steps if step.get("name") == step_name]
    if len(matches) != 1:
        raise AssertionError(f"expected exactly one {step_name!r} step, found {len(matches)}")
    return dict(matches[0])


_COMPOSE_VAR = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<modifier>:[-?])(?P<argument>[^}]*))?\}")


def _expand_compose_env(text: str, environ: dict[str, str]) -> str:
    """Resolve compose ``${VAR}``, ``${VAR:-default}`` and ``${VAR:?error}`` expressions."""

    def substitute(match: re.Match[str]) -> str:
        name = match.group("name")
        modifier = match.group("modifier")
        value = environ.get(name)
        if modifier == ":-":
            return value or match.group("argument")
        if modifier == ":?":
            if not value:
                raise KeyError(match.group("argument"))
            return value
        if value is None:
            raise KeyError(name)
        return value

    return _COMPOSE_VAR.sub(substitute, text)


def _real_attestation_payload(sha256: str) -> list[dict[str, Any]]:
    """Mirror the real ``gh attestation verify --format json`` output shape.

    Each entry is the attested-artifact-processing result
    (``{"attestation": <bundle>, "verificationResult": ...}``, cli/cli
    ``pkg/cmd/attestation/verification.AttestationProcessingResult``) and the
    in-toto statement carrying the ``subject`` array lives at
    ``verificationResult.statement`` (sigstore-go ``verify.VerificationResult``).
    Live capture needs GHCR pull access, which this environment does not have,
    so this fixture encodes that real nesting directly from those structs.
    """
    return [
        {
            "attestation": {
                "bundle": {
                    "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
                    "dsseEnvelope": {"payloadType": "application/vnd.in-toto+json"},
                },
                "bundle_url": "",
                "initiator": "farnalabs",
            },
            "verificationResult": {
                "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
                "statement": {
                    "_type": "https://in-toto.io/Statement/v1",
                    "predicateType": "https://slsa.dev/provenance/v1",
                    "subject": [
                        {
                            "name": "ghcr.io/farnalabs/farna-control",
                            "digest": {"sha256": sha256},
                        }
                    ],
                    "predicate": {"buildDefinition": {"buildType": "https://slsa-framework.github.io/github-actions-buildtypes/workflow/v1"}},
                },
                "signature": {"certificate": {"subjectAlternativeName": ("https://github.com/farnalabs/farna-control/.github/workflows/release-unified.yml@refs/tags/v0.1.0-rc1")}},
                "verifiedTimestamps": [
                    {
                        "type": "Tlog",
                        "uri": "https://rekor.sigstore.dev",
                        "timestamp": "2026-11-08T00:00:00Z",
                    }
                ],
                "verifiedIdentity": {"subjectAlternativeName": ("https://github.com/farnalabs/farna-control/.github/workflows/release-unified.yml@refs/tags/v0.1.0-rc1")},
            },
        }
    ]


def test_bundle_release_uses_product_title_without_changing_bundle_identity() -> None:
    workflow = _release_workflow_text()
    publication = workflow[workflow.index('RELEASE_TITLE="Farna Control ${RC_TAG}"') :]
    existing_release, new_release = publication.split("          else\n", maxsplit=1)

    assert "TAG: bundle-v${{ inputs.version }}" in workflow
    assert 'RELEASE_TITLE="Farna Control ${RC_TAG}"' in publication
    assert 'gh release edit "$TAG" --title "$RELEASE_TITLE"' in existing_release
    assert 'gh release upload "$TAG" "${ASSETS[@]}"' in existing_release
    assert 'gh release create "$TAG"' in new_release
    assert '--title "$RELEASE_TITLE"' in new_release
    assert '--title "$TAG"' not in publication
    assert 'release=f"bundle-v{version}"' in workflow


def test_ga_release_uses_product_title_while_tag_stays_machine_facing() -> None:
    workflow = _release_workflow_text()
    promotion = workflow[workflow.index('RELEASE_TITLE="Farna Control ${GA_TAG}"') :]

    assert 'GA_TAG="v${VERSION}"' in workflow
    assert 'RELEASE_TITLE="Farna Control ${GA_TAG}"' in promotion
    assert 'gh release edit "$GA_TAG" --target "$GA_SHA" --title "$RELEASE_TITLE"' in promotion
    assert 'gh release create "$GA_TAG" --target "$GA_SHA" --title "$RELEASE_TITLE"' in promotion
    assert '--title "$GA_TAG"' not in promotion


def test_rc_validation_runs_the_docker_acceptance_matrix_before_the_fuzz_leg() -> None:
    workflow = _rc_validate_text()
    matrix_start = workflow.index(_MATRIX_START)
    fuzz_start = workflow.index(_FUZZ_JOB_START)
    matrix = workflow[matrix_start:fuzz_start]

    assert "needs: [clean-host-compose]" in matrix
    assert "needs: [clean-host-compose, docker-upgrade-rollback]" in workflow[fuzz_start:]
    assert "scripts/verify_compose_upgrade_rollback.py" in matrix
    assert '--old-tag "$OLD_TAG"' in matrix
    assert '--new-tag "$RC_TAG"' in matrix
    assert "alpha-docker-upgrade-rollback-${{ github.run_id }}" in matrix
    assert "scripts/render_validation_compose.py" in matrix
    assert "packaged compose asset is intentionally hard-pinned to RC_TAG" in matrix
    assert matrix_start < fuzz_start


def test_rc_validation_renders_matrix_compose_without_a_concrete_tag() -> None:
    step = _rc_validate_step("Render matrix compose image from the phase TAG")
    run = step["run"]

    assert "scripts/render_validation_compose.py" in run
    assert '--compose-file "$MATRIX_COMPOSE_FILE"' in run
    # The default selector path must be used: a concrete --tag would make every
    # matrix phase exercise one tag instead of the TAG each phase supplies.
    assert "--tag" not in run
    assert "TAG" in run


def test_rc_validation_matrix_renders_phase_tags_through_compose_substitution(tmp_path: Path) -> None:
    compose_file = tmp_path / "docker-compose.prod.yml"
    compose_file.write_text(
        "services:\n  modulo:\n    image: ghcr.io/farnalabs/farna-control:v1.1.0-rc1\n",
        encoding="utf-8",
    )
    helper = REPO_ROOT / "scripts" / "render_validation_compose.py"
    result = subprocess.run(  # noqa: S603 - fixed repository helper under test
        [sys.executable, str(helper), "--compose-file", str(compose_file)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0
    rendered = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    expression = rendered["services"]["modulo"]["image"]
    selector = "${TAG:?TAG is required - set the image tag for this matrix phase}"
    assert expression == f"ghcr.io/farnalabs/farna-control:{selector}"

    # The selector must REQUIRE TAG: an unset variable has to fail rather than
    # silently render an empty tag that no registry can resolve.
    with pytest.raises(KeyError, match="TAG is required"):
        _expand_compose_env(expression, {})

    phases = {
        "clean-install-old": "v1.0.0",
        "upgrade-new": "v1.1.0-rc1",
        "failed-upgrade": "v1.1.0-rc1",
        "rollback-old": "v1.0.0",
    }
    rendered_images = {phase: _expand_compose_env(expression, {"TAG": tag}) for phase, tag in phases.items()}

    assert rendered_images == {
        "clean-install-old": "ghcr.io/farnalabs/farna-control:v1.0.0",
        "upgrade-new": "ghcr.io/farnalabs/farna-control:v1.1.0-rc1",
        "failed-upgrade": "ghcr.io/farnalabs/farna-control:v1.1.0-rc1",
        "rollback-old": "ghcr.io/farnalabs/farna-control:v1.0.0",
    }
    assert rendered_images["clean-install-old"] == rendered_images["rollback-old"]
    assert rendered_images["upgrade-new"] == rendered_images["failed-upgrade"]
    assert rendered_images["clean-install-old"] != rendered_images["upgrade-new"]


def test_render_helper_renders_a_concrete_tag_on_request(tmp_path: Path) -> None:
    compose_file = tmp_path / "docker-compose.prod.yml"
    compose_file.write_text(
        "services:\n  modulo:\n    image: ghcr.io/farnalabs/farna-control:v1.1.0-rc1\n",
        encoding="utf-8",
    )

    _render_helper().render_matrix_compose(compose_file, "v1.0.0")

    rendered = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    assert rendered["services"]["modulo"]["image"] == "ghcr.io/farnalabs/farna-control:v1.0.0"


def test_render_helper_fails_when_no_modulo_image_line_exists(tmp_path: Path) -> None:
    compose_file = tmp_path / "docker-compose.prod.yml"
    compose_file.write_text("services:\n  db:\n    image: postgres:16\n", encoding="utf-8")

    with pytest.raises(ValueError, match="expected exactly one modulo image to render, found 0"):
        _render_helper().render_matrix_compose(compose_file)


def test_render_helper_refuses_multiple_modulo_image_lines(tmp_path: Path) -> None:
    compose_file = tmp_path / "docker-compose.prod.yml"
    original = "services:\n  modulo:\n    image: ghcr.io/farnalabs/farna-control:v1.0.0\n  worker:\n    image: ghcr.io/farnalabs/farna-control:v1.0.0\n"
    compose_file.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="expected exactly one modulo image to render, found 2"):
        _render_helper().render_matrix_compose(compose_file)

    assert compose_file.read_text(encoding="utf-8") == original


def test_rc_validation_refuses_to_claim_docker_matrix_without_previous_release() -> None:
    matrix = _rc_validate_matrix_text()

    assert "no previous published bundle-v* release exists" in matrix
    assert "refusing to claim Docker upgrade/rollback coverage" in matrix
    assert "could not resolve a previous published bundle-v* release" in matrix


def test_rc_validation_resolves_the_previous_bundle_tag_from_the_current_release() -> None:
    workflow = _rc_validate_text()
    matrix = workflow[workflow.index(_PREDECESSOR_START) : workflow.index(_MATRIX_RUN_START)]

    assert 'current_bundle_tag="bundle-v${version}"' in matrix
    assert "scripts/validate_release_tag.py resolve-previous" in matrix
    assert '--current "$current_bundle_tag"' in matrix
    # The current bundle is published only after this validation is dispatched,
    # so the step must not require it in the release history.
    assert "release-unified publishes the current bundle AFTER it dispatches this" in matrix
    assert "the current tag itself is excluded" in matrix
    assert "bundle-v*) ;;" in matrix
    assert 'gh release download "$bundle_tag"' in matrix
    assert 'echo "OLD_TAG=$old_tag" >> "$GITHUB_ENV"' in matrix
    assert 'old_tag="bundle-v' not in matrix


def test_rc_validation_current_bundle_tag_selects_the_previous_published_tag() -> None:
    validator = _release_validator()
    releases = [
        {"tag_name": "bundle-v1.2.0", "draft": False, "prerelease": False},
        {"tag_name": "bundle-v1.3.0", "draft": False, "prerelease": False},
    ]

    assert validator.resolve_previous_release([releases], "bundle-v1.3.0") == "bundle-v1.2.0"


def test_rc_validation_resolves_predecessor_when_current_bundle_is_not_published() -> None:
    validator = _release_validator()
    releases = [
        [
            {"tag_name": "bundle-v1.1.0", "draft": False, "prerelease": False},
            {"tag_name": "bundle-v1.2.0", "draft": False, "prerelease": False},
        ]
    ]

    # The RC's own bundle release does not exist yet at dispatch time.
    assert validator.resolve_previous_release(releases, "bundle-v1.3.0") == "bundle-v1.2.0"


def test_rc_validation_predecessor_never_selects_current_or_a_newer_release() -> None:
    validator = _release_validator()

    assert (
        validator.resolve_previous_release(
            [[{"tag_name": "bundle-v1.3.0", "draft": False, "prerelease": False}]],
            "bundle-v1.3.0",
        )
        is None
    )
    assert (
        validator.resolve_previous_release(
            [[{"tag_name": "bundle-v1.4.0", "draft": False, "prerelease": False}]],
            "bundle-v1.3.0",
        )
        is None
    )


def test_rc_validation_predecessor_ignores_drafts_and_prereleases() -> None:
    validator = _release_validator()
    releases = [
        [
            {"tag_name": "bundle-v1.0.0", "draft": False, "prerelease": False},
            {"tag_name": "bundle-v1.1.0", "draft": True, "prerelease": False},
            {"tag_name": "bundle-v1.2.0", "draft": False, "prerelease": True},
        ]
    ]

    assert validator.resolve_previous_release(releases, "bundle-v1.3.0") == "bundle-v1.0.0"


def test_rc_validation_rejects_predecessor_checksum_and_version_mismatches() -> None:
    workflow = _rc_validate_text()
    matrix = workflow[workflow.index(_PREDECESSOR_START) : workflow.index(_MATRIX_RUN_START)]

    assert 'gh release download "$bundle_tag"' in matrix
    assert "--pattern SHA256SUMS" in matrix
    assert 'published_sums="$RUNNER_TEMP/SHA256SUMS"' in matrix
    assert "no SHA256SUMS artifact" in matrix
    assert 'no checksum for $(basename "$downloaded_archive")' in matrix
    assert "checksum mismatch for published predecessor bundle asset" in matrix
    assert 'BUNDLE_VERSION="$bundle_version"' in matrix
    assert "published predecessor bundle version" in matrix
    assert "including any RC suffix" in matrix


def _bundle_release(tag: str, *asset_names: str) -> dict[str, Any]:
    """A published bundle release entry as the list-releases API returns it."""
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": [{"name": name} for name in asset_names],
    }


def _predecessor_asset_resolver() -> str:
    """The asset-name resolver exactly as the workflow ships it.

    The job checks out the RC tag's tree, so the resolver cannot live in a
    ``scripts/`` helper added after that RC was cut - it is embedded in the
    workflow and these tests execute that embedded code, not a copy of it.
    """
    run = _rc_validate_step(_PREDECESSOR_START)["run"]
    return _python_heredoc(run, "ASSET")


def _resolve_predecessor_asset(
    tmp_path: Path,
    release_pages: Any,
    bundle_tag: str,
    bundle_version: str,
) -> subprocess.CompletedProcess[str]:
    release_json = tmp_path / "release-pages.json"
    release_json.write_text(json.dumps(release_pages), encoding="utf-8")
    return subprocess.run(  # noqa: S603 - fixed in-workflow resolver under test
        [sys.executable, "-c", _predecessor_asset_resolver(), str(release_json), bundle_tag, bundle_version],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_rc_validation_predecessor_compose_asset_resolves_the_legacy_naming(tmp_path: Path) -> None:
    # bundle-v0.3.328 was published before the FAR-2580 artefact rename, so its
    # compose asset keeps the modulo-<v>-compose.tar.gz name. The upgrade matrix
    # must still find it instead of demanding the post-rename name.
    release_pages = [
        [
            _bundle_release(
                "bundle-v0.3.328",
                "modulo-0.3.328-compose.tar.gz",
                "modulo-0.3.328-linux-amd64.tar.gz",
                "Modulo-0.3.328-macos-arm64.dmg",
                "SHA256SUMS",
            )
        ]
    ]

    result = _resolve_predecessor_asset(tmp_path, release_pages, "bundle-v0.3.328", "0.3.328")

    assert result.returncode == 0
    assert result.stdout.strip() == "modulo-0.3.328-compose.tar.gz"


def test_rc_validation_predecessor_compose_asset_resolves_the_post_rename_naming(tmp_path: Path) -> None:
    release_pages = [
        [
            _bundle_release(
                "bundle-v0.3.329",
                "farna-control-0.3.329-compose.tar.gz",
                "farna-control-0.3.329-linux-amd64.tar.gz",
                "SHA256SUMS",
            )
        ]
    ]

    result = _resolve_predecessor_asset(tmp_path, release_pages, "bundle-v0.3.329", "0.3.329")

    assert result.returncode == 0
    assert result.stdout.strip() == "farna-control-0.3.329-compose.tar.gz"


def test_rc_validation_predecessor_compose_asset_prefers_the_current_naming_when_both_exist(tmp_path: Path) -> None:
    release_pages = [
        [
            _bundle_release(
                "bundle-v0.3.329",
                "modulo-0.3.329-compose.tar.gz",
                "farna-control-0.3.329-compose.tar.gz",
            )
        ]
    ]

    # Deterministic: the post-rename asset is the artefact of record. Integrity
    # is unchanged either way because the SHA256SUMS entry is matched against
    # whichever name this returns.
    result = _resolve_predecessor_asset(tmp_path, release_pages, "bundle-v0.3.329", "0.3.329")

    assert result.returncode == 0
    assert result.stdout.strip() == "farna-control-0.3.329-compose.tar.gz"


def test_rc_validation_predecessor_compose_asset_names_both_patterns_when_neither_exists(tmp_path: Path) -> None:
    release_pages = [
        [
            _bundle_release(
                "bundle-v0.3.328",
                "modulo-0.3.327-compose.tar.gz",
                "modulo-0.3.328-linux-amd64.tar.gz",
                "SHA256SUMS",
            )
        ]
    ]

    result = _resolve_predecessor_asset(tmp_path, release_pages, "bundle-v0.3.328", "0.3.328")

    assert result.returncode == 1
    assert "bundle-v0.3.328" in result.stderr
    assert "farna-control-0.3.328-compose.tar.gz" in result.stderr
    assert "modulo-0.3.328-compose.tar.gz" in result.stderr
    assert not result.stdout


def test_rc_validation_predecessor_compose_asset_fails_closed_for_an_unpublished_bundle(tmp_path: Path) -> None:
    draft = {
        "tag_name": "bundle-v0.3.328",
        "draft": True,
        "prerelease": False,
        "assets": [{"name": "modulo-0.3.328-compose.tar.gz"}],
    }

    unpublished = _resolve_predecessor_asset(tmp_path, [[draft]], "bundle-v0.3.328", "0.3.328")
    absent = _resolve_predecessor_asset(
        tmp_path,
        [[_bundle_release("bundle-v0.3.327", "modulo-0.3.327-compose.tar.gz")]],
        "bundle-v0.3.328",
        "0.3.328",
    )

    assert unpublished.returncode == 1
    assert "is not a published release" in unpublished.stderr
    assert absent.returncode == 1
    assert "does not contain bundle-v0.3.328" in absent.stderr


def test_rc_validation_resolves_the_predecessor_compose_asset_name_from_the_release() -> None:
    workflow = _rc_validate_text()
    matrix = workflow[workflow.index(_PREDECESSOR_START) : workflow.index(_MATRIX_RUN_START)]

    # The resolver is embedded in the workflow, not a scripts/ helper: the job
    # checks out the RC tag's tree, which predates any helper added later.
    assert "<<'ASSET'" in matrix
    assert "farna-control-{bundle_version}-compose.tar.gz" in matrix
    assert "modulo-{bundle_version}-compose.tar.gz" in matrix
    assert '--pattern "$compose_asset"' in matrix
    assert 'downloaded_archive="$RUNNER_TEMP/${compose_asset}"' in matrix
    # The resolved name is still cross-checked against the bundle version.
    assert 'farna-control-"${bundle_version}"-compose.tar.gz)' in matrix
    assert 'modulo-"${bundle_version}"-compose.tar.gz)' in matrix
    # The fixed post-rename name must not be hard-coded: a legacy predecessor
    # release carries no such asset and the download would fail.
    assert '--pattern "farna-control-${bundle_version}-compose.tar.gz"' not in matrix
    # Only the filename lookup is tolerant - every integrity gate still runs
    # against whichever name the release actually carries.
    assert "--pattern SHA256SUMS" in matrix
    assert 'no checksum for $(basename "$downloaded_archive")' in matrix
    assert 'checksum mismatch for published predecessor bundle asset $(basename "$downloaded_archive")' in matrix
    assert "does not contain docker-compose.prod.yml" in matrix
    assert 'gh attestation verify "$old_subject"' in matrix
    assert "verify-image-digest" in matrix


def test_rc_validation_records_the_predecessor_asset_name_it_used() -> None:
    workflow = _rc_validate_text()
    predecessor = workflow[workflow.index(_PREDECESSOR_START) : workflow.index(_MATRIX_RUN_START)]

    # The job log says which name was used (and that it was the legacy one).
    assert 'echo "Using predecessor bundle ${bundle_tag} compose asset ${compose_asset} (${predecessor_naming} naming)."' in predecessor
    # The record is written only after provenance verified, so it can never
    # name a predecessor that failed validation.
    verified_at = predecessor.index("Verified predecessor image identity:")
    assert predecessor.index('"compose_asset": "${compose_asset}"') > verified_at
    assert predecessor.index('"asset_naming": "${predecessor_naming}"') > verified_at
    assert predecessor.index('"bundle_tag": "${bundle_tag}"') > verified_at
    assert '"verified": true' in predecessor

    # ...and the evidence artefact carries it too.
    step = _rc_validate_step("Record predecessor bundle asset evidence")
    run = step["run"]
    assert step["if"] == "always()"
    assert 'predecessor_record="$RUNNER_TEMP/predecessor-asset.json"' in run
    assert 'evidence_dir="$RUNNER_TEMP/compose-matrix-evidence"' in run
    assert 'cp "$predecessor_record" "$evidence_dir/predecessor-asset.json"' in run

    # The record must run after the matrix (which refuses a non-empty evidence
    # directory) and before the upload that ships it.
    matrix = _rc_validate_matrix_text()
    assert matrix.index(_MATRIX_RUN_START) < matrix.index("Record predecessor bundle asset evidence") < matrix.index("Upload Docker acceptance evidence")


def test_image_digest_verification_accepts_real_attestation_verify_shape() -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64
    attestation = _real_attestation_payload("a" * 64)

    assert validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", digest, attestation) == digest


def test_image_digest_verification_rejects_subject_at_the_wrong_nesting() -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64
    # A regression guard: the pre-fix reader looked for ``subject`` directly
    # under ``verificationResult`` and therefore never saw real attestations.
    attestation = {"verificationResult": {"subject": [{"digest": {"sha256": "a" * 64}}]}}

    with pytest.raises(validator.ReleaseValidationError, match="does not contain resolved digest"):
        validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", digest, attestation)


def test_image_digest_verification_rejects_a_foreign_attested_subject() -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64
    attestation = _real_attestation_payload("b" * 64)

    with pytest.raises(validator.ReleaseValidationError, match="does not contain resolved digest"):
        validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", digest, attestation)


def test_image_digest_verification_accepts_a_bare_top_level_statement() -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64
    attestation = {"subject": [{"digest": {"sha256": "a" * 64}}]}

    assert validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", digest, attestation) == digest


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/attacker/farna-control:v1.2.3",
        "ghcr.io/farnalabs/farna-control-evil:v1.2.3",
        "docker.io/farnalabs/farna-control:v1.2.3",
    ],
)
def test_image_digest_verification_rejects_foreign_images(image: str) -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64
    attestation = _real_attestation_payload("a" * 64)

    with pytest.raises(validator.ReleaseValidationError, match=re.escape("must be this project's GHCR reference")):
        validator.verify_image_digest(image, digest, attestation)


def test_image_digest_verification_fails_closed_for_missing_provenance() -> None:
    validator = _release_validator()
    digest = "sha256:" + "a" * 64

    with pytest.raises(validator.ReleaseValidationError, match="does not contain resolved digest"):
        validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", digest, {})


def test_image_digest_verification_ignores_unrelated_nested_sha256_metadata() -> None:
    validator = _release_validator()
    requested = "sha256:" + "a" * 64
    attestation = _real_attestation_payload("b" * 64)
    attestation[0]["verificationResult"]["statement"]["predicate"] = {"metadata": {"sha256": "a" * 64}}

    with pytest.raises(validator.ReleaseValidationError, match="does not contain resolved digest"):
        validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", requested, attestation)


def test_image_digest_verification_rejects_malformed_subject_digest() -> None:
    validator = _release_validator()
    requested = "sha256:" + "a" * 64
    attestation = _real_attestation_payload("not-a-digest")

    with pytest.raises(validator.ReleaseValidationError, match="does not contain resolved digest"):
        validator.verify_image_digest("ghcr.io/farnalabs/farna-control:v1.2.3", requested, attestation)


def test_image_digest_cli_accepts_attestation_json_and_rejects_missing_digest(
    tmp_path: Path,
) -> None:
    import json

    digest = "sha256:" + "a" * 64
    attestation_path = tmp_path / "attestation.json"
    attestation_path.write_text(json.dumps(_real_attestation_payload("a" * 64)), encoding="utf-8")
    script = REPO_ROOT / "scripts" / "validate_release_tag.py"
    command = [
        sys.executable,
        str(script),
        "verify-image-digest",
        "--image",
        "ghcr.io/farnalabs/farna-control:v1.2.3",
        "--digest",
        digest,
        "--attestation-json",
        str(attestation_path),
    ]

    success = subprocess.run(  # noqa: S603 - fixed CLI under test
        command, capture_output=True, text=True, check=False, timeout=30
    )
    assert success.returncode == 0
    assert success.stdout.strip() == digest
    assert not success.stderr

    missing = subprocess.run(  # noqa: S603 - fixed CLI under test
        [*command[:-1], str(tmp_path / "missing.json")],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert missing.returncode == 1
    assert "cannot read GitHub API JSON" in missing.stderr


def test_rc_validation_uses_predecessor_bundle_image_tag_before_promotion() -> None:
    workflow = _rc_validate_text()
    matrix = workflow[workflow.index(_PREDECESSOR_START) : workflow.index(_MATRIX_RUN_START)]

    assert 'gh release download "$bundle_tag"' in matrix
    assert 'compose_file="$bundle_dir/docker-compose.prod.yml"' in matrix
    assert 'service = services.get("farna-control") or services.get("modulo") or {}' in matrix
    assert 'image = service.get("image")' in matrix
    assert 'old_tag="$(COMPOSE_FILE="$compose_file" BUNDLE_VERSION="$bundle_version" \\' in matrix
    assert "uv run --no-project --no-sync --no-build --with pyyaml==6.0.3 python - <<'PY'" in matrix
    assert 'BUNDLE_VERSION="$bundle_version" python3' not in matrix
    assert 're.fullmatch(r"v[0-9]+\\.[0-9]+\\.[0-9]+(?:-rc[0-9]+)?", tag)' in matrix
    assert 'expected_version = os.environ["BUNDLE_VERSION"]' in matrix
    assert "published predecessor bundle version" in matrix
    assert "predecessor compose pins non-immutable or unexpected image tag" in matrix
    assert 'docker buildx imagetools inspect "$old_image"' in matrix
    assert 'gh attestation verify "$old_subject"' in matrix
    assert "verify-image-digest" in matrix
    assert "no verifiable build provenance" in matrix
    assert 'published_sums="$RUNNER_TEMP/SHA256SUMS"' in matrix
    assert 'no checksum for $(basename "$downloaded_archive")' in matrix
    assert "checksum mismatch for published predecessor bundle asset" in matrix
    assert "does not derive old_tag from bundle_tag" not in matrix


def test_rc_validation_does_not_export_a_dead_old_image_digest() -> None:
    text = _rc_validate_text()

    assert "OLD_IMAGE_DIGEST" not in text


def test_rc_validation_evidence_upload_tolerates_a_missing_directory() -> None:
    step = _rc_validate_step("Upload Docker acceptance evidence")

    assert step["with"]["if-no-files-found"] == "warn"
    assert step["with"]["path"] == "${{ runner.temp }}/compose-matrix-evidence"


# ---------------------------------------------------------------------------
# FAR-2480: retryable notarization stapling
#
# Apple CloudKit ticket delivery lags notarization, so the in-run staple retry
# can exhaust without meaning the notarization is lost. Stapling must move to a
# retryable, idempotent path, and the release must not fail because the ticket
# has not propagated yet. These are the structural pins for that split.
# ---------------------------------------------------------------------------


def _staple_retry_workflow_text() -> str:
    return STAPLE_RETRY_WORKFLOW.read_text(encoding="utf-8")


def _staple_retry_workflow() -> dict[str, Any]:
    return yaml.safe_load(_staple_retry_workflow_text())


def _workflow_triggers(workflow: dict[str, Any]) -> dict[Any, Any]:
    # PyYAML resolves the unquoted `on` key to boolean True (YAML 1.1).
    raw = workflow.get("on", workflow.get(True))
    assert isinstance(raw, dict), "workflow must declare at least one trigger"
    return raw


def _python_heredoc(script: str, marker: str) -> str:
    start = script.index("<<'" + marker + "'")
    body = script[start:].split("\n", 1)[1]
    return body[: body.index("\n" + marker)]


def test_macos_staple_retry_workflow_exists_and_is_dispatch_and_scheduled() -> None:
    assert STAPLE_RETRY_WORKFLOW.is_file(), "the FAR-2480 staple retry workflow must exist"
    workflow = _staple_retry_workflow()
    triggers = _workflow_triggers(workflow)

    assert "workflow_dispatch" in triggers, "the retry must be dispatchable on demand"
    assert "schedule" in triggers, "the retry must run on a schedule as the backstop"
    schedule = triggers["schedule"]
    assert isinstance(schedule, list)
    assert schedule
    assert any("cron" in entry for entry in schedule)

    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    for name in ("version", "architecture", "release_tag", "run_id", "force"):
        assert name in dispatch_inputs, f"workflow_dispatch must declare the '{name}' input"
    assert set(dispatch_inputs["architecture"]["options"]) == {"all", "arm64", "x86_64"}


def test_macos_staple_retry_invokes_the_idempotent_helper() -> None:
    workflow = _staple_retry_workflow()
    run_scripts = [step["run"] for job in workflow["jobs"].values() for step in job.get("steps", []) if isinstance(step.get("run"), str)]
    combined = "\n".join(run_scripts)

    assert "scripts/macos/staple-and-verify.sh" in combined, "the workflow must run the staple helper"
    helper = STAPLE_HELPER.read_text(encoding="utf-8")
    # Idempotency: the guard must run BEFORE the staple action. A guard that is
    # removed or reordered lets a schedule re-staple an already-good DMG.
    guard = helper.index("xcrun stapler validate")
    action = helper.index("xcrun stapler staple")
    assert guard < action, "the already-stapled guard must precede the staple action"
    assert "record_result unchanged" in helper
    assert "record_result stapled" in helper


def test_macos_staple_helper_keeps_every_hard_gate() -> None:
    helper = STAPLE_HELPER.read_text(encoding="utf-8")

    # Every gate is fail-closed and none may be dropped.
    assert "codesign --verify" in helper
    assert "xcrun stapler staple" in helper
    assert "xcrun stapler validate" in helper
    assert "spctl --assess" in helper
    assert "hdiutil verify" in helper
    assert "set -euo pipefail" in helper


def _step(workflow: dict[str, Any], job_id: str, step_name: str) -> dict[str, Any]:
    for step in workflow["jobs"][job_id].get("steps", []):
        if step.get("name") == step_name:
            return step
    raise AssertionError(f"job {job_id!r} has no step named {step_name!r}")


def _release_upload_command(workflow: dict[str, Any], job_id: str, step_name: str) -> str:
    """Return the full `gh release upload` invocation, continuations joined.

    Scoped to the named step on purpose: `gh release download ... --clobber`
    also appears in these workflows, and the completion marker has its own
    `gh release upload`, so a whole-file `"--clobber" in text` check passes even
    when `--clobber` is removed from the DMG upload.
    """
    script = _step(workflow, job_id, step_name)["run"]
    lines = script[script.index("gh release upload") :].splitlines()
    command: list[str] = []
    for line in lines:
        command.append(line.strip())
        if not line.rstrip().endswith("\\"):
            break
    return " ".join(command)


def test_macos_staple_retry_republishes_with_clobber() -> None:
    workflow = _staple_retry_workflow()
    upload = _release_upload_command(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")

    assert "gh release upload" in upload, "the retry must attach the stapled DMG to the release"
    assert "--clobber" in upload.split(), "replacing the unstapled asset requires --clobber on the upload"
    # The retry regenerates the checksum file and signed manifest in the same job
    # as the clobber, so replacement never publishes stale hashes.
    text = STAPLE_RETRY_WORKFLOW.read_text(encoding="utf-8")
    assert "SHA256SUMS" in text
    assert "RELEASE_MANIFEST.json" in text
    assert "sha256sum --check SHA256SUMS" in text


def test_macos_staple_retry_republish_is_consistency_driven() -> None:
    workflow = _staple_retry_workflow()
    publish = workflow["jobs"]["publish-stapled"]
    condition = " ".join(str(publish["if"]).split())

    assert "needs.resolve-target.outputs.release_tag != ''" in condition
    # Regression pin: gating the publish job on the staple result is what left a
    # partial upload permanently unrepaired - the next run's staple is a no-op
    # `unchanged`, so nothing ever regenerated the stale metadata.
    assert "needs.staple.outputs.changed" not in condition, "publication must be driven by metadata consistency, not by whether this run stapled"

    detect = _step(workflow, "publish-stapled", "Detect whether the release metadata matches its artefacts")
    script = detect["run"]
    assert "needs_republish" in script
    assert "SHA256SUMS" in script
    assert "RELEASE_MANIFEST.json" in script
    # The decision is made from the release's ACTUAL bytes, not from the staple log.
    assert "sha256" in script
    for step_name in (
        "Regenerate SHA256SUMS and the signed release manifest",
        "Publish the stapled DMG(s) and refreshed manifest",
    ):
        step = _step(workflow, "publish-stapled", step_name)
        assert "needs_republish == 'true'" in str(step.get("if", "")), f"{step_name!r} must only run when the metadata disagrees with the artefacts"


def test_macos_staple_retry_verifies_the_published_metadata() -> None:
    workflow = _staple_retry_workflow()
    verify = _step(workflow, "publish-stapled", "Verify the published release metadata")
    script = verify["run"]

    assert "needs_republish == 'true'" in str(verify.get("if", ""))
    # Re-reads the metadata FROM the release - the local copies prove nothing
    # about what was published.
    assert "gh release download" in script
    assert "SHA256SUMS" in script
    assert "RELEASE_MANIFEST.json" in script
    # ...and compares it against the published asset digests, failing on mismatch.
    assert "releases/tags" in script
    assert "verify_signature" in script
    assert "raise SystemExit" in script


def test_macos_staple_retry_records_and_honours_a_completion_marker() -> None:
    workflow = _staple_retry_workflow()
    resolve = _step(workflow, "resolve-target", "Resolve version, release tag and architectures")
    resolve_script = resolve["run"]

    # The marker is honoured in the LINUX resolve job, so a completed release
    # never spawns a paid macOS runner on the 3-hourly schedule.
    assert workflow["jobs"]["resolve-target"]["runs-on"] == "ubuntu-latest"
    assert "MACOS_STAPLED.json" in resolve_script
    assert 'completed="true"' in resolve_script
    assert "completed=%s" in resolve_script
    completed_output = workflow["jobs"]["resolve-target"].get("outputs", {}).get("completed")
    assert completed_output == "${{ steps.resolve.outputs.completed }}"

    # Regression pin for the short-circuit. `architectures="` alone is vacuous:
    # it also matches the initialiser at the top of the script, so it kept
    # passing after the completion-path reset was deleted - which silently
    # restored the paid-macos-job-every-3-hours behaviour. Pin the reset
    # INSIDE the completion branch, and pin the job guard that consumes it.
    completion_branch = _completion_branch(resolve_script)
    for reset in ('version=""', 'release_tag=""', 'architectures=""', 'run_id=""'):
        assert reset in completion_branch, f"the completion branch must blank {reset}"
    staple_condition = " ".join(str(workflow["jobs"]["staple"]["if"]).split())
    assert "needs.resolve-target.outputs.completed != 'true'" in staple_condition, "the staple job must gate on the resolve job's completed output"
    assert "needs.resolve-target.outputs.architectures != ''" in staple_condition

    record = _step(workflow, "publish-stapled", "Record the verified staple state on the release")
    assert "gh release upload" in record["run"]
    assert "MACOS_STAPLED.json" in record["run"]
    # Only a successful staple may claim completion - otherwise a still-
    # propagating ticket would be recorded as finished - and the marker must
    # never be written after a failed verification (an explicit `if:` replaces a
    # step's implicit success() guard, so it is spelled out).
    record_condition = " ".join(str(record["if"]).split())
    assert "needs.staple.result == 'success'" in record_condition
    assert "success()" in record_condition


def _completion_branch(script: str) -> str:
    """Return only the `marker_state == "complete"` arm of the resolve script."""
    start = script.index('"$marker_state" == "complete"')
    end = script.index("elif", start)
    return script[start:end]


def _write_release_dmgs(tmp_path: Path, version: str, arm64: bytes, x86_64: bytes) -> None:
    root = tmp_path / "release-assets"
    root.mkdir(exist_ok=True)
    (root / f"FarnaControl-{version}-macos-arm64.dmg").write_bytes(arm64)
    (root / f"FarnaControl-{version}-macos-x86_64.dmg").write_bytes(x86_64)


def _record_marker(
    tmp_path: Path,
    version: str,
    verified_arches: str,
    prior: dict[str, Any] | None,
) -> dict[str, Any]:
    """Execute the record step's embedded Python the way the workflow does."""
    workflow = _staple_retry_workflow()
    record = _step(workflow, "publish-stapled", "Record the verified staple state on the release")
    source = _python_heredoc(record["run"], "PY")
    marker = tmp_path / "MACOS_STAPLED.json"
    prior_path = tmp_path / "prior.json"
    if prior is not None:
        prior_path.write_text(json.dumps(prior), encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [sys.executable, "-c", source, str(marker), str(prior_path)],
        cwd=tmp_path,
        env={**os.environ, "VERSION": version, "VERIFIED_ARCHES": verified_arches},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(marker.read_text(encoding="utf-8"))


def test_macos_staple_marker_records_only_the_architectures_this_run_verified(tmp_path: Path) -> None:
    version = "0.1.0"
    arm_bytes, x86_bytes = b"arm64-bytes", b"x86_64-bytes"
    _write_release_dmgs(tmp_path, version, arm_bytes, x86_bytes)

    # A single-architecture dispatch stapled/verified arm64 only.
    payload = _record_marker(tmp_path, version, "arm64", prior=None)

    by_name = {artefact["name"]: artefact for artefact in payload["artifacts"]}
    arm = by_name[f"FarnaControl-{version}-macos-arm64.dmg"]
    x86 = by_name[f"FarnaControl-{version}-macos-x86_64.dmg"]
    assert arm["staple_verified"] is True
    assert x86["staple_verified"] is False, "a single-architecture run must never record the other DMG as staple-verified"
    assert arm["sha256"] == hashlib.sha256(arm_bytes).hexdigest()
    assert x86["sha256"] == hashlib.sha256(x86_bytes).hexdigest()


def test_macos_staple_marker_carries_forward_a_prior_verification_only_for_unchanged_bytes(
    tmp_path: Path,
) -> None:
    version = "0.1.0"
    _write_release_dmgs(tmp_path, version, b"arm64-bytes", b"x86_64-bytes")
    first = _record_marker(tmp_path, version, "arm64", prior=None)

    # A later run that staples only x86_64 keeps arm64's verified claim: its
    # bytes are unchanged, so the prior verification still applies.
    second = _record_marker(tmp_path, version, "x86_64", prior=first)
    by_name = {artefact["name"]: artefact for artefact in second["artifacts"]}
    assert by_name[f"FarnaControl-{version}-macos-arm64.dmg"]["staple_verified"] is True
    assert by_name[f"FarnaControl-{version}-macos-x86_64.dmg"]["staple_verified"] is True

    # A prior claim about DIFFERENT bytes no longer applies to the rebuilt DMG.
    _write_release_dmgs(tmp_path, version, b"rebuilt-arm64-bytes", b"x86_64-bytes")
    third = _record_marker(tmp_path, version, "x86_64", prior=second)
    by_name = {artefact["name"]: artefact for artefact in third["artifacts"]}
    assert by_name[f"FarnaControl-{version}-macos-arm64.dmg"]["staple_verified"] is False


def _resolve_marker_state(
    tmp_path: Path,
    version: str,
    marker: dict[str, Any],
    release: dict[str, Any],
) -> str:
    """Execute the resolve step's embedded marker check the way the workflow does."""
    workflow = _staple_retry_workflow()
    resolve = _step(workflow, "resolve-target", "Resolve version, release tag and architectures")
    source = _python_heredoc(resolve["run"], "PY")
    marker_path = tmp_path / "MACOS_STAPLED.json"
    release_path = tmp_path / "release.json"
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    release_path.write_text(json.dumps(release), encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [sys.executable, "-c", source, str(marker_path), str(release_path), version],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_macos_staple_short_circuit_requires_every_artefact_to_be_verified(tmp_path: Path) -> None:
    version = "0.1.0"
    arm_name = f"FarnaControl-{version}-macos-arm64.dmg"
    x86_name = f"FarnaControl-{version}-macos-x86_64.dmg"
    arm_bytes, x86_bytes = b"arm64-bytes", b"x86_64-bytes"
    arm_sha = hashlib.sha256(arm_bytes).hexdigest()
    x86_sha = hashlib.sha256(x86_bytes).hexdigest()
    release = {
        "assets": [
            {"name": arm_name, "digest": f"sha256:{arm_sha}", "size": len(arm_bytes)},
            {"name": x86_name, "digest": f"sha256:{x86_sha}", "size": len(x86_bytes)},
        ]
    }

    def artefact(name: str, sha: str, size: int, verified: bool | None) -> dict[str, Any]:
        entry: dict[str, Any] = {"name": name, "sha256": sha, "size": size}
        if verified is not None:
            entry["staple_verified"] = verified
        return entry

    both_verified = {
        "version": version,
        "artifacts": [
            artefact(arm_name, arm_sha, len(arm_bytes), True),
            artefact(x86_name, x86_sha, len(x86_bytes), True),
        ],
    }
    assert _resolve_marker_state(tmp_path, version, both_verified, release) == "complete"

    # Matching digests alone are not enough: an unverified artefact is still work.
    partial = {
        "version": version,
        "artifacts": [
            artefact(arm_name, arm_sha, len(arm_bytes), True),
            artefact(x86_name, x86_sha, len(x86_bytes), False),
        ],
    }
    state = _resolve_marker_state(tmp_path, version, partial, release)
    assert state.startswith("stale:")
    assert "was never staple-verified" in state
    assert x86_name in state

    # A legacy marker with no verification flag must never be trusted.
    legacy = {
        "version": version,
        "artifacts": [
            artefact(arm_name, arm_sha, len(arm_bytes), None),
            artefact(x86_name, x86_sha, len(x86_bytes), None),
        ],
    }
    assert _resolve_marker_state(tmp_path, version, legacy, release).startswith("stale:")

    # Omitting an artefact outright is incomplete, not complete-by-omission.
    incomplete = {
        "version": version,
        "artifacts": [artefact(arm_name, arm_sha, len(arm_bytes), True)],
    }
    state = _resolve_marker_state(tmp_path, version, incomplete, release)
    assert state.startswith("stale:")
    assert x86_name in state

    # Verified but different live bytes still forces a re-staple.
    rebuilt = {
        "assets": [
            {"name": arm_name, "digest": f"sha256:{arm_sha}", "size": len(arm_bytes)},
            {"name": x86_name, "digest": f"sha256:{'0' * 64}", "size": len(x86_bytes)},
        ]
    }
    state = _resolve_marker_state(tmp_path, version, both_verified, rebuilt)
    assert state.startswith("stale:")
    assert x86_name in state


def test_release_unified_staple_dispatch_is_non_fatal() -> None:
    workflow = yaml.safe_load(_release_workflow_text())
    job = workflow["jobs"]["dispatch-staple-retry"]
    step = next(s for s in job["steps"] if "gh workflow run macos-staple-retry.yml" in str(s.get("run", "")))
    script = step["run"]

    assert "for attempt in 1 2 3" in script, "the dispatch must retry"
    assert "::warning::" in script, "a final dispatch failure must be reported, not silent"
    assert script.rstrip().endswith("exit 0"), "a dispatch failure must not fail a published release"
    # A failed post-publication dispatch must never be masked with a banned
    # `continue-on-error` (structural check - the script comments name the ban).
    assert not job.get("continue-on-error")
    for job_step in job["steps"]:
        assert not job_step.get("continue-on-error")


def test_macos_staple_retry_python_heredocs_compile() -> None:
    workflow = _staple_retry_workflow()
    scripts = [step["run"] for job in workflow["jobs"].values() for step in job.get("steps", []) if isinstance(step.get("run"), str) and "<<'PY'" in step["run"]]
    assert scripts, "the staple retry workflow must embed its Python logic"
    for script in scripts:
        compile(_python_heredoc(script, "PY"), str(STAPLE_RETRY_WORKFLOW), "exec")


def test_macos_staple_retry_manifest_heredoc_compiles_as_python() -> None:
    workflow = _staple_retry_workflow()
    scripts = [step["run"] for job in workflow["jobs"].values() for step in job.get("steps", []) if isinstance(step.get("run"), str) and "build_release_manifest" in step["run"]]
    assert scripts, "the republish job must regenerate the signed manifest"
    for script in scripts:
        compile(_python_heredoc(script, "PY"), str(STAPLE_RETRY_WORKFLOW), "exec")


def test_release_unified_dispatches_the_staple_retry() -> None:
    workflow = yaml.safe_load(_release_workflow_text())

    dispatch_jobs = [job_id for job_id, job in workflow["jobs"].items() if any("macos-staple-retry.yml" in str(step.get("run", "")) for step in job.get("steps", []))]
    assert dispatch_jobs, "release-unified must consume the staple retry path"
    # Two dispatch sites now exist (FAR-2573): the held-publication hand-off
    # inside publish-release, and the post-publication republish trigger. Pin the
    # post-publication one by identity - picking the first job that mentions the
    # workflow coupled this test to step ordering instead of the contract.
    assert "dispatch-staple-retry" in dispatch_jobs
    dispatch_job = workflow["jobs"]["dispatch-staple-retry"]
    assert "publish-release" in dispatch_job["needs"]
    assert "actions" in dispatch_job.get("permissions", {})
    assert dispatch_job["permissions"]["actions"] == "write"
    text = _release_workflow_text()
    assert "gh workflow run macos-staple-retry.yml" in text


# ---------------------------------------------------------------------------
# FAR-2483: the final manifest must survive downloading every large installer,
# and publication must stay fail-closed when the manifest did not succeed.
# ---------------------------------------------------------------------------


def _release_workflow() -> dict[str, Any]:
    return yaml.safe_load(_release_workflow_text())


def _bash_executable() -> str:
    """Return a bash that can execute the workflow's POSIX guard script.

    Git for Windows ships bash, but the plain ``bash`` on PATH there is often
    the WSL launcher; prefer Git's own shell when it exists, then fall back to
    PATH (which is the only option on the Linux CI runner).
    """
    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        for candidate in (
            Path(program_files) / "Git" / "bin" / "bash.exe",
            Path(program_files) / "Git" / "usr" / "bin" / "bash.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if found is None:
        pytest.skip("bash is required to execute the publication guard script")
    return found


def test_final_release_manifest_timeout_fits_the_large_macos_installers() -> None:
    workflow = _release_workflow()
    timeout = workflow["jobs"]["final-release-manifest"]["timeout-minutes"]

    # The job downloads the linux bundle plus BOTH ~400 MB macOS DMGs (~1 GB
    # total) before hashing and packaging them. Run 42606704332 had both
    # installers built and smoke-tested but ran out of time mid-download of the
    # x86_64 DMG at the old 15-minute cap, so the manifest was cancelled and
    # publication refused. Keep a floor well above the observed download time.
    assert isinstance(timeout, int)
    assert timeout >= 30


def test_final_release_manifest_hashes_each_artefact_without_loading_it_into_memory() -> None:
    workflow = _release_workflow()
    script = _step(workflow, "final-release-manifest", "Build final signed manifest after every platform artifact")["run"]

    # Reading a ~400 MB DMG with read_bytes() holds the whole blob in memory;
    # the manifest hashes them one at a time, streaming a single chunk.
    assert "read_bytes()" not in script
    assert "hashlib.file_digest" in script
    # The embedded Python must still compile so a broken edit fails the suite.
    assert "<<'PY'" in script
    compile(_python_heredoc(script, "PY"), str(RELEASE_WORKFLOW), "exec")


def test_publish_release_refuses_when_a_dependency_did_not_succeed(
    tmp_path: Path,
) -> None:
    workflow = _release_workflow()
    guard = _step(workflow, "publish-release", "Validate publication dependencies")["run"]
    script_path = tmp_path / "guard.sh"
    script_path.write_text(guard, encoding="utf-8", newline="\n")

    success_env = {
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    completed = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, **success_env},
    )
    assert completed.returncode == 0
    assert "All publication dependencies succeeded." in completed.stdout


@pytest.mark.parametrize(
    ("env_var", "job_name", "result"),
    [
        ("MANIFEST_RESULT", "final-release-manifest", "cancelled"),
        ("MANIFEST_RESULT", "final-release-manifest", "failure"),
        ("RELEASE_RESULT", "release", "failure"),
        ("ATTEST_RESULT", "attest-artefacts", "skipped"),
        ("LINUX_DEB_RESULT", "linux-deb", "failure"),
        ("LINUX_DEB_RESULT", "linux-deb", "skipped"),
        ("MACOS_RESULT", "macos-installer", "cancelled"),
        ("NOTARIZATION_RESULT", "verify-notarization-tickets", "failure"),
        ("NOTARIZATION_RESULT", "verify-notarization-tickets", "skipped"),
    ],
    ids=[
        "manifest-cancelled",
        "manifest-failure",
        "release-failure",
        "attest-skipped",
        "linux-deb-failure",
        "linux-deb-skipped",
        "macos-cancelled",
        "notarization-failure",
        "notarization-skipped",
    ],
)
def test_publish_release_blocks_publication_for_every_unsuccessful_dependency(
    env_var: str,
    job_name: str,
    result: str,
    tmp_path: Path,
) -> None:
    workflow = _release_workflow()
    guard = _step(workflow, "publish-release", "Validate publication dependencies")["run"]
    script_path = tmp_path / "guard.sh"
    script_path.write_text(guard, encoding="utf-8", newline="\n")

    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
        env_var: result,
    }
    completed = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=env,
    )

    assert completed.returncode == 1
    # GitHub Actions reads the `::error::` annotation from stdout, so the guard's
    # refusal is emitted there rather than on stderr.
    assert f"Publication dependency '{job_name}' did not succeed (result: {result})" in completed.stdout
    assert "refusing to publish" in completed.stdout


def test_release_unified_keeps_macos_hard_gates_while_consume_retry() -> None:
    workflow = yaml.safe_load(_release_workflow_text())

    # The publication dependency on macos-installer is unchanged: a hard gate
    # failure (codesign, Gatekeeper, hdiutil) still fails the release. Only
    # stapling is retried out of band.
    final_job = workflow["jobs"]["final-release-manifest"]
    condition = " ".join(str(final_job["if"]).split())
    assert "needs.macos-installer.result == 'success'" in condition
    assert "macos-installer" in workflow["jobs"]["publish-release"]["needs"]

    guard_names = [step.get("name") for step in workflow["jobs"]["publish-release"]["steps"]]
    assert "Validate publication dependencies" in guard_names
    guard_index = guard_names.index("Validate publication dependencies")
    guard_script = workflow["jobs"]["publish-release"]["steps"][guard_index]["run"]
    assert "macos-installer" in guard_script

    # The hard gates themselves still live in macos-installer.yml.
    installer = MACOS_INSTALLER_WORKFLOW.read_text(encoding="utf-8")
    assert "app_codesign_verify codesign --verify" in installer
    assert "mounted_app_spctl spctl --assess" in installer
    assert "dmg_verify hdiutil verify" in installer
    assert "dmg_staple_validate xcrun stapler validate" in installer


# ---------------------------------------------------------------------------
# FAR-2579: the .deb is built from the release bundle, validated on Ubuntu
# 22.04 + 24.04, folded into SHA256SUMS + the signed manifest (and so the
# attestation, which covers final-release-artefacts), and attached to the
# release. A dry-run rehearses the package + validation without publishing.
# ---------------------------------------------------------------------------

_DEB_NAME = "farna-control_${VERSION}_amd64.deb"


def test_release_builds_the_deb_from_the_release_bundle() -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["linux-deb"]
    assert job["uses"] == "./.github/workflows/linux-deb.yml"
    # FAR-2745: `resume-artefacts` is an additional need so the job can be
    # skipped on a PROVEN resume cache hit (pinned separately); the deb is still
    # built from `bundle`, never from anywhere else.
    assert set(job["needs"]) == {"release", "bundle", "resume-artefacts"}
    condition = " ".join(str(job["if"]).split())
    assert "inputs.mode == 'cut' || inputs.mode == 'recut'" in condition
    assert "needs.bundle.result == 'success'" in condition
    assert job["with"] == {
        "version": "${{ inputs.version }}",
        "bundle_artifact": "bundle-artefacts-amd64",
        "full_check": True,
    }


def test_dry_run_rehearses_the_deb_without_publishing() -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["dry-run-linux-deb"]
    assert job["uses"] == "./.github/workflows/linux-deb.yml"
    assert job["needs"] == ["dry-run-bundle"]
    assert job["if"] == "inputs.mode == 'dry-run'"
    assert job["with"]["bundle_artifact"] == "bundle-artefacts-amd64"
    publishers = ("final-release-manifest", "attest-artefacts", "publish-release")
    for publisher in publishers:
        assert "dry-run-linux-deb" not in workflow["jobs"][publisher]["needs"]


def test_deb_artifact_name_matches_what_bundle_release_uploads() -> None:
    bundle = (REPO_ROOT / ".github" / "workflows" / "bundle-release.yml").read_text(encoding="utf-8")
    assert "name: bundle-artefacts-${{ matrix.arch }}" in bundle
    linux_deb = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "linux-deb.yml").read_text(encoding="utf-8"))
    assert linux_deb[True]["workflow_call"]["outputs"]["deb_artifact"]["value"] == "${{ jobs.build-deb.outputs.deb_artifact }}"


def test_final_manifest_requires_and_covers_the_deb() -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["final-release-manifest"]
    assert "linux-deb" in job["needs"]
    assert "needs.linux-deb.result == 'success'" in " ".join(str(job["if"]).split())
    downloads = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/download-artifact@")]
    # FAR-2745 (C1): the .deb must be downloaded by its LITERAL artefact name,
    # never via `needs.linux-deb.outputs.deb_artifact`. On a resume linux-deb is
    # skipped, so that output is EMPTY, and an empty `name:` makes
    # actions/download-artifact fetch every artefact into per-artefact
    # subdirectories - the flat `sha256sum --check sha256` below then never finds
    # the .deb and no manifest can be produced on a resume.
    deb_artifact_name = "farna-control-deb-${{ inputs.version }}-amd64"
    deb_downloads = [step for step in downloads if step["with"]["name"] == deb_artifact_name]
    assert len(deb_downloads) == 1
    assert deb_downloads[0]["with"]["path"] == "deb-artefacts"
    assert "${{ needs.linux-deb.outputs.deb_artifact }}" not in {step["with"]["name"] for step in downloads}
    script = _step(workflow, "final-release-manifest", "Build final signed manifest after every platform artifact")["run"]
    sums_lines = [line for line in script.splitlines() if "> SHA256SUMS" in line]
    assert len(sums_lines) == 2
    for line in sums_lines:
        assert f'"{_DEB_NAME}"' in line
    assert 'names.append(f"farna-control_{version}_amd64.deb")' in script


def _run_stage_step(tmp_path: Path, deb_bytes: bytes, sha_bytes: bytes) -> subprocess.CompletedProcess[str]:
    workflow = _release_workflow()
    script = _step(workflow, "final-release-manifest", "Stage the validated .deb into the release set")["run"]
    (tmp_path / "deb-artefacts").mkdir()
    (tmp_path / "release-artefacts").mkdir()
    (tmp_path / "deb-artefacts" / "farna-control_9.9.9_amd64.deb").write_bytes(deb_bytes)
    (tmp_path / "deb-artefacts" / "farna-control_9.9.9_amd64.deb.sha256").write_bytes(sha_bytes)
    script_path = tmp_path / "stage.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    return subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, "VERSION": "9.9.9"},
    )


def test_stage_step_copies_only_a_checksum_verified_deb(tmp_path: Path) -> None:
    payload = b"debian package bytes"
    digest = hashlib.sha256(payload).hexdigest()
    completed = _run_stage_step(tmp_path, payload, f"{digest}  farna-control_9.9.9_amd64.deb\n".encode())
    assert completed.returncode == 0, completed.stderr
    staged = sorted(path.name for path in (tmp_path / "release-artefacts").iterdir())
    assert staged == ["farna-control_9.9.9_amd64.deb"]


def test_stage_step_refuses_a_deb_that_fails_its_checksum(tmp_path: Path) -> None:
    wrong = hashlib.sha256(b"other bytes").hexdigest()
    completed = _run_stage_step(tmp_path, b"tampered", f"{wrong}  farna-control_9.9.9_amd64.deb\n".encode())
    assert completed.returncode != 0
    assert not (tmp_path / "release-artefacts" / "farna-control_9.9.9_amd64.deb").exists()


def test_publish_release_requires_and_attaches_the_deb() -> None:
    workflow = _release_workflow()
    publish = workflow["jobs"]["publish-release"]
    assert "linux-deb" in publish["needs"]
    guard = _step(workflow, "publish-release", "Validate publication dependencies")
    assert guard["env"]["LINUX_DEB_RESULT"] == "${{ needs.linux-deb.result }}"
    inventory = _step(workflow, "publish-release", "Verify portable release artefacts")["run"]
    assert f'"release-artefacts/{_DEB_NAME}"' in inventory
    create = _step(workflow, "publish-release", "Create GitHub Release with assets")["run"]
    assets = create[create.index("ASSETS=(") : create.index(")", create.index("ASSETS=("))]
    assert f'"release-artefacts/{_DEB_NAME}"' in assets


def test_attestation_covers_the_final_release_set_that_carries_the_deb() -> None:
    workflow = _release_workflow()
    attest = workflow["jobs"]["attest-artefacts"]
    assert "final-release-manifest" in attest["needs"]
    names = [step.get("with", {}).get("name") for step in attest["steps"]]
    assert "final-release-artefacts-${{ inputs.version }}" in names
    subjects = [step["with"]["subject-path"] for step in attest["steps"] if "subject-path" in step.get("with", {})]
    assert "release-artefacts/*" in subjects


def test_freeze_cleanup_runs_after_a_failed_deb_build() -> None:
    assert "linux-deb" in _release_workflow()["jobs"]["freeze-cleanup"]["needs"]


def _staple_regenerate_sums_section() -> str:
    """The bash half of the staple retry's regeneration step (SHA256SUMS only)."""
    script = _step(_staple_retry_workflow(), "publish-stapled", "Regenerate SHA256SUMS and the signed release manifest")["run"]
    start = script.index("cd release-assets")
    end = script.index("cd ..", start)
    # `set -eo pipefail` rather than `set -euo pipefail`: the block expands an
    # empty `deb_asset=()` under nounset, which bash 4.4+ (the ubuntu CI runner)
    # treats as no-args but macOS bash 3.2 rejects as unbound. The argv passed to
    # sha256sum is identical either way, so dropping nounset in the harness keeps
    # this test runnable on every dev host without weakening the sums assertion.
    return "set -eo pipefail\n" + script[start:end]


def _run_staple_sums(tmp_path: Path, *, with_deb: bool) -> list[str]:
    assets = tmp_path / "release-assets"
    assets.mkdir()
    names = [
        "farna-control-9.9.9-linux-amd64.tar.gz",
        "FarnaControl-9.9.9-macos-arm64.dmg",
        "FarnaControl-9.9.9-macos-x86_64.dmg",
        "farna-control-9.9.9-compose.tar.gz",
    ]
    if with_deb:
        names.append("farna-control_9.9.9_amd64.deb")
    for name in names:
        (assets / name).write_bytes(name.encode())
    script_path = tmp_path / "sums.sh"
    script_path.write_text(_staple_regenerate_sums_section(), encoding="utf-8", newline="\n")
    completed = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, "VERSION": "9.9.9"},
    )
    assert completed.returncode == 0, completed.stderr
    # Git-for-Windows sha256sum marks binary mode with a leading "*"; GNU on the
    # Linux runner writes two spaces. Normalise both to the bare file name.
    return sorted(line.split(None, 1)[1].strip().lstrip("*") for line in (assets / "SHA256SUMS").read_text(encoding="utf-8").splitlines())


def test_staple_retry_republish_keeps_the_deb_in_sha256sums(tmp_path: Path) -> None:
    covered = _run_staple_sums(tmp_path, with_deb=True)
    assert "farna-control_9.9.9_amd64.deb" in covered
    assert len(covered) == 5


def test_staple_retry_republish_of_a_pre_deb_release_needs_no_deb(tmp_path: Path) -> None:
    covered = _run_staple_sums(tmp_path, with_deb=False)
    assert "farna-control_9.9.9_amd64.deb" not in covered
    assert len(covered) == 4


def test_staple_retry_consistency_and_manifest_track_the_deb() -> None:
    workflow = _staple_retry_workflow()
    consistency = _step(workflow, "publish-stapled", "Detect whether the release metadata matches its artefacts")["run"]
    assert 'required.append(f"farna-control_{version}_amd64.deb")' in consistency
    regenerate = _step(workflow, "publish-stapled", "Regenerate SHA256SUMS and the signed release manifest")["run"]
    assert 'names.append(f"farna-control_{version}_amd64.deb")' in regenerate
    held = STAPLE_RETRY_WORKFLOW.read_text(encoding="utf-8")
    assert 'ASSETS+=("release-assets/farna-control_${VERSION}_amd64.deb")' in held


# ---------------------------------------------------------------------------
# FAR-2573: publication requires a VERIFIED notarization ticket for the exact
# bytes being published. bundle-v0.3.328 shipped both DMGs with a deferred
# staple, so a Gatekeeper-ON Mac rejected the published asset.
# ---------------------------------------------------------------------------

_TICKET_GATE_STEP = "Verify notarization tickets cover the exact bytes being published"


def _run_ticket_gate(
    tmp_path: Path,
    env: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Execute the publish job's ticket gate exactly as the workflow does."""
    workflow = _release_workflow()
    script = _step(workflow, "publish-release", _TICKET_GATE_STEP)["run"]
    script_path = tmp_path / "ticket-gate.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    output_path = tmp_path / "github-output.txt"
    output_path.write_text("", encoding="utf-8")
    completed = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={**os.environ, **env, "GITHUB_OUTPUT": str(output_path)},
    )
    return completed, output_path.read_text(encoding="utf-8")


def _ticket_gate_env(tmp_path: Path, version: str) -> dict[str, str]:
    artefacts = tmp_path / "release-artefacts"
    artefacts.mkdir(exist_ok=True)
    arm, x86 = b"arm64-dmg-bytes", b"x86_64-dmg-bytes"
    (artefacts / f"FarnaControl-{version}-macos-arm64.dmg").write_bytes(arm)
    (artefacts / f"FarnaControl-{version}-macos-x86_64.dmg").write_bytes(x86)
    return {
        "VERSION": version,
        "VERIFIED_ARM64_SHA256": hashlib.sha256(arm).hexdigest(),
        "VERIFIED_X86_64_SHA256": hashlib.sha256(x86).hexdigest(),
    }


def test_publish_ticket_gate_holds_publication_when_the_ticket_is_missing(tmp_path: Path) -> None:
    version = "1.2.3"
    env = _ticket_gate_env(tmp_path, version)

    # No verified ticket: the gate must record `publish=false`, which skips
    # release creation and the tag push. It must NOT conclude "publish".
    completed, outputs = _run_ticket_gate(tmp_path, {**env, "TICKETS_VERIFIED": "false"})
    assert completed.returncode == 0, completed.stderr
    assert "publish=false" in outputs
    assert "HELD" in completed.stdout

    # An UNKNOWN verdict (empty output - the macOS job is a hard need, so this
    # is defence in depth) must also fail closed, never publish.
    completed, outputs = _run_ticket_gate(tmp_path, {**env, "TICKETS_VERIFIED": ""})
    assert completed.returncode == 0, completed.stderr
    assert "publish=false" in outputs

    # A verified ticket on these exact bytes permits publication.
    completed, outputs = _run_ticket_gate(tmp_path, {**env, "TICKETS_VERIFIED": "true"})
    assert completed.returncode == 0, completed.stderr
    assert "publish=true" in outputs

    # The digest link is what makes the ticket apply to the PUBLISHED bytes: a
    # different digest is a hard refusal, not a hold.
    completed, _ = _run_ticket_gate(
        tmp_path,
        {**env, "TICKETS_VERIFIED": "true", "VERIFIED_X86_64_SHA256": "0" * 64},
    )
    assert completed.returncode == 1
    assert "not the artefact a notarization ticket was verified on" in completed.stdout


def test_publish_release_gates_creation_on_the_ticket_and_holds_rather_than_publishing() -> None:
    workflow = _release_workflow()
    publish = workflow["jobs"]["publish-release"]

    # The verdict is produced on macOS, against the artefact that is uploaded.
    assert "verify-notarization-tickets" in publish["needs"]
    verify = workflow["jobs"]["verify-notarization-tickets"]
    assert verify["runs-on"].startswith("macos-")
    assert verify["outputs"]["tickets_verified"] == "${{ steps.verify.outputs.tickets_verified }}"
    verify_script = _step(workflow, "verify-notarization-tickets", "Verify a notarization ticket is stapled to every DMG being published")["run"]
    assert "xcrun stapler validate" in verify_script
    assert "spctl --assess" in verify_script
    # Both native DMGs are checked - a release cannot ship one verified ticket
    # and one deferred staple.
    assert "FarnaControl-${VERSION}-macos-${arch}.dmg" in verify_script
    assert "for arch in arm64 x86_64" in verify_script

    # Nothing is created or pushed unless the gate said publish.
    for step_name in ("Create GitHub Release with assets", "Push the bundle tag"):
        step = _step(workflow, "publish-release", step_name)
        assert "steps.ticket-gate.outputs.publish == 'true'" in str(step.get("if", "")), f"{step_name} must be gated on the verified ticket"

    # Held: a single, explicit hand-off to the retry - which is the publisher.
    hold = _step(workflow, "publish-release", "Hold publication and hand it to the staple retry")
    assert "steps.ticket-gate.outputs.publish != 'true'" in str(hold.get("if", ""))
    hold_script = hold["run"]
    assert "gh workflow run macos-staple-retry.yml" in hold_script
    for flag in ("-f publish_release=true", "-f run_id=", "-f rc_tag=", "-f architecture=all"):
        assert flag in hold_script, f"the hand-off must pass {flag}"
    assert hold_script.rstrip().endswith("exit 1"), "a held release with no publisher must fail, never conclude green"

    # The post-condition permits a green run only when the hand-off was
    # confirmed; every other non-publication is still a failure.
    post = _step(workflow, "publish-release", "Assert the release and bundle tag exist")
    post_script = post["run"]
    assert "HANDOFF_DISPATCHED" in post_script
    assert "nothing will ever publish this release" in post_script

    # The post-publication dispatch must not fire a second, publish-less run on
    # top of the held hand-off.
    dispatch_if = " ".join(str(workflow["jobs"]["dispatch-staple-retry"]["if"]).split())
    assert "needs.publish-release.outputs.published == 'true'" in dispatch_if


def test_macos_staple_retry_is_the_publisher_for_a_held_release() -> None:
    workflow = _staple_retry_workflow()
    dispatch_inputs = _workflow_triggers(workflow)["workflow_dispatch"]["inputs"]
    assert dispatch_inputs["publish_release"]["type"] == "boolean"
    assert dispatch_inputs["rc_tag"]["type"] == "string"

    resolve = _step(workflow, "resolve-target", "Resolve version, release tag and architectures")["run"]
    assert 'publish_release="true"' in resolve
    assert "publish_release=true requires run_id" in resolve
    assert "rc_tag" in resolve

    # The held artefact set comes from the release run, not from a release.
    download = _step(workflow, "publish-stapled", "Download the held publication's release artefacts")["run"]
    assert "gh run download" in download
    assert "final-release-artefacts-${VERSION}" in download

    # A release created this way must carry the same asset set as a normal one.
    openapi = _step(workflow, "publish-stapled", "Dump OpenAPI schema for a held publication")
    assert "release-assets/openapi.json" in openapi["run"]

    publish = _step(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")
    script = publish["run"]
    assert "gh release create" in script
    assert "--target" in script
    # It publishes ONLY bytes this run's macOS job staple-verified, both arches.
    assert "VERIFIED_ARCHES" in script
    assert "was not staple-verified by this run" in script
    assert "needs.resolve-target.outputs.publish_release != 'true' || needs.staple.result == 'success'" in " ".join(str(publish.get("if", "")).split())
    # An existing release is repaired, never re-created: no double publish.
    assert 'gh release view "$RELEASE_TAG"' in script

    verify = _step(workflow, "publish-stapled", "Verify the published release metadata")
    assert "needs.resolve-target.outputs.publish_release == 'true'" in str(verify.get("if", ""))

    # The scheduled backstop must still find a bundle release whatever its
    # prerelease flag: one published by an earlier run may still be a
    # prerelease (FAR-2573), even though new ones are not (FAR-2576).
    assert "select(.prerelease == false)" not in resolve
    assert "select(.prerelease == true)" not in resolve


def _gh_release_commands(script: str, verb: str) -> list[str]:
    """Return each ``gh release <verb>`` invocation, line continuations joined."""
    joined = re.sub(r"\\\n\s*", " ", script)
    return [line.strip() for line in joined.splitlines() if f"gh release {verb} " in line]


def test_rc_bundle_release_is_published_as_a_non_prerelease() -> None:
    # FAR-2576: during alpha every bundle is an -rc build and is what users
    # install. install.sh (/releases/latest), native-release-smoke.yml and
    # validate_release_tag.py all require prerelease=false, so neither
    # publisher may mark the bundle release a prerelease.
    workflow = _release_workflow()
    create = _step(workflow, "publish-release", "Create GitHub Release with assets")["run"]
    # Latest is decided explicitly from the published bundle releases: the
    # newest bundle is Latest, an older (re-run / out-of-order) one is not.
    # gh's default for a new release is make_latest=true, so leaving it unset
    # would let an older cut claim Latest.
    assert "PUBLISH_ARGS=(--prerelease=false --latest)" in create
    assert "PUBLISH_ARGS=(--prerelease=false --latest=false)" in create
    assert 'if [ "$newest_version" = "$VERSION" ]' in create
    assert re.search(r"--prerelease(?!=false)", create) is None
    creates = _gh_release_commands(create, "create")
    edits = _gh_release_commands(create, "edit")
    assert len(creates) == 1
    assert len(edits) == 1
    # A new release is created non-prerelease; an existing one (e.g. a
    # prerelease left by an earlier run) is repaired the same way, and both
    # paths take the same explicit make_latest decision.
    assert '"${PUBLISH_ARGS[@]}"' in creates[0]
    assert '"${PUBLISH_ARGS[@]}"' in edits[0]

    retry = _staple_retry_workflow()
    retry_create = _step(retry, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")["run"]
    assert re.search(r"--prerelease(?!=false)", retry_create) is None
    retry_creates = _gh_release_commands(retry_create, "create")
    assert len(retry_creates) == 1
    assert "--prerelease=false" in retry_creates[0]
    # A late held publication must not force Latest over a newer bundle, and
    # the decision must be explicit (absence of the flag is not a decision:
    # the server defaults make_latest to true for a new release).
    assert "LATEST_ARGS=(--latest=false)" in retry_create
    assert "LATEST_ARGS=(--latest)" in retry_create
    assert 'if [ "$newest_version" = "$VERSION" ]' in retry_create
    assert '"${LATEST_ARGS[@]}"' in retry_creates[0]


def test_staple_retry_republish_repairs_a_stale_prerelease_flag() -> None:
    # FAR-2576: the scheduled backstop re-staples an existing release without
    # recreating it. A release an earlier FAR-2573 run published as a
    # prerelease must be repaired on that path too, not left a prerelease.
    workflow = _staple_retry_workflow()
    script = _step(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")["run"]
    edits = _gh_release_commands(script, "edit")
    assert any("--prerelease=false" in edit for edit in edits), "re-stapling an existing release must repair a stale prerelease flag"
    # Repairing an older bundle must never drag Latest back to it.
    assert all("--latest" not in edit for edit in edits)


def test_held_publication_checkout_fetches_full_history_for_the_changelog() -> None:
    workflow = _staple_retry_workflow()
    checkout = _step(workflow, "publish-stapled", "Check out the release tag")

    # The held path generates release notes from the RC tag's history. A
    # shallow clone makes `git describe` fail and `git rev-list
    # --max-parents=0` return the RC commit itself, so the changelog range is
    # empty and generate_changelog.py falls back to unrelated merged PRs.
    assert checkout["with"]["fetch-depth"] == 0, "a held publication needs full history and tags"
    assert checkout["with"]["ref"] == "${{ needs.resolve-target.outputs.rc_tag || needs.resolve-target.outputs.release_tag }}"

    publish = _step(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")["run"]
    # The held publication must mirror release-unified.yml: resolve the changelog
    # base by version order, not ancestry. `git describe` skipped the side-line
    # v0.4.8 / v0.4.9 GA tags and re-listed shipped entries; the version-ordered
    # selector is the only accepted derivation.
    assert "git describe --tags" not in publish
    assert "git tag --list 'v[0-9]*'" in publish
    assert 'PREV=""' in publish
    assert "git rev-list --max-parents=0" in publish
    assert "scripts/generate_changelog.py" in publish


def test_held_publication_publisher_links_uploaded_dmgs_to_verified_digests() -> None:
    workflow = _staple_retry_workflow()
    outputs = workflow["jobs"]["staple"]["outputs"]
    assert outputs["arm64_sha256"] == "${{ steps.collect.outputs.arm64_sha256 }}"
    assert outputs["x86_64_sha256"] == "${{ steps.collect.outputs.x86_64_sha256 }}"

    # The macOS job records the digest of the exact bytes the helper verified.
    staple = _step(workflow, "staple", "Staple each requested DMG")["run"]
    assert 'sha256sum "$dmg"' in staple
    assert "verified-digests.txt" in staple

    publish_step = _step(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")
    env = publish_step["env"]
    assert env["VERIFIED_ARM64_SHA256"] == "${{ needs.staple.outputs.arm64_sha256 }}"
    assert env["VERIFIED_X86_64_SHA256"] == "${{ needs.staple.outputs.x86_64_sha256 }}"
    script = publish_step["run"]
    # An arch name is not enough: `unchanged` publishes the release-run copy, so
    # the publisher must prove that copy is the bytes the ticket was verified on.
    assert "not the artefact a notarization ticket was verified on" in script
    assert 'sha256sum "$dmg_path"' in script
    assert "for arch in arm64 x86_64" in script


def test_held_publication_rearms_itself_when_the_staple_is_still_missing() -> None:
    workflow = _staple_retry_workflow()
    publish = workflow["jobs"]["publish-stapled"]
    assert publish["outputs"]["published"] == "${{ steps.publish.outputs.published }}"
    publish_step = _step(workflow, "publish-stapled", "Publish the stapled DMG(s) and refreshed manifest")
    assert publish_step.get("id") == "publish"
    assert "printf 'published=true" in publish_step["run"]

    # The scheduled backstop only scans EXISTING releases, so a held release
    # that failed its first staple has no other publisher. The held run must
    # re-arm itself until publication succeeds.
    held = workflow["jobs"]["held-retry"]
    condition = " ".join(str(held["if"]).split())
    assert "needs.resolve-target.outputs.publish_release == 'true'" in condition
    assert "needs.publish-stapled.outputs.published != 'true'" in condition
    assert held["permissions"]["actions"] == "write"

    step = next(s for s in held["steps"] if "gh workflow run macos-staple-retry.yml" in str(s.get("run", "")))
    script = step["run"]
    assert "-f publish_release=true" in script
    assert '-f run_id="$RUN_ID"' in script
    assert '-f rc_tag="$RC_TAG"' in script
    assert '-f retry_deadline="$RETRY_DEADLINE"' in script
    assert "now >= RETRY_DEADLINE" in script, "the re-dispatch must be bounded by a deadline"
    assert "A human must re-dispatch" in script, "past the deadline the run must fail loudly for a human"
    assert script.rstrip().endswith("exit 1")

    # release-unified hands the first held run a deadline so the chain is bounded.
    release = _release_workflow()
    hold = _step(release, "publish-release", "Hold publication and hand it to the staple retry")["run"]
    assert "RETRY_DEADLINE=$(( $(date -u +%s) + 86400 ))" in hold
    assert '-f retry_deadline="$RETRY_DEADLINE"' in hold


# ---------------------------------------------------------------------------
# FAR-2484: the release proves schema freshness on the EXACT commit itself.
#
# A release samples a main commit that may be seconds old, and merges land
# through the merge queue with GITHUB_TOKEN - which does not trigger push
# workflows - so a completed ci.yml run for that exact commit usually does not
# exist. Requiring one aborted a healthy cut (run 42673260700 on 5ea37c5, where
# the only run for the commit was an unrelated single-job re-run). The release
# workflow now dispatches ci.yml against a temporary tag pinned at the exact
# commit when no run proves the gate, waits (bounded) for the Schema freshness
# job, and always deletes the tag. These tests execute that proof logic.
# ---------------------------------------------------------------------------

_SCHEMA_PROOF_STEPS = {
    "schema-gate": "Ensure schema freshness CI on the exact commit",
    "release": "Assert schema-freshness gate green on exact cut/recut commit",
}
_SCHEMA_PROOF_TARGET = "d1c4e2b4a9f04f7a8e1c2d3b4a5f60798a9b0c1d"
_SCHEMA_GREEN_RUN = {"databaseId": 11, "status": "completed", "conclusion": "success"}
_SCHEMA_GREEN_JOBS = {"11": [{"name": "Schema freshness", "status": "completed", "conclusion": "success"}]}


def _schema_proof_script(job_id: str) -> str:
    job = "release-prepare" if job_id == "release" else job_id
    return _step(_release_workflow(), job, _SCHEMA_PROOF_STEPS[job_id])["run"]


def _schema_proof_python(job_id: str) -> str:
    return _python_heredoc(_schema_proof_script(job_id), "PY")


def _schema_proof_module(tmp_path: Path) -> Any:
    path = tmp_path / "schema_freshness_proof.py"
    path.write_text(_schema_proof_python("release"), encoding="utf-8")
    return _load_module("schema_freshness_proof", path)


def _fake_gh(
    calls: list[list[str]],
    *,
    runs: list[dict[str, Any]],
    jobs: dict[str, list[dict[str, Any]]],
    runs_after_dispatch: list[dict[str, Any]] | None = None,
    jobs_after_dispatch: dict[str, list[dict[str, Any]]] | None = None,
    list_sequence: list[list[dict[str, Any]]] | None = None,
    list_returncode: int = 0,
    list_exception: Exception | None = None,
    create_returncode: int = 0,
    delete_returncode: int = 0,
    delete_returncodes: list[int] | None = None,
    delete_stderr: str = "",
    existing_tags: list[str] | None = None,
) -> Any:
    """Stand-in for the ``gh`` CLI the proof shells out to.

    ``list_sequence`` (when supplied) is consumed one entry per ``gh run list``
    call, which is how a test models a run that changes state between polls.
    ``delete_returncode`` / ``delete_returncodes`` / ``delete_stderr`` model the
    DELETE of the temporary tag: the default succeeds, while a non-zero code
    models GitHub answering a missing ref with 404/422 or a genuine failure. A
    ``delete_returncodes`` list supplies one code per successive attempt.
    ``list_exception`` makes a ``gh run list`` call raise, modelling an
    unexpected (non-``SystemExit``) failure inside the proof loop.
    """
    dispatched = [False]
    sequence = list(list_sequence) if list_sequence is not None else None

    def gh(*args: str) -> Any:
        calls.append(list(args))
        if args[:3] == ("api", "-X", "POST"):
            if create_returncode != 0:
                return SimpleNamespace(returncode=create_returncode, stdout="", stderr="gh: HTTP 502")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        if args[:3] == ("api", "-X", "DELETE"):
            returncode = delete_returncode
            if delete_returncodes is not None:
                returncode = delete_returncodes.pop(0) if delete_returncodes else 0
            stderr = delete_stderr if returncode != 0 else ""
            return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)
        if args[:2] == ("api", "-X"):
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        if args[0] == "api" and any("matching-refs" in arg for arg in args):
            payload = [[{"ref": "refs/tags/" + name} for name in (existing_tags or [])]]
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[:2] == ("workflow", "run"):
            dispatched[0] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:3] == ("run", "list", "--workflow"):
            if list_exception is not None:
                raise list_exception
            if list_returncode != 0:
                return SimpleNamespace(returncode=list_returncode, stdout="", stderr="gh: API unavailable")
            if sequence is not None:
                payload = sequence.pop(0) if sequence else []
            elif dispatched[0] and runs_after_dispatch is not None:
                payload = runs_after_dispatch
            else:
                payload = runs
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[0] == "api" and "/actions/runs/" in args[1]:
            run_id = args[1].split("/actions/runs/")[1].split("/")[0]
            table = jobs_after_dispatch if dispatched[0] and jobs_after_dispatch is not None else jobs
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"jobs": table.get(run_id, [])}),
                stderr="",
            )
        raise AssertionError(f"unexpected gh invocation: {args}")

    return gh


def _configure_proof_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_wait_seconds: int = 2,
    backoff_seconds: str = "0",
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/modulo")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("SCHEMA_GATE_POLL_INTERVAL_SECONDS", "1")
    monkeypatch.setenv("SCHEMA_GATE_MAX_WAIT_SECONDS", str(max_wait_seconds))
    # FAR-2720: no real backoff between DELETE retries unless a test asks for it.
    monkeypatch.setenv("SCHEMA_GATE_DELETE_RETRY_BACKOFF_SECONDS", backoff_seconds)


def _run_schema_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh: Any,
    *,
    max_wait_seconds: int = 2,
    backoff_seconds: str = "0",
) -> tuple[int, str]:
    module = _schema_proof_module(tmp_path)
    monkeypatch.setattr(module, "gh", gh)
    _configure_proof_env(monkeypatch, max_wait_seconds=max_wait_seconds, backoff_seconds=backoff_seconds)
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        try:
            module.main([_SCHEMA_PROOF_TARGET])
        except SystemExit as exc:
            return (int(exc.code or 0), stdout.getvalue())
    return (0, stdout.getvalue())


def _tag_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[:3] == ["api", "-X", "POST"]]


def _dispatches(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[:2] == ["workflow", "run"]]


def test_release_schema_freshness_proof_is_wired_into_both_jobs() -> None:
    workflow = _release_workflow()
    discovery_script = _schema_proof_script("schema-gate")
    release_script = _schema_proof_script("release")

    # The exact-commit proof is a real, executable step in both the dedicated
    # schema-gate job and the release-prepare job, and both carry the SAME logic
    # - a fix applied to one cannot silently skip the other (the preflight gate
    # and the tagging gate).
    assert "python3 - \"$TARGET_SHA\" <<'PY'" in discovery_script
    assert "python3 - \"$TARGET_SHA\" <<'PY'" in release_script
    assert _schema_proof_python("schema-gate") == _schema_proof_python("release")
    compile(_schema_proof_python("schema-gate"), str(RELEASE_WORKFLOW), "exec")

    # Only the dedicated schema-gate job holds the write token the proof needs
    # to create/delete the temporary tag and dispatch ci.yml. The discovery gate
    # must never run with a write token.
    schema_gate_permissions = workflow["jobs"]["schema-gate"]["permissions"]
    assert schema_gate_permissions["actions"] == "write"
    assert schema_gate_permissions["contents"] == "write"
    preflight_permissions = workflow["jobs"]["preflight"]["permissions"]
    assert preflight_permissions.get("contents") == "read"
    # The discovery gate runs scripts/run_release_preflight.py, which queries the
    # Actions API (gh run list --workflow, gh api .../actions/runs/<id>/jobs).
    # GitHub sets unlisted permissions to `none`, so the key must be PRESENT and
    # exactly `read` -- an absent key is not a safe default here.
    assert preflight_permissions.get("actions") == "read"
    assert workflow["jobs"]["preflight"]["needs"] == ["schema-gate"]
    preflight_checkout = workflow["jobs"]["preflight"]["steps"][0]
    assert preflight_checkout["with"]["persist-credentials"] is False

    # The release-prepare job tags releases, so it already holds both.
    release_permissions = workflow["jobs"]["release-prepare"]["permissions"]
    assert release_permissions["actions"] == "write"
    assert release_permissions["contents"] == "write"

    step = _step(workflow, "schema-gate", _SCHEMA_PROOF_STEPS["schema-gate"])
    assert step["if"] == "inputs.mode != 'dry-run'"
    # FAR-2752: the proof consumes the ONE resolved release target rather than
    # github.sha, and the release-prepare job's proof consumes the same output.
    assert workflow["jobs"]["schema-gate"]["needs"] == ["resolve-target"]
    assert step["env"]["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"

    release_step = _step(workflow, "release-prepare", _SCHEMA_PROOF_STEPS["release"])
    assert release_step["id"] == "schema-freshness"
    assert release_step["env"]["MODE"] == "${{ inputs.mode }}"
    assert release_step["env"]["CUT_SHA"] == "${{ steps.cut-commit.outputs.cut_sha }}"
    assert release_step["env"]["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"


def test_release_schema_freshness_proof_dispatches_ci_for_the_exact_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout
    # A temporary ref is created AT the exact commit, ci.yml is dispatched on
    # it, and the ref is deleted again - all pinned to the commit being cut.
    [tag_create] = _tag_calls(calls)
    assert tag_create[3] == "repos/farnalabs/modulo/git/refs"
    assert any(arg.startswith("ref=refs/tags/ci-verify-" + _SCHEMA_PROOF_TARGET[:12]) for arg in tag_create)
    assert any(arg == "sha=" + _SCHEMA_PROOF_TARGET for arg in tag_create)
    [dispatch] = _dispatches(calls)
    assert dispatch[2] == "ci.yml"
    assert dispatch[4].startswith("ci-verify-" + _SCHEMA_PROOF_TARGET[:12])
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert deletes, "the temporary verification tag must be deleted"
    assert "refs/tags/" + dispatch[4] in deletes[0][3]


def test_release_schema_freshness_proof_does_not_read_an_unrelated_run_as_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The observed failure shape: the commit's only ci.yml run is a re-run of
    # one unrelated failed job, so it has no Schema freshness job at all.
    # That run is not evidence the gate failed - the proof must dispatch a
    # real run instead of reporting "not found".
    unrelated_run = {"databaseId": 9, "status": "completed", "conclusion": "failure"}
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[unrelated_run],
        jobs={
            "9": [
                {
                    "name": "Trigger Branch Fixer on main CI failure",
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        },
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0
    assert _dispatches(calls), "an unrelated run must trigger a real CI dispatch, not a failure"
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout


def test_release_schema_freshness_proof_waits_for_a_pending_run_without_duplicating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pending_run = {"databaseId": 12, "status": "in_progress", "conclusion": None}
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={
            "12": [{"name": "Schema freshness", "status": "in_progress", "conclusion": None}],
            **_SCHEMA_GREEN_JOBS,
        },
        list_sequence=[[pending_run], [_SCHEMA_GREEN_RUN], [_SCHEMA_GREEN_RUN]],
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0
    assert not _dispatches(calls), "an in-flight Schema freshness job must be waited for, not duplicated"
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout


def test_release_schema_freshness_proof_fails_closed_on_a_red_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[{"databaseId": 8, "status": "completed", "conclusion": "failure"}],
        jobs={"8": [{"name": "Schema freshness", "status": "completed", "conclusion": "failure"}]},
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1
    assert "::error::Schema freshness was 'failure' on exact target " + _SCHEMA_PROOF_TARGET in stdout
    assert "refusing to tag" in stdout
    assert not _tag_calls(calls), "a red gate must never create a verification tag"


def test_release_schema_freshness_proof_recovers_from_a_reclaimed_verification_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2998: the observed failure. A previous cut dispatched ci.yml on
    # ci-verify-<sha12>-<run-id>; its cleanup reclaimed that tag, so every job on
    # the run now fails at checkout with "couldn't find remote ref" and the run
    # is permanently red. A later cut reused it by target SHA and failed closed
    # with "Schema freshness was 'failure' ... refusing to tag" forever. The run
    # must instead be recognised as DEAD (its headBranch tag no longer exists on
    # origin) and replaced by a fresh dispatch on this release run's own tag.
    dead_tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-46959572008"
    dead_run = {
        "databaseId": 46959738256,
        "status": "completed",
        "conclusion": "failure",
        "headBranch": dead_tag,
    }
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[dead_run],
        # The dead run's Schema freshness job failed at checkout. That verdict
        # must be irrelevant: the run's exact ref no longer exists, so it is not
        # evidence either way.
        jobs={"46959738256": [{"name": "Schema freshness", "status": "completed", "conclusion": "failure"}]},
        # The remote tag list does NOT contain the dead run's verification tag.
        existing_tags=[],
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0, stdout
    # The old permanent failure must be gone.
    assert "refusing to tag" not in stdout
    assert "Schema freshness was 'failure'" not in stdout
    # The dead run is named and explained, never silently ignored.
    assert "::notice::CI run 46959738256" in stdout
    assert dead_tag in stdout
    assert "reclaimed" in stdout
    # Its failed job was never consulted: the run was discarded on its ref.
    assert not any("/actions/runs/46959738256/jobs" in arg for call in calls for arg in call)
    # Recovery: a fresh run is dispatched on THIS release run's own tag.
    [dispatch] = _dispatches(calls)
    assert dispatch[2] == "ci.yml"
    assert dispatch[4] == "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout


def test_release_schema_freshness_proof_still_fails_closed_on_a_live_verification_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2998 must not weaken the gate. A completed run whose Schema freshness
    # job genuinely failed, and whose exact ci-verify ref STILL exists, is real
    # evidence and must still fail closed. Only a DEAD ref is discarded.
    live_tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-7777"
    genuine_failure = {
        "databaseId": 7777,
        "status": "completed",
        "conclusion": "failure",
        "headBranch": live_tag,
    }
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[genuine_failure],
        jobs={"7777": [{"name": "Schema freshness", "status": "completed", "conclusion": "failure"}]},
        existing_tags=[live_tag],
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1, stdout
    assert "::error::Schema freshness was 'failure' on exact target " + _SCHEMA_PROOF_TARGET in stdout
    assert "refusing to tag" in stdout
    assert not _dispatches(calls), "a genuine failure on a live ref must never dispatch a replacement"


def test_release_schema_freshness_proof_times_out_and_cleans_up_the_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    gh = _fake_gh(calls, runs=[], jobs={}, runs_after_dispatch=[], jobs_after_dispatch={})

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1
    assert "::error::Timed out after 2s waiting for a green Schema freshness job" in stdout
    assert "refusing to tag" in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert deletes, "a timed-out proof must still delete the temporary verification tag"


def test_release_schema_freshness_proof_fails_closed_when_the_query_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A failed query is never evidence of absence.
    calls: list[list[str]] = []
    gh = _fake_gh(calls, runs=[], jobs={}, list_returncode=1)

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1
    assert "::error::Could not confirm a CI workflow run for exact target " + _SCHEMA_PROOF_TARGET in stdout
    assert "last error" in stdout
    assert not _dispatches(calls)


def test_release_schema_freshness_proof_treats_a_green_job_in_a_red_run_as_inconclusive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A green Schema freshness job inside a run that concluded red for an
    # UNRELATED reason (here a job cancelled mid-flight, which fails the whole
    # run) must not permanently poison an otherwise schema-fresh commit. The
    # proof treats that run as inconclusive and dispatches a fresh run, which -
    # when fully green - proves the gate.
    stale_red_run = {"databaseId": 21, "status": "completed", "conclusion": "failure"}
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[stale_red_run],
        jobs={"21": [{"name": "Schema freshness", "status": "completed", "conclusion": "success"}]},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0, stdout
    # The stale red run is named in a notice, never turned into a hard failure.
    assert "::notice::CI run 21 concluded 'failure'" in stdout
    assert "treating it as inconclusive" in stdout
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout
    # It falls through to a fresh verification dispatch rather than tagging red.
    assert _tag_calls(calls), "the inconclusive red run must fall through to a fresh dispatch"
    assert _dispatches(calls)


def test_release_schema_freshness_proof_does_not_pass_a_green_job_inside_a_red_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The pass condition is unchanged: only a completed run whose conclusion is
    # success AND whose Schema freshness job is success may pass. A red run with
    # a green Schema freshness job is never itself turned into a pass, even
    # though it is no longer a hard failure - with no fresh green run appearing,
    # the proof times out and refuses to tag.
    stale_red_run = {"databaseId": 22, "status": "completed", "conclusion": "failure"}
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[stale_red_run],
        jobs={"22": [{"name": "Schema freshness", "status": "completed", "conclusion": "success"}]},
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1, stdout
    assert "Schema freshness passed on exact target" not in stdout
    assert "Timed out after 2s waiting for a green Schema freshness job" in stdout
    assert "refusing to tag" in stdout


def test_release_schema_freshness_proof_tolerates_a_lost_create_response(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
        create_returncode=1,
        existing_tags=[tag],
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0, stdout
    assert "create response for " + tag + " was lost" in stdout
    assert _dispatches(calls), "the tag already exists, so ci.yml must still be dispatched"
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert deletes, "a tag that existed must still be deleted"


def test_release_schema_freshness_proof_fails_when_the_tag_was_not_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    gh = _fake_gh(calls, runs=[], jobs={}, create_returncode=1, existing_tags=[])

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1
    assert "::error::Could not create the temporary CI-verification tag" in stdout
    assert not _dispatches(calls)


def test_release_schema_freshness_proof_treats_an_absent_ref_delete_as_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: GitHub answers a DELETE of a ref that never existed (or was
    # already reclaimed by the always-run cleanup job) with 422 "Reference does
    # not exist". That is absence, not a leak: the proof must finish cleanly
    # with no ::warning:: and no ::error::, rather than falsely warning an
    # operator about a tag that was already gone.
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
        delete_returncode=1,
        delete_stderr="gh: Reference does not exist (HTTP 422)",
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0, stdout
    assert "::warning::" not in stdout
    assert "::error::" not in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert deletes, "the proof must still attempt to delete the temporary tag"


def test_release_schema_freshness_proof_fails_loudly_when_the_tag_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: a non-zero DELETE that does NOT mean "absent", with the tag
    # still listed on origin after both attempts, is a real leak. A leaked
    # ci-verify-* tag is not inert - an unfiltered describe could pick it as
    # the changelog base - so the proof must fail loudly, not warn.
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
        delete_returncode=1,
        delete_stderr="gh: HTTP 502",
        existing_tags=[tag],
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1, stdout
    assert "::error::Could not delete the temporary CI-verification tag " + tag in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) >= 2, "the proof must retry the delete before failing loudly"


def test_release_schema_freshness_proof_treats_a_missing_tag_delete_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: when an existing completed run already proves the gate, no tag
    # is created, so the finally still attempts a DELETE. GitHub reports a
    # missing ref as 422 "Reference does not exist"; that is a benign no-op,
    # not a leak, and must not surface as a warning or an error.
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[_SCHEMA_GREEN_RUN],
        jobs=_SCHEMA_GREEN_JOBS,
        existing_tags=[],
        delete_returncodes=[1],
        delete_stderr="gh: Reference does not exist (HTTP 422)",
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 0, stdout
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout
    assert "::warning::" not in stdout
    assert "::error::" not in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) == 1, "an absent ref is not retried"


def test_release_schema_freshness_proof_fails_loudly_when_a_created_tag_survives_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: when the tag exists and both DELETE attempts fail with the tag
    # still on origin, the proof must retry once and then fail the job loudly
    # with ::error:: instead of warning and continuing with a leaked tag.
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[_SCHEMA_GREEN_RUN],
        jobs_after_dispatch=_SCHEMA_GREEN_JOBS,
        existing_tags=[tag],
        delete_returncodes=[1, 1],
        delete_stderr="gh: Forbidden (HTTP 403)",
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1, stdout
    assert "Schema freshness passed on exact target " + _SCHEMA_PROOF_TARGET in stdout
    assert "::error::Could not delete the temporary CI-verification tag " + tag in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) == 2, "a still-present tag is retried exactly once"


def test_release_schema_freshness_proof_keeps_the_original_diagnostic_when_cleanup_also_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: a cleanup failure stays loud WITHOUT replacing the proof's own
    # error. Here the proof times out (its diagnostic) and the tag survives
    # deletion, so both ::error:: lines must appear and the timeout must win.
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        runs_after_dispatch=[],
        jobs_after_dispatch={},
        existing_tags=[tag],
        delete_returncodes=[1, 1],
        delete_stderr="gh: Forbidden (HTTP 403)",
    )

    code, stdout = _run_schema_proof(tmp_path, monkeypatch, gh)

    assert code == 1, stdout
    assert "::error::Timed out after 2s waiting for a green Schema freshness job" in stdout
    assert "::error::Could not delete the temporary CI-verification tag " + tag in stdout
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) == 2


def test_release_schema_freshness_proof_does_not_mask_an_unexpected_error_with_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720 (prove-the-fix): a non-SystemExit failure from the proof must
    # propagate as itself and must NOT be replaced by the cleanup's SystemExit.
    # The old code called fail() (SystemExit) inside the finally, which masked
    # the RuntimeError; the new code prints the cleanup ::error:: and re-raises
    # the original exception. The tag also survives deletion, so cleanup fails.
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    gh = _fake_gh(
        calls,
        runs=[],
        jobs={},
        existing_tags=[tag],
        delete_returncodes=[1, 1],
        delete_stderr="gh: Forbidden (HTTP 403)",
        list_exception=RuntimeError("gh run list exploded"),
    )
    module = _schema_proof_module(tmp_path)
    monkeypatch.setattr(module, "gh", gh)
    _configure_proof_env(monkeypatch)
    stdout = io.StringIO()

    with redirect_stdout(stdout), pytest.raises(RuntimeError, match="gh run list exploded"):
        module.main([_SCHEMA_PROOF_TARGET])

    out = stdout.getvalue()
    assert "::error::Could not delete the temporary CI-verification tag " + tag in out
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) == 2, "cleanup still retries the DELETE before letting the error through"


def test_release_schema_freshness_proof_backs_off_between_delete_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: when SCHEMA_GATE_DELETE_RETRY_BACKOFF_SECONDS is positive, the
    # proof must sleep for exactly that many seconds between the two DELETE
    # attempts. The proof succeeds immediately, so the only sleep is the backoff.
    tag = "ci-verify-" + _SCHEMA_PROOF_TARGET[:12] + "-4242"
    calls: list[list[str]] = []
    sleeps: list[float] = []
    gh = _fake_gh(
        calls,
        runs=[_SCHEMA_GREEN_RUN],
        jobs=_SCHEMA_GREEN_JOBS,
        existing_tags=[tag],
        delete_returncodes=[1, 1],
        delete_stderr="gh: Forbidden (HTTP 403)",
    )
    module = _schema_proof_module(tmp_path)
    monkeypatch.setattr(module, "gh", gh)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    _configure_proof_env(monkeypatch, backoff_seconds="3")
    stdout = io.StringIO()

    with redirect_stdout(stdout), pytest.raises(SystemExit) as excinfo:
        module.main([_SCHEMA_PROOF_TARGET])

    assert int(excinfo.value.code or 0) == 1
    assert sleeps == [3], "the configured backoff must be slept once between DELETE attempts"
    deletes = [call for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert len(deletes) == 2


def test_release_schema_freshness_proof_rejects_a_negative_delete_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: a negative backoff is a loud, clean failure, not a silent clamp.
    calls: list[list[str]] = []
    gh = _fake_gh(calls, runs=[], jobs={})
    module = _schema_proof_module(tmp_path)
    monkeypatch.setattr(module, "gh", gh)
    _configure_proof_env(monkeypatch, backoff_seconds="-1")
    stdout = io.StringIO()

    with redirect_stdout(stdout), pytest.raises(SystemExit) as excinfo:
        module.main([_SCHEMA_PROOF_TARGET])

    assert int(excinfo.value.code or 0) == 1
    assert "::error::SCHEMA_GATE_DELETE_RETRY_BACKOFF_SECONDS must not be negative." in stdout.getvalue()
    assert calls == []


def test_release_schema_freshness_proof_rejects_a_non_integer_delete_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FAR-2720: a non-integer backoff must use the clean ::error:: + SystemExit
    # style of the adjacent negative check, not an uncaught ValueError traceback.
    calls: list[list[str]] = []
    gh = _fake_gh(calls, runs=[], jobs={})
    module = _schema_proof_module(tmp_path)
    monkeypatch.setattr(module, "gh", gh)
    _configure_proof_env(monkeypatch, backoff_seconds="abc")
    stdout = io.StringIO()

    with redirect_stdout(stdout), pytest.raises(SystemExit) as excinfo:
        module.main([_SCHEMA_PROOF_TARGET])

    assert int(excinfo.value.code or 0) == 1
    assert "::error::SCHEMA_GATE_DELETE_RETRY_BACKOFF_SECONDS must be an integer, got: 'abc'." in stdout.getvalue()
    assert calls == []


def test_release_schema_gate_cleanup_reclaims_this_runs_tags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["schema-gate-cleanup"]
    assert job["if"] == "always()"
    assert job["permissions"]["contents"] == "write"
    assert set(job["needs"]) == {"schema-gate", "release"}
    script = _step(workflow, "schema-gate-cleanup", "Delete any ci-verify-* tag this run created")["run"]
    module_path = tmp_path / "ci_verify_cleanup.py"
    module_path.write_text(_python_heredoc(script, "PY"), encoding="utf-8")
    module = _load_module("ci_verify_cleanup", module_path)

    calls: list[list[str]] = []

    def gh(*args: str) -> Any:
        calls.append(list(args))
        if any("matching-refs" in arg for arg in args):
            payload = [
                [
                    {"ref": "refs/tags/ci-verify-aaaaaaaaaaaa-4242"},
                    {"ref": "refs/tags/ci-verify-bbbbbbbbbbbb-4242"},
                    {"ref": "refs/tags/ci-verify-aaaaaaaaaaaa-9999"},
                ]
            ]
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(module, "gh", gh)
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/modulo")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    with redirect_stdout(io.StringIO()):
        module.main()

    deleted = [call[3].rsplit("/", 1)[1] for call in calls if call[:3] == ["api", "-X", "DELETE"]]
    assert sorted(deleted) == ["ci-verify-aaaaaaaaaaaa-4242", "ci-verify-bbbbbbbbbbbb-4242"]


def test_changelog_base_resolution_uses_previous_ga_release() -> None:
    # The changelog base must be the highest published GA release below the
    # version being released, resolved by version order. Ancestry-based
    # `git describe` skipped the side-line v0.4.8 / v0.4.9 GA tags and returned
    # an older tag, re-listing already-shipped entries in the generated section
    # and the published Release notes. Every changelog base site (promote
    # reuse/create, GA publish, RC publish) must use the version-ordered
    # selection, and it must only accept bare vX.Y.Z tags - so a leaked
    # ci-verify-* helper tag or a v*-rc* tag can never become the base.
    text = _release_workflow_text()
    selectors = [line for line in text.splitlines() if "git tag --list 'v[0-9]*'" in line and not line.lstrip().startswith("#")]
    assert len(selectors) >= 3, selectors
    # No changelog-base site may still derive the base from ancestry.
    describes = [line for line in text.splitlines() if "git describe --tags" in line and not line.lstrip().startswith("#")]
    assert describes == [], describes


def _changelog_base_selector_sites(text: str | None = None) -> list[str]:
    """Extract every inline PREV-resolution site from a release workflow.

    Each changelog-base selector is a ``while ... done`` loop over
    ``git tag --list 'v[0-9]*'``. The statement immediately preceding the loop
    (ignoring blank lines and comments) must initialise ``PREV``: under
    ``set -euo pipefail`` a selector that sets nothing leaves ``PREV`` unset,
    so the ``[ -z "$PREV" ]`` fallback aborts with "PREV: unbound variable".
    The extracted block starts at that preceding statement so each test
    exercises the real initialiser at *every* site rather than injecting one.
    Defaults to release-unified.yml; pass another workflow's text (e.g. the
    held staple-retry publication path) to exercise its mirrored site.
    """
    lines = (_release_workflow_text() if text is None else text).splitlines()
    sites: list[str] = []
    for loop_idx, line in enumerate(lines):
        if line.strip() != "while IFS= read -r cand; do":
            continue
        init_idx = loop_idx - 1
        while init_idx >= 0 and (not lines[init_idx].strip() or lines[init_idx].lstrip().startswith("#")):
            init_idx -= 1
        assert init_idx >= 0, "selector loop has no preceding statement"
        end_idx = next(i for i in range(loop_idx, len(lines)) if "done < <(git tag --list 'v[0-9]*'" in lines[i])
        block = lines[init_idx : end_idx + 1]
        indent = len(block[0]) - len(block[0].lstrip())
        sites.append("\n".join(line[indent:] if line.strip() else "" for line in block))
    return sites


def test_every_changelog_base_site_initialises_prev() -> None:
    # Regression: the "Create GitHub Release with assets" selector (RC publish)
    # once omitted the ``PREV=""`` initialiser the other two sites carry, so its
    # fallback path aborted with "PREV: unbound variable" whenever no published
    # GA tag sat strictly below VERSION. Every site must initialise PREV before
    # its loop.
    sites = _changelog_base_selector_sites()
    assert len(sites) >= 3, sites
    for site in sites:
        first_statement = site.splitlines()[0].strip()
        assert first_statement == 'PREV=""', first_statement


def _git_executable() -> str:
    found = shutil.which("git")
    if found is None:
        pytest.skip("git is required to exercise the changelog base selector")
    return found


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_git_executable(), *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
    ).stdout.strip()


def _tag(repo: Path, tag: str) -> None:
    _git(repo, "tag", tag)


def test_changelog_base_selects_previous_ga_tag_across_side_line_tags(tmp_path: Path) -> None:
    # Reproduce the observed topology: v0.4.7 is an ancestor of the release
    # lineage, but v0.4.8 / v0.4.9 sit on a side branch and are NOT ancestors,
    # so `git describe` returned v0.4.7. The selector must instead return
    # v0.4.9 for a 0.4.10 release.
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
    _tag(repo, "v0.4.7")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "main work")
    # A side release-metadata line carrying v0.4.8 / v0.4.9, never merged back.
    _git(repo, "checkout", "-q", "-b", "release-meta")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "metadata 0.4.8")
    _tag(repo, "v0.4.8")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "metadata 0.4.9")
    _tag(repo, "v0.4.9")
    _git(repo, "checkout", "-q", "main")
    # Sanity: describe cannot see the side-line tags.
    described = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_git_executable(), "describe", "--tags", "--match", "v*", "--exclude", "v*-rc*", "--abbrev=0"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()
    assert described == "v0.4.7"

    sites = _changelog_base_selector_sites()
    assert len(sites) >= 3, sites
    for site in sites:
        # Exercise the site's own initialiser, not an injected one.
        script = "set -u\nVERSION='0.4.10'\n" + site + "\nprintf '%s' \"$PREV\"\n"
        result = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
            [_bash_executable(), "-c", script],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        assert result.stdout.strip() == "v0.4.9", site


def test_changelog_base_selector_without_qualifying_tag_keeps_prev_defined(tmp_path: Path) -> None:
    # When no published GA tag sits strictly below VERSION the loop sets
    # nothing, so under `set -u` an uninitialised PREV would abort with
    # "PREV: unbound variable" before the fallback could run. Every site's
    # initialiser must leave PREV defined (empty) in that case.
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
    _tag(repo, "v0.4.10")
    for site in _changelog_base_selector_sites():
        script = "set -u\nVERSION='0.4.10'\n" + site + "\nprintf '%s' \"x${PREV}\"\n"
        result = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
            [_bash_executable(), "-c", script],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        # A missing initialiser makes `${PREV}` abort with "PREV: unbound
        # variable"; a present one leaves PREV empty, so the output is exactly "x".
        assert result.returncode == 0, result.stderr
        assert result.stdout == "x", site


def test_held_publication_changelog_base_selects_previous_ga_tag(tmp_path: Path) -> None:
    # The held staple-retry publication mirrors release-unified.yml's changelog
    # base resolution. It once still used ancestry-based `git describe`, which
    # skipped the side-line v0.4.8 / v0.4.9 GA tags (not ancestors of the RC)
    # and re-listed shipped entries in the bundle release notes. Exercise the
    # mirrored site against that exact topology.
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
    _tag(repo, "v0.4.7")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "main work")
    _git(repo, "checkout", "-q", "-b", "release-meta")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "metadata 0.4.8")
    _tag(repo, "v0.4.8")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "metadata 0.4.9")
    _tag(repo, "v0.4.9")
    _git(repo, "checkout", "-q", "main")

    sites = _changelog_base_selector_sites(_staple_retry_workflow_text())
    assert len(sites) >= 1, sites
    for site in sites:
        script = "set -u\nVERSION='0.4.10'\n" + site + "\nprintf '%s' \"$PREV\"\n"
        result = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
            [_bash_executable(), "-c", script],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.stdout.strip() == "v0.4.9", site


def _changelog_generation_invocations(text: str | None = None) -> list[str]:
    """Return every ``generate_changelog.py`` invocation as one joined command.

    Each invocation starts on the line containing the script path and continues
    across backslash line-continuations until the terminating (non-continued)
    line. Comment lines are skipped.
    """
    lines = (_release_workflow_text() if text is None else text).splitlines()
    invocations: list[str] = []
    idx = 0
    while idx < len(lines):
        if "scripts/generate_changelog.py" in lines[idx] and not lines[idx].lstrip().startswith("#"):
            parts = [lines[idx].strip()]
            while parts[-1].endswith("\\") and idx + 1 < len(lines):
                idx += 1
                parts.append(lines[idx].strip())
            invocations.append(" ".join(part.rstrip("\\").strip() for part in parts))
        idx += 1
    return invocations


def test_every_changelog_generation_guards_against_duplicate_prs() -> None:
    # FAR-3276: a generated section that re-lists a PR already published in an
    # earlier CHANGELOG section (the observable symptom of a wrong changelog
    # base) must be refused at every generation site. The --body-only
    # expected-section calls carry --guard-against explicitly; the write calls
    # pass --output, which the generator self-guards. A site with neither would
    # publish a duplicate silently.
    invocations = _changelog_generation_invocations()
    assert len(invocations) >= 5, invocations
    for command in invocations:
        guarded = "--guard-against" in command or "--output" in command
        assert guarded, command
    body_only = [command for command in invocations if "--body-only" in command]
    assert len(body_only) >= 2, body_only
    for command in body_only:
        assert "--guard-against" in command, command


def test_changelog_guard_compares_against_the_validated_rc_changelog() -> None:
    # The --guard-against input must be the validated RC's published CHANGELOG,
    # read from the RC commit (not the mutating working tree). That excludes the
    # same-version section added at promote, so a regeneration is idempotent
    # while an earlier section's PR still fails the guard.
    text = _release_workflow_text()
    guard_assignments = [line for line in text.splitlines() if "RC_CHANGELOG=" in line]
    assert len(guard_assignments) >= 2, guard_assignments
    show_lines = [line for line in text.splitlines() if 'git show "${RC_SHA}:CHANGELOG.md"' in line]
    assert len(show_lines) >= 2, show_lines


# ---------------------------------------------------------------------------
# FAR-2577: a notarization still PENDING at build time is HELD and handed to
# macos-staple-retry.yml. A submission Apple later REJECTS must fail that retry
# loudly and stop the held-publication re-dispatch, not be retried as a
# "missing ticket" until the 24h deadline.
# ---------------------------------------------------------------------------
_VERDICT_STEP = "Check Apple's verdict on the recorded notarization submissions"
_HELD_RETRY_STEP = "Re-dispatch the held publication while its notarization ticket propagates"


def _write_stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _posix_path(path: Path) -> str:
    """Render a path for a bash PATH entry (Git Bash does not translate `C:/...`)."""
    text = path.as_posix()
    if len(text) > 2 and text[1] == ":":
        return "/" + text[0].lower() + text[2:]
    return text


def _run_step_with_stubs(script_path: Path, bin_dir: Path, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a workflow step with the stub tools first on PATH.

    Git Bash prepends its own directories to an inherited PATH, so the stubs are
    exported inside the shell rather than passed through the environment.
    """
    prefix = 'export PATH="' + _posix_path(bin_dir) + ':$PATH"; exec bash "$0"'
    return subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), "-c", prefix, str(script_path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )


def _verdict_stub_bin(tmp_path: Path) -> Path:
    """gh / base64 / xcrun / python3 stand-ins for the verdict step."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    # `gh run download <run> --repo <r> --name <artifact> --dir <dir>` copies a
    # prepared record into <dir>, or fails when no such artifact was prepared.
    _write_stub(
        bin_dir / "gh",
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >>"$FAKE_GH_CALLS"\n'
        'name=""; dir=""\n'
        'while [[ $# -gt 0 ]]; do case "$1" in --name) name="$2"; shift 2 ;; --dir) dir="$2"; shift 2 ;; *) shift ;; esac; done\n'
        '[[ -f "$FAKE_ARTIFACTS/$name.env" ]] || exit 1\n'
        'cp "$FAKE_ARTIFACTS/$name.env" "$dir/submission.env"\n',
    )
    _write_stub(bin_dir / "base64", "#!/usr/bin/env bash\ncat >/dev/null\nprintf 'fixture-key'\n")
    _write_stub(
        bin_dir / "xcrun",
        '#!/usr/bin/env bash\n[[ "$1 $2" == "notarytool info" ]] || exit 1\nprintf \'{"id": "%s", "status": "%s"}\\n\' "$3" "$(cat "$FAKE_ARTIFACTS/status-$3")"\n',
    )
    _write_stub(bin_dir / "python3", "#!/usr/bin/env bash\nexec " + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n')
    return bin_dir


def _run_verdict_step(tmp_path: Path, statuses: dict[str, str], *, secrets: bool = True) -> tuple[subprocess.CompletedProcess[str], str, str]:
    """Execute the staple job's verdict step exactly as the workflow does."""
    version = "1.2.3"
    artefacts = tmp_path / "artefacts"
    artefacts.mkdir()
    for arch, status in statuses.items():
        submission_id = f"sub-{arch}"
        (artefacts / f"macos-notary-submission-{version}-{arch}.env").write_text(f"phase=pending\nsubmission_id={submission_id}\nstatus=In Progress\n", encoding="utf-8")
        (artefacts / f"status-{submission_id}").write_text(status, encoding="utf-8")
    script = _step(_staple_retry_workflow(), "staple", _VERDICT_STEP)["run"]
    script_path = tmp_path / "verdict.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    output_path = tmp_path / "github-output.txt"
    output_path.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    bin_dir = _verdict_stub_bin(tmp_path)
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output_path),
        "RUNNER_TEMP": str(runner_temp),
        "FAKE_ARTIFACTS": str(artefacts),
        "FAKE_GH_CALLS": str(tmp_path / "gh-calls.log"),
        "VERSION": version,
        "RUN_ID": "4242",
        "REPO": "farnalabs/farna-control",
        "ARCHITECTURES": "arm64 x86_64",
        "NOTARY_KEY_B64": "Zml4dHVyZQ==" if secrets else "",
        "NOTARY_KEY_ID": "FAKEKEYID" if secrets else "",
        "NOTARY_ISSUER": "00000000-0000-0000-0000-000000000000" if secrets else "",
    }
    completed = _run_step_with_stubs(script_path, bin_dir, cwd=REPO_ROOT, env=env)
    calls_path = tmp_path / "gh-calls.log"
    calls = calls_path.read_text(encoding="utf-8") if calls_path.exists() else ""
    return completed, output_path.read_text(encoding="utf-8"), calls


def test_staple_retry_checks_apples_verdict_before_stapling() -> None:
    workflow = _staple_retry_workflow()
    staple = workflow["jobs"]["staple"]
    names = [step.get("name") for step in staple["steps"]]
    assert names.index(_VERDICT_STEP) < names.index("Staple each requested DMG")
    verdict = _step(workflow, "staple", _VERDICT_STEP)
    assert verdict.get("id") == "verdict"
    assert verdict["if"] == "env.RUN_ID != ''"
    assert "scripts/macos/notary-submission-status.sh" in verdict["run"]
    assert verdict["env"]["NOTARY_KEY_B64"] == "${{ secrets.MACOS_NOTARY_API_KEY_P8 }}"
    assert staple["outputs"]["notary_rejected"] == "${{ steps.verdict.outputs.notary_rejected }}"


def test_staple_retry_fails_loudly_when_apple_rejected_a_held_submission(tmp_path: Path) -> None:
    completed, output, _calls = _run_verdict_step(tmp_path, {"arm64": "Invalid", "x86_64": "In Progress"})

    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "notary_rejected=true" in output.splitlines()
    error_lines = [line for line in completed.stdout.splitlines() if line.startswith("::error::")]
    assert len(error_lines) == 1, completed.stdout
    assert "arm64 DMG (submission sub-arm64) ended 'Invalid'" in error_lines[0]


@pytest.mark.parametrize("apple_status", ["In Progress", "Accepted"])
def test_staple_retry_keeps_retrying_a_submission_apple_has_not_rejected(tmp_path: Path, apple_status: str) -> None:
    completed, output, calls = _run_verdict_step(tmp_path, {"arm64": apple_status, "x86_64": apple_status})

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert output.splitlines() == ["notary_rejected=false"]
    assert "::error::" not in completed.stdout
    assert "--name macos-notary-submission-1.2.3-arm64" in calls
    assert "--name macos-notary-submission-1.2.3-x86_64" in calls


def test_staple_retry_verdict_check_tolerates_a_run_without_a_record(tmp_path: Path) -> None:
    """An older run has no submission record; stapling stays the proof."""
    completed, output, _calls = _run_verdict_step(tmp_path, {})

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert output.splitlines() == ["notary_rejected=false"]
    assert "has no notarization submission record for arm64" in completed.stdout


def test_staple_retry_verdict_check_without_secrets_never_blocks(tmp_path: Path) -> None:
    completed, output, calls = _run_verdict_step(tmp_path, {"arm64": "Invalid"}, secrets=False)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert output.splitlines() == ["notary_rejected=false"]
    assert not calls


def test_held_retry_stops_rearming_a_rejected_submission(tmp_path: Path) -> None:
    workflow = _staple_retry_workflow()
    held = workflow["jobs"]["held-retry"]
    assert held["env"]["NOTARY_REJECTED"] == "${{ needs.staple.outputs.notary_rejected }}"
    script = _step(workflow, "held-retry", _HELD_RETRY_STEP)["run"]
    script_path = tmp_path / "held-retry.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    _write_stub(bin_dir / "gh", '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$FAKE_GH_CALLS"\n')
    calls_path = tmp_path / "gh-calls.log"
    completed = _run_step_with_stubs(
        script_path,
        bin_dir,
        cwd=tmp_path,
        env={
            **os.environ,
            "FAKE_GH_CALLS": str(calls_path),
            "NOTARY_REJECTED": "true",
            "RELEASE_TAG": "bundle-v1.2.3",
            "RUN_ID": "4242",
            "VERSION": "1.2.3",
            "RC_TAG": "v1.2.3-rc1",
            "REPO": "farnalabs/farna-control",
            "RETRY_DEADLINE": "",
        },
    )

    assert completed.returncode == 1
    assert "Apple rejected its notarization" in completed.stdout
    assert not calls_path.exists(), "a rejected submission must never be re-dispatched"


def test_held_retry_still_rearms_a_submission_apple_has_not_rejected(tmp_path: Path) -> None:
    """The control case for the test above: the stub sees the re-dispatch."""
    script = _step(_staple_retry_workflow(), "held-retry", _HELD_RETRY_STEP)["run"]
    script_path = tmp_path / "held-retry.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    _write_stub(bin_dir / "gh", '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$FAKE_GH_CALLS"\n')
    calls_path = tmp_path / "gh-calls.log"
    completed = _run_step_with_stubs(
        script_path,
        bin_dir,
        cwd=tmp_path,
        env={
            **os.environ,
            "FAKE_GH_CALLS": str(calls_path),
            "NOTARY_REJECTED": "false",
            "RELEASE_TAG": "bundle-v1.2.3",
            "RUN_ID": "4242",
            "VERSION": "1.2.3",
            "RC_TAG": "v1.2.3-rc1",
            "REPO": "farnalabs/farna-control",
            "RETRY_DEADLINE": "",
        },
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "workflow run macos-staple-retry.yml" in calls_path.read_text(encoding="utf-8")


def test_release_holds_a_pending_notarization_instead_of_publishing_it() -> None:
    """FAR-2577 relies on FAR-2573: an unstapled (pending) DMG is HELD, never published."""
    workflow = _release_workflow()
    gate = _step(workflow, "publish-release", _TICKET_GATE_STEP)
    hold = _step(workflow, "publish-release", "Hold publication and hand it to the staple retry")
    assert hold["if"] == "steps.ticket-gate.outputs.publish != 'true'"
    assert gate.get("id") == "ticket-gate"
    verify = workflow["jobs"]["verify-notarization-tickets"]
    verify_script = next(step["run"] for step in verify["steps"] if step.get("id") == "verify")
    assert 'xcrun stapler validate "$dmg"' in verify_script
    assert 'tickets_verified="false"' in verify_script


# ---------------------------------------------------------------------------
# FAR-2745: a failed cut/recut publication is RESUMED from the existing RC tag
# and its already-built immutable artefacts, never by minting a new RC and
# never by rebuilding the notarized bytes. These are structural pins: the real
# guards are executed in tests/unit/test_promote_resume.py and the release-job
# guards in tests/unit/test_deploy_workflow_rehearsal.py.
# ---------------------------------------------------------------------------

_RESUME_INPUT_DOC = "docs/release-process.md"
_RESUME_PROOF_STEP = "Prove the existing RC tag for a resumed cut or recut"
_RESUME_IMAGES_STEP = "Reuse the existing RC images after proving them (resume only)"


def _dispatch_inputs() -> dict[str, Any]:
    workflow = _release_workflow()
    dispatch = workflow.get("on") or workflow.get(True)
    assert isinstance(dispatch, dict), "release-unified.yml has no workflow_dispatch trigger"
    return dict(dispatch["workflow_dispatch"]["inputs"])


def test_resume_input_is_documented_for_cut_and_recut() -> None:
    resume = _dispatch_inputs()["resume"]
    assert resume["type"] == "boolean"
    assert resume["default"] is False
    description = str(resume["description"])
    # The promote resume keeps its wording; the cut/recut resume is named too.
    assert "mode=promote" in description
    assert "mode=cut/recut" in description
    assert "target_sha" in description

    header = _release_workflow_text().split("jobs:", 1)[0]
    assert "resume=true" in header
    assert "FAR-2745" in header


def test_resume_guard_refuses_every_non_genuine_cut_or_recut_resume() -> None:
    workflow = _release_workflow()
    script = _step(workflow, "resolve-target", "Resolve the target commit (pin or origin/main)")["run"]

    assert 'elif [ "$MODE" = "cut" ] || [ "$MODE" = "recut" ]; then' in script
    for failure_code in (
        "resume_target_sha_required",
        "resume_version_promoted",
        "resume_rc_tag_missing",
        "resume_rc_tag_ambiguous",
        "resume_rc_tag_not_annotated",
        "resume_rc_tag_mismatch",
        "resume_rc_tag_query_failed",
    ):
        assert failure_code in script, f"resolve-target never refuses with '{failure_code}'"
    # An unsupported mode (dry-run) is still refused loudly, with its own reason.
    assert "resume_unsupported_mode" in script
    assert "A dry-run publishes nothing and must never resume." in script

    # FAR-2745 (B1): the RC-tag predicate keys on the COMMIT, never on how many
    # RC tags the version has. An earlier recut leaves rc1, rc2, ... at OTHER
    # commits, and those must not refuse a resume of this one - only two tags at
    # the SAME commit is ambiguous.
    assert "RC_AT_TARGET_COUNT" in script
    assert "awk -v sha=\"$RESUME_TARGET\" 'NF == 2 && $2 == sha { print $1 }'" in script
    # The old count-based refusal is gone: "exactly one RC tag exists for the
    # version" silently breaks every resume after a recut.
    assert "a resume requires exactly one" not in script

    # The release-prepare job re-proves the same predicate against its own
    # checkout, so the two guards cannot drift.
    proof = _step(workflow, "release-prepare", _RESUME_PROOF_STEP)["run"]
    assert "RC_AT_TARGET_COUNT" in proof
    assert "awk -v sha=\"$TARGET_SHA\" 'NF == 2 && $2 == sha { print $1 }'" in proof
    assert "a resume requires exactly one" not in proof


_RESUME_TARGET_COMMIT = "c" * 40


def _resume_rc_listing(entries: tuple[tuple[str, str], ...]) -> str:
    """Render `git ls-remote --tags` output for annotated RC tags.

    Each entry is (tag name, commit the tag dereferences to); every annotated
    tag produces the object line plus its `^{}` peeled-commit line, which is
    exactly what the resume predicate reads.
    """
    lines: list[str] = []
    for index, (name, commit) in enumerate(entries):
        object_sha = f"{index + 1:040x}"
        lines.append(f"{object_sha}\trefs/tags/{name}")
        lines.append(f"{commit}\trefs/tags/{name}^{{}}")
    return "\n".join(lines) + "\n"


def _run_resolve_target_resume_guard(tmp_path: Path, listing: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Execute the real resolve-target guard against a stubbed tag state.

    This is the executable half of the pin: the predicate is bash + awk, so a
    text assertion cannot prove that rc1/rc2 at older commits still resolves a
    resume for rc3's commit, nor that two tags at one commit is refused.
    """
    script = _step(_release_workflow(), "resolve-target", "Resolve the target commit (pin or origin/main)")["run"]
    script_path = tmp_path / "resolve-target.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    listing_path = tmp_path / "rc-listing.txt"
    listing_path.write_text(listing, encoding="utf-8", newline="\n")
    output_path = tmp_path / "github-output.txt"
    output_path.write_text("", encoding="utf-8")
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    _write_stub(
        bin_dir / "git",
        "#!/usr/bin/env bash\n"
        'case "$1" in\n'
        "  ls-remote)\n"
        '    case "$*" in\n'
        "      *--exit-code*) exit 2 ;;\n"
        '      *) cat "$FAKE_RC_LISTING" ;;\n'
        "    esac\n"
        "    ;;\n"
        "  fetch) exit 0 ;;\n"
        "  cat-file) exit 0 ;;\n"
        '  rev-parse) printf "%s\\n" "$FAKE_TARGET_SHA" ;;\n'
        "  merge-base) exit 0 ;;\n"
        '  *) printf "unexpected git call: %s\\n" "$*" >&2; exit 1 ;;\n'
        "esac\n",
    )
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output_path),
        "MODE": "cut",
        "VERSION": "1.2.3",
        "RESUME": "true",
        "REQUESTED_SHA": _RESUME_TARGET_COMMIT,
        "FAKE_TARGET_SHA": _RESUME_TARGET_COMMIT,
        "FAKE_RC_LISTING": str(listing_path),
    }
    completed = _run_step_with_stubs(script_path, bin_dir, cwd=tmp_path, env=env)
    return completed, output_path.read_text(encoding="utf-8")


def test_resume_accepts_multiple_rc_tags_when_exactly_one_is_at_the_target_commit(tmp_path: Path) -> None:
    listing = _resume_rc_listing(
        (
            ("v1.2.3-rc1", "1" * 40),
            ("v1.2.3-rc2", "2" * 40),
            ("v1.2.3-rc3", _RESUME_TARGET_COMMIT),
        )
    )
    completed, output = _run_resolve_target_resume_guard(tmp_path, listing)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert f"target_sha={_RESUME_TARGET_COMMIT}" in output
    assert "target_pinned=true" in output
    # The newest tag at the target commit is the identity reused, not rc1/rc2.
    assert "v1.2.3-rc3" in completed.stdout


def test_resume_refuses_two_rc_tags_at_the_same_commit(tmp_path: Path) -> None:
    listing = _resume_rc_listing(
        (
            ("v1.2.3-rc1", "1" * 40),
            ("v1.2.3-rc2", _RESUME_TARGET_COMMIT),
            ("v1.2.3-rc3", _RESUME_TARGET_COMMIT),
        )
    )
    completed, _output = _run_resolve_target_resume_guard(tmp_path, listing)

    assert completed.returncode != 0
    assert "[resume_rc_tag_ambiguous]" in completed.stdout


def test_resume_refuses_rc_tags_that_only_point_at_other_commits(tmp_path: Path) -> None:
    listing = _resume_rc_listing((("v1.2.3-rc1", "1" * 40), ("v1.2.3-rc2", "2" * 40)))
    completed, _output = _run_resolve_target_resume_guard(tmp_path, listing)

    assert completed.returncode != 0
    assert "[resume_rc_tag_mismatch]" in completed.stdout
    assert "resume_rc_tag_ambiguous" not in completed.stdout


@pytest.mark.parametrize(
    "step_name",
    [
        "Validate prior release cut state (cut only)",
        "Establish release publication hold (cut only)",
        "Prepare exact cut commit through protected main (cut only)",
        "Cut release candidate and freeze main",
        "Recut from current main",
    ],
)
def test_release_job_skips_bump_and_tag_steps_on_resume(step_name: str) -> None:
    condition = str(_step(_release_workflow(), "release-prepare", step_name).get("if", ""))
    assert "inputs.resume != true" in condition
    assert "inputs.mode == 'cut'" in condition or "inputs.mode == 'recut'" in condition


def test_release_job_proves_the_existing_rc_tag_on_resume() -> None:
    step = _step(_release_workflow(), "release-prepare", _RESUME_PROOF_STEP)
    condition = str(step.get("if", ""))
    assert "inputs.resume == true" in condition
    assert "inputs.mode == 'cut'" in condition
    assert "inputs.mode == 'recut'" in condition
    assert step.get("shell") == "bash"

    script = step["run"]
    for failure_code in (
        "resume_rc_tag_missing",
        "resume_rc_tag_ambiguous",
        "resume_rc_tag_not_annotated",
        "resume_rc_tag_mismatch",
        "resume_checkout_mismatch",
    ):
        assert failure_code in script, f"the resume proof never refuses with '{failure_code}'"
    assert 'git ls-remote --tags origin "refs/tags/v${VERSION}-rc*"' in script
    assert 'git checkout --detach "$TARGET_SHA"' in script
    assert 'echo "rc_tag=${RC_TAG}" >> "$GITHUB_OUTPUT"' in script
    assert 'echo "cut_sha=${TARGET_SHA}" >> "$GITHUB_OUTPUT"' in script
    # A resume proves an existing tag; it must never create or move one.
    assert "git tag" not in script
    assert "git push" not in script


def test_release_job_reuses_proven_rc_images_on_resume() -> None:
    workflow = _release_workflow()
    publish = _step(workflow, "release", "Verify assembled container image manifests and export digests")
    assert "inputs.resume != true" in str(publish.get("if", ""))
    # The runner-opencode manifest is assembled first and verified in its own
    # release step. A resume must skip both verification/export steps too: the
    # release-prepare job supplies the proven existing RC tag, so these steps
    # skip on resume rather than re-verifying or re-publishing over the images
    # the reuse step has to prove.
    publish_runner = _step(workflow, "release", "Verify assembled runner-opencode manifest and export digest")
    assert "inputs.resume != true" in str(publish_runner.get("if", ""))

    reuse = _step(workflow, "release", _RESUME_IMAGES_STEP)
    condition = str(reuse.get("if", ""))
    assert "inputs.resume == true" in condition
    assert "inputs.mode == 'cut'" in condition
    assert "inputs.mode == 'recut'" in condition

    script = reuse["run"]
    assert "docker buildx imagetools inspect" in script
    assert "gh attestation verify" in script
    assert "oci://" in script
    assert "^sha256:[0-9a-f]{64}$" in script
    for output_name in ("all_in_one_digest", "backend_digest", "frontend_digest", "runner_opencode_digest"):
        assert f"output_name={output_name}" in script, f"the image-reuse step does not emit {output_name}"
    assert 'echo "${output_name}=${digest}" >> "$GITHUB_OUTPUT"' in script
    # FAR-2745 (C1): the reused bytes are pinned by the immutable RC tag and the
    # signer, NOT by a source digest. The digest is read from the immutable
    # v<version>-rcN tag (whose identity resume-proof re-proved), and
    # --signer-workflow proves release-unified.yml produced the attestation.
    # --source-digest is deliberately ABSENT: an attestation's recorded source
    # digest is the ATTESTING RUN's github.sha (the main commit at dispatch),
    # never the version-bump merge commit that becomes the cut commit, so the
    # flag can never match on a cut resume and aborted every one of them.
    assert "--signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml" in script
    # Assert on executed lines, not the explanatory comments that name the flag.
    executed = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "--source-digest" not in executed
    # The digest comes from the tag, and the tag is the proven existing RC tag.
    assert 'reference="ghcr.io/$image_name:$TAG"' in script
    assert 'case "$TAG" in' in script
    assert 'v"${VERSION}"-rc[0-9]*' in script
    assert reuse["env"]["RC_TAG"] == "${{ needs.release-prepare.outputs.rc_tag }}"
    # Nothing in this step may bind to the cut commit any more.
    assert "CUT_SHA" not in reuse.get("env", {})
    assert "CUT_SHA" not in script
    # A skipped rebuild must fail closed, not degrade into a silent pass.
    assert "|| true" not in script
    assert "continue-on-error" not in str(reuse)


def test_release_job_image_digest_outputs_survive_resume() -> None:
    outputs = _release_workflow()["jobs"]["release"]["outputs"]
    assert outputs["rc_tag"] == "${{ steps.rc-output.outputs.rc_tag }}"
    assert outputs["target_sha"] == "${{ steps.rc-output.outputs.target_sha }}"
    assert outputs["target_pinned"] == "${{ steps.rc-output.outputs.target_pinned }}"
    # The runner-opencode manifest is assembled first (build-runner-image then
    # assemble-runner-image) so its digest can be baked into the Bundled Runner
    # template before the application images are built, so its verified digest
    # comes from publish_runner_image; every other image digest comes from
    # publish_images. A resume supplies all four from the proven existing RC tag.
    producing_step = {
        "all_in_one_digest": "steps.publish_images.outputs",
        "backend_digest": "steps.publish_images.outputs",
        "frontend_digest": "steps.publish_images.outputs",
        "runner_opencode_digest": "steps.publish_runner_image.outputs",
    }
    for digest_output, producer in producing_step.items():
        expression = outputs[digest_output]
        assert producer in expression
        assert "steps.resume_images.outputs" in expression


def test_release_process_documents_cut_recut_resume_and_cache_key() -> None:
    docs = (REPO_ROOT / _RESUME_INPUT_DOC).read_text(encoding="utf-8")

    assert "### Resuming a failed cut or recut publication" in docs
    assert "-f mode=cut -f version=0.4.0 -f target_sha=<cut-commit> -f resume=true" in docs
    assert "never mints a new tag" in docs
    # The durable store and its single key are the part-B contract.
    assert "release-final-artefacts-<version>-<cut-sha>" in docs
    assert "10 GB" in docs
    assert "generated_at" in docs
    assert "gh attestation verify <file> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml" in docs
    assert "A HELD release is still owned by `macos-staple-retry.yml`" in docs
    assert "never crosses a version bump" in docs
    # B1: the predicate is the commit, not the tag count.
    assert "RC tags at *other* commits are ignored" in docs
    # B2/B3: the durable store's size, exact-key restore and re-upload names.
    assert "on the order of 1 GB" in docs
    assert "exact key only - never with `restore-keys`" in docs
    for artefact_name in (
        "bundle-artefacts-amd64",
        "farna-control-deb-<version>-amd64",
        "macos-installer-<version>-arm64",
        "macos-installer-<version>-x86_64",
    ):
        assert artefact_name in docs, f"the resume path's re-upload name {artefact_name!r} is undocumented"
    assert "include_windows=true" in docs


# ---------------------------------------------------------------------------
# FAR-2745 part B: the durable artefact store is ONE exact cache key per
# (version, cut commit). One resume-only job restores and PROVES it, the three
# expensive build jobs are skipped only on a proven hit, and the attestation job
# saves the key once (cache keys are immutable).
# ---------------------------------------------------------------------------

_ARTEFACT_CACHE_KEY = "release-final-artefacts-${{ inputs.version }}-${{ needs.release.outputs.target_sha }}"
_RESUME_ARTEFACTS_JOB = "resume-artefacts"
_RESTORE_STEP = "Restore the immutable release artefact set (exact key only)"
_CACHE_MISS_STEP = "Fail closed when the immutable artefact set is not cached"
_MANIFEST_PROOF_STEP = "Verify the restored manifest signature, cut commit and checksums"
_ATTESTATION_PROOF_STEP = "Verify a build provenance attestation for every restored artefact"
_PROVE_STEP = "Prove the restored artefact set is complete"
_RESUME_ARTEFACT_UPLOADS = (
    ("Re-upload the proven Linux bundle as bundle-artefacts-amd64", "bundle-artefacts-amd64"),
    ("Re-upload the proven .deb under its release artefact name", "farna-control-deb-${{ inputs.version }}-amd64"),
    ("Re-upload the proven macOS arm64 installer", "macos-installer-${{ inputs.version }}-arm64"),
    ("Re-upload the proven macOS x86_64 installer", "macos-installer-${{ inputs.version }}-x86_64"),
)


def test_resume_artefacts_job_is_resume_only_and_restores_one_exact_key() -> None:
    job = _release_workflow()["jobs"][_RESUME_ARTEFACTS_JOB]
    condition = str(job["if"])
    assert "inputs.resume == true" in condition
    assert "inputs.mode == 'cut'" in condition
    assert "inputs.mode == 'recut'" in condition

    restore = _step(_release_workflow(), _RESUME_ARTEFACTS_JOB, _RESTORE_STEP)
    assert str(restore["uses"]).startswith("actions/cache/restore@")
    assert restore["with"]["key"] == _ARTEFACT_CACHE_KEY
    # Exact key only: a restore-key could hand this run another release's bytes.
    assert "restore-keys" not in restore["with"]
    assert "continue-on-error" not in restore

    # proven_hit is a job output so the build jobs can gate on it; it is emitted
    # by the LAST step of the job (see the completeness pin below).
    assert job["outputs"]["proven_hit"] == "${{ steps.prove.outputs.proven_hit }}"


def test_resume_artefacts_fails_closed_on_a_cache_miss() -> None:
    step = _step(_release_workflow(), _RESUME_ARTEFACTS_JOB, _CACHE_MISS_STEP)
    condition = str(step["if"])
    # Resume mode AND a miss: the fail-closed step must cover a miss, and a hit
    # must not trip it.
    assert "inputs.resume == true" in condition
    assert "steps.restore.outputs.cache-hit != 'true'" in condition

    script = step["run"]
    for required in (
        "[resume_artefact_cache_miss]",
        "release-final-artefacts-${VERSION}-${CUT_SHA}",
        "10 GB",
        "evicted",
        "exit 1",
    ):
        assert required in script, f"the cache-miss failure never mentions {required!r}"
    # A miss is a hard failure, never a warning or a silent rebuild.
    assert "continue-on-error" not in step
    assert "|| true" not in script

    # FAR-2745 (M9): the message alone is not the guarantee. A miss fails THIS
    # job, and only if every builder is gated on `inputs.resume != true` does
    # that failure leave no builder running - i.e. a failed resume can never fall
    # back to a silent rebuild of the notarized DMGs. This assertion fails
    # against the buggy builders (which had no `inputs.resume != true` and keyed
    # their skip on proven_hit).
    workflow = _release_workflow()
    for job_id in _BUILDER_JOBS:
        builder_condition = str(workflow["jobs"][job_id]["if"])
        assert "inputs.resume != true" in builder_condition, f"{job_id} could rebuild after a failed resume"
        assert "proven_hit" not in builder_condition


def test_resume_artefacts_proves_every_restored_byte_before_anything_consumes_it() -> None:
    workflow = _release_workflow()
    names = [str(step.get("name")) for step in workflow["jobs"][_RESUME_ARTEFACTS_JOB]["steps"]]

    manifest_proof = _step(workflow, _RESUME_ARTEFACTS_JOB, _MANIFEST_PROOF_STEP)
    attestation_proof = _step(workflow, _RESUME_ARTEFACTS_JOB, _ATTESTATION_PROOF_STEP)
    for proof in (manifest_proof, attestation_proof):
        assert "continue-on-error" not in proof
        assert "|| true" not in str(proof.get("run", ""))

    # The proofs run before any artefact is re-uploaded for a downstream job.
    first_upload = names.index(_RESUME_ARTEFACT_UPLOADS[0][0])
    assert names.index(_MANIFEST_PROOF_STEP) < first_upload
    assert names.index(_ATTESTATION_PROOF_STEP) < first_upload

    manifest_script = manifest_proof["run"]
    # Signed manifest against the checked-in trust store, and the release
    # identity bound to this resume's cut commit.
    assert "verify_release_from_files" in manifest_script
    # FAR-2745 (M2): the expectation is the trust store's own current key id -
    # a duplicated literal would drift from the store AND inflate the brand
    # gate's product-name count. No EXPECTED_KEY_ID env binding may return.
    assert "EXPECTED_KEY_ID" not in manifest_proof.get("env", {})
    assert "EXPECTED_KEY_ID" not in manifest_script
    assert "expected_key_id = m._KEY_ID_CURRENT" in manifest_script
    assert 'body.get("generated_at") != cut_sha' in manifest_script
    assert "sha256sum --check --strict SHA256SUMS" in manifest_script

    attestation_script = attestation_proof["run"]
    assert "gh attestation verify" in attestation_script
    assert "--repo farnalabs/farna-control" in attestation_script
    assert "--signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml" in attestation_script


@pytest.mark.parametrize(("step_name", "artefact_name"), _RESUME_ARTEFACT_UPLOADS)
def test_resume_artefacts_reuploads_the_exact_downstream_artefact_names(step_name: str, artefact_name: str) -> None:
    step = _step(_release_workflow(), _RESUME_ARTEFACTS_JOB, step_name)
    assert step["with"]["name"] == artefact_name
    assert step["with"]["if-no-files-found"] == "error"


def test_resume_deb_artefact_name_matches_linux_deb() -> None:
    # linux-deb.yml names its own artefact `${...}`; the resume upload must use
    # the identical template or final-release-manifest downloads nothing.
    linux_deb = (REPO_ROOT / ".github" / "workflows" / "linux-deb.yml").read_text(encoding="utf-8")
    assert "farna-control-deb-${VERSION}-amd64" in linux_deb
    assert _RESUME_ARTEFACT_UPLOADS[1][1] == "farna-control-deb-${{ inputs.version }}-amd64"

    # FAR-2745 (M8): proving the producer name is not enough - the CONSUMER was
    # the actual defect. final-release-manifest must download the .deb by the
    # same literal name the producer (and the resume re-upload) use, so a
    # resumed run where linux-deb is skipped still finds the .deb. This fails
    # against the buggy consumer, which used the (empty-on-resume) job output.
    workflow = _release_workflow()
    consumer_names = {step["with"]["name"] for step in workflow["jobs"]["final-release-manifest"]["steps"] if str(step.get("uses", "")).startswith("actions/download-artifact@")}
    assert "farna-control-deb-${{ inputs.version }}-amd64" in consumer_names
    assert "${{ needs.linux-deb.outputs.deb_artifact }}" not in consumer_names


def test_resume_artefacts_emits_proven_hit_only_after_the_set_is_complete() -> None:
    workflow = _release_workflow()
    steps = workflow["jobs"][_RESUME_ARTEFACTS_JOB]["steps"]
    names = [str(step.get("name")) for step in steps]
    # Last step: nothing can partially prove the set then fail after emitting
    # the output a consumer skips its rebuild on.
    assert names[-1] == _PROVE_STEP
    script = _step(workflow, _RESUME_ARTEFACTS_JOB, _PROVE_STEP)["run"]
    assert 'echo "proven_hit=true" >> "$GITHUB_OUTPUT"' in script
    for artefact in (
        "farna-control-${VERSION}-linux-amd64.tar.gz",
        "FarnaControl-${VERSION}-macos-arm64.dmg",
        "FarnaControl-${VERSION}-macos-x86_64.dmg",
        "farna-control-${VERSION}-compose.tar.gz",
        "farna-control_${VERSION}_amd64.deb",
        "SHA256SUMS",
        "RELEASE_MANIFEST.json",
        "RELEASE_MANIFEST.json.sig",
    ):
        assert artefact in script, f"the completeness proof does not cover {artefact!r}"


_BUILDER_JOBS = ["bundle", "linux-deb", "macos-installer", "windows-native-artifacts", "windows-installer"]


@pytest.mark.parametrize("job_id", _BUILDER_JOBS)
def test_a_resume_never_runs_a_builder(job_id: str) -> None:
    """FAR-2745 (M3): a resume skips work, never rebuilds the notarized DMGs.

    The previous gate was `!(inputs.resume == true && ... proven_hit == 'true')`.
    A resume whose prove step FAILED leaves `proven_hit` empty, so that gate was
    TRUE and the builders ran - silently rebuilding the notarized DMGs, the exact
    thing the ticket forbids. The gate is now a flat `inputs.resume != true`, so
    NO resume - proved or not - can reach a builder. This test fails against the
    old condition (it has no `inputs.resume != true` and keys on proven_hit).
    """
    job = _release_workflow()["jobs"][job_id]
    condition = str(job["if"])
    # A resume never runs a builder, whether or not it proved the cache.
    assert "inputs.resume != true" in condition, f"{job_id} can run on a resume"
    # The proven-hit rebuild path is gone: an empty proven_hit can no longer
    # fall through to a build.
    assert "proven_hit" not in condition, f"{job_id} still rebuilds on an unproven resume"
    # A normal cut/recut still builds (the builder is not skipped unconditionally).
    assert "inputs.mode == 'cut'" in condition or "inputs.mode == 'recut'" in condition
    assert "continue-on-error" not in job


def test_final_manifest_accepts_skipped_builds_only_under_a_proven_resume() -> None:
    job = _release_workflow()["jobs"]["final-release-manifest"]
    needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
    assert _RESUME_ARTEFACTS_JOB in needs

    condition = " ".join(str(job["if"]).split())
    # The resumed branch: every skipped build is bound to a SUCCESSFUL resume
    # job that emitted proven_hit=true.
    assert ("(inputs.resume == true && needs.resume-artefacts.result == 'success' && needs.resume-artefacts.outputs.proven_hit == 'true' && needs.bundle.result == 'skipped' && needs.linux-deb.result == 'skipped' && needs.macos-installer.result == 'skipped')") in condition
    # The normal branch: every build must have succeeded, and the resume job is
    # skipped (it never runs on a plain cut/recut).
    assert ("(needs.resume-artefacts.result == 'skipped' && needs.bundle.result == 'success' && needs.linux-deb.result == 'success' && needs.macos-installer.result == 'success')") in condition
    # Both branches are alternatives of one disjunction, so a skipped build can
    # never satisfy the plain-cut branch.
    assert condition.count("needs.bundle.result == 'skipped'") == 1
    assert condition.count("needs.bundle.result == 'success'") == 1


def test_attest_artefacts_saves_the_immutable_set_once_per_version_and_commit() -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["attest-artefacts"]
    names = [str(step.get("name")) for step in job["steps"]]

    probe = _step(workflow, "attest-artefacts", "Probe for an existing immutable artefact cache entry")
    assert str(probe["uses"]).startswith("actions/cache/restore@")
    assert probe["with"]["key"] == _ARTEFACT_CACHE_KEY
    assert probe["with"]["lookup-only"] is True

    save = _step(workflow, "attest-artefacts", "Save the immutable artefact set under its single (version, commit) key")
    assert str(save["uses"]).startswith("actions/cache/save@")
    assert save["with"]["key"] == _ARTEFACT_CACHE_KEY
    # Cache keys are immutable: never attempt to re-save an existing key.
    assert "steps.cache-probe.outputs.cache-hit != 'true'" in str(save["if"])

    keep = _step(workflow, "attest-artefacts", "Keep the original cached bytes when the key already exists")
    assert "steps.cache-probe.outputs.cache-hit == 'true'" in str(keep["if"])
    assert "already cached" in keep["run"]

    # The cache is written from the attested set, never before attestation.
    assert names.index("Attest the file artefacts") < names.index("Probe for an existing immutable artefact cache entry")
    assert names.index("Attest the file artefacts") < names.index("Save the immutable artefact set under its single (version, commit) key")

    # The existing attest steps and permissions are untouched.
    assert job["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    attest_files = _step(workflow, "attest-artefacts", "Attest the file artefacts")
    assert attest_files["with"]["subject-path"] == "release-artefacts/*"
    assert "continue-on-error" not in attest_files


def test_attest_artefacts_cache_key_is_one_version_and_one_commit() -> None:
    # The key format itself: exactly two interpolations, the version and the
    # resolved cut commit - never a run id, a timestamp or a tag name.
    assert _ARTEFACT_CACHE_KEY.startswith("release-final-artefacts-")
    assert _ARTEFACT_CACHE_KEY.count("${{") == 2
    assert "${{ inputs.version }}" in _ARTEFACT_CACHE_KEY
    assert "${{ needs.release.outputs.target_sha }}" in _ARTEFACT_CACHE_KEY


@pytest.mark.parametrize(
    ("job_id", "step_name"),
    [
        pytest.param("final-release-manifest", "Stage the validated .deb into the release set", id="deb-checksum"),
        pytest.param(
            "final-release-manifest",
            "Build final signed manifest after every platform artifact",
            id="signed-manifest-and-sums",
        ),
        pytest.param(
            "verify-notarization-tickets",
            "Verify a notarization ticket is stapled to every DMG being published",
            id="ticket-stapled",
        ),
        pytest.param("publish-release", "Verify portable release artefacts", id="published-asset-inventory"),
        pytest.param(
            "publish-release",
            "Verify notarization tickets cover the exact bytes being published",
            id="ticket-covers-published-bytes",
        ),
        pytest.param(
            "publish-release",
            "Verify final manifest signature against the checked-in trust store",
            id="manifest-trust-store",
        ),
        pytest.param(
            "publish-release",
            "Verify the published release assets and manifest signature",
            id="published-assets",
        ),
        pytest.param("publish-release", "Assert the release and bundle tag exist", id="release-tag-post-condition"),
        pytest.param("attest-artefacts", "Assert the exact macOS DMG is present", id="attestation-dmg-inventory"),
        pytest.param("attest-artefacts", "Verify image attestations", id="image-attestations"),
    ],
)
def test_resume_never_gates_a_verification_step(job_id: str, step_name: str) -> None:
    """A resume skips work, never proof: no verification step may become conditional on it."""
    step = _step(_release_workflow(), job_id, step_name)
    condition = str(step.get("if", ""))
    assert "resume" not in condition
    assert "proven_hit" not in condition
    assert "cache" not in condition
    assert "continue-on-error" not in step


# ---------------------------------------------------------------------------
# FAR-2745 QA fixes: C2 (publish accept a proven-resume skip), M5 (a resume
# never mutates freeze state) and M6 (refuse a resume when the release is not
# resumable, and still dispatch the staple retry over a proven-resume skip).
# ---------------------------------------------------------------------------


def _run_publish_dependency_guard(tmp_path: Path, env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    guard = _step(_release_workflow(), "publish-release", "Validate publication dependencies")["run"]
    script_path = tmp_path / "guard.sh"
    script_path.write_text(guard, encoding="utf-8", newline="\n")
    base = {
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    base.update(env_overrides)
    return subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, **base},
    )


def test_publish_release_accepts_a_proven_resume_skip_of_the_build_jobs(tmp_path: Path) -> None:
    """FAR-2745 (C2): a proven resume skips linux-deb and macos-installer.

    Their `skipped` result must be accepted ONLY on a proven resume; skipped in
    any other state (a plain cut/recut, or a resume job that failed / did not
    prove the cache) still refuses publication. This fails against the old guard,
    which hard-required `success` for every dependency on every run.
    """
    accepted = _run_publish_dependency_guard(
        tmp_path,
        {
            "LINUX_DEB_RESULT": "skipped",
            "MACOS_RESULT": "skipped",
            "RESUME": "true",
            "RESUME_RESULT": "success",
            "PROVEN_HIT": "true",
        },
    )
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "All publication dependencies succeeded." in accepted.stdout

    refused_cases = {
        "non-resume-linux-deb-skip": {"LINUX_DEB_RESULT": "skipped"},
        "non-resume-macos-skip": {"MACOS_RESULT": "skipped"},
        "failed-resume": {
            "LINUX_DEB_RESULT": "skipped",
            "MACOS_RESULT": "skipped",
            "RESUME": "true",
            "RESUME_RESULT": "failure",
            "PROVEN_HIT": "true",
        },
        "unproven-resume": {
            "LINUX_DEB_RESULT": "skipped",
            "MACOS_RESULT": "skipped",
            "RESUME": "true",
            "RESUME_RESULT": "success",
            "PROVEN_HIT": "",
        },
    }
    for case, overrides in refused_cases.items():
        refused = _run_publish_dependency_guard(tmp_path, overrides)
        assert refused.returncode == 1, f"{case} did not refuse"
        assert "refusing to publish" in refused.stdout, case


def test_freeze_cleanup_never_runs_on_a_resume() -> None:
    """FAR-2745 (M5): a resume creates, moves and deletes nothing.

    In particular it never clears release-freeze, so a FAILED resume can never
    lift the freeze a normal cut owns. The normal cut/recut behaviour is
    unchanged: still gated on failure(). This fails against the old condition,
    which ran freeze-cleanup for a failed resume too.
    """
    condition = " ".join(str(_release_workflow()["jobs"]["freeze-cleanup"]["if"]).split())
    assert "inputs.resume != true" in condition
    assert "failure()" in condition


_REFUSE_RESUME_STEP = "Refuse a resume of a release that is not resumable"


def test_refuse_resume_step_is_wired_and_fails_closed() -> None:
    """FAR-2745 (M6): the resume-resumable gate checks both hazards, fail-closed."""
    step = _step(_release_workflow(), "release-prepare", _REFUSE_RESUME_STEP)
    condition = str(step.get("if", ""))
    assert "inputs.resume == true" in condition
    assert "inputs.mode == 'cut'" in condition
    assert "inputs.mode == 'recut'" in condition
    script = step["run"]
    # An existing release (draft or published) refuses the resume.
    assert "gh release view" in script
    assert "bundle-v${VERSION}" in script
    assert "[resume_release_exists]" in script
    # A queued/in-progress staple retry for this version refuses the resume,
    # filtered by the version-bearing run title.
    assert "gh run list" in script
    assert "macos-staple-retry.yml" in script
    assert "displayTitle" in script
    assert "[resume_staple_in_progress]" in script
    # FAR-2745 (M1): gh's --status is single-valued (last flag wins), so a
    # status filter can hide a queued run. The query must return every status
    # and filter in Python.
    executed = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "--status" not in executed
    # Fail closed: an unknown release/staple state refuses rather than proceeding.
    assert "[resume_release_query_failed]" in script
    assert "[resume_staple_query_failed]" in script
    assert "continue-on-error" not in step
    assert "|| true" not in script


def _resume_resumable_stub_bin(tmp_path: Path, *, release_exists: bool, runs_path: Path) -> Path:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    release_exit = 0 if release_exists else 1
    release_body = "release exists" if release_exists else "release not found"
    # FAR-2745 (M1): the `run list` stub reproduces gh's REAL single-valued
    # `--status` semantics (the last occurrence wins) and records its argv, so a
    # regression back to `--status queued --status in_progress` makes a queued
    # run invisible exactly as it does in production - and the test says so.
    stub = (
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >>"$FAKE_GH_CALLS"\n'
        'if [ "$1 $2" = "release view" ]; then\n'
        f'  printf "%s\\n" "{release_body}" >&2\n'
        f"  exit {release_exit}\n"
        "fi\n"
        'if [ "$1 $2" = "run list" ]; then\n'
        '  status=""\n'
        '  prev=""\n'
        '  for arg in "$@"; do\n'
        '    if [ "$prev" = "--status" ]; then status="$arg"; fi\n'
        '    prev="$arg"\n'
        "  done\n"
        '  FAKE_STATUS="$status" python3 - "$FAKE_RUNS_JSON" <<\'PY\'\n'
        "import json, os, sys\n"
        "runs = json.load(open(sys.argv[1], encoding='utf-8'))\n"
        "status = os.environ.get('FAKE_STATUS') or ''\n"
        "if status:\n"
        "    runs = [r for r in runs if r.get('status') == status]\n"
        "print(json.dumps(runs))\n"
        "PY\n"
        "  exit 0\n"
        "fi\n"
        'printf "unexpected gh call: %s\\n" "$*" >&2; exit 99\n'
    )
    _write_stub(bin_dir / "gh", stub)
    _write_stub(bin_dir / "python3", "#!/usr/bin/env bash\nexec " + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n')
    return bin_dir


def _run_refuse_resume_step(tmp_path: Path, *, release_exists: bool, runs_json: str) -> subprocess.CompletedProcess[str]:
    step = _step(_release_workflow(), "release-prepare", _REFUSE_RESUME_STEP)
    script_path = tmp_path / "refuse.sh"
    script_path.write_text(step["run"], encoding="utf-8", newline="\n")
    runs_path = tmp_path / "runs.json"
    runs_path.write_text(runs_json, encoding="utf-8", newline="\n")
    bin_dir = _resume_resumable_stub_bin(tmp_path, release_exists=release_exists, runs_path=runs_path)
    env = {
        **os.environ,
        "GH_TOKEN": "stub-token",
        "REPO": "farnalabs/farna-control",
        "VERSION": "1.2.3",
        "FAKE_RUNS_JSON": _posix_path(runs_path),
        "FAKE_GH_CALLS": _posix_path(tmp_path / "gh-calls.log"),
    }
    return _run_step_with_stubs(script_path, bin_dir, cwd=tmp_path, env=env)


def test_refuse_resume_step_proceeds_when_unpublished_and_no_staple_running(tmp_path: Path) -> None:
    # Only a COMPLETED staple run for this version exists -> no active race.
    runs = json.dumps([{"databaseId": 111, "status": "completed", "displayTitle": "Retry staple v1.2.3"}])
    completed = _run_refuse_resume_step(tmp_path, release_exists=False, runs_json=runs)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "may proceed" in completed.stdout


def test_refuse_resume_step_refuses_when_the_release_already_exists(tmp_path: Path) -> None:
    completed = _run_refuse_resume_step(tmp_path, release_exists=True, runs_json="[]")
    assert completed.returncode == 1
    assert "[resume_release_exists]" in completed.stdout


@pytest.mark.parametrize("status", ["queued", "in_progress", "requested", "waiting", "pending"])
def test_refuse_resume_step_refuses_when_a_staple_for_this_version_is_active(tmp_path: Path, status: str) -> None:
    """FAR-2745 (M1): a QUEUED run must be visible, not just an in-progress one.

    The stub reproduces gh's single-valued ``--status`` semantics, so a
    regression that filters on ``--status in_progress`` returns nothing for a
    queued run and this test fails.
    """
    runs = json.dumps([{"databaseId": 222, "status": status, "displayTitle": "Retry staple v1.2.3"}])
    completed = _run_refuse_resume_step(tmp_path, release_exists=False, runs_json=runs)
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "[resume_staple_in_progress]" in completed.stdout
    assert "222" in completed.stdout


def test_refuse_resume_step_never_filters_the_staple_query_by_one_status(tmp_path: Path) -> None:
    """FAR-2745 (M1): gh's ``--status`` is single-valued, so any filter hides a
    run in a different state. The step must list every status and let its own
    Python filter select the active ones."""
    runs = json.dumps([{"databaseId": 444, "status": "queued", "displayTitle": "Retry staple v1.2.3"}])
    completed = _run_refuse_resume_step(tmp_path, release_exists=False, runs_json=runs)
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "[resume_staple_in_progress]" in completed.stdout

    calls = (tmp_path / "gh-calls.log").read_text(encoding="utf-8")
    run_list_calls = [line for line in calls.splitlines() if line.startswith("run list")]
    assert run_list_calls, f"the step never queried the staple runs: {calls!r}"
    for call in run_list_calls:
        argv = call.split()
        status_flags = argv.count("--status")
        # Either no status filter (every status returned) or exactly one query
        # per status: more than one --status flag on a single invocation would
        # silently drop all but the last.
        assert status_flags <= 1, f"gh rejected/misread a multi-valued --status: {call}"


def test_refuse_resume_step_ignores_a_staple_for_another_version(tmp_path: Path) -> None:
    runs = json.dumps([{"databaseId": 333, "status": "in_progress", "displayTitle": "Retry staple v9.9.9"}])
    completed = _run_refuse_resume_step(tmp_path, release_exists=False, runs_json=runs)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_dispatch_staple_retry_accepts_a_proven_resume_skip_of_macos_installer() -> None:
    """FAR-2745 (M6): on a proven resume macos-installer is skipped, but the
    staple retry must still be dispatched over the restored DMGs."""
    job = _release_workflow()["jobs"]["dispatch-staple-retry"]
    needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
    assert _RESUME_ARTEFACTS_JOB in needs
    condition = " ".join(str(job["if"]).split())
    assert "needs.macos-installer.result == 'success'" in condition
    assert "inputs.resume == true" in condition
    assert "needs.resume-artefacts.result == 'success'" in condition
    assert "needs.resume-artefacts.outputs.proven_hit == 'true'" in condition


def test_staple_retry_has_a_version_bearing_run_name() -> None:
    """FAR-2745 (M6): the resume gate filters active staple retries by version,
    which requires the run name to carry the version."""
    text = (REPO_ROOT / ".github" / "workflows" / "macos-staple-retry.yml").read_text(encoding="utf-8")
    assert "run-name:" in text
    assert "${{ inputs.version }}" in text


# ---------------------------------------------------------------------------
# FAR-3049: recreate the ephemeral review instance after a GA promotion.
#
# `recreate-release-instance` dispatches a real Hetzner destroy/re-buy behind
# `confirm=BUY`, so it must never report success it cannot verify. Sibling
# dispatch jobs have a structural pin; these add the YAML contract AND an
# execution test for the embedded shell's failure path, where a review found an
# unknown pre-dispatch baseline was inferred as a successful dispatch (no
# ::error::, no email) even when every dispatch was rejected.
# ---------------------------------------------------------------------------

_RECREATE_JOB_ID = "recreate-release-instance"
_RECREATE_DISPATCH_STEP = "Dispatch the devtools recreate"
_RECREATE_ALERT_STEP = "Alert the operator when the recreate could not be dispatched"


def _recreate_job() -> dict[str, Any]:
    return _release_workflow()["jobs"][_RECREATE_JOB_ID]


def test_recreate_release_instance_is_promote_gated_and_never_continue_on_error() -> None:
    job = _recreate_job()

    assert job["needs"] == ["release", "promote-compose", "publish-pypi"]
    condition = " ".join(str(job["if"]).split())
    assert "!cancelled()" in condition
    assert "inputs.mode == 'promote'" in condition
    for need in ("release", "promote-compose", "publish-pypi"):
        assert f"needs.{need}.result == 'success'" in condition

    # `continue-on-error` would hide a failed dispatch (and is banned by
    # .semgrep/continue-on-error-in-ci.yaml); the alert step owns the failure.
    assert not job.get("continue-on-error")
    for step in job["steps"]:
        assert not step.get("continue-on-error")


def test_recreate_release_instance_dispatch_and_alert_contract() -> None:
    workflow = _release_workflow()
    dispatch = _step(workflow, _RECREATE_JOB_ID, _RECREATE_DISPATCH_STEP)
    script = dispatch["run"]

    # The dispatch argv is exactly the devtools release-instance.yml contract.
    assert "gh workflow run release-instance.yml" in script
    assert "--repo farnalabs/devtools" in script
    assert "-f action=recreate" in script
    assert "release_version=$VERSION" in script
    assert "instance_name=$INSTANCE_NAME" in script
    assert "INSTANCE_NAME=release-control" in script
    assert "-f confirm=BUY" in script
    # The dispatch input is mapped through `env`, never interpolated into `run`.
    assert dispatch["env"]["RELEASE_VERSION"] == "${{ inputs.version }}"

    # The alert step is the failure path: it must run for ANY non-dispatched
    # outcome, including when the dispatch step itself failed.
    alert = _step(workflow, _RECREATE_JOB_ID, _RECREATE_ALERT_STEP)
    alert_condition = " ".join(str(alert["if"]).split())
    assert alert_condition == "always() && steps.dispatch.outputs.dispatched != 'true'"
    assert "::error::" in alert["run"]
    # The embedded alert Python must compile so a broken edit fails the suite.
    compile(_python_heredoc(alert["run"], "PY"), str(RELEASE_WORKFLOW), "exec")


def _run_recreate_dispatch(
    tmp_path: Path,
    *,
    baseline_exit: int,
    baseline_ids: str,
    dispatch_exits: tuple[int, ...],
    later_ids: str,
    version: str = "0.4.5",
    token: str | None = "dummy-token",
) -> tuple[dict[str, str], str, str]:
    """Execute the dispatch step's embedded shell with a stub ``gh``.

    Returns ``(outputs, stdout, dispatch_calls)`` where ``outputs`` is the
    parsed ``$GITHUB_OUTPUT`` and ``dispatch_calls`` is the concatenated argv of
    every ``gh workflow run`` the script executed. ``baseline_exit`` controls
    the FIRST ``gh run list`` (the pre-dispatch baseline); ``later_ids`` is what
    every subsequent ``gh run list`` returns; ``dispatch_exits`` is the exit code
    per ``gh workflow run`` attempt (the last value repeats).
    """
    if os.name == "nt":
        pytest.skip("the stub-gh harness needs a POSIX shell")

    work = Path(tempfile.mkdtemp(dir=tmp_path))
    bin_dir = work / "bin"
    bin_dir.mkdir()
    state = work / "state"
    state.mkdir()
    (state / "baseline_exit").write_text(str(baseline_exit), encoding="utf-8")
    (state / "baseline").write_text(baseline_ids, encoding="utf-8")
    (state / "later").write_text(later_ids, encoding="utf-8")
    (state / "dispatch_exits").write_text("\n".join(str(code) for code in dispatch_exits) + "\n", encoding="utf-8")

    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        "#!/usr/bin/env bash\n"
        'sd="$(dirname "$0")/../state"\n'
        'case "$1 $2" in\n'
        '  "run list")\n'
        '    n=$(cat "$sd/count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$sd/count"\n'
        '    if [ "$n" -eq 1 ]; then\n'
        '      rc=$(cat "$sd/baseline_exit")\n'
        '      if [ "$rc" != "0" ]; then exit "$rc"; fi\n'
        '      cat "$sd/baseline"\n'
        "    else\n"
        '      cat "$sd/later"\n'
        "    fi\n"
        "    ;;\n"
        '  "workflow run")\n'
        '    printf "%s\\n" "$*" >> "$sd/dispatch_calls"\n'
        '    n=$(cat "$sd/dispatch_count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$sd/dispatch_count"\n'
        '    code=$(sed -n "${n}p" "$sd/dispatch_exits")\n'
        '    [ -n "$code" ] || code=$(tail -n 1 "$sd/dispatch_exits")\n'
        '    exit "$code"\n'
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
        newline="\n",
    )
    stub_gh.chmod(0o755)
    stub_sleep = bin_dir / "sleep"
    stub_sleep.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
    stub_sleep.chmod(0o755)

    script_path = work / "dispatch.sh"
    script_path.write_text(
        _step(_release_workflow(), _RECREATE_JOB_ID, _RECREATE_DISPATCH_STEP)["run"],
        encoding="utf-8",
        newline="\n",
    )
    output_path = work / "github_output"
    output_path.write_text("", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_STEP_SUMMARY": str(work / "summary"),
        "RELEASE_VERSION": version,
    }
    if token is None:
        env.pop("DEVTOOLS_DISPATCH_TOKEN", None)
    else:
        env["DEVTOOLS_DISPATCH_TOKEN"] = token

    completed = subprocess.run(  # noqa: S603 - fixed interpreter running repository-owned workflow text
        [_bash_executable(), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr

    outputs: dict[str, str] = {}
    for line in output_path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            outputs[key] = value
    calls = state / "dispatch_calls"
    return outputs, completed.stdout, calls.read_text(encoding="utf-8") if calls.exists() else ""


def test_recreate_release_instance_unknown_baseline_fails_closed(tmp_path: Path) -> None:
    # Review repro: the pre-dispatch `gh run list` fails, every `gh workflow
    # run` is rejected, and a later `gh run list` returns an OLD run id. The old
    # code accepted that as a successful dispatch - leaving the run green and
    # the review instance un-recreated, silently.
    outputs, stdout, calls = _run_recreate_dispatch(
        tmp_path,
        baseline_exit=1,
        baseline_ids="",
        dispatch_exits=(1, 1, 1),
        later_ids="999",
    )

    assert outputs["dispatched"] == "false", "an unverifiable dispatch must never be reported as success"
    assert not outputs["run_url"]
    assert "treating the dispatch as accepted" not in stdout
    # The dispatch step stays non-gating: the alert step, not this one, alerts.
    assert "::error::" not in stdout
    # With an unknown baseline a non-zero exit cannot be told apart from an
    # accepted-but-unconfirmed POST, so the step must dispatch EXACTLY once and
    # fail closed - a blind retry could queue a duplicate destroy/re-buy.
    attempts = [line for line in calls.splitlines() if line.strip()]
    assert len(attempts) == 1, f"unknown baseline must not retry the dispatch, got {attempts!r}"


def test_recreate_release_instance_unknown_baseline_single_dispatch_is_reported_without_url(tmp_path: Path) -> None:
    # Baseline unknown but the one dispatch is accepted: report success, but do
    # NOT resolve a run url from an unverified run list (an old id could be
    # mistaken for the new run).
    outputs, stdout, calls = _run_recreate_dispatch(
        tmp_path,
        baseline_exit=1,
        baseline_ids="",
        dispatch_exits=(0,),
        later_ids="999",
    )

    assert outputs["dispatched"] == "true"
    assert not outputs["run_url"]
    assert len([line for line in calls.splitlines() if line.strip()]) == 1
    assert "::error::" not in stdout


def test_recreate_release_instance_success_reports_the_new_run(tmp_path: Path) -> None:
    outputs, _, calls = _run_recreate_dispatch(
        tmp_path,
        baseline_exit=0,
        baseline_ids="100 101",
        dispatch_exits=(0,),
        later_ids="100 101 205",
    )

    assert outputs["dispatched"] == "true"
    assert outputs["run_url"] == "https://github.com/farnalabs/devtools/actions/runs/205"
    argv = calls.strip()
    for expected in ("action=recreate", "release_version=0.4.5", "instance_name=release-control", "confirm=BUY"):
        assert expected in argv


def test_recreate_release_instance_lost_response_with_known_baseline_is_accepted(tmp_path: Path) -> None:
    outputs, stdout, _ = _run_recreate_dispatch(
        tmp_path,
        baseline_exit=0,
        baseline_ids="100",
        dispatch_exits=(1,),
        later_ids="100 300",
    )

    assert outputs["dispatched"] == "true"
    assert outputs["run_url"].endswith("/300")
    assert "treating the dispatch as accepted" in stdout


def test_recreate_release_instance_bad_inputs_report_dispatched_false(tmp_path: Path) -> None:
    bad_version, _, _ = _run_recreate_dispatch(tmp_path, baseline_exit=0, baseline_ids="", dispatch_exits=(0,), later_ids="", version="1.2")
    assert bad_version == {"dispatched": "false", "reason": "bad_version"}

    missing_token, _, calls = _run_recreate_dispatch(tmp_path, baseline_exit=0, baseline_ids="", dispatch_exits=(0,), later_ids="", token=None)
    assert missing_token == {"dispatched": "false", "reason": "missing_token"}
    assert "workflow run" not in calls


# ---------------------------------------------------------------------------
# FAR-3105 / FAR-3108: the bundle workflow is a dispatch target for an
# already-promoted version. The promote-publishes-bundle wiring added by
# FAR-3105 (#4102) as a reusable-workflow call was reverted under FAR-3108
# after release-unified.yml failed to start (startup_failure, zero jobs); the
# restore makes the promote path DISPATCH bundle-release.yml as its own run
# instead, and
# scripts/publish_bundle_release.py stays as the recovery for an
# already-promoted version whose bundle is missing.
# ---------------------------------------------------------------------------
BUNDLE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "bundle-release.yml"
BUNDLE_PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "publish_bundle_release.py"


def _bundle_workflow() -> dict[str, Any]:
    return yaml.safe_load(BUNDLE_WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the `on:` block whether PyYAML kept the key as `on` or `True`."""
    return workflow["on"] if "on" in workflow else workflow[True]


def test_release_unified_publishes_the_bundle_on_promote() -> None:
    # FAR-3108: the promote path dispatches bundle-release.yml instead of
    # calling it as a reusable `workflow_call`. The promote-bundle reusable
    # wiring added by #4102 was reverted after release-unified.yml failed to
    # start (startup_failure, zero jobs). The restore keeps promote
    # dispatch-only: this job must be a plain job that dispatches the bundle
    # run and awaits it.
    workflow = _release_workflow()
    jobs = workflow["jobs"]

    assert "promote-bundle" in jobs
    job = jobs["promote-bundle"]
    assert "uses" not in job, "promote-bundle must dispatch bundle-release.yml as its own run; it must not call a reusable workflow"
    assert job["needs"] == ["release"]
    condition = " ".join(str(job["if"]).split())
    assert "inputs.mode == 'promote'" in condition
    assert "needs.release.result == 'success'" in condition
    assert "needs.release.outputs.promote_rc_tag != ''" in condition
    assert job["runs-on"] == "ubicloud-standard-2"
    assert job["timeout-minutes"] == 75

    # The release job must export the validated RC tag the promote step
    # resolved; without it the dispatch gate and rc_tag input are empty. The
    # step that writes it must declare `id: promote`, or the output resolves to
    # an empty value and the bundle publish is silently skipped on every promote.
    release_outputs = jobs["release"]["outputs"]
    assert release_outputs["promote_rc_tag"] == "${{ steps.promote.outputs.rc_tag }}"
    promote_steps = [step for step in jobs["release"]["steps"] if step.get("id") == "promote"]
    assert len(promote_steps) == 1, "the release output resolves steps.promote, so its step must declare `id: promote`"
    promote_script = str(promote_steps[0].get("run", ""))
    assert re.search(
        r'echo "rc_tag=\$LATEST_RC"\s*\n\s*echo "promote_sha=\$METADATA_SHA"\s*\n\s*\} >> "\$GITHUB_OUTPUT"',
        promote_script,
    )
    assert re.search(
        r'echo "rc_tag=\$RC_TAG"\s*\n\s*echo "promote_sha=\$GA_SHA"\s*\n\s*\} >> "\$GITHUB_OUTPUT"',
        promote_script,
    )

    # Dispatch only: read the repository, write actions (dispatch + read the
    # run). The dispatched run publishes with its own permissions and its own
    # secrets (including the `release` environment), so this job must never
    # carry the signing key.
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    assert "secrets" not in job

    steps = job["steps"]
    assert len(steps) == 1
    dispatch_step = steps[0]
    env = dispatch_step["env"]
    assert env["VERSION"] == "${{ inputs.version }}"
    assert env["RC_TAG"] == "${{ needs.release.outputs.promote_rc_tag }}"
    assert env["BUILD_REF"] == "${{ needs.release.outputs.promote_rc_tag }}"
    assert env["RUNNER_IMAGE_REF"] == "${{ needs.release.outputs.runner_image_ref }}"

    scripts = str(dispatch_step["run"])
    # It dispatches the bundle workflow with the SAME inputs the reusable call
    # used to pass, mapped through env (never interpolated inline).
    assert "gh workflow run bundle-release.yml" in scripts
    assert '-f "version=${VERSION}"' in scripts
    assert '-f "rc_tag=${RC_TAG}"' in scripts
    assert '-f "ref=${BUILD_REF}"' in scripts
    assert '-f "runner_image_ref=${RUNNER_IMAGE_REF}"' in scripts
    # A real release must never ship the all-zero runner placeholder.
    assert '-f "require_runner_image_pin=true"' in scripts
    assert '-f "publish_release=true"' in scripts
    assert "BUNDLE_MANIFEST_SIGNING_KEY" not in scripts

    # Every dispatched input must be declared by the target workflow's
    # workflow_dispatch contract, so a renamed input fails here rather than at
    # dispatch time (FAR-3108's class guard).
    dispatch_inputs = _triggers(_bundle_workflow())["workflow_dispatch"]["inputs"]
    dispatched_names = set(re.findall(r'-f\s+"?([A-Za-z0-9_]+)=', scripts))
    undeclared = dispatched_names - set(dispatch_inputs)
    assert not undeclared, f"promote-bundle dispatches inputs bundle-release.yml does not declare: {sorted(undeclared)}"
    for name in ("version", "rc_tag", "ref", "runner_image_ref", "require_runner_image_pin", "publish_release"):
        assert name in dispatched_names

    # It resolves the run it just created (a set-difference over `gh run list`,
    # never a clock comparison) and awaits its conclusion, bounded to an hour.
    # A failed baseline snapshot must fail the step, never fall back to an
    # empty baseline that would match an older run.
    assert "set -euo pipefail" in scripts
    assert "gh run list" in scripts
    assert "gh run view" in scripts
    assert 'if [ "$status" = "completed" ]; then' in scripts
    assert 'if [ "$conclusion" != "success" ]; then' in scripts
    assert "deadline=$(( $(date -u +%s) + 3600 ))" in scripts
    baseline = re.search(r'before_ids="\$\(gh run list[^)]*\)"', scripts)
    assert baseline is not None, "the pre-dispatch baseline snapshot must be present"
    assert "|| true" not in baseline.group(0), "a failed baseline snapshot must fail the step, never fall back to an empty baseline"

    # The direct-dispatch publish path stays available on bundle-release.yml
    # and the script stays as the recovery for an already-promoted version.
    assert BUNDLE_PUBLISH_SCRIPT.is_file(), "the post-promote bundle recovery script must exist"
    assert "bundle-release.yml" in BUNDLE_PUBLISH_SCRIPT.read_text(encoding="utf-8")


def test_release_unified_reusable_bundle_callers_are_cut_and_dry_run_only() -> None:
    """Keep promote dispatch-only after the reusable wiring was reverted.

    FAR-3108: the nested reusable-workflow promote wiring was added by #4102
    and release-unified.yml failed to start (startup_failure, zero jobs), so it
    was reverted. A blanket "no reusable call anywhere" guard cannot hold
    because the cut/recut (`bundle`) and rehearsal (`dry-run-bundle`) paths are
    legitimate pre-existing reusable calls. So pin the precise release-unified
    invariant instead: its reusable `bundle-release.yml` callers are exactly
    those two paths, they stay build-only, and both pass only declared inputs
    and required secrets. The promote path is NOT among them. Other workflows
    also call bundle-release.yml; the sibling test_workflow_call_inputs.py owns
    the repo-wide `with:` input contract.
    """
    workflow = _release_workflow()
    jobs = workflow["jobs"]

    bundle_reusable_callers = {name for name, job in jobs.items() if isinstance(job, dict) and str(job.get("uses", "")).endswith("bundle-release.yml")}
    assert bundle_reusable_callers == {"bundle", "dry-run-bundle"}

    bundle_call = _triggers(_bundle_workflow())["workflow_call"]
    declared_secrets = bundle_call["secrets"]
    required_secrets = {name for name, spec in declared_secrets.items() if isinstance(spec, dict) and spec.get("required") is True}

    for job_id in bundle_reusable_callers:
        job = jobs[job_id]
        overridden = dict(job.get("with") or {})
        publish = overridden.get("publish_release")
        assert publish is not True, f"{job_id} must stay build-only; publish_release belongs to the promote-bundle dispatch"
        secrets_block = job.get("secrets")
        assert isinstance(secrets_block, dict), f"{job_id} must pass bundle-release.yml secrets as an explicit mapping"
        supplied_secrets = dict(secrets_block)
        undeclared_secrets = set(supplied_secrets) - set(declared_secrets)
        assert not undeclared_secrets, f"{job_id} passes undeclared bundle-release.yml secrets: {sorted(undeclared_secrets)}"
        missing_secrets = required_secrets - set(supplied_secrets)
        assert not missing_secrets, f"{job_id} omits required bundle-release.yml secrets: {sorted(missing_secrets)}"


def test_bundle_release_is_dispatchable_and_verifies_an_existing_release() -> None:
    workflow = _bundle_workflow()
    triggers = _triggers(workflow)

    dispatch = triggers["workflow_dispatch"]["inputs"]
    for name in ("version", "rc_tag", "ref", "runner_image_ref", "require_runner_image_pin", "publish_release"):
        assert name in dispatch
    assert dispatch["publish_release"]["default"] is True
    assert dispatch["require_runner_image_pin"]["default"] is True

    call = triggers["workflow_call"]["inputs"]
    # The cut/recut caller must keep its contract: it builds, it never publishes.
    assert call["publish_release"]["default"] is False
    assert triggers["workflow_call"]["outputs"]["release_exists"]["value"] == "${{ jobs.existing-release.outputs.exists }}"

    jobs = workflow["jobs"]
    assert jobs["existing-release"]["if"] == "inputs.publish_release == true"
    # The job output resolves steps.detect.outputs.exists, so the detection step
    # MUST carry `id: detect`; without it every `steps.detect` reference is empty,
    # the build always runs and the idempotent verify path is unreachable.
    existing = jobs["existing-release"]
    assert existing["outputs"]["exists"] == "${{ steps.detect.outputs.exists }}"
    step_ids = [step.get("id") for step in existing["steps"]]
    assert "detect" in step_ids, "the existing-release output resolves steps.detect, so its step must declare `id: detect`"
    bundle_condition = " ".join(str(jobs["bundle"]["if"]).split())
    assert "needs.version-parity.result == 'success'" in bundle_condition
    assert "needs.existing-release.outputs.exists != 'true'" in bundle_condition

    # The existing-release path verifies, it never depends on (or runs) the build.
    verify = jobs["verify-published-release"]
    assert verify["if"] == "inputs.publish_release == true && needs.existing-release.outputs.exists == 'true'"
    assert verify["needs"] == ["existing-release"]
    verify_scripts = "\n".join(step.get("run", "") for step in verify["steps"])
    assert "RELEASE_MANIFEST.json.sig" in verify_scripts
    assert "verify_signature" in verify_scripts
    assert "gh attestation verify" in verify_scripts

    # Publication is gated on the fresh build and never runs on the existing case.
    publish = jobs["publish-release"]
    publish_condition = " ".join(str(publish["if"]).split())
    assert "inputs.publish_release == true" in publish_condition
    assert "needs.existing-release.outputs.exists != 'true'" in publish_condition
    assert "needs.bundle.result == 'success'" in publish_condition
    publish_scripts = "\n".join(step.get("run", "") for step in publish["steps"])
    assert "gh release create" in publish_scripts
    assert "RELEASE_MANIFEST.json.sig" in publish_scripts
    assert "--latest" in publish_scripts
    steps = {step.get("name", ""): step for step in publish["steps"]}
    attest = next(step for name, step in steps.items() if "attest-build-provenance" in str(step.get("uses", "")))
    assert attest["with"]["subject-path"] == "release-artefacts/farna-control-${{ inputs.version }}-linux-amd64.tar.gz"
    assert publish["permissions"]["attestations"] == "write"


def test_bundle_publish_script_verifies_the_signed_asset_set() -> None:
    """The recovery CLI verifies the SAME signed set the publishers ship (FAR-3268).

    The publishers now ship ``SHA256SUMS.minisig`` beside ``SHA256SUMS`` (and the
    ``minisign.pub`` it verifies under) and prove the published bytes with the
    shipped auditor script. The idempotent recovery must download and prove the
    same bytes, or it would certify a release it did not actually verify.
    """
    source = BUNDLE_PUBLISH_SCRIPT.read_text(encoding="utf-8")

    # The detached checksum signature is part of the downloaded manifest set.
    manifest_line = next(line for line in source.splitlines() if line.startswith("_MANIFEST_ASSETS"))
    assert "SHA256SUMS.minisig" in manifest_line
    # The public key travels with the signature it verifies under.
    assert '"minisign.pub"' in source
    # The shipped auditor script is what proves the published bytes.
    assert "verify_release_checksums.sh" in source


# ---------------------------------------------------------------------------
# FAR-3128: the apt repository refresh dispatch fails closed.
#
# apt-repo.yml has no scheduled backstop, so a silently failed dispatch leaves
# the apt index stale until a human notices. The dispatch job must therefore
# fail the run rather than warn and fall through to success.
# ---------------------------------------------------------------------------
def test_dispatch_apt_repo_fails_closed_when_the_refresh_cannot_be_issued() -> None:
    """A failed apt-repo dispatch must end the step with `exit 1`, not `exit 0`.

    The job is found by id and the dispatch step by its `gh workflow run`
    command, so a rename fails the test instead of passing vacuously.
    """
    workflow = yaml.safe_load(_release_workflow_text())
    job = workflow["jobs"]["dispatch-apt-repo"]
    dispatch = next(step for step in job["steps"] if "gh workflow run apt-repo.yml" in str(step.get("run", "")))
    script = str(dispatch["run"])
    assert "exit 1" in script
    assert "::error::" in script
    assert "${VERSION}" in script
    assert "::warning::Could not dispatch apt-repo.yml" not in script
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])


# ---------------------------------------------------------------------------
# FAR-3114: an automated channel publication validates in the same run.
#
# A push or release made with GITHUB_TOKEN creates no run for any other
# workflow. A workflow whose only publication trigger is `release` therefore
# cannot be dispatched to validate the publication it just performed, so every
# release-triggered workflow must also declare `workflow_dispatch`.
# ---------------------------------------------------------------------------
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _trigger_names(workflow: dict[str, Any]) -> set[str]:
    """Return the trigger names whether the `on:` value is a string, a list or a mapping."""
    raw = _triggers(workflow)
    if isinstance(raw, str):
        return {raw}
    return {str(name) for name in raw}


def test_every_release_triggered_workflow_also_declares_workflow_dispatch() -> None:
    """A `release`-triggered workflow must be dispatchable by its channel publisher.

    A publication made with `GITHUB_TOKEN` starts no workflow run, so a workflow
    that only listens for `release` can never be dispatched to validate the
    publication it performed. The scan covers every workflow file, asserts it
    found the real workflow set and at least one release trigger, so a wrong
    path fails here instead of passing silently.
    """
    paths = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert len(paths) > 10, f"expected more than 10 workflows under {WORKFLOWS_DIR}"
    release_triggered: list[str] = []
    for path in paths:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = _trigger_names(workflow)
        if "release" not in triggers:
            continue
        release_triggered.append(path.name)
        assert "workflow_dispatch" in triggers, f"{path.name} runs on release but declares no workflow_dispatch"
    assert release_triggered, f"no release-triggered workflow was found under {WORKFLOWS_DIR}"


# ---------------------------------------------------------------------------
# FAR-3268: the release-signing steps are INLINED in every workflow that checks
# out a historical ref, because such a job cannot resolve a LOCAL action from
# that tree - a tag cut before this support existed carries no
# .github/actions/sign-release-checksums at all, and resolving a second checkout
# of the job's own workflow commit dragged in repo-walking tests, tag heuristics,
# checkout ordering and Docker build-context questions. The action is kept ONLY
# for jobs whose checkout is the current commit (ci.yml, merge-validate.yml).
#
# The cost of inlining is duplication, so the duplication is pinned here: every
# copy of a marked block must be BYTE-IDENTICAL, the pinned minisign version and
# digest must appear exactly once in each install block with the expected values,
# the attest action must be pinned to one commit SHA repo-wide, the
# published-bytes verification must prove the signature BEFORE it trusts the
# checksum list, and only the two current-commit jobs may use the action.
# ---------------------------------------------------------------------------
_BLOCK_MARKERS = (
    "far-3268 minisign install",
    "far-3268 sign and verify",
    "far-3268 verify published bytes",
)
_PINNED_MINISIGN_VERSION = "2.0.1"
_PINNED_MINISIGN_SHA256 = "a6e6f0eb5affcd13b730fcd04acc0537c9260ef03eee0b510af2c35255c4273d"
_SIGNING_ACTION = "sign-release-checksums"
#: The only jobs allowed to use the local action: their checkout is the commit
#: under test, so the action is the version they are running.
_CURRENT_COMMIT_ACTION_CALLERS = frozenset({"ci.yml", "merge-validate.yml"})
_ACTION_FILE = REPO_ROOT / ".github" / "actions" / _SIGNING_ACTION / "action.yml"
_ATTEST_ACTION = "actions/attest-build-provenance"


def _job_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    return steps if isinstance(steps, list) else []


def _uses_of(step: dict[str, Any]) -> str:
    return str(step.get("uses", ""))


def _workflow_files() -> list[Path]:
    """Every workflow, by glob - a workflow added later is covered automatically."""
    return sorted(WORKFLOWS_DIR.glob("*.yml"))


def _run_scripts(path: Path) -> list[tuple[str, str]]:
    """Every ``run:`` script of a workflow (or composite action), with a location."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise AssertionError(f"{path} did not parse as a mapping")
    scripts: list[tuple[str, str]] = []
    jobs = document.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            for index, step in enumerate(_job_steps(job or {})):
                if isinstance(step.get("run"), str):
                    scripts.append((f"{job_id}:step{index}", step["run"]))
    runs = document.get("runs")
    if isinstance(runs, dict):
        for index, step in enumerate(runs.get("steps") or []):
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                scripts.append((f"action:step{index}", step["run"]))
    return scripts


def _marked_blocks(marker: str) -> list[tuple[str, str, str]]:
    """Every copy of one marked block as ``(file, location, dedented text)``."""
    opener = f"# >>> {marker}"
    closer = f"# <<< {marker}"
    copies: list[tuple[str, str, str]] = []
    for path in [*_workflow_files(), _ACTION_FILE]:
        if not path.is_file():
            continue
        for location, script in _run_scripts(path):
            if opener not in script:
                continue
            body = script[script.index(opener) :]
            assert closer in body, f"{path.name} {location}: the {marker!r} block has no closing marker"
            body = body[: body.index(closer) + len(closer)]
            copies.append((path.relative_to(REPO_ROOT).as_posix(), location, textwrap.dedent(body)))
    return copies


def test_every_inlined_signing_block_is_byte_identical_wherever_it_is_copied() -> None:
    """The single anti-drift pin: one text per marker, in every copy.

    A duplicated shell block is only safe while the copies cannot diverge, so a
    whitespace change, a reordered command or a dropped guard in ANY one copy
    must fail here rather than reach a release.
    """
    for marker in _BLOCK_MARKERS:
        copies = _marked_blocks(marker)
        assert copies, f"no copy of the {marker!r} block exists; the workflows lost it"
        texts = {text for _file, _where, text in copies}
        assert len(texts) == 1, f"the {marker!r} block drifted between {len(copies)} copies: " + ", ".join(f"{file} ({where})" for file, where, _text in copies)


def test_the_install_block_is_inlined_in_every_job_that_needs_minisign() -> None:
    """Non-vacuous placement: exactly the historical-checkout jobs, plus the action.

    The three release-unified publishing jobs, the staple retry, the manual bundle
    recovery and deploy's pre-deploy unit gate all check out something other than
    the running commit, so all four files must carry the block. A new site that
    forgets it, or a removed one, fails here.
    """
    expected = {
        (".github/workflows/release-unified.yml", "final-release-manifest"),
        (".github/workflows/release-unified.yml", "publish-release"),
        (".github/workflows/release-unified.yml", "promote-compose"),
        (".github/workflows/macos-staple-retry.yml", "publish-stapled"),
        (".github/workflows/bundle-release.yml", "publish-release"),
        (".github/workflows/verifier-release.yml", "release"),
        (".github/workflows/deploy.yml", "backend-unit"),
        (".github/actions/sign-release-checksums/action.yml", "action"),
    }
    found = {(file, where.split(":")[0]) for file, where, _text in _marked_blocks(_BLOCK_MARKERS[0])}
    assert found == expected, f"the minisign install block is not in the right jobs: missing={sorted(expected - found)}, unexpected={sorted(found - expected)}"


_SIGN_SITES = {
    (".github/workflows/release-unified.yml", "final-release-manifest"),
    (".github/workflows/release-unified.yml", "promote-compose"),
    (".github/workflows/bundle-release.yml", "publish-release"),
    (".github/workflows/macos-staple-retry.yml", "publish-stapled"),
    (".github/workflows/verifier-release.yml", "release"),
}
_VERIFY_SITES = {
    (".github/workflows/release-unified.yml", "publish-release"),
    (".github/workflows/release-unified.yml", "promote-compose"),
    (".github/workflows/bundle-release.yml", "publish-release"),
    (".github/workflows/macos-staple-retry.yml", "publish-stapled"),
}


def _block_sites(marker: str) -> set[tuple[str, str]]:
    return {(file, where.split(":")[0]) for file, where, _text in _marked_blocks(marker)}


def test_the_sign_and_verify_blocks_are_in_the_expected_jobs() -> None:
    """Placement, not just presence: each block appears in exactly its jobs.

    A new sign or verify site that is not wired - or a removed one - fails here,
    so the expected ``(file, job)`` set is the contract, not a file-level check.
    """
    sign = _block_sites(_BLOCK_MARKERS[1])
    verify = _block_sites(_BLOCK_MARKERS[2])
    assert sign == _SIGN_SITES, f"the sign block is not in the expected jobs: missing={sorted(_SIGN_SITES - sign)}, unexpected={sorted(sign - _SIGN_SITES)}"
    assert verify == _VERIFY_SITES, f"the verify block is not in the expected jobs: missing={sorted(_VERIFY_SITES - verify)}, unexpected={sorted(verify - _VERIFY_SITES)}"


def test_every_job_that_signs_or_verifies_also_installs_minisign() -> None:
    """A sign/verify block is unusable without the pinned binary in the same job."""
    install = _block_sites(_BLOCK_MARKERS[0])
    for file, job in _SIGN_SITES | _VERIFY_SITES:
        assert (file, job) in install, f"{file} ({job}) signs or verifies but has no inlined minisign install block"


def test_a_historical_ref_job_never_requires_the_signature_or_key_unconditionally() -> None:
    """A pre-FAR-3268 ref has no committed key and the sign block skips LOUDLY.

    When it skips, ``SHA256SUMS.minisig`` is never produced and ``release/minisign.pub``
    is absent from the checkout. So in every historical-ref publishing job:

    * the checksum signature and the key are never elements of a base
      ``ASSETS=``/``MANIFEST_ASSETS=`` literal (only appended with ``+=`` inside a
      guard), or the publish step would hard-fail on their absence; and
    * a copy of ``release/minisign.pub`` is guarded - by a shell ``if`` that names
      the file, or by a step-level ``hashFiles``/``if`` guard.

    Without this, resuming or promoting an RC cut before this branch merged failed
    AFTER the sign block skipped, instead of publishing unsigned as intended.

    ``verifier-release.yml`` is NOT a historical-ref publishing job: it fails
    before the build when the tag has no committed ``release/minisign.pub`` (see
    ``test_build_verifier_binary.py``), so its release job legitimately requires
    the signature and key unconditionally and is excluded here.
    """
    verifier_release_job = (".github/workflows/verifier-release.yml", "release")
    historical_sites = sorted(_SIGN_SITES - {verifier_release_job})
    assert historical_sites, "the historical-ref sign-site inventory must not be empty"
    for file, job in historical_sites:
        document = yaml.safe_load((REPO_ROOT / file).read_text(encoding="utf-8"))
        for index, step in enumerate(_job_steps(document["jobs"][job])):
            run = step.get("run")
            if not isinstance(run, str):
                continue
            location = f"{file} ({job} step{index})"
            # Case-insensitive array names: a lowercase `assets=(...)` literal
            # is just as unconditional as the uppercase ASSETS form.
            for array_name in ("ASSETS", "MANIFEST_ASSETS", "assets", "manifest_assets"):
                for match in re.finditer(rf"(?<![A-Za-z0-9_]){array_name}=\(", run):
                    start = match.end() - 1
                    end = run.index(")", start)
                    body = run[start:end]
                    assert "SHA256SUMS.minisig" not in body, f"{location}: {array_name} base literal must not carry the conditional checksum signature"
                    assert "minisign.pub" not in body, f"{location}: {array_name} base literal must not carry the conditional public key"
            step_if = str(step.get("if") or "")
            lines = run.splitlines()
            for copy in re.finditer(r"cp (?:--|-f) release/minisign\.pub", run):
                line_index = run[: copy.start()].count("\n")
                guarded = "minisign.pub" in step_if or _guarded_by_if(lines, line_index, ("SHA256SUMS.minisig", "release/minisign.pub"))
                assert guarded, f"{location}: copying release/minisign.pub must be gated on the file existing"


def _guarded_by_if(lines: list[str], index: int, needles: tuple[str, ...]) -> bool:
    """True when ``lines[index]`` sits inside an ``if``/``elif`` naming a needle."""
    depth = 0
    for line in reversed(lines[:index]):
        stripped = line.strip()
        if stripped == "fi" or stripped.startswith("fi ") or stripped.endswith(" fi"):
            depth += 1
        elif re.match(r"^(if|elif)\b", stripped):
            if depth == 0:
                return any(needle in stripped for needle in needles)
            depth -= 1
    return False


def test_the_install_block_pins_one_minisign_version_and_digest() -> None:
    """Both pins, exactly once per copy, with the hash actually verified."""
    for file, where, text in _marked_blocks(_BLOCK_MARKERS[0]):
        location = f"{file} ({where})"
        assert text.count("MINISIGN_VERSION=") == 1, f"{location}: MINISIGN_VERSION must be set exactly once"
        assert f"MINISIGN_VERSION={_PINNED_MINISIGN_VERSION}\n" in text, f"{location}: the minisign version must be pinned to {_PINNED_MINISIGN_VERSION}"
        assert text.count("MINISIGN_SHA256=") == 1, f"{location}: MINISIGN_SHA256 must be set exactly once"
        assert f"MINISIGN_SHA256={_PINNED_MINISIGN_SHA256}\n" in text, f"{location}: the minisign digest must be pinned to the verified release archive"
        # The digest is only a pin if it is checked against the downloaded bytes,
        # and the archive is only usable if it is the right OS and architecture.
        assert "sha256sum --check --strict -" in text, f"{location}: the pinned digest must be verified with sha256sum --check --strict"
        assert 'if [ "$(uname -s)" != "Linux" ]' in text, f"{location}: the install must fail loudly off Linux"
        assert 'case "$(uname -m)" in' in text, f"{location}: the install must select the architecture binary"


def test_the_sign_block_fails_closed_and_proves_the_signature_it_makes() -> None:
    """An empty secret is an error, the key file is private and short-lived, and
    the new signature is checked against the COMMITTED key before it can ship."""
    for file, where, text in _marked_blocks(_BLOCK_MARKERS[1]):
        location = f"{file} ({where})"
        # Fail closed: never publish an unsigned checksum list.
        assert 'if [ -z "${MINISIGN_SECRET_KEY:-}" ]' in text, f"{location}: the sign step must fail closed on an empty secret"
        assert "refusing to publish an unsigned SHA256SUMS" in text
        # The secret is written to a private temp file and removed on exit.
        assert 'keyfile="$(mktemp)"' in text, f"{location}: the secret must be written to a mktemp file"
        assert "chmod 600" in text, f"{location}: the secret file must be mode 600"
        assert "trap 'rm -f \"$keyfile\"' EXIT" in text, f"{location}: the secret file must be removed on exit, failure included"
        # Sign, then verify the signature that was just made.
        sign = text.index("minisign -S ")
        verify = text.index("minisign -V ")
        assert sign < verify, f"{location}: the sign step must verify the signature it just made"
        # ...under the key committed in the repo, not the secret's own key.
        assert 'public_key="${GITHUB_WORKSPACE}/release/minisign.pub"' in text, f"{location}: verify against the committed public key"
        # A ref with no committed key is skipped LOUDLY, never silently passed.
        assert "::warning::" in text, f"{location}: the skipped-unsigned case must be a loud warning"
        # A relative SIGN_CHECKSUMS must resolve against the workspace root, not
        # whatever directory the caller happened to be in - so the block cd's first.
        assert 'cd "$GITHUB_WORKSPACE"' in text, f"{location}: the sign step must cd to the workspace root so a relative SIGN_CHECKSUMS is caller-independent"
        assert text.index('cd "$GITHUB_WORKSPACE"') < text.index("minisign -S "), f"{location}: the cd must precede signing"


def test_the_published_bytes_block_proves_the_signature_before_it_trusts_the_checksums() -> None:
    """Trust order: ``minisign -V`` FIRST, only then ``sha256sum --check``.

    The checksum list is attacker-writable until the detached signature proves it,
    so checking the files against an unproven list consumes exactly the bytes an
    attacker would rewrite. This is the order the shipped auditor script uses, so
    a CI verdict and an offline auditor's verdict cannot disagree.
    """
    for file, where, text in _marked_blocks(_BLOCK_MARKERS[2]):
        location = f"{file} ({where})"
        verify = text.index("minisign -V ")
        checksums = text.index("sha256sum --check")
        assert verify < checksums, f"{location}: the signature over SHA256SUMS must be verified BEFORE sha256sum trusts the list"
        # The published key must also match the committed one when the checkout
        # carries it, or a swapped key would verify under itself.
        assert 'cmp -s "${GITHUB_WORKSPACE}/release/minisign.pub" minisign.pub' in text, f"{location}: the published key must be compared with the committed key"
        # An unsigned (pre-FAR-3268) release is skipped LOUDLY, never passed.
        assert "::warning::" in text, f"{location}: the unsigned-release case must be a loud warning"
        assert "exit 0" in text, f"{location}: the unsigned-release case must exit cleanly, with the warning above"


_VERIFY_MARKER = f"# >>> {_BLOCK_MARKERS[2]}"


def _verify_caller_regions() -> list[tuple[str, str]]:
    """Every verify site's caller text: the script BEFORE the block opener."""
    regions: list[tuple[str, str]] = []
    for file, job in sorted(_VERIFY_SITES):
        document = yaml.safe_load((REPO_ROOT / file).read_text(encoding="utf-8"))
        for index, step in enumerate(_job_steps(document["jobs"][job])):
            run = step.get("run")
            if not isinstance(run, str) or _VERIFY_MARKER not in run:
                continue
            regions.append((f"{file} ({job} step{index})", run[: run.index(_VERIFY_MARKER)]))
    return regions


def test_every_verify_site_derives_signedness_from_the_committed_key_not_the_inventory() -> None:
    """The release asset list is the UNTRUSTED object being verified, never the definition.

    A signed release whose signature and key were deleted from the release has the
    pair absent from the inventory too, so deriving expected signedness from the
    inventory misclassifies it as "pre-FAR-3268 unsigned" and SKIPS - failing open.
    The caller must derive it from the checked-out ref's committed key (the sign
    block's own predicate) immediately before the marker, keep the inventory only
    as a cross-check, and never pass a literal.
    """
    regions = _verify_caller_regions()
    assert {location.split(" (")[0] for location, _ in regions} == {file for file, _ in _VERIFY_SITES}, "every verify site must carry a caller derivation"
    for location, caller in regions:
        assert '[ -f "${GITHUB_WORKSPACE}/release/minisign.pub" ]' in caller, f"{location}: expected signedness must come from the committed release/minisign.pub, not the release inventory"
        assert "gh release view" in caller, f"{location}: the release asset inventory must still be read as a cross-check"
        assert "--json assets" in caller, f"{location}: the inventory must be read from the release asset list (--json assets)"
        assert not re.search(r"RELEASE_SIGNED=(?:true|false)\b", caller), f"{location}: RELEASE_SIGNED must be derived, never a literal"
        assert not re.search(r"RELEASE_INVENTORY_SIGNED=(?:true|false)\b", caller), f"{location}: RELEASE_INVENTORY_SIGNED must be derived, never a literal"


def test_the_published_bytes_block_cross_checks_the_release_inventory() -> None:
    """The inventory is a cross-check, never the definition: disagreement FAILS.

    Signedness is defined by the committed key, but a release whose inventory
    disagrees with it - a signature pair deleted from, or added to, the release -
    is itself broken and must fail, not be followed or silently skipped.
    """
    for file, where, text in _marked_blocks(_BLOCK_MARKERS[2]):
        location = f"{file} ({where})"
        assert "${RELEASE_INVENTORY_SIGNED:?" in text, f"{location}: the block must require the inventory cross-check value"
        assert 'if [ -f "${GITHUB_WORKSPACE}/release/minisign.pub" ]; then release_signed=true; else release_signed=false; fi' in text, f"{location}: the block must derive expected signedness from the committed key"
        guard = text.index('if [ "$inventory_signed" != "$release_signed" ]')
        tail = text[guard : text.index('cd "$verify_dir"')]
        assert "exit 1" in tail, f"{location}: an inventory that disagrees with the committed-key expectation must FAIL (not skip)"


def test_every_attestation_use_is_pinned_to_one_commit_sha() -> None:
    """The attestation steps stay inline (their subject-path differs per site), so
    the ACTION VERSION is pinned here instead: one full commit SHA repo-wide."""
    refs: dict[str, set[str]] = {}
    for path in [*_workflow_files(), _ACTION_FILE]:
        if not path.is_file():
            continue
        for ref in re.findall(rf"{re.escape(_ATTEST_ACTION)}@(\S+)", path.read_text(encoding="utf-8")):
            refs.setdefault(ref, set()).add(path.name)
    assert refs, f"no {_ATTEST_ACTION} use was found; this pin would be vacuous"
    assert len(refs) == 1, f"{_ATTEST_ACTION} is pinned to more than one ref: " + json.dumps({ref: sorted(files) for ref, files in refs.items()}, sort_keys=True)
    (ref,) = refs
    assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{_ATTEST_ACTION} must be pinned to a full commit SHA, not {ref!r}"


def test_only_current_commit_jobs_use_the_local_signing_action() -> None:
    """A historical-ref job must not resolve the signing action from its own tree.

    The action is a LOCAL action, so it resolves from the checked-out tree - which
    for a resumed RC, a re-promoted GA, a repaired tag or a manual RC deploy may
    predate it, or lack it entirely. Only ci.yml and merge-validate.yml (whose
    checkout IS the commit under test) may use it; every other job inlines the
    marked blocks, and no workflow may resurrect the `.actions-src` checkout the
    inlining replaced.
    """
    local_uses: list[tuple[str, str, str]] = []
    for path in _workflow_files():
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {}).items():
            for step in _job_steps(job or {}):
                target = _uses_of(step)
                if target.startswith("./"):
                    local_uses.append((path.name, job_id, target))

    signing_callers = {name for name, _job, target in local_uses if target == f"./.github/actions/{_SIGNING_ACTION}"}
    assert signing_callers == _CURRENT_COMMIT_ACTION_CALLERS, f"the local signing action must be used only by {sorted(_CURRENT_COMMIT_ACTION_CALLERS)}, found {sorted(signing_callers)}"

    signing_sites = {(name, job) for name, job, target in local_uses if target == f"./.github/actions/{_SIGNING_ACTION}"}
    expected_sites = {
        ("ci.yml", "backend-affected-tests"),
        ("ci.yml", "transport-policy"),
        ("merge-validate.yml", "backend-unit"),
    }
    assert signing_sites == expected_sites, f"the minisign install is missing from a job that runs test_verify_release_checksums.py: expected={sorted(expected_sites)}, found={sorted(signing_sites)}"

    for path in [*_workflow_files(), _ACTION_FILE, REPO_ROOT / ".gitignore", REPO_ROOT / ".dockerignore"]:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert ".actions-src" not in text, f"{path.name} still references the .actions-src checkout, which no longer exists"
        assert "${{ job.workflow_sha }}" not in text, f"{path.name} still checks out its own workflow commit; the inlined blocks replaced that"


# ---------------------------------------------------------------------------
# FAR-3262: the verifier binaries are published as their OWN verifier release,
# keyed by the verifier's TOOL_VERSION, with byte-identical inlined signing
# blocks. The product release workflows are deliberately untouched.
# ---------------------------------------------------------------------------

VERIFIER_RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-release.yml"
VERIFIER_BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_verifier_binary.py"


def test_the_verifier_release_inlines_its_own_copies_of_the_signing_blocks() -> None:
    """FAR-3262: verifier-release.yml carries the marked blocks, byte-identical."""
    install = _block_sites(_BLOCK_MARKERS[0])
    sign = _block_sites(_BLOCK_MARKERS[1])
    assert (".github/workflows/verifier-release.yml", "release") in install
    assert (".github/workflows/verifier-release.yml", "release") in sign
    for marker in (_BLOCK_MARKERS[0], _BLOCK_MARKERS[1]):
        copies = _marked_blocks(marker)
        own = [text for file, _where, text in copies if file == ".github/workflows/verifier-release.yml"]
        assert len(own) == 1, f"expected one {marker!r} copy in verifier-release.yml, found {len(own)}"
        for file, where, text in copies:
            assert text == own[0], f"the {marker!r} copy in {file} ({where}) drifted from the verifier-release copy"


def test_the_verifier_release_workflow_is_keyed_by_tool_version_and_fails_on_mismatch() -> None:
    """FAR-3262: the tag verifier-v<TOOL_VERSION> cannot disagree with the verifier it ships."""
    workflow = yaml.safe_load(VERIFIER_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    # Dispatch-only from the default branch with a required version input: no
    # push (tag) trigger, so the workflow definition that runs is main's
    # reviewed copy rather than whatever file sits at a tag commit.
    assert "push" not in triggers
    assert "workflow_dispatch" in triggers
    assert triggers["workflow_dispatch"]["inputs"]["version"]["required"] is True

    version_job = workflow["jobs"]["verify-version"]
    request = next(step for step in version_job["steps"] if step.get("id") == "request")
    assert request["env"]["REQUESTED_VERSION"] == "${{ inputs.version }}"
    assert "refs/heads/main" in request["run"]
    check = next(step for step in version_job["steps"] if step.get("id") == "check")
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in check["run"]
    assert "scripts/build_verifier_binary.py --print-release-assets" in check["run"]

    build = workflow["jobs"]["build"]
    assert build["uses"] == "./.github/workflows/verifier-binaries.yml"
    assert build["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    # The approval gate and the signing jobs use separate environments
    # (FAR-3432): approve pauses once on verifier-release-approval, while the
    # signing jobs read verifier-release (main-only, no required reviewers) to
    # avoid extra approval prompts. A reusable-workflow caller job cannot declare
    # `environment` (GitHub rejects it on a `uses` job), so this call passes the
    # secret names and verifier-binaries.yml's build job declares verifier-release.
    assert "environment" not in build
    assert "environment" not in build["with"]
    assert build["with"]["require_signing"] is True
    assert workflow["jobs"]["approve"]["environment"] == "verifier-release-approval"
    assert workflow["jobs"]["release"]["environment"] == "verifier-release"
    assert workflow["jobs"]["release"]["env"]["TAG"] == "verifier-v${{ needs.verify-version.outputs.version }}"

    # The build helper enforces the equality and FAILS on a mismatch.
    printed = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(VERIFIER_BUILD_SCRIPT), "--print-version"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert printed.returncode == 0, printed.stderr
    version = printed.stdout.strip()
    matched = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(VERIFIER_BUILD_SCRIPT), "--check-release-version", f"verifier-v{version}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert matched.returncode == 0, matched.stderr
    wrong = "0.0.0" if version != "0.0.0" else "9.9.9"
    mismatch = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(VERIFIER_BUILD_SCRIPT), "--check-release-version", f"verifier-v{wrong}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert mismatch.returncode != 0
    assert "does not match TOOL_VERSION" in mismatch.stderr


def test_the_verifier_pypi_job_runs_the_state_helper_from_the_workflow_commit() -> None:
    """FAR-3548: the publication-state helper is release tooling, so it comes from the workflow commit.

    The wheel is still built and its metadata asserted on the verified release
    SHA; only the publication-state check reads the helper from a second
    checkout of github.workflow_sha, because a tag's checked-out scripts cannot
    contain a post-tag fix.
    """
    workflow = yaml.safe_load(VERIFIER_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["publish-pypi"]
    steps = job["steps"]

    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 2, f"expected the release checkout and the workflow-tools checkout, found {len(checkouts)}"
    release_checkout, tools_checkout = checkouts
    assert release_checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert release_checkout["with"]["persist-credentials"] is False
    assert "path" not in release_checkout["with"]
    assert tools_checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert tools_checkout["with"]["path"] == ".workflow-tools"
    assert tools_checkout["with"]["persist-credentials"] is False

    names = [step.get("name") for step in steps]
    build_index = names.index("Build the farna-verifier distributions")
    metadata_index = names.index("Assert the built wheel name and version match this release")
    state_index = names.index("Check whether this version is already published on PyPI")
    tools_index = steps.index(tools_checkout)
    # The workflow-commit checkout feeds only the state step: the wheel build
    # and its metadata assertions ran earlier, on the verified release SHA.
    assert build_index < tools_index < state_index
    assert metadata_index < tools_index

    build = steps[build_index]
    assert build["working-directory"] == "packaging/farna-verifier"
    metadata = steps[metadata_index]
    assert metadata["working-directory"] == "packaging/farna-verifier"

    state_script = steps[state_index]["run"]
    assert "../../.workflow-tools/scripts/pypi_publication_state.py" in state_script
    assert "../../scripts/pypi_publication_state.py" not in state_script
    # Post-publish verification still reads the helper shipped at the verified
    # release commit.
    verify = next(step for step in steps if step.get("name") == "Verify the PyPI publication against this build")
    assert "../../scripts/pypi_publication_state.py" in verify["run"]


# ---------------------------------------------------------------------------
# FAR-3432: release signing secrets are scoped to protected GitHub Environments.
# ---------------------------------------------------------------------------
_RELEASE_SIGNING_SECRETS = frozenset(
    {
        "MINISIGN_SECRET_KEY",
        "PYPI_TOKEN",
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
        "MACOS_DEVELOPER_ID_CERTIFICATE_P12",
        "MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD",
        "MACOS_NOTARY_API_KEY_P8",
        "MACOS_NOTARY_KEY_ID",
        "MACOS_NOTARY_ISSUER_ID",
    }
)
_RELEASE_ENV_WORKFLOWS = (
    "release-unified.yml",
    "macos-staple-retry.yml",
    "bundle-release.yml",
    "windows-installer.yml",
    "macos-installer.yml",
    "signing-canary.yml",
    "verifier-release.yml",
    "verifier-binaries.yml",
)
_VERIFIER_BUILD_ENVIRONMENT = "${{ inputs.require_signing && 'verifier-release' || 'verifier-ci' }}"
_EXPECTED_RELEASE_ENVIRONMENTS = {
    ("release-unified.yml", "preflight"): "release-automation",
    ("release-unified.yml", "final-release-manifest"): "release",
    ("release-unified.yml", "promote-compose"): "release",
    ("release-unified.yml", "publish-pypi"): "pypi",
    ("macos-staple-retry.yml", "staple"): "release-automation",
    ("macos-staple-retry.yml", "publish-stapled"): "release-automation",
    ("bundle-release.yml", "publish-release"): "release",
    ("windows-installer.yml", "build"): "release",
    ("windows-installer.yml", "sign"): "release",
    ("macos-installer.yml", "build"): "release",
    ("signing-canary.yml", "sign-and-verify"): "release-automation",
    ("verifier-release.yml", "release"): "verifier-release",
    ("verifier-release.yml", "publish-pypi"): "pypi",
    ("verifier-binaries.yml", "build-and-smoke"): _VERIFIER_BUILD_ENVIRONMENT,
}
_VERIFIER_CALLER_JOB = ("verifier-release.yml", "build")
_VERIFIER_CALL_SECRETS = frozenset(
    {
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
        "MACOS_DEVELOPER_ID_CERTIFICATE_P12",
        "MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD",
        "MACOS_NOTARY_API_KEY_P8",
        "MACOS_NOTARY_KEY_ID",
        "MACOS_NOTARY_ISSUER_ID",
    }
)


def _release_environment_workflow_documents() -> dict[str, dict[str, Any]]:
    return {name: yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8")) for name in _RELEASE_ENV_WORKFLOWS}


def _jobs_referencing_signing_secrets(documents: dict[str, dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    referencing: dict[tuple[str, str], dict[str, Any]] = {}
    for name, workflow in documents.items():
        for job_id, job in workflow["jobs"].items():
            serialised = json.dumps(job)
            if any(f"secrets.{secret}" in serialised for secret in _RELEASE_SIGNING_SECRETS):
                referencing[(name, job_id)] = job
    return referencing


def _declared_environment(job: dict[str, Any]) -> Any:
    environment = job.get("environment")
    if isinstance(environment, dict):
        return environment.get("name")
    return environment


def test_every_job_reading_a_release_signing_secret_declares_its_environment() -> None:
    """FAR-3432: no job reads a release signing secret without its environment."""
    referencing = _jobs_referencing_signing_secrets(_release_environment_workflow_documents())
    readable = {key: job for key, job in referencing.items() if key != _VERIFIER_CALLER_JOB}
    declared = {key: _declared_environment(job) for key, job in readable.items()}
    wrong = {key: value for key, value in declared.items() if _EXPECTED_RELEASE_ENVIRONMENTS.get(key) != value}
    missing = sorted(set(_EXPECTED_RELEASE_ENVIRONMENTS) - set(declared))
    unexpected = sorted(set(declared) - set(_EXPECTED_RELEASE_ENVIRONMENTS))
    assert declared == _EXPECTED_RELEASE_ENVIRONMENTS, f"every job reading a release signing secret must declare its environment: missing={missing}, unexpected={unexpected}, wrong={wrong}"


def test_signing_reusable_workflow_callers_pass_secret_names_and_the_callee_declares_the_environment() -> None:
    """A reusable-workflow caller job cannot declare `environment` (GitHub rejects it)."""
    documents = _release_environment_workflow_documents()
    release_jobs = documents["release-unified.yml"]["jobs"]
    for job_id, callee in (("windows-installer", "windows-installer.yml"), ("macos-installer", "macos-installer.yml")):
        caller = release_jobs[job_id]
        assert caller["uses"] == f"./.github/workflows/{callee}"
        assert caller["secrets"] == "inherit"
        assert "environment" not in caller
    referencing = _jobs_referencing_signing_secrets(documents)
    assert _VERIFIER_CALLER_JOB in referencing
    verifier_caller = referencing[_VERIFIER_CALLER_JOB]
    assert verifier_caller["uses"] == "./.github/workflows/verifier-binaries.yml"
    assert "environment" not in verifier_caller
    assert set(verifier_caller["secrets"]) == _VERIFIER_CALL_SECRETS
    callee = documents["verifier-binaries.yml"]["jobs"]["build-and-smoke"]
    assert _declared_environment(callee) == _VERIFIER_BUILD_ENVIRONMENT


def test_publish_jobs_keep_the_pypi_environment() -> None:
    documents = _release_environment_workflow_documents()
    for name in ("release-unified.yml", "verifier-release.yml"):
        assert documents[name]["jobs"]["publish-pypi"]["environment"] == "pypi"


def test_unattended_jobs_use_the_reviewer_free_automation_environment_and_verifier_approves_once() -> None:
    """Scheduled/read-only jobs must not wait on required reviewers; verifier's gate is separate from its signing env."""
    documents = _release_environment_workflow_documents()
    assert documents["signing-canary.yml"]["jobs"]["sign-and-verify"]["environment"] == "release-automation"
    assert documents["macos-staple-retry.yml"]["jobs"]["staple"]["environment"] == "release-automation"
    assert documents["macos-staple-retry.yml"]["jobs"]["publish-stapled"]["environment"] == "release-automation"
    assert documents["release-unified.yml"]["jobs"]["preflight"]["environment"] == "release-automation"
    verifier_jobs = documents["verifier-release.yml"]["jobs"]
    assert verifier_jobs["approve"]["environment"] == "verifier-release-approval"
    assert verifier_jobs["release"]["environment"] == "verifier-release"
    assert "secrets." not in json.dumps(verifier_jobs["approve"])


def test_release_process_doc_documents_the_environment_scope_and_azure_subjects() -> None:
    doc = (REPO_ROOT / "docs" / "release-process.md").read_text(encoding="utf-8")
    assert "https://token.actions.githubusercontent.com" in doc
    assert "api://AzureADTokenExchange" in doc
    assert "repo:farnalabs@295734645/farna-control@1355129421:environment:release" in doc
    assert "repo:farnalabs@295734645/farna-control@1355129421:environment:release-automation" in doc
    assert "repo:farnalabs@295734645/farna-control@1355129421:environment:verifier-release" in doc
    assert "`pypi`" in doc
    assert "`release`" in doc
    assert "`release-automation`" in doc
    assert "`verifier-release`" in doc
    assert "`verifier-release-approval`" in doc
    assert "`verifier-ci`" in doc
    assert "BEFORE any secret is moved into it" in doc
    assert "NO required reviewers on `release-automation` and `verifier-release`" in doc
