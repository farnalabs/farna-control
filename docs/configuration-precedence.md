# Configuration Precedence (Native Single-Install)

How configuration is resolved on a native single-install bundle, and why
the native path has a DIFFERENT precedence mechanism from the Docker
Compose / plain-process deployment path. The two mechanisms are NOT the
same; this page says where each lives and what wins over what.

---

## Native installs (the launcher boot): env > state.json > defaults

On a native install, the launcher composes the bundled-service config
from two credential-free/0600 inputs in the data dir (state.json holds
ports; secrets.json holds generated passwords) and pins the composed
values as a 0600 dotenv file (`config.env`) inside the data dir.
`compose_config` emits eight keys today: `DATABASE_URL` (the app role),
`DATABASE_ADMIN_URL` (the owner role, used for DDL and migrations),
`REDIS_URL`, `FARNA_CONTROL_SYSTEM_DATABASE_URL`, `SAQ_AUTH_USERNAME`,
`SAQ_AUTH_PASSWORD`, `SECRET_KEY` and `FERNET_KEY`. The four URLs are
assembled from `state.json` ports plus `secrets.json` passwords;
`SECRET_KEY`, `FERNET_KEY` and `SAQ_AUTH_PASSWORD` are derived from the
state HMAC key in `secrets.json` with domain separation, and
`SAQ_AUTH_USERNAME` is the fixed login name `admin`. The direct
`Settings(**source())` path (`LauncherConfigSource`) resolves only the three
URL fields in `_COMPOSED_FIELDS`; the four launcher-owned keys reach
`Settings` through the pinned `config.env`, which carries all eight keys.
For those four keys the per-key precedence is operator environment > value
already persisted in `config.env` > launcher-derived value (FAR-2581).

Those eight keys are the composed minimum, not the full contents of
`config.env`. The pinned file can also carry keys that `compose_config` does
not derive:

- the product-analytics opt-in (`FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL`,
  `FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED`, and the launcher-minted
  `FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET`) written by the installers
  when the operator opts in (FAR-2741/FAR-2747). The launcher mints the
  instance secret when an endpoint is configured and nothing supplied one;
- `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`, pointing at the Ed25519 key the
  launcher mints on first boot when no inline key or key file is supplied
  (FAR-2903). An operator-supplied inline
  `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` wins and is never persisted.

These keys follow the same per-key precedence (operator environment > persisted
`config.env` > installer/launcher value). `LauncherConfigSource` does not
resolve them in-process: they reach `Settings` through the pinned dotenv, and
the analytics values are additionally exported to the process environment for
the workers and the consent resolver.

Implementation: `backend/src/farna/launcher/config_source.py`
(`compose_config`, `write_pinned_env_file`). The pin lands through
`farna.settings.pin_env_file`, so every `get_settings()` call in the API,
the SAQ children, and the CLI sees the bundled endpoints.

### Precedence order

1. **Real environment variables** the operator exports in their shell.
   A real env var ALWAYS outranks the pinned file: the pinned dotenv
   source sits between the env source and the field defaults in
   `pydantic-settings` resolution, pinned only for values the operator
   did not set.
2. **The pinned composed config (`config.env` in the data dir)**, whose
   values derive from `state.json` (ports) + `secrets.json` (passwords).
   Editing `state.json` ports or rotating `secrets.json` changes these
   on the NEXT boot.
3. **Field defaults** in `farna.settings` sit below the pinned file.

Practical consequence: exporting `DATABASE_URL` in your shell says
"ignore the bundled Postgres and use mine" (`PG*` client vars are scrubbed
at boot and ambient `DATABASE_URL`/`REDIS_URL` are refused before first
boot per ADR 031 Decisions 2/8, so only intentional exports survive).

## Compose / container deployments: env > secret-manager > defaults

The Compose path has NO pinned config file. Settings come straight from
the container environment (env file, orchestration variables, or a
secrets manager per [deployment-security.md](./deployment-security.md));
pydantic-settings resolves env then defaults. There is no state.json
step, and no launcher scrub: docker-compose's env semantics ARE the
precedence surface.

## settings.py vs settings_resolver.py - two different mechanisms

Do not conflate these; they do NOT share a code path:

- `backend/src/farna/settings.py` is the pydantic-settings `Settings`
  model and the env-resolution machinery (field defaults, env source,
  dotenv support, the pin seam used by the native launcher).
- `backend/src/farna/db/settings_resolver.py` is something DIFFERENT
  ENTIRELY: it resolves ORG-LEVEL runtime state (for example the
  org-wide trigger pause, `org_row_is_paused`) from the database rows -
  a per-request decision layered above Settings, read fresh from Postgres
  on every fire path. It is not part of the precedence order above, but it
  is not env-free either: its `resolve_schema_validator_mode` resolver runs a
  four-level chain (FAR-899) of
  `organisations.settings_json["schema_validator_mode"]` (per-org) →
  `system_config` row (instance-wide) → `FARNA_CONTROL_SCHEMA_VALIDATOR_MODE`
  env var (first-boot seed only) → `lenient`. Note the direction: the
  database wins over the env var once a runtime value exists, which is
  the opposite of the Settings order above.

---

## Cross-Reference

| Topic | Document |
|-------|----------|
| Environment variable reference | [`docs/configuration-reference.md`](./configuration-reference.md) |
| Secrets and key management | [`docs/security/secret-management.md`](./security/secret-management.md) |
| System requirements (install envelopes) | [`docs/system-requirements.md`](./system-requirements.md) |
| Troubleshooting (native bundles) | [`docs/troubleshooting.md`](./troubleshooting.md) |
