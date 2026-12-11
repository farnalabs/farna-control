"""FAR-2827: the stable and version-pinned native-installer entry points.

``deploy/caddy/Caddyfile`` publishes ``/install.sh`` for a Caddy-fronted
deployment, and every shipped nginx surface publishes the same entry point:
``deploy/fly/nginx.conf`` (the Fly ingress behind ``control.farna.dev``),
``deploy/nginx/all-in-one.conf`` (the self-hosted all-in-one image),
``deploy/nginx/default.conf`` (the reference include read by the RC fuzz schema
filter), the Helm frontend configmap
(``deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml``, whose
embedded ``default.conf`` is a YAML block scalar) and the production frontend
image (``frontend/Dockerfile.prod``, whose server block is written with a
``COPY <<'EOF'`` heredoc rather than a standalone file). These checks read the
*real* config files and pin the things that make the advertised URL trustworthy:

* an exact-path ``/install.sh`` handler that redirects to the checked-in
  ``scripts/install.sh`` on the default branch, plus a ``?version=<X.Y.Z>`` form
  that redirects to the same file at the release tag ``bundle-v<X.Y.Z>``, with a
  malformed version refused rather than silently served from the default branch;
* the release-tag convention itself, cross-checked against the pipeline that
  CREATES ``bundle-v<version>`` tags and the installer that CONSUMES them, so
  the redirect cannot drift to a tag shape nothing publishes.

The live URL can only be observed after a deploy; these are the static and
contract-level gates. The post-deploy curl checks are recorded in
``docs/product-map/infra/native-single-install.md``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest


def _repo_root() -> Path:
    """Walk up from this test file to the repository root."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "deploy" / "caddy" / "Caddyfile").is_file():
            return parent
    raise RuntimeError("Could not locate the repo root (deploy/caddy/Caddyfile)")


_REPO_ROOT = _repo_root()
_CADDYFILE = _REPO_ROOT / "deploy" / "caddy" / "Caddyfile"
_FLY_NGINX = _REPO_ROOT / "deploy" / "fly" / "nginx.conf"
_ALLINONE_NGINX = _REPO_ROOT / "deploy" / "nginx" / "all-in-one.conf"
_DEFAULT_NGINX = _REPO_ROOT / "deploy" / "nginx" / "default.conf"
_INSTALLER = _REPO_ROOT / "scripts" / "install.sh"
_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release-unified.yml"

#: The standalone nginx configs that serve Farna Control: the Fly ingress, the
#: self-hosted all-in-one image, and the reference ``default.conf`` (read by the
#: RC fuzz schema filter and pinned by the runtime-config architecture test).
#: Each is a server-block include, so the same exact-match installer block must
#: appear in all of them.
_NGINX_CONFIGS = (_FLY_NGINX, _ALLINONE_NGINX, _DEFAULT_NGINX)

#: The Helm frontend configmap embeds the same server block as a YAML block
#: scalar, so its installer location is indented inside the `default.conf`
#: string rather than sitting at the 4-space indent of the standalone includes.
#: It is a shipped ingress in its own right and must publish the same entry
#: point.
_HELM_CONFIGMAP = _REPO_ROOT / "deploy" / "helm" / "farna-control" / "templates" / "frontend-nginx-configmap.yaml"

#: The production frontend image embeds its nginx server block as a
#: ``COPY <<'EOF' /etc/nginx/conf.d/default.conf`` heredoc rather than a
#: standalone file, so it is a shipped ingress surface in its own right. Its
#: route set is smaller than the reference includes (no ``/healthz``,
#: ``/.well-known/``, ``/ws``, ``/mcp``, ``robots.txt`` or static-extension
#: regex), so it is shape-checked by
#: ``test_prod_dockerfile_installer_location_is_exact_match`` and carried by the
#: redirect and pinned-target parametrisations below.
_PROD_DOCKERFILE = _REPO_ROOT / "frontend" / "Dockerfile.prod"

#: Every nginx surface that must publish the installer entry point.
_NGINX_INSTALLER_CONFIGS = (*_NGINX_CONFIGS, _HELM_CONFIGMAP, _PROD_DOCKERFILE)

