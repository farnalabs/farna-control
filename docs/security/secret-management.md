# Secret Management

## How Secrets Are Stored

Farna Control supports four backends for secret storage, configured via the `FARNA_CONTROL_SECRETS_BACKEND` environment variable:

| Backend | Env Value | Description |
|---------|-----------|-------------|
| Fernet (default) | `fernet` | Encrypted at rest in the database using `FERNET_KEY`. Fernet symmetric encryption (AES-128-CBC + HMAC-SHA256). The key must be base64 that decodes to exactly 32 bytes; a standard-alphabet value (`openssl rand -base64 32`, containing `+` or `/`) is canonicalised to urlsafe base64 at every Fernet-construction seam, so it is accepted alongside a `Fernet.generate_key()` value. |
| OpenBao | `openbao` | Vault-API compatible KV v2 secrets engine via `hvac`, scoped per organisation. Configured via `OPENBAO_ADDR`, `OPENBAO_TOKEN` or `OPENBAO_ROLE_ID`+`OPENBAO_SECRET_ID`; optional `OPENBAO_MOUNT_POINT` (default `secret`), `OPENBAO_PATH_PREFIX` (default `farna-control/secrets`) and `OPENBAO_NAMESPACE` (base `X-Vault-Namespace`). |
| HashiCorp Vault | `vault` | KV v2 secrets engine via `hvac`. Configured via `VAULT_ADDR`, `VAULT_TOKEN` or `VAULT_ROLE_ID`+`VAULT_SECRET_ID`. Supported for existing Vault deployments; see the licensing note below. |
| AWS Secrets Manager | `aws` | Managed via `boto3`. IAM role or access key determines access. |

### OpenBao organisation scoping

The `openbao` backend derives the organisation id from the active session context (`app.organisation_id`, or `session.info` on the SQLite test backend) on every operation and stores each secret under `<OPENBAO_PATH_PREFIX>/<organisation_id>/<key>`. One organisation cannot read another organisation's secret even when both share the same mount and token, and an absent organisation context fails closed before any OpenBao request. `OPENBAO_NAMESPACE`, when set, is passed to `hvac.Client(namespace=...)` and becomes the `X-Vault-Namespace` header for a shared base namespace.

### OpenBao and Vault licensing

HashiCorp Vault is licensed under the Business Source License 1.1 (BUSL-1.1), which restricts embedding or bundling it in a product offered to third parties. Farna Control never bundles or embeds a Vault (or OpenBao) server binary: the `vault` backend only speaks to a customer-operated Vault server over HTTP, so existing Vault deployments remain supported without distributing Vault.

OpenBao is the MPL-2.0-licensed, Linux Foundation / OpenSSF-governed fork of Vault 1.14 and exposes the same Vault HTTP API. It is the preferred external secrets backend for new Vault-compatible deployments, and adds organisation path scoping in this implementation (the path prefix segment) plus optional namespace support. Neither server is shipped with Farna Control; operators run their own instance.

At startup, Farna Control reads `SECRET_KEY` (for JWT signing, minimum 32 bytes) and `FERNET_KEY` (for Fernet encryption, at least 32 bytes). The application refuses to start if either is absent or insufficient. The startup check enforces a minimum length; a `FERNET_KEY` that base64-decodes to exactly 32 bytes is canonicalised to urlsafe base64 before it reaches `Fernet`, so either `Fernet.generate_key()` or `openssl rand -base64 32` works. A value that does not decode to 32 bytes (for example a hex key) is left untouched and fails later at `Fernet()`.

Connector credentials and webhook secrets are decrypted once per run into a run-scoped context object. Decrypted values **never** enter:

- LangGraph state or checkpoint blobs
- OTel span attributes
- Application logs
- API responses (masked with `●●●●●` by default, with a 30-second server-authenticated reveal option)

### Short-lived connector credentials

A connector configured for short-lived credentials does not keep a long-lived token in the credential store. The pipeline engine mints a scoped secret per agent node at node start and revokes it when the node completes (`core/pipeline_engine/node_credential_lifecycle.py`). The mint is audited as `credential.minted` and the release as `credential.revoked`; neither payload carries the secret. A node with no recorded agent identity fails closed for a short-lived connector before any call is made. Run detail reports each connector node's `credential_class` (`static` or `short_lived`).

The GitHub connector's short-lived mode is a GitHub App installation credential: `config_json` carries `github_app_id` and `github_installation_id`, and the encrypted credential carries `app_private_key`. The App private key is redacted from connector error detail and health-check output like the token. The App JWT is signed on demand and never stored; installation tokens are minted with a one-hour lifetime scoped from the node's capability scope. A partial App configuration is rejected rather than treated as static PAT credentials; an optional `token` may be stored alongside a complete App configuration.

