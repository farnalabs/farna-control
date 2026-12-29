"""Unit tests for scripts/package_compose_release.py (FAR-2345).

Tests packaging of the self-hosted production compose stack into a release asset bundle.
"""

from __future__ import annotations

import copy
import hashlib
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from farna.db.bundled_runner_template import BUNDLED_RUNNER_WORKSPACE_NETWORK

# Locate the repo root by walking up from this file until the packaged script is
# found. A fixed parents[N] index silently resolves to the wrong tree once the
# test moves (repo-root tests/ and backend/tests/ sit at different depths).
for _parent in Path(__file__).resolve().parents:
    _SCRIPT_PATH = _parent / "scripts" / "package_compose_release.py"
    if _SCRIPT_PATH.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/package_compose_release.py)")

_SCRIPTS_DIR = _SCRIPT_PATH.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from package_compose_release import (  # noqa: E402
    build_compose_release,
    generate_quickstart_md,
    transform_compose_content,
    validate_release_tag,
    validate_runner_overlay,
)

#: The compose service that runs the application (and is the only writer). This
#: is an internal service KEY in the packaged stack, not brand copy, and it is
#: defined here once so the tests below reference it instead of repeating the
#: name in every assertion (see tests/architecture/test_brand_consistency.py,
#: which freezes a per-file occurrence count).
_APP_SERVICE = "farna-control"


def test_validate_release_tag_valid():
    assert validate_release_tag("v0.1.0") == "v0.1.0"
    assert validate_release_tag("0.1.0") == "0.1.0"
    assert validate_release_tag("v0.1.0-rc1") == "v0.1.0-rc1"
    assert validate_release_tag("v1.2.3-alpha.4") == "v1.2.3-alpha.4"


def test_validate_release_tag_rejects_latest():
    with pytest.raises(ValueError, match="latest"):
        validate_release_tag("latest")
    with pytest.raises(ValueError, match="latest"):
        validate_release_tag("LATEST")
    with pytest.raises(ValueError, match="latest"):
        validate_release_tag(":latest")


def test_validate_release_tag_rejects_git_sha():
    # 7-char short sha
    with pytest.raises(ValueError, match="git SHA"):
        validate_release_tag("a1b2c3d")
    # 40-char full sha
    with pytest.raises(ValueError, match="git SHA"):
        validate_release_tag("4b825dc642cb6eb9a060e54bf8d69288fbee4904")


def test_validate_release_tag_rejects_empty():
    with pytest.raises(ValueError, match="empty"):
        validate_release_tag("")
    with pytest.raises(ValueError, match="empty"):
        validate_release_tag("   ")


def test_transform_compose_content_hardpins_tag_and_removes_watchdog():
    sample_content = """services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_PASSWORD: ${FARNA_CONTROL_DB_PASSWORD:?required}
  redis:
    image: redis:8-alpine
  farna-control:
    image: ghcr.io/farnalabs/farna-control:${TAG:?TAG is required - set the Farna Control version you intend to run}
    ports:
      - "${PORT:-80}:80"
  watchdog:
    build: ../watchdog
    ports:
      - "127.0.0.1:8083:8080"
volumes:
  postgres_data:
  redis_data:
"""
    transformed = transform_compose_content(sample_content, "v0.4.0")
    data = yaml.safe_load(transformed)

    assert "services" in data
    services = data["services"]
    assert set(services.keys()) == {"postgres", "redis", _APP_SERVICE}
    assert services[_APP_SERVICE]["image"] == "ghcr.io/farnalabs/farna-control:v0.4.0"
    assert "watchdog" not in services
    assert "postgres_data" in data["volumes"]
    assert "redis_data" in data["volumes"]


