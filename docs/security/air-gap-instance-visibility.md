# Air-gap mode: visibility of existing configured instances

Air-gap mode is an instance-level switch for deployments that must run with no
external network dependency. It filters the catalogues that decide what a user
can newly create, and it refuses an execution substrate that would dispatch a
sandbox outside the network perimeter.

This page defines what happens to instances that were already configured
before the mode was turned on. It is the policy behind the readiness report at
`Admin -> Air-gap readiness` (`GET /api/v1/admin/air-gap/readiness`).

## Policy

Existing configured instances are **retained and are never deleted** by turning
the mode on. Their **use is blocked while air-gap mode is ON**: turning the mode
off restores the previous behaviour without recreating anything.

Visibility is per class, and the difference is deliberate:

- **Connector instances and model backends** stay visible in their own
  listings. The mode filters only the creation catalogues, so a stored record
  still lists and still resolves; only its use is refused.
- **Environment profiles** are retained and undeleted but are **omitted from
  `GET /api/v1/environment-profiles` while the mode is ON** — that listing
  offers an execution substrate, and an off-perimeter substrate cannot be
  offered under the mode. A filtered-out profile reappears unchanged when the
  mode is OFF.

Reporting is factual in both modes. The readiness response reports how many
configured instances are incompatible with air-gap mode whether the mode is ON
or OFF, because the count describes configured state, not the switch.

## The three instance classes

Air-gap mode treats three kinds of configured record:

| Class | What counts as incompatible |
|---|---|
| Connector instances | A connector type that is not in the curated in-perimeter connector set (for example GitHub, Slack, Datadog). |
| Model backends | A provider that is not in the curated in-perimeter model-provider set (for example OpenAI, Anthropic, a hosted opencode gateway). |
| Environment profiles | A `provider_type` that is not in the curated in-perimeter substrate set (for example `e2b`). |

The curated sets are the single source of truth in the air-gap capability
registry. A type is in-perimeter only when Farna Control can operate it against a
self-hosted or otherwise operator-controlled endpoint; accepting a `base_url`
override is necessary but not sufficient, because some providers stay
cloud-coupled for licensing or for other services they require.

## Why records are not hidden or deleted

A configured connector instance, model backend or environment profile is
referenced by pipelines, run history and audit records. Hiding or deleting the
record would leave those references unresolved and would rewrite what a past
run actually used. Deleting a record to enforce a forward-looking policy would
also destroy operator configuration that is valid again the moment the mode is
turned off.

So the mode is a **forward-looking control**, not a retroactive cleanup:

- connector-instance and model-backend list and detail reads keep resolving the
  stored record; an environment profile still resolves by id and in detail, but
  its listing omits it while the mode is ON;
- past runs keep resolving the connector, backend and profile they used;
- audit evidence is not invalidated;
- turning the mode off leaves the records unchanged.

Silently invalidating a stored backend, connector instance or profile is never
acceptable. If an operator wants to remove one, that is an explicit action on
the instance itself, not a side effect of the mode.

## How the block applies while the mode is ON

Refusal is enforced at execution time, at the point a stored instance is
resolved for use, for all three classes:

- **Environment profiles**: a profile whose substrate is not in-perimeter is
  refused at sandbox dispatch, before a provider is resolved or a sandbox is
  created. The pipeline dispatch boundary and the environment-profile sandbox
  test both refuse it, naming the offending provider type and the in-perimeter
  alternatives; the two surfaces word the refusal slightly differently, but keep
  the same vocabulary.
- **Connector instances**: resolving a retained connector whose type is not
  in-perimeter (`ConnectorHub.get`) refuses it before it is returned. The run
  fails with a clear node error that names the connector, its type and the
  remediation; it does not surface as an uncaught server error.
- **Model backends**: resolving a retained backend (`ModelBackendHub.get` and
  `get_with_rotation`) refuses it before it is returned when its provider is
  not in-perimeter. A cloud fallback selected by rotation is refused the same
  way. The refusal is a typed backend-unavailable error, so the model/agent
  path reports a clear failure rather than an uncaught server error.

In every case the record is still retained and never deleted: connector
instances and model backends stay listed, while an incompatible environment
profile is omitted from its listing but still resolves by id and reappears when
the mode is OFF. The code catalogue surfaces remain filtered as well, so the
retained cloud types and providers are
not offered when new configuration is created, and an integration primitive
that needs a non-in-perimeter connector type is refused on library import.

The readiness report is the operator's inventory of what remains configured but
is incompatible. It reports aggregate counts only, with no instance ids, names
or configuration, so it can be read safely by the same `org.config` viewer role
that reads the catalogue.

## OFF mode

When air-gap mode is OFF, the catalogues, listings and dispatch behaviour are
unchanged. The readiness report still returns the incompatible counts so an
operator can see, before turning the mode on, how many configured instances
would become unusable. No listing is modified by reading the report.

## Related

- `docs/security/bundled-runner-operator-guide.md` covers the air-gapped
  installation and no-egress environment profile setup.
- The air-gap readiness view is read-only. The mode itself is the instance
  runtime-config key `FARNA_CONTROL_AIR_GAP_MODE`, set by a system
  administrator on the Runtime Config page.
