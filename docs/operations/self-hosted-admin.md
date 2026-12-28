# Self-Hosted Admin Operations

**Audience:** Platform engineers and SREs operating a self-hosted Farna Control
instance. This guide covers emergency administrative procedures that require
direct infrastructure access – beyond what the application API or admin UI
provides.

**Prerequisite reading:**
- `docs/deployment.md` – base deployment reference
- `docs/deployment-security.md` – security hardening baseline
- `docs/security/secret-management.md` – key management and rotation
- `docs/operations/backup.md` – backup/restore procedures
- `docs/operations/admin-bypass.md` – LangGraph checkpoint bypass procedures
- `docs/configuration-reference.md` – all env vars reference
- `docs/system-requirements.md` – hardware and platform requirements
- `docs/upgrade-process.md` – upgrade and rollback procedures

---

## 1. Overview

Self-hosted deployments give the operator full control over the infrastructure
stack, including direct database access, filesystem access, and environment
variable management. This power is necessary for emergency recovery but comes
with significant responsibility – every bypass step documented here **skips
application-layer validation and audit logging**.

### When to Use This Guide vs. File a Support Issue

| Situation | Do this |
|-----------|---------|
| A pipeline run is stuck and `POST /api/v1/runs/{id}/cancel` cannot recover it | Follow `docs/operations/admin-bypass.md` |
| An admin user forgot their password | **Reset via `farna-control users reset-password`** (§2) |
| An existing install has no system admin (created before the first-admin change) | **Grant via `farna-control users grant-system-admin <email>`** (§2.5) |
| `SECRET_KEY` was rotated and all sessions are invalid | Restart services – sessions re-negotiate (§3.1) |
| `FERNET_KEY` was rotated and credentials fail to decrypt | Re-enter credentials under the new key; `farna-control restore --previous-fernet-key` does not recover a lost key (§3.2) |
| Both `SECRET_KEY` and `FERNET_KEY` are lost | **You cannot recover encrypted data** – restore from backup (§4) |
| You cannot authenticate to the admin UI to debug a configuration issue | Local auth bypass (§5) |
| You suspect a bug in the application | File a GitHub issue – do not modify the database |
| You want to add a feature or modify schema | Do not manually DDL – write a migration |
| Data corruption, security incident, or tenant breach | Follow `docs/security/incident-response-playbook.md` |

### Guiding Principle

> **Prefer the application API and CLI commands over direct database access.**
> Only reach for a bypass procedure when the normal path is unreachable (lost
> credentials, corrupt configuration, crashed service).

---

## 2. Admin Password Reset

If a local admin is locked out (forgotten password, lost SSO provider, corrupt
user record), use the supported CLI path first:

```bash
# Native single-install: resolves the bundled database from the launcher data dir.
farna-control users reset-password admin@example.com

# Docker Compose / self-hosted: resolves DATABASE_URL from the environment.
DATABASE_URL=... farna-control users reset-password admin@example.com
```

The command prompts for the new password (or accepts `--password`), refuses
break-glass accounts, and invalidates the account's refresh-token families.
Access JWTs already issued remain valid until they expire. Add `--force` when
`FARNA_CONTROL_USERS` is set, and `--data-dir <dir>` when the launcher data dir is not
the default.

If the CLI is unavailable, reset the hash directly in the database. Identity
lives in `accounts`; org-role membership lives in `org_memberships`.

### 2.1 Identify the Admin Account

```sql
SELECT a.id, a.email, om.role, om.organisation_id
FROM accounts a
JOIN org_memberships om ON om.account_id = a.id
WHERE om.role = 'admin'
  AND om.deactivated_at IS NULL
  AND a.active
  AND a.kind = 'human'
ORDER BY a.email;
```

### 2.2 Generate a bcrypt Password Hash

```bash
# Generate a bcrypt hash using python directly:
python3 -c "
import bcrypt
password = b'<new-temporary-password>'
hashed = bcrypt.hashpw(password, bcrypt.gensalt(rounds=12))
print(hashed.decode())
"
```

### 2.3 Update the Password

```sql
UPDATE accounts
SET password_hash = '<bcrypt-hash-from-step-2>',
    must_change_password = TRUE
WHERE id = '<admin-account-uuid>';
```

### 2.4 Verify

1. Log in via the admin UI or API with the new password.
2. The `must_change_password` flag forces a change on next login.
3. If SSO is the primary auth method, also re-enable the IdP provider in
   admin settings before logging out.