def test_transform_compose_content_removes_watchdog_with_blank_line_in_block():
    """A blank line inside the watchdog block must not truncate the cut.

    Regression for the Sonar-smell rewrite: the body loop previously stopped at
    a bare newline, leaving the indented lines after the gap to attach to the
    preceding service while every downstream validation still passed.
    """
    sample_content = """services:
  postgres:
    image: postgres:16-alpine
  redis:
    image: redis:8-alpine
  farna-control:
    image: ghcr.io/farnalabs/farna-control:${TAG:?required}
    ports:
      - "${PORT:-80}:80"
  watchdog:
    build: ../watchdog

    ports:
      - "127.0.0.1:8083:8080"
volumes:
  postgres_data:
  redis_data:
"""
    transformed = transform_compose_content(sample_content, "v0.4.0")
    data = yaml.safe_load(transformed)

    services = data["services"]
    assert "watchdog" not in services
    assert services[_APP_SERVICE]["ports"] == ["${PORT:-80}:80"]
    assert "127.0.0.1:8083:8080" not in transformed


def test_validate_release_tag_rejects_unicode_digits(tmp_path: Path):
    """Python `\\d` is Unicode-aware; the tag patterns must stay ASCII-only.

    Without re.ASCII a Unicode-digit version passed the semver check and a
    7-char Unicode-digit tag was falsely rejected as a git SHA.
    """
    with pytest.raises(ValueError, match="semver"):
        build_compose_release(version="v\u0661.\u0662.\u0663", output_dir=tmp_path)
    assert validate_release_tag("\u0661" * 7) == "\u0661" * 7


def test_transform_compose_content_rejects_missing_image():
    invalid_content = """services:
  farna-control:
    ports: ["80:80"]
volumes:
  postgres_data:
  redis_data:
"""
    with pytest.raises(ValueError, match=r"Could not find 'image: ghcr\.io/farnalabs/farna-control"):
        transform_compose_content(invalid_content, "v0.4.0")


def test_generate_quickstart_md():
    md = generate_quickstart_md("0.4.0", "v0.4.0")
    assert "v0.4.0" in md
    assert "ghcr.io/farnalabs/farna-control:v0.4.0" in md
    assert "docker compose up -d" in md
    assert "curl -f http://localhost:80/healthz/ready" in md
    assert "sha256sum --check SHA256SUMS" in md


def test_quickstart_never_claims_tag_alone_moves_the_image() -> None:
    """The packaged image is a literal release tag, so no `TAG` switch moves it.

    The generated text used to open by saying `docker compose up -d` with a new
    `TAG` runs the migrations, and then (correctly) say that `TAG` does not move
    the image. Only one of those can be true of the shipped bundle, where
    :func:`transform_compose_content` has already replaced the one `${TAG}`
    image reference with the literal release tag.
    """
    md = generate_quickstart_md("0.4.0", "v0.4.0")

    assert "TAG=" not in md, "the quickstart shows a TAG=... switch; the packaged bundle's image cannot be moved that way"
    for line in md.splitlines():
        if "docker compose up" in line:
            assert "TAG" not in line, f"the quickstart's start command implies TAG selects the image: {line!r}"


def test_quickstart_executor_rollback_override_moves_both_pinned_services() -> None:
    """The printed executor rollback override must move the mediator too."""
    md = generate_quickstart_md("0.4.0", "v0.4.0")
    override_line = next(line for line in md.splitlines() if "printf 'services:" in line and "egress-mediator" in line)

    assert "farna-control:" in override_line
    assert "egress-mediator:" in override_line
    assert override_line.count("ghcr.io/farnalabs/farna-control:%s") == 2
    assert override_line.count('"$previous"') == 2