## What NOT to Commit

The following must never appear in the repository:

- `SECRET_KEY`: JWT signing key
- `FERNET_KEY`: Fernet encryption key
- `DATABASE_URL`: database connection string with credentials
- Any `FARNA_CONTROL_*_KEY`: API keys for integrations
- `.env` files: environment variable dumps
- Service account keys or tokens
- Any file containing plaintext credentials

Gitleaks runs as a pre-commit hook and in CI to catch accidental commits of these patterns. If gitleaks blocks your commit, see the false positive handling section below.

## How to Rotate Secrets

### SECRET_KEY / FERNET_KEY

1. Generate a new key:
   - `SECRET_KEY`: any 32+ byte random value (`openssl rand -base64 32`)
   - `FERNET_KEY`: a URL-safe base64 string decoding to exactly 32 bytes (`python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`)
2. For `FERNET_KEY`, set the new key as `FERNET_KEY` and keep the old key in
   `FERNET_KEY_OLD` during the rotation window so existing values remain
   decryptable.
3. Restart Farna Control services (a rolling restart is recommended).
4. As a system administrator (permission `admin.rotation.manage`), start the
   rotation:

   ```bash
   curl -X POST "$FARNA_CONTROL_URL/api/v1/admin/rotation/rotate-key" \
     -H "Authorization: Bearer $ACCESS_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"new_fernet_key": "<new-key>", "old_fernet_key": "<current-key>"}'
   ```

   `old_fernet_key` is optional and defaults to the running `FERNET_KEY`. The
   call returns `202 Accepted` with a `task_id`: re-encryption runs as a
   background task, and the old key stays valid for reads until it finishes,
   so the rotation needs no downtime. The endpoint answers `409` while another
   rotation is in progress and `503` when `FARNA_CONTROL_SYSTEM_DATABASE_URL` is unset
   (the cross-org `farna_control_system` role is required; without it the rotation
   would silently re-encrypt nothing).
5. Poll `GET /api/v1/admin/rotation/status` until `rotation_in_progress` is
   `false`, then inspect `last_rotation_result`. Keep `FERNET_KEY_OLD`
   available until the rotation completes successfully, then remove it and
   restart the services.
6. Verify successful startup and a successful rotation result in the logs.

**Note**: Rotating `SECRET_KEY` invalidates all existing JWT sessions. Setting
`FERNET_KEY` alone does not rewrite existing ciphertext. The rotation endpoint
accepts the new key and an optional previous key; provide the previous key when
it differs from the current key so the service can decrypt and re-encrypt
stored values.

### OpenBao and Vault Secrets

1. Log into the OpenBao or Vault UI or CLI.
2. Navigate to the secret path configured for Farna Control. On OpenBao this is under `<OPENBAO_PATH_PREFIX>/<organisation_id>/<key>`; on Vault it is `<VAULT_PATH_PREFIX>/<key>`.
3. Update the secret values.
4. Farna Control picks up the changes on the next decrypt cycle (per-run).

### AWS Secrets Manager

1. Use the AWS Console, CLI, or SDK to update the secret value.
2. Optionally configure automatic rotation via AWS Secrets Manager rotation schedules.

## Incident Response: Leaked Secret Procedure

If a secret is accidentally committed and pushed:

1. **Immediately revoke the leaked secret**: rotate the affected credential (see rotation steps above).
2. **Remove the secret from git history** using `git filter-branch` or `bfg-repo-cleaner`.
3. **Force-push the cleaned history** (coordinate with your team to rebase open branches).
4. **Audit access logs**: check for unauthorized access between the leak time and revocation.
5. **Update the allowlist** if the leak was from a path that should be excluded from scanning.

## Gitleaks False Positive Handling

Gitleaks may flag legitimate test fixtures, config templates, or documentation examples. To suppress a false positive:

### Per-File Allowlisting

Add the file path to the `[allowlist]` section in `.gitleaks.toml` at the repository root:

```toml
[allowlist]
paths = [
    "tests/",
    "docs/api/examples/",
]
```

### Per-Line Inline Ignore (Gitleaks v8.18+)

Add a gitleaks ignore comment to the specific line:

```python
# gitleaks:allow
SECRET_KEY = "placeholder-for-testing-only"
```

### Commit-Level Silence (Emergency Only)

If gitleaks is blocking a legitimate commit and you need to bypass temporarily:

```bash
git commit --no-verify -m "message"
```

Then file an issue to fix the allowlist permanently.