> ⚠️ The direct database path does not invalidate existing sessions. The CLI
> path signs out refresh-token families but does not revoke access JWTs that
> have already been issued. If the reset is part of a security incident, rotate
> `SECRET_KEY` and restart services to invalidate all outstanding JWTs (see §3.1).

### 2.5 First-Run Admin and the System-Admin Flag

Farna Control makes the first human account on an installation the organisation
`admin` **and** the instance-wide `is_system_admin` flag, whatever its email
address. That holds whether the account is created through the browser first-run
setup screen or seeded through `FARNA_CONTROL_USERS` / `farna-control users add`.
A later human account keeps the legacy rule - the `admin` org role only for the
literal `admin` address (or the seeder's built-in first-party admin address),
otherwise `runner` - and is never automatically made a system admin. The demo
account is excluded: it is created without the system-admin flag, and the
recovery command below refuses it.

**Existing installs are not backfilled.** An install created before this rule can
end up with an org admin but no system admin at all: the first-human grant
applies only to an account created after the change, and no boot-time migration
promotes an existing account. Grant the flag explicitly:

```bash
# Native single-install: resolves the bundled database from the launcher data dir.
farna-control users grant-system-admin admin@example.com

# Docker Compose / self-hosted: resolves DATABASE_URL from the environment.
DATABASE_URL=... farna-control users grant-system-admin admin@example.com
```

The command sets `accounts.is_system_admin` and records a `user_system_admin_granted`
audit event on the org audit chain. It refuses an unknown email, service
accounts (which can never hold the flag), and the demo user; it is idempotent
(re-running on an existing system admin reports the state and records nothing
new). The CLI command is grant-only: there is no CLI revoke command. A current
system admin can grant or revoke the flag in the admin users surface
(`PUT /api/v1/admin/users/{user_id}/system-admin`), which refuses a revoke that
would leave zero active, non-break-glass human system admins and refuses
service, break-glass and demo accounts. When an install has no system admin, the CLI
command remains the recovery path. `farna-control users list` shows a
`system_admin` column so you can confirm the state.

An organisation admin who is not a system admin cannot reset the password of,
change the role of, deactivate or reactivate a system admin account (`403`), and
SCIM cannot modify one (see the
[SCIM provisioning guide](../scim/provisioning.md#protected-accounts)).

The flag is read from the JWT at login, so the operator's **current** access
token still carries the previous value until the next sign-in or token refresh:
login mints the token from the account row, and the refresh endpoint re-reads
the live `is_system_admin` flag and issues a new access token carrying it.

If `FARNA_CONTROL_USERS` is set — the common Docker / bootstrap case — the
command refuses before writing anything; pass `--force` to proceed, exactly as
with `users add` and `users reset-password`. Add `--data-dir <dir>` when the
launcher data dir is not the default.

### 2.6 Invitations and Accounts Shared Between Organisations

An account is shared by every organisation it belongs to, and so is its password.

**Accepting an invitation.** A new person chooses a password. Someone who
already has an account must show it is theirs: enter its current password on the
accept page, or accept while signed in as that account. Otherwise the request is
refused (`403`), and repeated wrong passwords count towards the same lockout as
sign-in. An existing single sign-on or SCIM account cannot accept an invitation
at all (`409`), and another organisation's single sign-on refuses it too (see
below). Another organisation can add it through its own SCIM provisioning, as long
as the account has no local password; the user then signs in as before and
switches organisation. A local account that has no password can only accept while
signed in as it. "Signed in" means a current browser session: a signed-out or revoked session
does not count.

**Linking single sign-on to an existing account.** A sign-in through an
organisation's provider links to (or relinks) an existing account only when every
membership of that account, removed ones included, is in the provider's
organisation. An account that also belongs elsewhere keeps working with the
identity already linked to it, but cannot be linked to a new one. An account with
no memberships is only accepted with its already linked identity. Privileged
accounts (system admin, break-glass) additionally need that identity to be linked
already, and single sign-on never reactivates their deactivated membership.

"Already linked" means the same identity from the same provider. The link records
which provider made it (the provider's database row, or the environment-variable
provider), so another provider asserting the same identity is not accepted.
Deleting a provider and creating it again makes a new provider. A refused sign-in shows the generic sign-in failure, is recorded as
`sso_link_refused` in the provider organisation's audit log, and leaves any
pending invitation unused. Such a user signs in the way they did before.

**Upgrade note: links made before the provider was recorded.** Existing links do
not say which provider made them, and the upgrade does not guess.

- A user whose memberships are all in one organisation needs to do nothing: their
  next single sign-on records the provider.
- A system admin or break-glass account keeps single sign-on only if all of these
  hold at its next sign-in: the install has exactly one organisation (the two
  built-in reserved organisations do not count, the demo organisation does); there
  is exactly one provider of that protocol (database and environment-variable
  providers together; an `FARNA_CONTROL_OIDC_PROVIDERS` entry copied into the
  database at boot counts once); and a database provider has not been created or
  changed (any edit, including a rename) since the account last signed in. An
  account that also belongs to a second organisation is in the same position.
- Anyone else who is refused signs in with their password. If they have none, set
  one with `farna-control users reset-password <email>` (section 2.5 describes the
  `--force` and `--data-dir` options; break-glass accounts are refused).

To restore single sign-on for a refused account, first confirm which provider the
person really uses, then record it with a database owner connection:

```sql
UPDATE accounts
   SET sso_provider_key = 'db:' || sso_providers.id
  FROM sso_providers
 WHERE sso_providers.provider_id = 'your-provider-slug'
   AND accounts.email = 'person@example.com';
```

A mistyped slug or email updates no row (`UPDATE 0`). For an
environment-variable provider set the value to `'env:saml'` or
`'env:oidc:your-provider-slug'`. The identity the provider asserts must still
match the one already stored for the account.

**Changing a provider withdraws privileged links.** Editing a provider's client
ID, discovery URL, metadata URL, metadata XML or SP entity ID (a SAML metadata
or certificate update included) withdraws single sign-on from every system admin
and break-glass account linked through it. So does creating or deleting a provider
for such an account whose link predates the recorded provider. The link is marked
`revoked`, the provider's audit event lists the accounts, and nothing re-binds it
at sign-in: sign in with the password and restore it with the statement above.
Rotating only the client secret changes nothing. This covers configuration stored
in Farna Control only. Whoever controls the server behind an unchanged metadata or
discovery URL can change what it serves without any link being withdrawn, and
changes to environment-variable providers are not tracked, so link a privileged
account only through a provider whose administrators you trust with that account.

**Upgrade note: accounts already in two or more organisations.** A password
user in this position cannot move to single sign-on and keeps using the
password. A single sign-on user stays with the provider linked last before the
upgrade and can no longer switch to another organisation's provider (and, per the
note above, needs the provider recorded by an operator). There is no
route that unlinks an identity, so if that provider stops asserting the same
identity (a new subject, provider slug or SAML entity id, or a deleted and
recreated provider), a system admin who
belongs to one of the user's organisations has to reset the password so that the
user can sign in with it.

**Resetting passwords.** An organisation admin can reset the password of an
account that belongs only to their organisation. Once the account has a
membership in any other organisation (including a removed one), only a system
admin can reset it (`403` otherwise). In the same way, only a system admin can
use "create user" to set a password on a passwordless account that already
exists.

**If a member has no password and cannot accept an invitation,** an admin who is
allowed to reset their password does so; they then enter that temporary password
on the accept page. An account with no memberships at all can be set up by a
system admin.

---

## 3. Key Recovery

### 3.1 Lost `SECRET_KEY`

Rotating `SECRET_KEY` invalidates all existing JWT sessions but does **not**
affect encrypted data at rest (that uses `FERNET_KEY`). Recovery is simple:

1. Generate a new key: `openssl rand -base64 32`
2. Set `SECRET_KEY` in the environment.
3. Restart Farna Control services.
4. All users (including admin) must re-authenticate.

**No data is lost.** Sessions are ephemeral – users log back in.

### 3.2 Lost `FERNET_KEY`

**This is a data-loss scenario.** `FERNET_KEY` encrypts connector credentials,
webhook secrets, and model backend API keys at rest. If the key is lost:

1. **Do not restart services** – the application will refuse to start if
   `FERNET_KEY` is absent, but running instances will continue to work with
   cached decrypted credentials in memory.
2. **If the key file was deleted but the process is still running**, recover
   it from `/proc/<pid>/environ` or the process environment if it was
   injected as an env var:
   ```bash
   # Requires root or same-user access
   cat /proc/<modulo-pid>/environ | tr '\0' '\n' | grep FERNET_KEY
   ```
3. **If the key is truly unrecoverable**:
   - Any encrypted credential will fail to decrypt on next access.
   - You must rotate every stored credential (re-create API keys, webhook
     secrets, connector tokens) and re-enter them under the new key via the
     admin UI.
   - Checkpoint blobs encrypted with the old key are **unrecoverable**
     unless you have a backup (see §4).
4. **Always store a backup copy of `FERNET_KEY`** in a separate vault,
   password manager, or offline storage – never only in the running
   environment.

### 3.3 Key Rotation Best Practice

```bash
# Generate new keys while keeping old values
NEW_SECRET_KEY=$(openssl rand -base64 32)
NEW_FERNET_KEY=$(python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")

# Update environment and restart for SECRET_KEY
export SECRET_KEY="$NEW_SECRET_KEY"
```

For `FERNET_KEY`, do not re-enter every credential. Set the new key as
`FERNET_KEY`, keep the previous key in `FERNET_KEY_OLD`, restart, then run the
authenticated rotation endpoint; it re-encrypts stored values in the background
while the old key remains valid for reads. See
[`docs/security/secret-management.md`](../security/secret-management.md) for the
exact request, polling step and `FERNET_KEY_OLD` cleanup.

---

## 4. Database Backup & Restore

Full backup/restore procedures are documented in `docs/operations/backup.md`.
This section covers emergency-specific scenarios.

### 4.1 Pre-Bypass Snapshot

Before any write operation against the database outside the application
(startup blocking emergency), take a snapshot:

```bash
pg_dump -Fc -f /tmp/pre-emergency-$(date +%Y%m%dT%H%M%S).dump "$DATABASE_URL"
```

### 4.2 Restore from Snapshot

```bash
# Stop the application
systemctl stop modulo

# Drop and recreate the database (farna_control is the shipped default name;
# use the database named in DATABASE_URL if you chose another).
dropdb farna_control
createdb farna_control

# Restore
pg_restore -d "$DATABASE_URL" /tmp/pre-emergency-*.dump

# Restart
systemctl start modulo

# Verify health
curl -s https://farna-control.example.com/healthz | python3 -m json.tool
```

### 4.3 Point-in-Time Recovery

If Postgres WAL archiving is configured, you can recover to a specific
transaction:

```bash
# Restore from base backup, then replay WAL to target time
pg_restore -d farna_control /backups/base.dump
cp /var/lib/postgresql/wal_archive/* /var/lib/postgresql/16/main/pg_wal/
pg_ctl promote
```

WAL archiving configuration is **not** set up by default. See
`docs/deployment-security.md` §3.4 for the advisory lock configuration.

---

## 5. Auth Bypass for Debugging

When troubleshooting a configuration issue that prevents login (broken SSO,
corrupt admin user settings, rate-limit self-lockout), you can bypass auth
locally.

### 5.1 Local Access

The `farna-control` CLI exposes the launcher commands (`start`, `stop`, `status`,
`logs`, `doctor`, `support`, `upgrade`, `service`, `clear-degraded`), the
`backup` / `restore` / `apply` commands, and the `users` group. Password reset
is `farna-control users reset-password` (§2). Token creation and the other
emergency actions below still require direct database access; there is no
`farna-control sessions` command.

### 5.2 Create a Temporary Operator API Token

If you cannot log in via the UI but the application is running, create a
short-lived API token with the `operator` role directly in the database:

```sql
-- Requires pgcrypto (gen_random_bytes / digest). The schema has no `users`
-- table: identity lives in `accounts`, and org membership in `org_memberships`.
-- `org_api_keys.account_id` is a NOT NULL FK to `accounts.id`, so the key must
-- be owned by a real, active admin/break-glass account.
--
-- validate_api_key requires key = 'mk_' + 32-char urlsafe token, where
-- lookup_prefix = left(token, 8) and hashed_secret = SHA-256 hex of the FULL
-- key ('mk_' || token). The recipe stores exactly those values and returns the
-- one-time bearer token the admin must use.
WITH admin AS (
    SELECT a.id AS account_id, om.organisation_id AS org_id
    FROM accounts a
    JOIN org_memberships om ON om.account_id = a.id
    WHERE a.active AND (a.is_system_admin OR a.is_break_glass)
    ORDER BY a.is_break_glass DESC, a.email
    LIMIT 1
),
new_key AS (
    SELECT replace(replace(encode(gen_random_bytes(24), 'base64'), '+', '-'), '/', '_') AS token,
           gen_random_uuid() AS kid
    FROM admin
)
INSERT INTO org_api_keys (id, name, lookup_prefix, hashed_secret, role, scope, expires_at, created_at, organisation_id, account_id)
SELECT
    n.kid,
    'emergency-bypass-token',
    left(n.token, 8),
    encode(digest('mk_' || n.token, 'sha256'), 'hex'),
    'operator',
    'org',
    NOW() + INTERVAL '1 hour',
    NOW(),
    a.org_id,
    a.account_id
FROM new_key n, admin a
RETURNING name, ('mk_' || (SELECT token FROM new_key)) AS bearer_token;
```

The `RETURNING` clause prints the one-time `Bearer` token (`mk_<token>`). Use it
directly in the `Authorization` header - there is no separate prefix/secret to
concatenate, exactly like a normally minted key. This example calls
`GET /api/v1/auth/me`, which any authenticated principal can read, so a `200`
proves the token authenticates:
```bash
curl -H "Authorization: Bearer mk_<token>" https://farna-control.example.com/api/v1/auth/me
```

An org-scoped key is capped at `operator`: its effective role is the lower of
the key's `role` column and the owning account's live org role, so it cannot
call org-admin-only routes such as `GET /api/v1/admin/org`. When you need the
token to perform org-admin actions, store a `scope = 'user'` key with
`role = 'admin'` (the schema permits the `admin` role only for user-scoped
keys) owned by an account whose live org role is `admin`; a break-glass
account is created with the `admin` role.

**Safeguards:**
- Set a short expiry (1 hour in the example above).
- Delete the token after use: `DELETE FROM org_api_keys WHERE name = 'emergency-bypass-token';`
- Audit the action in the admin bypass log (see §6).

### 5.3 Rate-Limit Self-Lockout

If rate limiting is blocking your own admin access, wait for the rate-limit
window to expire or restart services to reset in-memory counters. Rate
limits are configured through the admin rate-limits API
(`GET`/`PUT /api/v1/admin/rate-limits`, which requires the
`system.config.manage` system permission and the `rate_limits` feature);
there is no `RATE_LIMIT_DEFAULT` environment variable.

> ⚠️ Do not bypass rate limiting in production without also restricting
> network access (e.g., allowlisting admin IPs at the reverse proxy).

### 5.4 When NOT to Bypass Auth

| Situation | Do NOT | Do this instead |
|-----------|--------|-----------------|
| User reports they cannot log in | Create a DB-level token for them | Reset their password via the procedure in §2 |
| SSO provider is down | Create permanent bypass tokens | Switch to local admin account or wait for SSO recovery |
| You are investigating a security incident | Bypass auth in a way that masks your actions | Use a dedicated audit account, log every command |
| Pipelines are running | Modify user credentials mid-run | Cancel pipelines first, then reset credentials |
| You are not the platform admin | Bypass any auth control | Escalate to the platform owner |

---

## 6. Audit Trail

Every emergency bypass operation **must** be logged to
`/var/log/modulo/admin-bypass.log` (or equivalent for your deployment).
This creates an auditable record independent of the application's
cryptographic audit chain.

### Log Format

Each entry is a single JSON line:

```json
{
  "timestamp": "2026-06-28T12:00:00Z",
  "operator": "admin@example.com",
  "operation": "reset_password | create_api_token | key_rotation | db_restore",
  "reason": "Lost admin access after SSO provider decommission",
  "sql_or_command": "farna-control users reset-password admin@example.com",
  "affected_resources": ["accounts:<account-uuid>"],
  "backup_taken": true
}
```

### Procedure

```bash
# 1. Take a database backup before any write bypass
pg_dump -Fc -f /tmp/pre-bypass-$(date +%Y%m%dT%H%M%S).dump "$DATABASE_URL"

# 2. Execute the bypass
# 3. Log the operation
cat >> /var/log/modulo/admin-bypass.log <<< '{"timestamp": "...", ...}'

# 4. Verify application still works
curl -s https://farna-control.example.com/healthz | python3 -m json.tool

# 5. If the operation caused a regression, restore from backup
pg_restore -d "$DATABASE_URL" /tmp/pre-bypass-*.dump
```

---

## 7. Recovery Decision Tree

```
Emergency situation
  │
  ├─ Can you use the CLI? (uv run farna-control ...)
  │     └─ Yes → Use the CLI command
  │     └─ No  → Continue below
  │
  ├─ Is the application running?
  │     └─ Yes → Use temporary API token (§5.2)
  │     └─ No  → Continue below
  │
  ├─ Is it a password/key issue?
  │     └─ Lost SECRET_KEY → Generate new one, restart (§3.1)
  │     └─ Lost FERNET_KEY → Restore from backup (§4) or accept data loss
  │     └─ Forgotten admin password → Reset via CLI (§2)
  │
  ├─ Is it a stuck pipeline?
  │     └─ Yes → Follow docs/operations/admin-bypass.md
  │
  └─ Is it a data corruption or suspected bug?
        └─ Data corruption → Restore from backup (§4.3)
        └─ Suspected bug   → File GitHub issue, do not modify data
```

---

## 8. License Verification Key

A license key is only as trustworthy as the public key used to verify it.
Farna Control ships a built-in development key so local development and the test suite
work out of the box. **Outside debug mode that development key is not a trust
anchor**: a license that would only verify against it is refused, and the
instance stays on the Community tier.

To activate a Team license, configure the production public key that signed it:

```bash
# Ed25519 public key, 64 hex characters (the PUBLIC half, not the private key)
FARNA_CONTROL_LICENSE_PUBLIC_KEY=<public-key-hex>
```

Set it wherever your other secrets live (for example `/etc/modulo/modulo.env`,
your container environment, or `fly secrets set`; a native install keeps it in
`config.env` in the data directory), then restart the API and
worker processes. The license email carries both the license key and this value.

Behavior:

| Condition | What happens |
|---|---|
| No license key configured (ordinary Community self-hosting) | Boots normally on the Community tier. |
| `FARNA_CONTROL_LICENSE_KEY` configured, no `FARNA_CONTROL_LICENSE_PUBLIC_KEY`, debug off | **Startup fails** with an error naming `FARNA_CONTROL_LICENSE_PUBLIC_KEY`. No license can be verified, so the instance refuses to boot rather than run silently unlicensed. |
| License uploaded through the admin API while only the development key is available | The upload is rejected and the message names `FARNA_CONTROL_LICENSE_PUBLIC_KEY`; the instance keeps running on its current tier. |
| `FARNA_CONTROL_LICENSE_PUBLIC_KEY` set to the real production key | Licenses signed by the matching private key verify normally. |
| `FARNA_CONTROL_LICENSE_PUBLIC_KEY` set to the built-in development key, debug off | Treated exactly like leaving it unset: the development key is not trusted. |
| `debug` is on | The development key remains usable, for local development only. Never enable debug on a production deployment. |

Every process (API and workers) reads the same environment. Restart all of them
after changing the key.

### Retain the anchor with the license

`FARNA_CONTROL_LICENSE_PUBLIC_KEY` is the public half of the keypair that signed your
license. It is not secret, so keep a copy wherever you keep the license key. If
you hold a Farnalabs-issued license and lose the anchor, that license can no
longer be verified, and only Farnalabs holds the matching private key to issue
a replacement against the anchor you still have.

A successor can also issue Team licenses without Farnalabs: generate your own
Ed25519 keypair, set its public half as `FARNA_CONTROL_LICENSE_PUBLIC_KEY`, and sign
licenses with the private half. The full procedure is in
[Continuity and Escrow](../continuity-and-escrow.md#issue-your-own-team-license).

---

## Cross-Reference

| Topic | Document |
|-------|----------|
| LangGraph checkpoint bypass | `docs/operations/admin-bypass.md` |
| Backup & restore | `docs/operations/backup.md` |
| Secret management & rotation | `docs/security/secret-management.md` |
| Incident response | `docs/security/incident-response-playbook.md` |
| Deployment security hardening | `docs/deployment-security.md` |
| Deployment basics | `docs/deployment.md` |
| Admin bypass audit log | `docs/operations/admin-bypass.md` §6 |
| System requirements | `docs/system-requirements.md` |
| Configuration reference | `docs/configuration-reference.md` |
| Upgrade process | `docs/upgrade-process.md` |
| Public launch checklist | `docs/public-launch-checklist.md` |