#: Matches the exact-match location opening at ANY indentation, so one helper
#: reads both the standalone .conf includes and the indented Helm configmap.
_NGINX_INSTALLER_OPENING = re.compile(r"\n[ \t]*location = /install\.sh \{")

#: Directive order that must be preserved: the installer handle sits after every
#: backend route and before the SPA catch-all, so it can neither shadow nor be
#: captured by any of them.
_PROTECTED_ORDER = (
    "\n    @health {",
    "\n    @api {",
    "\n    @wellknown {",
    "\n    @mcp {",
    "\n    @ws {",
    "\n    handle @installer {",
    "\n    handle {",
)


def _read(path: Path) -> str:
    """Read a repository file as UTF-8 text."""
    return path.read_text(encoding="utf-8")


def _brace_block(text: str, opening: str) -> str:
    """Return the brace-matched body of the block that starts at ``opening``."""
    start = text.index(opening) + len(opening)
    depth = 1
    index = start
    while depth:
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        index += 1
    return text[start : index - 1]


def _installer_block() -> str:
    """The real ``handle @installer`` block from the checked-in Caddyfile."""
    return _brace_block(_read(_CADDYFILE), "\n    handle @installer {")


def _nginx_installer_block(path: Path) -> str:
    """The real ``location = /install.sh`` block from a checked-in nginx config.

    Works for the 4-space-indented standalone ``.conf`` includes and for the
    8-space-indented block scalar inside the Helm configmap: only the exact
    opening's indentation differs, and ``_brace_block`` is indent-agnostic.
    """
    text = _read(path)
    openings = _NGINX_INSTALLER_OPENING.findall(text)
    assert len(openings) == 1, f"{path} must declare exactly one `location = /install.sh` block"
    opening = _NGINX_INSTALLER_OPENING.search(text)
    assert opening is not None
    return _brace_block(text, opening.group(0))


def _redirect_targets(block: str) -> list[str]:
    """Every redirect target in ``block``, in file order."""
    return re.findall(r"redir\s+\S+\s+(\S+)\s+302", block)


def test_installer_rule_is_exact_path_and_sits_between_backend_routes_and_spa() -> None:
    """The rule matches only ``/install.sh`` and keeps the protected path order."""
    caddyfile = _read(_CADDYFILE)

    matcher = _brace_block(caddyfile, "\n    @installer {")
    assert re.search(r"^\s*path\s+/install\.sh\s*$", matcher, re.MULTILINE)
    assert "*" not in matcher

    assert caddyfile.count("\n    handle @installer {") == 1
    positions = [caddyfile.index(marker) for marker in _PROTECTED_ORDER]
    assert positions == sorted(positions), "the installer handle must sit after every backend route and before the SPA catch-all"


def test_installer_redirects_to_the_checked_in_script() -> None:
    """Stable and pinned forms redirect to scripts/install.sh; a bad version is refused."""
    block = _installer_block()
    targets = _redirect_targets(block)
    assert len(targets) == 2

    stable = [target for target in targets if target.endswith("/farnalabs/farna-control/main/scripts/install.sh")]
    pinned = [target for target in targets if "{query.version}" in target]
    assert len(stable) == 1
    assert len(pinned) == 1
    assert pinned[0].endswith("/scripts/install.sh")

    assert "not query version=*" in block
    assert re.search(r"respond\s+\"[^\"]*X\.Y\.Z[^\"]*\"\s+400", block)


def test_pinned_target_follows_the_release_tag_convention() -> None:
    """The URL's tag shape is the prefix the pipeline creates and the installer consumes."""
    block = _installer_block()

    matcher = re.search(r"\{query\.version\}\.matches\('([^']+)'\)", block)
    assert matcher is not None
    version_pattern = matcher.group(1)
    assert re.fullmatch(version_pattern, "0.3.329")
    assert re.fullmatch(version_pattern, "0.0.1")
    assert re.fullmatch(version_pattern, "0.3") is None
    assert re.fullmatch(version_pattern, "0.3.329-rc.1") is None
    assert re.fullmatch(version_pattern, "../evil") is None

    installer = _read(_INSTALLER)
    consumer = re.search(r"\$\{RELEASE_TAG#([A-Za-z0-9-]+)\}", installer)
    assert consumer is not None, "scripts/install.sh no longer derives the version from a bundle tag"
    tag_prefix = consumer.group(1)

    workflow = _read(_RELEASE_WORKFLOW)
    producers = set(re.findall(r'"refs/tags/([A-Za-z0-9-]+)\$\{VERSION\}"', workflow))
    assert producers, "release-unified.yml no longer creates any version tag"
    assert tag_prefix in producers, f"nothing creates a {tag_prefix}<version> tag"

    pinned = [target for target in _redirect_targets(block) if "{query.version}" in target]
    assert len(pinned) == 1
    assert f"/{tag_prefix}{{query.version}}/" in pinned[0]