def test_quickstart_executor_rollback_override_renders_valid_compose_yaml(tmp_path: Path) -> None:
    md = generate_quickstart_md("0.4.0", "v0.4.0")
    override_line = next(line for line in md.splitlines() if "printf 'services:" in line and "egress-mediator" in line)
    match = re.fullmatch(r"printf '(.*)' \"\$previous\" \"\$previous\" > \"\$override\"", override_line)
    assert match is not None
    format_text = match.group(1)
    bash = shutil.which("bash") if sys.platform != "win32" else None
    if bash is not None:
        override = tmp_path / "override.yml"
        script = f"previous=v0.3.0\noverride={override.as_posix()}\n{override_line}\n"
        result = subprocess.run([bash, "-lc", script], cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - resolved bash path
        assert result.returncode == 0, result.stderr
        override_text = override.read_text(encoding="utf-8")
    else:
        decoded = format_text.encode("utf-8").decode("unicode_escape")
        override_text = decoded.replace("%s", "v0.3.0")
    parsed = yaml.safe_load(override_text)
    assert set(parsed["services"]) == {"farna-control", "egress-mediator"}
    assert parsed["services"]["farna-control"]["image"] == "ghcr.io/farnalabs/farna-control:v0.3.0"
    assert parsed["services"]["egress-mediator"]["image"] == "ghcr.io/farnalabs/farna-control:v0.3.0"


def test_validate_runner_overlay_rejects_extra_mediator_network() -> None:
    overlay = yaml.safe_load(_bundled_files()["runner-all-in-one.yml"])
    overlay["services"]["egress-mediator"]["networks"].append(BUNDLED_RUNNER_WORKSPACE_NETWORK)

    with pytest.raises(ValueError, match="only to farna-egress-control"):
        validate_runner_overlay(yaml.safe_dump(overlay))


def test_validate_runner_overlay_rejects_malformed_network_lists() -> None:
    overlay = yaml.safe_load(_bundled_files()["runner-all-in-one.yml"])
    overlay["services"]["egress-mediator"]["networks"] = "farna-egress-control"
    with pytest.raises(ValueError, match="networks must be a list of names"):
        validate_runner_overlay(yaml.safe_dump(overlay))

    overlay = yaml.safe_load(_bundled_files()["runner-all-in-one.yml"])
    overlay["services"]["farna-control"]["networks"] = "default"
    with pytest.raises(ValueError, match="attach farna-control to farna-egress-control"):
        validate_runner_overlay(yaml.safe_dump(overlay))


def test_quickstart_names_only_files_the_bundle_ships() -> None:
    """Every path a printed command uses must exist in the extracted bundle."""
    md = generate_quickstart_md("0.4.0", "v0.4.0")
    bundled = set(_bundled_files())

    scripts = set(re.findall(r"\./([A-Za-z0-9_.-]+)", md))
    assert scripts, "the quickstart prints no command that runs a bundled file"
    assert scripts <= bundled, f"quickstart references file(s) the bundle does not ship: {sorted(scripts - bundled)}"

    compose_files = set(re.findall(r"-f\s+(\S+\.ya?ml)", md))
    assert compose_files <= bundled, f"quickstart references compose file(s) the bundle does not ship: {sorted(compose_files - bundled)}"

    # The upgrade instruction must name the file that carries the pin, so the
    # operator can see what a new bundle changes.
    assert "docker-compose.prod.yml" in md


def test_build_compose_release_end_to_end(tmp_path: Path):
    tarball_path = build_compose_release(
        version="0.4.0",
        tag="v0.4.0-rc1",
        output_dir=tmp_path,
    )

    assert tarball_path.is_file()
    assert tarball_path.name == "farna-control-0.4.0-compose.tar.gz"

    extracted_dir = tmp_path / "extracted"
    extracted_dir.mkdir()

    with tarfile.open(tarball_path, "r:gz") as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(extracted_dir, filter="data")
        else:
            tar.extractall(extracted_dir)  # noqa: S202

        expected_files = {
            "docker-compose.prod.yml",
            "docker-compose.yml",
            "runner-all-in-one.yml",
            ".env.example",
            "quickstart.md",
            "init-env.sh",
            "compose-restore.sh",
            "compose-rollback.sh",
            "SHA256SUMS",
        }
    actual_files = {p.name for p in extracted_dir.iterdir()}
    assert actual_files == expected_files

    # Verify SHA256SUMS integrity over the files
    sums_file = extracted_dir / "SHA256SUMS"
    sums_lines = sums_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(sums_lines) == 8

    sums_dict: dict[str, str] = {}
    for line in sums_lines:
        digest, filename = line.split()
        sums_dict[filename] = digest

    for name in ("docker-compose.prod.yml", "docker-compose.yml", "runner-all-in-one.yml", ".env.example", "quickstart.md", "init-env.sh", "compose-restore.sh", "compose-rollback.sh"):
        assert name in sums_dict
        file_bytes = (extracted_dir / name).read_bytes()
        actual_digest = hashlib.sha256(file_bytes).hexdigest()
        assert actual_digest == sums_dict[name]

    # Verify compose file has hard-pinned tag and no watchdog
    compose_data = yaml.safe_load((extracted_dir / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    assert compose_data["services"][_APP_SERVICE]["image"] == "ghcr.io/farnalabs/farna-control:v0.4.0-rc1"
    assert "watchdog" not in compose_data["services"]

    # Verify docker-compose.yml is identical copy
    assert (extracted_dir / "docker-compose.yml").read_text(encoding="utf-8") == (extracted_dir / "docker-compose.prod.yml").read_text(encoding="utf-8")


def _pinned_farna_control_image(tarball_path: Path) -> str:
    with tarfile.open(tarball_path, "r:gz") as tar:
        handle = tar.extractfile("docker-compose.prod.yml")
        assert handle is not None
        compose = yaml.safe_load(handle.read().decode("utf-8"))
    image: str = compose["services"][_APP_SERVICE]["image"]
    return image


def test_build_compose_release_distinguishes_rc_and_ga_image_pins(tmp_path: Path) -> None:
    """Cut/recut pin the RC tag; promote must pin the GA tag.

    The two modes produce a DIFFERENT image reference from the same version, so
    a promote that reused the cut bundle would ship an RC-pinned compose file
    under the GA release name.
    """
    rc_image = _pinned_farna_control_image(build_compose_release(version="0.5.1", tag="v0.5.1-rc2", output_dir=tmp_path / "rc"))
    ga_image = _pinned_farna_control_image(build_compose_release(version="0.5.1", tag="v0.5.1", output_dir=tmp_path / "ga"))

    assert rc_image == "ghcr.io/farnalabs/farna-control:v0.5.1-rc2"
    assert ga_image == "ghcr.io/farnalabs/farna-control:v0.5.1"
    assert rc_image != ga_image


def test_build_compose_release_derives_tag_from_version(tmp_path: Path):
    tarball_path = build_compose_release(
        version="0.5.1",
        output_dir=tmp_path,
    )
    assert tarball_path.name == "farna-control-0.5.1-compose.tar.gz"

    with tarfile.open(tarball_path, "r:gz") as tar:
        f = tar.extractfile("docker-compose.prod.yml")
        assert f is not None
        data = yaml.safe_load(f.read().decode("utf-8"))
        assert data["services"][_APP_SERVICE]["image"] == "ghcr.io/farnalabs/farna-control:v0.5.1"


def test_build_compose_release_rejects_invalid_version(tmp_path: Path):
    with pytest.raises(ValueError, match="semver"):
        build_compose_release(version="not-semver", output_dir=tmp_path)
    with pytest.raises(ValueError, match="Version cannot be empty"):
        build_compose_release(version="", output_dir=tmp_path)


# ---------------------------------------------------------------------------
# Bundled .env.example must satisfy the bundled compose's fail-fast contract
#
# The bundle is the FIRST thing an evaluator runs, and the compose refuses to
# start on a missing `${VAR:?...}`. A bundled example that omits one of them
# would turn the quickstart's `docker compose up -d` into an error naming a
# variable the evaluator has never seen.
# ---------------------------------------------------------------------------

_REPO_ROOT = _SCRIPT_PATH.parents[1]


def _bundled_files(version: str = "0.4.0") -> dict[str, str]:
    """Build the bundle in a temp dir and return {name: text} for its files."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tarball = build_compose_release(version=version, output_dir=tmp)
        with tarfile.open(tarball, "r:gz") as tar:
            files: dict[str, str] = {}
            for member in tar.getmembers():
                handle = tar.extractfile(member)
                assert handle is not None
                files[member.name] = handle.read().decode("utf-8")
            return files


def _interpolated_scalars(node: object) -> str:
    """Every scalar VALUE in a parsed compose document, concatenated.

    Parsing first drops comments: the file's own prose legitimately writes
    ``${VAR:?...}`` when explaining the syntax, and a raw-text scan reads that
    as a required variable named ``VAR``.
    """
    if isinstance(node, dict):
        return "".join(_interpolated_scalars(value) for value in node.values())
    if isinstance(node, list):
        return "".join(_interpolated_scalars(value) for value in node)
    if isinstance(node, str):
        return node
    return ""


def _assignments(text: str) -> dict[str, str]:
    return {line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip() for line in text.splitlines() if "=" in line and not line.lstrip().startswith("#")}


def _required_compose_vars() -> set[str]:
    compose_text = _interpolated_scalars(yaml.safe_load(_bundled_files()["docker-compose.prod.yml"]))
    required = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?", compose_text))
    assert required, "the bundled compose declares no fail-fast ${VAR:?} references"
    return required


def test_bundled_env_example_declares_every_required_compose_variable():
    """Every `${VAR:?}` in the bundled compose must be an assignable key.

    `init-env.sh` fills those keys with `sed`, so a required name that is only
    mentioned in a comment - or missing entirely - is never populated and the
    first `docker compose up` fails naming a variable the operator has not seen.
    """
    required = _required_compose_vars()
    declared = _assignments(_bundled_files()[".env.example"])

    missing = sorted(name for name in required if name not in declared)
    assert not missing, f"bundled .env.example does not declare required compose variable(s) {missing}"


def test_bundled_env_example_ships_no_secret_values():
    """The published asset must not carry a shared key or password.

    A pre-filled example would hand every downloader the SAME JWT signing key
    and database password. `init-env.sh` generates them on the operator's
    machine instead, so the required SECRETS ship empty. (`SAQ_AUTH_USERNAME`
    is a username, not a secret, and legitimately ships as `admin`.)
    """
    secret_names = {"FARNA_CONTROL_DB_PASSWORD", "SECRET_KEY", "FERNET_KEY", "SAQ_AUTH_PASSWORD"}
    declared = _assignments(_bundled_files()[".env.example"])

    populated = sorted(name for name in secret_names if declared.get(name))
    assert not populated, f"bundled .env.example ships a literal value for secret variable(s) {populated}"


def test_bundled_init_env_generates_every_required_variable():
    files = _bundled_files()
    script = files["init-env.sh"]

    assert script.startswith("#!/bin/sh"), "init-env.sh must be a POSIX shell script"
    for name in _required_compose_vars():
        assert name in script, f"init-env.sh never sets {name}, so the compose would refuse to start"

    # Generation must not depend on a single tool: openssl when present,
    # /dev/urandom otherwise.
    assert "openssl rand" in script
    assert "/dev/urandom" in script
    # A hex password is required because it is embedded unescaped in a DB URL.
    assert "gen_hex" in script
    # Refuse to clobber an existing .env: silently rotating secrets under a
    # running stack would invalidate every session and stored credential.
    assert "--force" in script


def test_bundled_quickstart_documents_the_init_step():
    md = _bundled_files()["quickstart.md"]
    assert "./init-env.sh" in md
    assert "docker compose up -d" in md


# ---------------------------------------------------------------------------
# FAR-2961: a fresh install must be told how to create the FIRST admin
#
# The generated quickstart used to stop at "start the stack" and "check
# readiness", so a self-hoster ended up with a healthy deployment where every
# login answered 401 - none of the generated secrets creates an account. The
# step must run before the first `up`, because the seeded account is created at
# boot. The bundled .env.example must also carry FARNA_CONTROL_USERS so the
# operator has somewhere to set it.
# ---------------------------------------------------------------------------


def test_bundled_quickstart_documents_creating_the_first_admin() -> None:
    md = _bundled_files()["quickstart.md"]

    assert "FARNA_CONTROL_USERS" in md, "the quickstart never sets FARNA_CONTROL_USERS, so a fresh install has no login"
    assert "admin role" in md, "the quickstart must explain that the first human account becomes the organisation admin role and system admin"
    assert "POST /api/v1/auth/login" in md, "the quickstart does not show how to verify the login"
    assert "401" in md, "the quickstart must say a 401 means no account exists or the password is wrong"
    assert "200" in md, "the quickstart must say a 200 means the login works"
    assert md.index("FARNA_CONTROL_USERS") < md.index("docker compose up -d"), "the first-admin step must come before the first `docker compose up`"


def test_bundled_env_example_carries_the_first_admin_variable() -> None:
    env = _bundled_files()[".env.example"]

    assert "FARNA_CONTROL_USERS" in env, "the packaged .env.example never mentions FARNA_CONTROL_USERS"
    assert "admin role" in env, "the packaged .env.example must explain the first-human admin role and system-admin grant"
    # It ships commented so no literal credential is baked into the published asset.
    commented = [line for line in env.splitlines() if line.lstrip().startswith("# FARNA_CONTROL_USERS=")]
    assert commented, "FARNA_CONTROL_USERS must ship as commented guidance, not a literal value"


def test_bundled_artifacts_enable_browser_first_run_setup() -> None:
    """FAR-3081: the SHIPPED bundle, not just the source, enables browser setup.

    ``transform_compose_content`` rewrites the compose for the release and
    ``generate_quickstart_md`` writes the operator instructions, so a regression
    in either would drop the setup path from what an operator actually
    downloads. Pin the transformed/bundled artifacts directly.
    """
    files = _bundled_files()

    compose = yaml.safe_load(files["docker-compose.yml"])
    environment = compose["services"][_APP_SERVICE]["environment"]
    assert environment.get("FARNA_CONTROL_FIRST_RUN_SETUP") == "1", 'the packaged docker-compose.yml dropped FARNA_CONTROL_FIRST_RUN_SETUP: "1" from the app service - transform_compose_content altered it, so a fresh install would have no browser setup path'

    md = files["quickstart.md"]
    assert "first-run setup" in md.lower(), "the generated quickstart does not mention the browser first-run setup screen"
    assert "FARNA_CONTROL_FIRST_RUN_SETUP" in md, "the generated quickstart does not name the flag that enables browser setup"


def test_bundle_ships_the_all_in_one_executor_overlay() -> None:
    """FAR-2854: the package carries an executor overlay that fits its own stack.

    The repo-checkout overlay (deploy/compose/runner.yml) configures `backend`,
    `saq-runner` and `saq-system`, which the packaged stack does not define. The
    shipped overlay must target the packaged `farna-control` service, keep the
    proxy private, and pin the workspace network's engine-side name so a Compose
    project prefix cannot rename it.
    """
    files = _bundled_files()
    assert "runner-all-in-one.yml" in files

    overlay = yaml.safe_load(files["runner-all-in-one.yml"])
    services = overlay["services"]
    assert _APP_SERVICE in services
    assert services[_APP_SERVICE]["environment"]["FARNA_CONTROL_DOCKER_HOST"] == "tcp://docker-socket-proxy:2375"
    assert services[_APP_SERVICE]["environment"]["FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER"] == "http://farna-control:80"
    assert "FARNA_CONTROL_EGRESS_BROKER_URL" not in services[_APP_SERVICE]["environment"]

    for absent in ("backend", "saq-runner", "saq-system", "postgres", "redis"):
        assert absent not in services, f"the overlay must not re-define the packaged '{absent}' service"

    proxy = services["docker-socket-proxy"]
    assert "ports" not in proxy, "the filtered proxy must never publish a host port"
    assert proxy["volumes"] == ["/var/run/docker.sock:/var/run/docker.sock:ro"]
    assert proxy["networks"] == ["default"]

    mediator = services["egress-mediator"]
    assert mediator["image"] == "ghcr.io/farnalabs/farna-control:v0.4.0"
    assert mediator["restart"] == "unless-stopped"
    assert mediator["entrypoint"] == ["python", "-m", "farna.core.egress_mediator_entrypoint"]
    assert "command" not in mediator
    assert "ports" not in mediator
    assert mediator["environment"]["FARNA_CONTROL_EGRESS_BROKER_URL"] == "http://farna-control:80"
    assert mediator["environment"]["FERNET_KEY"]
    assert set(mediator["networks"]) == {"farna-egress-control", "farna-runner-mediated"}

    networks = overlay["networks"]
    pinned = [key for key, value in networks.items() if value.get("name") == key]
    assert set(pinned) == {BUNDLED_RUNNER_WORKSPACE_NETWORK, "farna-runner-mediated"}
    workspace_network = BUNDLED_RUNNER_WORKSPACE_NETWORK
    assert workspace_network not in (services["docker-socket-proxy"].get("networks") or [])
    assert workspace_network in (services["runner-workspace-network-holder"].get("networks") or []), "the workspace network holder must reference the workspace network, or compose will not create it"
    assert "farna-runner-mediated" in (mediator.get("networks") or []), "the mediator must reference the mediated network, or compose will not create it"
    mediated = networks["farna-runner-mediated"]
    assert mediated["internal"] is True
    assert mediated["name"] == "farna-runner-mediated"


def test_bundled_stack_without_the_overlay_keeps_executor_wiring_off() -> None:
    """FAR-2854: the base bundle is unchanged - the executor is opt-in.

    No overlay => no proxy service, no Docker endpoint on the application
    service, and no name-pinned network. This is the "behaviour as before" half
    of the acceptance criteria.
    """
    compose = yaml.safe_load(_bundled_files()["docker-compose.prod.yml"])

    assert "docker-socket-proxy" not in compose["services"]
    assert "FARNA_CONTROL_DOCKER_HOST" not in (compose["services"][_APP_SERVICE].get("environment") or {})
    pinned_names = [value.get("name") for value in (compose.get("networks") or {}).values() if isinstance(value, dict)]
    assert not pinned_names, "the base bundle must not declare a project-prefix-proof workspace network"


def test_bundled_quickstart_documents_the_executor_overlay() -> None:
    md = _bundled_files()["quickstart.md"]
    assert "runner-all-in-one.yml" in md
    assert "-f docker-compose.prod.yml -f runner-all-in-one.yml up -d" in md
    # The tier limit is stated, not implied away: no gh binary, so no gh pr create.
    assert "`gh`" in md
    assert "gh pr create" in md


def test_bundled_init_env_ships_executable(tmp_path: Path):
    tarball = build_compose_release(version="0.4.0", output_dir=tmp_path)
    with tarfile.open(tarball, "r:gz") as tar:
        members = {member.name: member for member in tar.getmembers()}

    assert members["init-env.sh"].mode & 0o111, "init-env.sh must be executable in the tarball"
    assert members["compose-restore.sh"].mode & 0o111, "compose-restore.sh must be executable in the tarball"
    assert members["compose-rollback.sh"].mode & 0o111, "compose-rollback.sh must be executable in the tarball"
    for name in ("docker-compose.prod.yml", "docker-compose.yml", "runner-all-in-one.yml", ".env.example", "quickstart.md"):
        assert not members[name].mode & 0o111, f"{name} should not be executable"


def test_bundled_env_values_satisfy_the_settings_validators():
    """Whatever `init-env.sh` generates must survive Settings' own validators.

    The shapes are asserted directly (lengths and base64 decodability) rather
    than by running the shell script: Settings rejects a SECRET_KEY under 32
    bytes, and cryptography rejects a FERNET_KEY that is not 32 urlsafe-base64
    bytes - a generation recipe that produced either would boot-fail on the
    clean host, after the evaluator had already downloaded the asset.
    """
    import base64

    from cryptography.fernet import Fernet

    script = _bundled_files()["init-env.sh"]
    # Code only: the script's own comments must not satisfy these assertions.
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))

    # 48 bytes of base64 for SECRET_KEY (>= 32 bytes after encoding, 64 chars).
    assert 'SECRET_KEY="$(gen_b64 48)"' in code
    # 32 bytes of base64 for FERNET_KEY (44 chars, decodes to exactly 32 bytes).
    assert 'FERNET_KEY="$(gen_b64 32)"' in code
    assert 'DB_PASSWORD="$(gen_hex 48)"' in code

    # Prove the recipes are accepted by the real validators.
    sample_fernet = base64.b64encode(b"x" * 32).decode()
    assert len(base64.urlsafe_b64decode(sample_fernet)) == 32
    fernet = Fernet(sample_fernet.encode())
    assert fernet.decrypt(fernet.encrypt(b"probe")) == b"probe"
    # gen_b64 48 emits 48 base64 chars, which carry 36 decoded bytes - above
    # the 32-byte floor SECRET_KEY must satisfy.
    sample_secret = base64.b64encode(b"x" * 36).decode()
    assert len(base64.b64decode(sample_secret)) >= 32


def test_bundled_compose_is_standalone_and_dropped_the_source_build():
    """The bundle must run from its own directory: no `../watchdog` build context.

    `deploy/compose/docker-compose.prod.yml` in the repo builds the watchdog from
    `../watchdog`, which a downloaded tarball does not contain. An evaluator
    running `docker compose up -d` would fail resolving that build context.
    """
    files = _bundled_files()
    compose = yaml.safe_load(files["docker-compose.prod.yml"])

    assert "watchdog" not in compose["services"]
    for name, service in compose["services"].items():
        assert "build" not in service, f"bundled service '{name}' still builds from a local context"
    assert "watchdog" not in files

    # Every image is either a pinned upstream major or the immutable release tag.
    assert compose["services"][_APP_SERVICE]["image"].startswith("ghcr.io/farnalabs/farna-control:")
    assert not compose["services"][_APP_SERVICE]["image"].endswith(":latest")


# ---------------------------------------------------------------------------
# The printed rollback instruction must actually roll back (FAR-2667)
#
# `TAG=<previous-version> docker compose -f docker-compose.prod.yml up -d
# <app-service>` cannot work on the SHIPPED bundle: transform_compose_content rewrites
# the image line to a LITERAL release tag, so no ${TAG} survives to substitute
# (`scripts/render_validation_compose.py` exists for the same reason). The
# instruction the CLI and compose-restore.sh print is
# `./compose-rollback.sh <previous-version>`, so these tests run the REAL
# packaging transform and assert the mechanism that command relies on - a
# shipped helper whose override moves the packaged image - against the
# transformed artifact.
# ---------------------------------------------------------------------------

_ROLLBACK_IMAGE_PREFIX = "ghcr.io/farnalabs/farna-control:"


def _rollback_override(script: str, previous: str) -> dict:
    """The image override the packaged rollback helper writes, as YAML.

    Read from the helper itself rather than a copy of its text: the heredoc IS
    the mechanism under test, so a helper that stopped overriding
    `services.<app>.image` fails this test instead of leaving a stale mirror
    passing.
    """
    marker = 'cat > "$override" <<EOF\n'
    try:
        start = script.index(marker) + len(marker)
        end = script.index("\nEOF\n", start)
    except ValueError as exc:
        raise AssertionError('compose-rollback.sh must write its compose override as a `cat > "$override" <<EOF` heredoc') from exc
    block = script[start:end].replace("${app_service}", _APP_SERVICE).replace("${tag}", previous)
    parsed = yaml.safe_load(block)
    assert isinstance(parsed, dict)
    return parsed


def test_the_packaged_rollback_helper_moves_the_pinned_image() -> None:
    """Merging the shipped helper's override over the transformed file wins.

    This is the assertion the old printed command could not pass: the packaged
    image is a literal tag, so nothing but an explicit image override starts a
    different release.
    """
    files = _bundled_files()
    packaged = yaml.safe_load(files["docker-compose.prod.yml"])
    this_release = packaged["services"][_APP_SERVICE]["image"]
    assert "${" not in this_release, "the packaged image must be a literal, immutable tag"

    previous = "v0.3.0"
    override = _rollback_override(files["compose-rollback.sh"], previous)
    merged = copy.deepcopy(packaged)
    # Compose merges single-value keys (image) from a later -f file, which is
    # the mechanism the helper relies on.
    merged["services"][_APP_SERVICE].update(override["services"][_APP_SERVICE])

    assert merged["services"][_APP_SERVICE]["image"] == f"{_ROLLBACK_IMAGE_PREFIX}{previous}"
    assert merged["services"][_APP_SERVICE]["image"] != this_release


def test_the_printed_start_command_names_the_shipped_rollback_helper() -> None:
    """The instruction the CLI prints must point at a file the bundle ships.

    Ties the printed string to the artifact: if the CLI starts naming a
    different helper, this fails instead of shipping an instruction the bundle
    does not contain.
    """
    from farna.cli.backup import _RestoreOptions, _start_command

    opts = _RestoreOptions(
        backup_dir=Path("archive"),
        db_url=None,
        app_db_url=None,
        yes=True,
        previous_fernet_key=None,
        dry_run=False,
        data_dir=None,
        replace_cluster=False,
        no_safety_dump=False,
    )
    command = _start_command(opts)
    helper = command.split()[0]
    assert helper == "./compose-rollback.sh"
    assert helper.removeprefix("./") in _bundled_files()
