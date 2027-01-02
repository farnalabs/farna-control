"""Air-gapped mode: instance toggle, curated capability registry, filtering.

FAR-1784. Air-gapped mode is an instance-level switch that hides catalogue
entries which cannot operate inside the perimeter (a self-hosted or otherwise
operator-controlled network with no dependency on a vendor-hosted cloud API).

Capability is CURATED from each connector's implementation — never inferred
from the presence of a ``base_url`` config key alone, because several
connectors accept an override while still only supporting a vendor-hosted API.
The registry below is the single source of truth; the structural guard in
``tests/unit/core/test_air_gap_registry.py`` fails if a category silently loses
its last capable entry, or if a category with no capable entry is not listed in
``AIR_GAP_KNOWN_GAPS``, or if a mapped identifier is not present in its source
registry (the hub's buildable set / the model-provider vocabulary).

The toggle lives in the process-global runtime-config store
(``store._KEY_CONFIG``) so an admin override is hot-reloadable. The store is
in-memory and per-process, so this is an instance setting with no migration and
no change to the anonymous connector catalogue's auth contract.

Filtering is instance-level. It applies to the *catalogue* surfaces (which
connector types / model providers a user can newly create) and to the
environment-profile listings that offer an execution substrate (the profiles
list and the runners read model). Already-created connector instances and model
backends are never hidden by this slice: hiding a provider must not invalidate a
stored backend. A stored environment profile on a substrate the mode rejects is
likewise not deleted or invalidated — it is omitted from those listings while
the mode is on and reappears when it is off.

Execution-time refusal (FAR-2978). Retaining a record is not the same as
permitting its use. While the mode is on, resolving a stored instance refuses it
BEFORE use when its capability is not in-perimeter: ``ConnectorHub.get`` refuses
a connector whose type is not in ``AIR_GAP_CAPABLE_CONNECTOR_TYPES``, and
``ModelBackendHub.get`` / ``get_with_rotation`` refuse a backend (including a
fallback they would return) whose provider is not in
``AIR_GAP_CAPABLE_MODEL_PROVIDERS``. The record itself stays visible and
undeleted; only its use is blocked, and turning the mode off restores use
without recreating anything. The two predicates and refusal messages below are
the single shared policy both hubs call, so the message and the membership test
cannot drift apart.

``GET /api/v1/admin/air-gap/readiness`` reports the same curated registry per
category (what the instance CAN offer in-perimeter, never what is configured).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from farna.core.runtime_provider import RuntimeProviderError

if TYPE_CHECKING:
    from farna.core.model_backend_presets import ModelBackendPreset

#: Runtime-config store key holding the instance air-gap switch. Registered in
#: ``farna.core.runtime_config.store._KEY_CONFIG`` as hot-reloadable with
#: ``farna.core.air_gap:is_air_gap_mode_enabled`` as its consumer.
AIR_GAP_MODE_KEY = "FARNA_CONTROL_AIR_GAP_MODE"

#: Strict parsing: only these case-insensitive spellings enable the mode.
#: Everything else (including "", "false", "0", "no", "off", " true ") disables.
_ENABLED_VALUES: frozenset[str] = frozenset({"true", "1", "yes", "on"})


class AirGapProbeRefusedError(RuntimeProviderError):
    """Air-gap mode refused an E2B sandbox probe for a retained sandbox (FAR-2977).

    The ONE typed refusal every probe seam raises — ``node_runner``'s post-run
    probes (log tail, file read / write / stat / list) and ``evidence``'s no-op
    evidence probe (``_e2b_run_command`` / ``_e2b_list_files``) — so no external
    contact can escape the air-gap promise for a retained sandbox.

    Subclasses :class:`RuntimeProviderError` — the runtime-provider failure base
    those seams already raise for a missing/failed provider — so every existing
    ``RuntimeProviderError`` handler catches it unchanged and it is still a
    typed runtime failure, never a generic one. Raised by
    :func:`refuse_e2b_probe_when_air_gapped` BEFORE a provider is built or an
    SDK call is issued, because an E2B probe reaches the vendor-hosted sandbox
    API — external contact the air-gap promise forbids.

    The message names the operation, the retained sandbox reference and the
    remediation (destroy the retained sandbox, or turn air-gap mode off).
    Publishes its own class name via ``type(exc).__name__``; ``LEGACY_ALIASES``
    maps it to the stable ``sandbox.probe_refused`` code so a surfaced refusal
    never collapses to ``harness.unknown``.
    """

    def __init__(self, *, operation: str, sandbox_ref: str | None, provider_type: str | None) -> None:
        self.operation = operation
        self.sandbox_ref = sandbox_ref
        self.provider_type = provider_type
        route = provider_type or "e2b"
        super().__init__(
            f"Air-gap mode is enabled; refusing the {operation} probe for retained E2B sandbox '{sandbox_ref or '<unknown>'}'. The E2B route '{route}' contacts the vendor-hosted sandbox API, which is outside the network perimeter. Destroy the retained sandbox, or turn air-gap mode off, to probe it."
        )


#: Connector types that can operate against a self-hosted / in-perimeter
#: service. Every id is verified against its implementation below; each entry
#: must also be in ``buildable_connector_type_ids()`` (guard test).
AIR_GAP_CAPABLE_CONNECTOR_TYPES: frozenset[str] = frozenset(
    {
        # Local / generic transports: filesystem and shell have no network
        # dependency at all; the REST connector has no built-in host and
        # requires a tenant-supplied ``config_json.base_url``.
        "filesystem",
        "shell",
        "rest",
        # Forges with a first-class self-hosted target: Gitea is self-hosted
        # only (default codeberg.org is a public instance of the same API);
        # Forgejo is the Gitea-API-compatible fork with the same self-hosted
        # target (default codeberg.org); GitLab takes a self-managed ``base_url``; GitLab CI targets that same
        # self-managed GitLab. GitHub and GitHub Actions are EXCLUDED even
        # though they accept ``config_json.base_url`` for GitHub Enterprise
        # Server (FAR-1762): FAR-1784 states explicitly that ``base_url``
        # support is necessary but NOT sufficient, and names GHES as the worked
        # example — it supports ``base_url`` while remaining cloud-coupled for
        # licensing and Actions, so it cannot run fully in-perimeter.
        "gitea",
        "forgejo",
        "gitlab",
        "gitlab_ci",
        # Self-hosted CI servers: each takes an instance ``base_url`` (defaults
        # are loopback: Woodpecker requires one, Jenkins/TeamCity default to
        # localhost).
        "woodpecker",
        "jenkins",
        "teamcity",
        # Issue trackers with self-hosted support: Jira accepts a self-hosted
        # Server/Data Center API ``base_url``; YouTrack requires one; Plane is
        # built for self-hosted / air-gapped use with a required API root
        # (FAR-1767).
        "jira",
        "youtrack",
        "plane",
        # Self-hosted quality / automation services: SonarQube's default is a
        # loopback server; n8n's default is a loopback self-hosted instance.
        "sonarqube",
        "n8n",
        # Self-hosted observability: Grafana's default is a loopback server.
        "grafana",
    }
)

# Notable exclusions, each verified against the implementation:
# - github / github_actions_ci: accept ``config_json.base_url`` for GitHub
#   Enterprise Server (FAR-1762) but are not in-perimeter — FAR-1784 is explicit
#   that ``base_url`` support is necessary but NOT sufficient, citing GHES,
#   which stays cloud-coupled for licensing and Actions.
# - onepassword: the connector talks to a 1Password Connect server, but Connect
#   requires a 1Password cloud account for provisioning and sync, so it is not a
#   standalone in-perimeter secrets manager.
# - bitbucket: hardcodes https://api.bitbucket.org/2.0 (Bitbucket Cloud);
#   Bitbucket Server/Data Center uses a different API this connector lacks.
# - azure_repos / azure_pipelines / azure_key_vault: hardcode dev.azure.com /
#   Azure-hosted endpoints; there is no Azure DevOps Server / on-prem path.
# - slack / microsoft_teams / discord: fixed vendor-hosted APIs (slack.com,
#   graph.microsoft.com, discord.com) with no self-hosted target.
# - datadog / pagerduty / opsgenie / snyk / codeclimate: fixed vendor APIs.
# - linear / monday / shortcut / trello / asana / notion / sharepoint /
#   dropbox_paper / npm / pypi: fixed SaaS or public-registry endpoints.
# - sentry: cloud-only per this slice's brief; its ``base_url`` is not treated
#   as a supported self-hosted deployment path here.
# - confluence: builds ``https://{instance}`` only (no ``base_url``); a
#   supported self-hosted Data Center target is not established in this code.
# - ticket-tracker: routes to github (GHES-capable) OR trello (cloud-only), so
#   the router as a whole has no in-perimeter guarantee; excluded
#   conservatively.

#: Model providers that run against an operator-controlled endpoint. Each maps
#: to a loopback default in ``model_backend_hub._OPENAI_COMPATIBLE_BACKENDS``
#: and needs no API key (``_NO_CREDENTIALS_REQUIRED_PROVIDERS``), so it can run
#: on the same network as the instance. Cloud adapters (openai, anthropic,
#: gemini, deepseek, groq, ...) are excluded even where they accept a
#: ``base_url`` proxy override.
AIR_GAP_CAPABLE_MODEL_PROVIDERS: frozenset[str] = frozenset(
    {
        "jan",
        "llamacpp",
        "lm_studio",
        "localai",
        "ollama",
        "tgi",
        "vllm",
    }
)

#: Environment-profile ``provider_type`` values whose execution substrate runs
#: inside the customer's own perimeter. Vocabulary verified against
#: ``farna.db.models.environment_profile.PROVIDER_TYPES`` (the model CHECK's
#: single source of truth; the registry guard test pins this set against it):
#:
#: - ``runner_docker`` — the Bundled Runner: a Docker container on the
#:   operator's own engine (local socket or ``DOCKER_HOST``); no vendor API.
#: - ``kubernetes`` — ``KubernetesRuntimeProvider`` against the operator's
#:   cluster (operator-supplied kubeconfig / in-cluster service account); no
#:   vendor API.
#: - ``local`` — ``LocalRuntimeProvider`` executes commands inside an OS
#:   process sandbox (MXC) on the host running the instance: no network
#:   dependency and no credential at all (the sandbox denies network by
#:   default). NOT a test/dev-only shim and not a bare host-process fallback:
#:   ``build_hub`` always registers it, it requires an explicit
#:   ``config_json.sandbox.engine`` setting plus a discovered executor (failing
#:   closed otherwise), and its module docstring names single-VPS / self-hosted
#:   deployments as genuine targets.
#: - ``local_docker`` — the deprecated compatibility alias of ``runner_docker``
#:   (``LocalDockerRuntimeProvider`` delegates to the same
#:   ``DockerRuntimeProvider``, and the hub resolves the type to it). It remains
#:   an accepted stored value in the model vocabulary and is in-perimeter for
#:   the same reason ``runner_docker`` is, so excluding it would hide a
#:   customer-operated substrate.
#:
#: Excluded: ``e2b`` — ``E2BRuntimeProvider`` dispatches to the vendor-hosted
#: E2B sandbox API (``FARNA_CONTROL_E2B_API_KEY``); the substrate is outside the
#: perimeter and cannot run air-gapped.
AIR_GAP_CAPABLE_PROVIDER_TYPES: frozenset[str] = frozenset(
    {
        "local",
        "local_docker",
        "runner_docker",
        "kubernetes",
    }
)

#: Capability grouped by the eight registration categories the air-gap
#: readiness surface reports on (see ``GET /api/v1/admin/air-gap/readiness``).
#: ``models`` maps model-provider ids; every other category maps connector-type
#: ids. A category is either non-empty or named in ``AIR_GAP_KNOWN_GAPS``.
AIR_GAP_CATEGORIES: dict[str, frozenset[str]] = {
    "forge": frozenset({"gitea", "forgejo", "gitlab"}),
    "ci": frozenset({"woodpecker", "jenkins", "teamcity", "gitlab_ci"}),
    "issues": frozenset({"jira", "youtrack", "plane"}),
    "quality": frozenset({"sonarqube"}),
    "secrets": frozenset(),
    "observability": frozenset({"grafana"}),
    "models": AIR_GAP_CAPABLE_MODEL_PROVIDERS,
    "notifications": frozenset(),
}

#: Categories with no capable entry, each with the short reason surfaced to an
#: operator. The guard test requires this to exactly match the empty categories
#: in ``AIR_GAP_CATEGORIES`` — adding a gap here while entries exist fails.
AIR_GAP_KNOWN_GAPS: dict[str, str] = {
    "secrets": (
        "No standalone in-perimeter secrets connector type: the only secrets connector is 1Password Connect, "
        "which requires a 1Password cloud account for provisioning and sync, so it is not standalone in-perimeter. "
        "OpenBao is part of the sovereign reference stack but has no connector type in this registry yet."
    ),
    "notifications": (
        "No in-perimeter notification CONNECTOR TYPE exists in this registry: the Slack, Microsoft Teams, Discord, "
        "PagerDuty and Opsgenie connector types all target vendor-hosted APIs. The notifier's SMTP email leg is "
        "self-hostable (the operator supplies smtp_host, including a self-hosted relay) but it is a notifier channel, "
        "not a connector type, so it sits outside this connector catalogue."
    ),
}


def connector_type_is_air_gap_capable(value: object) -> bool:
    """Return True when a connector type is in the curated in-perimeter set.

    Connector implementations expose :class:`ConnectorType`; accepting the
    enum's canonical ``.value`` here avoids comparing a string representation
    such as ``"ConnectorType.GITHUB"`` with the registry's ids.
    """
    try:
        from farna.connectors.base import ConnectorType

        if isinstance(value, ConnectorType):
            value = value.value
        return str(value).strip().lower() in AIR_GAP_CAPABLE_CONNECTOR_TYPES
    except (TypeError, ValueError):
        return False


def model_provider_is_air_gap_capable(value: object) -> bool:
    """Return True when a model provider is in the curated in-perimeter set."""
    try:
        return str(value).strip().lower() in AIR_GAP_CAPABLE_MODEL_PROVIDERS
    except (TypeError, ValueError):
        return False


def connector_air_gap_refusal_message(connector_name: str, connector_type: object) -> str:
    """Return the refusal message for a connector that cannot run in air-gap mode.

    Pure message construction (no mode check): the callers decide whether to
    refuse and raise it as a typed error. The message names the connector and
    the remediation.
    """
    canonical = getattr(connector_type, "value", str(connector_type)).strip().lower()
    return f"Air-gap mode is enabled, but connector '{connector_name}' uses connector type '{canonical}', which is not air-gap capable: it operates outside the network perimeter. Bind the node to an in-perimeter connector type, or turn air-gap mode off."


def model_backend_air_gap_refusal_message(backend_name: str, provider: object) -> str:
    """Return the refusal message for a model backend that cannot run in air-gap mode.

    Pure message construction (no mode check): the callers decide whether to
    refuse and raise it as a typed error. The message names the backend and the
    remediation.
    """
    canonical = str(provider).strip().lower()
    return f"Air-gap mode is enabled, but model backend '{backend_name}' uses model provider '{canonical}', which is not air-gap capable: it calls a vendor-hosted endpoint outside the network perimeter. Bind the agent to an in-perimeter model backend, or turn air-gap mode off."


def is_air_gap_mode_enabled() -> bool:
    """Return True when the instance air-gap toggle is on.

    Reads the hot-reloadable runtime-config key, so an admin override takes
    effect without a restart. The store is per-process: web and worker each
    read their own copy, so deployments needing cross-process consistency
    should set ``FARNA_CONTROL_AIR_GAP_MODE`` in the environment instead.
    """
    # Imported lazily to keep this module a leaf: the store imports logging and
    # os only, but keeping the toggle module import-light avoids any risk of a
    # cycle once more consumers import air_gap from the route layer.
    from farna.core.runtime_config.store import get_runtime_config_store

    raw = get_runtime_config_store().get(AIR_GAP_MODE_KEY)
    if raw is None:
        return False
    return raw.lower() in _ENABLED_VALUES


def _is_e2b_probe_route(provider_type: str | None) -> bool:
    """True for the legacy / profile-less (``None``) or explicit ``"e2b"`` route.

    The two provider types that reach a probe seam are ``e2b`` and
    ``kubernetes``; only the E2B route contacts the vendor-hosted sandbox API.
    The constant lives in ``runner_capacity`` and is imported lazily so this
    module stays a leaf (no import-time coupling to the engine).
    """
    from farna.core.runner_capacity import RUNNER_PROVIDER_E2B

    return not provider_type or provider_type == RUNNER_PROVIDER_E2B


def refuse_e2b_probe_when_air_gapped(operation: str, sandbox_ref: str | None, provider_type: str | None) -> None:
    """Refuse an E2B-route sandbox probe while air-gap mode is on (FAR-2977).

    The ONE guard every probe seam calls (``node_runner`` post-run probes and
    ``evidence``'s no-op evidence probe), so no external contact can escape the
    air-gap promise for a retained sandbox. Semantics:

    * Air-gap OFF -> returns immediately; the pre-FAR-2977 behaviour is
      byte-for-byte unchanged.
    * A non-E2B route (a ``kubernetes`` / ``runner_docker`` profile) -> returns
      immediately; only the E2B route contacts the vendor-hosted API.
    * Air-gap ON + the E2B route (legacy ``None`` / ``"e2b"``) -> raises
      :class:`AirGapProbeRefusedError` BEFORE the caller builds a provider or
      issues an SDK request.

    The toggle is read at CALL time (never import time), so an admin override
    takes effect on the next probe without a restart.
    """
    if not _is_e2b_probe_route(provider_type):
        # A profile-declared, in-perimeter provider (kubernetes / docker) never
        # reaches the vendor-hosted E2B API, so its probes are unaffected.
        return
    if not is_air_gap_mode_enabled():
        return
    raise AirGapProbeRefusedError(operation=operation, sandbox_ref=sandbox_ref, provider_type=provider_type)


def ordered_connector_type_ids() -> list[str]:
    """The connector-type catalogue shared by the REST and MCP surfaces.

    Ordering (unchanged from FAR-1764): enum declaration order first, then any
    hub-native/plugin id absent from the enum, alphabetically. When air-gap
    mode is on the ordered catalogue is filtered to
    ``AIR_GAP_CAPABLE_CONNECTOR_TYPES``, preserving that order; when it is off
    the list is byte-identical to the pre-FAR-1784 catalogue.
    """
    # Lazy imports: the hub and the connector base are a heavier graph than this
    # leaf module, and both surfaces call this helper only at request time.
    from farna.connectors.base import ConnectorType
    from farna.core.connector_hub import buildable_connector_type_ids

    buildable = buildable_connector_type_ids()
    ordered: list[str] = [connector_type.value for connector_type in ConnectorType if connector_type.value in buildable]
    ordered += sorted(buildable - set(ordered))
    if not is_air_gap_mode_enabled():
        return ordered
    return [type_id for type_id in ordered if type_id in AIR_GAP_CAPABLE_CONNECTOR_TYPES]


def filter_model_provider_presets(presets: Sequence[ModelBackendPreset]) -> Sequence[ModelBackendPreset]:
    """Return ``presets`` unchanged when air-gap is off, else only capable providers.

    ``Sequence`` (not ``list``) so the caller's typed list keeps its element
    type without a cast; the input order is preserved.
    """
    if not is_air_gap_mode_enabled():
        return presets
    return [preset for preset in presets if preset.provider in AIR_GAP_CAPABLE_MODEL_PROVIDERS]


def filter_model_provider_ids(providers: Iterable[str]) -> list[str]:
    """Return ``providers`` (order preserved) filtered to capable providers.

    Used for the presets endpoint's ``base_url_providers`` list; it never
    mutates the source capability map and never changes the provider
    vocabulary used to validate stored backends.
    """
    if not is_air_gap_mode_enabled():
        return list(providers)
    return [provider for provider in providers if provider in AIR_GAP_CAPABLE_MODEL_PROVIDERS]


def provider_type_is_air_gap_capable(value: str) -> bool:
    """Return True when an environment-profile ``provider_type`` is in-perimeter.

    The pure predicate: it answers only "does this substrate run inside the
    customer's perimeter", never "is the mode on". Consumers that must honour
    the switch use :func:`air_gap_provider_type_filter`, so the mode decision
    has exactly one home and every consumer agrees.

    Case/whitespace-insensitive to match the provider hub's own normalisation
    of the stored value.
    """
    return value.strip().lower() in AIR_GAP_CAPABLE_PROVIDER_TYPES


def air_gap_provider_type_filter() -> frozenset[str] | None:
    """The provider-type allowlist for every environment-profile read.

    ``None`` when air-gap mode is off — callers pass it straight through as
    "no filter", so listings are byte-identical to the pre-FAR-1784 behaviour.
    When the mode is on it is ``AIR_GAP_CAPABLE_PROVIDER_TYPES``: ONE set, used
    by every consumer (the profiles list and the runners read model), so no
    surface can drift from another. Callers apply it in the query before
    pagination (never fetch-all-and-filter), so ``total`` stays coherent.
    """
    if not is_air_gap_mode_enabled():
        return None
    # Derived THROUGH the predicate so the registry and the capability answer
    # cannot disagree: any future normalisation change in
    # ``provider_type_is_air_gap_capable`` lands in the filter automatically.
    return frozenset(provider_type for provider_type in AIR_GAP_CAPABLE_PROVIDER_TYPES if provider_type_is_air_gap_capable(provider_type))
