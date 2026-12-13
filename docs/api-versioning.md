# API versioning

From 1.0 the Farna Control HTTP API is a stability contract. A self-hosted deployment upgrades between releases, and an integration written against one release keeps working across later minor and patch releases. This page states what that promise covers, how versions are numbered, what counts as a breaking change, and the deprecation window that gives a consumer time to adapt before a breaking change lands.

## The public API surface

The stability contract covers the REST endpoints served under `/api/v1`:

- the documented request shape of each endpoint (path, query and body parameters);
- the documented response shape of each endpoint (the fields and their types);
- the HTTP status codes each endpoint returns; and
- the error response shape.

Not covered by the contract:

- internal Python modules, classes and functions (importing them or calling them directly is not supported);
- the database schema and its migrations;
- internal event names on the run event stream; and
- private preview endpoints (routes presented as a developer-mode preview).

These are implementation detail. They may change in any release, and a consumer that depends on them does so at its own risk.

## Semantic versioning

The product version is `MAJOR.MINOR.PATCH`.

- **MAJOR** increments for a breaking change. A breaking change is never shipped in a MINOR or PATCH release.
- **MINOR** increments for additive change: a new endpoint, a new optional request field, a new response field, or a new status code for a new condition. A MINOR release is backwards compatible with the previous MINOR of the same MAJOR.
- **PATCH** increments for a fix that changes no documented behaviour: a bug fix, a performance improvement, or a security fix. A PATCH release is backwards compatible with the previous PATCH.

## What counts as a breaking change

A change is breaking if an existing, correct request can fail, or an existing response no longer has the shape a consumer relies on. Examples:

- removing or renaming a field in a request or a response;
- removing or renaming an endpoint;
- changing the type of a field (for example a string becoming an integer, or a single value becoming a list);
- changing the status code an endpoint returns for an existing condition;
- tightening validation so a request that was previously accepted is now rejected; and
- changing a documented default value.

Adding a new endpoint, adding an optional request field, adding a response field, or adding a status code for a genuinely new condition is additive, not breaking, and ships in a MINOR release.

## The deprecation window

A breaking change is announced before it is made, and the old surface keeps working while a consumer adapts. The policy is enforced at two levels, both already implemented.

**Product version.** A breaking change is announced at least one MINOR release before it is removed, is never removed in a PATCH release, and is removed only in a MAJOR release. The announcement names the replacement (the endpoint or field to move to) and the last version at which the old shape still worked. The announcement period is at least 90 days between the first release that announces the deprecation and the sunset date at which the old surface stops serving.

**HTTP deprecation headers.** Every response from a deprecated path carries the standard deprecation headers, so a consumer learns about the change at runtime as well as from the release notes:

- `Deprecation: true` marks the path as deprecated;
- `Sunset: <ISO-date>` names the date after which the path stops serving; and
- `Link: <migration-url>; rel="deprecation"` links to the migration guide.

The mechanism is `DeprecationHeaderMiddleware` (`backend/src/farna/api/middleware/deprecation_headers.py`). A path is registered as deprecated by calling `DeprecationHeaderMiddleware.deprecate(path, sunset=..., migration_url=...)` at startup in `backend/src/farna/api/main.py`. The live example is `/api/v1/system-admin/config`, deprecated with `Sunset: 2027-01-01` and the migration guide `/docs/operations/migrations/v1-config-to-admin`.

**Grace period.** For 30 days after the sunset date the path answers `410 Gone` (still carrying `Deprecation: true` and `Sunset`) instead of its old response, giving a consumer that missed the headers a final, explicit signal; after those 30 days the route is removed. A breaking security fix may use a shorter window than 90 days, at the maintainer's discretion.

During the announcement window both the old and the new shape work. The only exception is a status-code change that cannot coexist with the old one; in that case the old status code is kept until the MAJOR release that removes it.

**URL-path majors.** The public surface is served under `/api/v1`. A breaking change is normally expressed by deprecating the affected endpoint or field in place (above), not by minting a new path. When a change is so broad that the old and new shapes cannot coexist under one major, a new URL-path major (`/api/v2`) is introduced and the previous major enters the same deprecation cycle: it stays served, with the headers above, through a minimum 90-day sunset and the 30-day `410 Gone` grace before it is removed. At most two URL-path majors are served at once.

This page is the single authoritative API-versioning policy; `backend/docs/operations/api-versioning.md` redirects here.

## Migration note

Every MAJOR release carries a migration note in its release notes. The note lists each breaking change in that release, the old behaviour, the new behaviour, and how to adapt a consumer. A consumer reads its current version and the target MAJOR's migration note to plan an upgrade.

## Schema freshness

The generated TypeScript types for the API live in `frontend/src/lib/api/schema.ts` and are produced from the backend's OpenAPI document. They are committed to the repository, not generated at deploy time. The CI job named "Schema freshness" is the authority: it regenerates the types from the backend and fails when the committed file differs from what the generator produces. A pull request that changes the API must regenerate the types and commit `frontend/src/lib/api/schema.ts` in the same pull request, or the check fails. The release pipeline also refuses to tag a release unless a green "Schema freshness" job ran on the exact commit being released.

## Before 1.0

Before 1.0 the API is not yet a stability contract. The HTTP API, the request and response shapes, the status codes and the configuration keys can all change between releases with no deprecation window. That is why 1.0 is the line: the stability contract, the semantic versioning above, the deprecation window and the migration note all begin at 1.0.