def test_three_release_tags_carry_the_checked_in_installer() -> None:
    """The three newest bundle tags match the convention and ship scripts/install.sh."""
    listing = subprocess.run(
        [  # noqa: S607 - fixed argv: git on PATH, repository checkout
            "git",
            "tag",
            "--list",
            "bundle-v*",
            "--sort=-v:refname",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if listing.returncode != 0:
        pytest.skip("git is unavailable or this checkout has no tag list")
    tags = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
    if len(tags) < 3:
        pytest.skip("fewer than three bundle-v* tags in this checkout (shallow clone)")

    for tag in tags[:3]:
        assert re.fullmatch(r"bundle-v[0-9]+\.[0-9]+\.[0-9]+", tag)
        present = subprocess.run(  # noqa: S603 - argv is a fixed git command; the tag comes from git tag output
            [  # noqa: S607 - fixed argv: git on PATH, repository checkout
                "git",
                "cat-file",
                "-e",
                f"{tag}:scripts/install.sh",
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert present.returncode == 0, f"{tag} does not ship scripts/install.sh"


@pytest.mark.parametrize("config", _NGINX_CONFIGS, ids=["fly-nginx", "all-in-one-nginx", "default-nginx"])
def test_nginx_installer_location_is_exact_match(config: Path) -> None:
    """The nginx installer is an ``=`` exact match that can neither shadow nor be shadowed."""
    text = _read(config)

    assert len(_NGINX_INSTALLER_OPENING.findall(text)) == 1
    # No prefix or regex form, which would behave differently from an exact match.
    assert "location /install.sh" not in text
    assert "location ~ /install.sh" not in text
    assert "location ^~ /install.sh" not in text

    # The static-asset extension regex must not capture the ``.sh`` suffix.
    extension_regex = re.search(r"location\s+~\*\s+\\\.\(([^)]*)\)\$", text)
    assert extension_regex is not None, f"{config} has no static-extension regex to check"
    assert "sh" not in extension_regex.group(1).split("|")

    # Every protected upstream the exact match must leave untouched is still declared.
    protected_locations = (
        "location /api/",
        "location /.well-known/",
        "location /ws",
        "location /mcp",
        "location = /robots.txt",
        "location = /runtime-config.js",
        "\n    location / {",
    )
    for protected in protected_locations:
        assert protected in text, f"{config} lost protected location {protected!r}"
    has_health_route = ("location /healthz" in text) or ("location /health" in text)
    assert has_health_route, f"{config} lost its health route"


def test_helm_configmap_installer_location_is_exact_match() -> None:
    """The Helm frontend configmap publishes the same exact-match installer block.

    The configmap embeds its nginx server block as a YAML block scalar, so it is
    parsed from the rendered file text (the surrounding template carries Jinja
    that ``helm lint``/``helm template`` validate in CI). The route set differs
    from the Fly/all-in-one includes: there is no ``/health`` or ``robots.txt``
    location here, so only the routes the Helm ingress actually declares are
    asserted still present.
    """
    text = _read(_HELM_CONFIGMAP)

    assert len(_NGINX_INSTALLER_OPENING.findall(text)) == 1
    # No prefix or regex form, which would behave differently from an exact match.
    assert "location /install.sh" not in text
    assert "location ~ /install.sh" not in text
    assert "location ^~ /install.sh" not in text

    # The static-asset extension regex must not capture the ``.sh`` suffix.
    extension_regex = re.search(r"location\s+~\*\s+\\\.\(([^)]*)\)\$", text)
    assert extension_regex is not None, "the Helm configmap has no static-extension regex to check"
    assert "sh" not in extension_regex.group(1).split("|")

    # Every protected upstream the exact match must leave untouched is still declared.
    protected_locations = (
        "location /api/",
        "location /.well-known/",
        "location /ws",
        "location /mcp",
        "location = /runtime-config.js",
        "\n        location / {",
    )
    for protected in protected_locations:
        assert protected in text, f"the Helm configmap lost protected location {protected!r}"


def test_prod_dockerfile_installer_location_is_exact_match() -> None:
    """The production Dockerfile's heredoc server block publishes the same entry point.

    ``frontend/Dockerfile.prod`` writes its nginx config with
    ``COPY <<'EOF' /etc/nginx/conf.d/default.conf`` instead of a standalone
    file, so the installer block lives inside that heredoc. Its route set is
    smaller than the reference includes (no ``/healthz``, ``/.well-known/``,
    ``/ws``, ``/mcp``, ``robots.txt`` or static-extension regex), so only the
    locations it actually declares are asserted still present - the exact-match
    installer must neither shadow nor be shadowed by them.
    """
    text = _read(_PROD_DOCKERFILE)

    # The block must live inside the heredoc that becomes default.conf, so the
    # shipped image really publishes it rather than a comment mentioning it.
    heredoc_start = text.index("COPY <<'EOF' /etc/nginx/conf.d/default.conf")
    heredoc_end = text.index("\nEOF\n", heredoc_start)
    assert heredoc_start < text.index("location = /install.sh {") < heredoc_end

    assert len(_NGINX_INSTALLER_OPENING.findall(text)) == 1
    # No prefix or regex form, which would behave differently from an exact match.
    assert "location /install.sh" not in text
    assert "location ~ /install.sh" not in text
    assert "location ^~ /install.sh" not in text

    # Every protected upstream the exact match must leave untouched is still declared.
    protected_locations = (
        "location /api/",
        "location = /runtime-config.js",
        "\n    location / {",
    )
    for protected in protected_locations:
        assert protected in text, f"{_PROD_DOCKERFILE} lost protected location {protected!r}"


@pytest.mark.parametrize(
    "config",
    _NGINX_INSTALLER_CONFIGS,
    ids=["fly-nginx", "all-in-one-nginx", "default-nginx", "helm-configmap", "prod-dockerfile"],
)
def test_nginx_installer_redirects_and_refuses_bad_version(config: Path) -> None:
    """Stable and pinned forms redirect to scripts/install.sh; a bad version is refused."""
    block = _nginx_installer_block(config)

    assert "return 302 https://raw.githubusercontent.com/farnalabs/farna-control/main/scripts/install.sh;" in block
    assert "return 302 https://raw.githubusercontent.com/farnalabs/farna-control/bundle-v$arg_version/scripts/install.sh;" in block
    assert "return 400" in block
    assert "X.Y.Z" in block

    # No `version` parameter -> main; a PRESENT but empty `?version=` matches
    # `(^|&)version=` and is then validated (and refused) rather than falling through.
    assert 'if ($args !~ "(^|&)version=")' in block
    version_guard = re.search(r'if \(\$arg_version !~ "([^"]+)"\)', block)
    assert version_guard is not None
    version_pattern = version_guard.group(1)
    assert re.fullmatch(version_pattern, "0.3.329")
    assert re.fullmatch(version_pattern, "0.0.1")
    assert re.fullmatch(version_pattern, "0.3") is None
    assert re.fullmatch(version_pattern, "0.3.329-rc.1") is None
    assert re.fullmatch(version_pattern, "../evil") is None
    assert re.fullmatch(version_pattern, "") is None


@pytest.mark.parametrize(
    "config",
    _NGINX_INSTALLER_CONFIGS,
    ids=["fly-nginx", "all-in-one-nginx", "default-nginx", "helm-configmap", "prod-dockerfile"],
)
def test_nginx_pinned_target_uses_the_bundle_tag_prefix(config: Path) -> None:
    """The nginx redirect uses the same bundle-v<version> tag the release pipeline creates."""
    block = _nginx_installer_block(config)
    installer = _read(_INSTALLER)
    consumer = re.search(r"\$\{RELEASE_TAG#([A-Za-z0-9-]+)\}", installer)
    assert consumer is not None, "scripts/install.sh no longer derives the version from a bundle tag"
    tag_prefix = consumer.group(1)
    assert f"/{tag_prefix}$arg_version/" in block
