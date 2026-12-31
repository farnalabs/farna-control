# GitHub PR verdict recipe

A runnable recipe (FAR-2862) that turns a pull request event into a Farna Control
delivery verdict published to GitHub as the **required** status check
`farna-control/verdict`, and reports whether that check is actually enforced or
advisory on the branch the pull request merges into.

It composes two operations the GitHub connector already ships (the contract is
`docs/github-required-status-check.md`):

1. `write("commit_status")` publishes the verdict as a commit status, pinned to
   the pull request's head commit.
2. `query("branch_protection")` reads the merge target branch's protection rule
   and reports whether that context is required, as enforced or advisory.

A published status that is not marked required blocks nothing, so the recipe
reads enforcement as a first-class step instead of assuming it.

## Supported forges

The recipe in this document targets GitHub. The same two connector resources,
`query("branch_protection")` and `write("commit_status")`, are also implemented
for Gitea, Forgejo and GitLab under the shared contract
([`required-status-check-contract.md`](./required-status-check-contract.md)).
The differences that matter to an operator adapting the recipe:

- **Gitea and Forgejo** use the same `repo` (`owner/name`), `branch`, `sha` and
  `state` shapes and publish under the same `farna-control/verdict` context.
  Their connector types are `gitea` and `forgejo`; see
  [`gitea-required-status-check.md`](./gitea-required-status-check.md) and
  [`forgejo-required-status-check.md`](./forgejo-required-status-check.md) for
  their token permissions, branch-protection fields and the UI step to mark the
  check required. Neither reports `required_by_app_only`.
- **Gitea and Forgejo have an administrator-bypass caveat.** Gitea 1.22 has no
  enforce-admins equivalent, so repository administrators can bypass branch
  protection with a force merge; on Forgejo repository administrators bypass
  the rule unless `apply_to_admins` is enabled, and instance administrators can
  still bypass. See the administrator bypass caveat in
  [`gitea-required-status-check.md`](./gitea-required-status-check.md) and
  [`forgejo-required-status-check.md`](./forgejo-required-status-check.md).
- **GitLab** accepts `project` (or `repo` as an alias) with nested project paths
  percent-encoded. It publishes a plain commit status named
  `farna-control/verdict`, mapping `failure` to GitLab's `failed` state. Its
  enforcement read reports advisory reasons (`required_by_app_only`,
  `not_required`, `status_checks_not_required`, `branch_not_protected`) or
  `unknown` / `protection_unreadable`, but never `enforced` (the reason
  `required` is never emitted), because GitLab's "Status checks must succeed"
  setting gates External Status Checks rather than plain commit statuses. See
  [`gitlab-required-status-check.md`](./gitlab-required-status-check.md).
- The GitHub branch-protection prerequisites above (an admin token and the
  required-status-check rule on the merge target branch) have per-forge
  equivalents in those three docs.

## What the recipe runs

```
pull_request (opened / synchronize / reopened)
        |
        v
read required-check enforcement   (query branch_protection on pull_request.base.ref)
        |
        v
verdict gate                      (sandbox_agent: checks the pull request head)
        |
        +-- verdict == pass --> publish success  (write commit_status, state=success)
        |
        +-- verdict != pass --> publish failure  (write commit_status, state=failure)
```

Ordering is deliberate. The enforcement read runs first, so a token that lacks
branch-protection read permission fails before any status is published (the
connector also reads before it publishes when `branch` is supplied, so a retry
can never duplicate a real side effect). The two publish nodes each pass
`branch`, so the write re-reads enforcement and returns it beside the published
check.

## Prerequisites

All four are required for the check to gate merging.

### 1. A GitHub connector instance with a token that can write statuses and read branch protection

Create a GitHub connector whose credential is a token for the repository:

| Operation | Classic PAT scope | Fine-grained PAT permission |
|---|---|---|
| Publish a commit status (`write`) | `repo` (or `public_repo` on a public repo) | Commit statuses: read and write |
| Read branch protection (`query`) | `repo`, and the token's user must have admin on the repository | Administration: read, plus admin on the repository |

GitHub's branch-protection read requires admin on the repository; a token with
only code/status permissions gets HTTP 403. On GitHub's free plan, branch
protection on a private repository is not available, so the read can also 403
regardless of token scope. Leave the connector's `allowed_operations` empty
(unrestricted) or grant both `query` and `write`, otherwise the binding is
refused by the connector ACL at save time.

The recipe references the instance by `instance_id`. Copy the id after creating
it and replace the placeholder in the config below.

### 2. Mark the check required on the merge target branch

Branch protection is read and enforced from the rule for the branch the pull
request merges **into**, not the branch it came from. Add the rule to the target
branch (usually `main`):

- UI: repository **Settings, Branches**, edit the rule for the target branch (or
  **Add branch protection rule**), enable **Require status checks to pass before
  merging**, search for `farna-control/verdict`, select it, save.
- API: `PATCH /repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks`
  with `{"strict": <bool>, "contexts": [..., "farna-control/verdict"]}`.

The context only appears in the picker after Farna Control has published at
least one status for a commit on the repository, so run the recipe once, then
add the rule.

### 3. Do not let administrators bypass the required check

A repository administrator (or the owner of the token used to publish) is
exempt from required status checks unless **Do not allow bypassing the above
settings** is on. The branch-protection API field is `enforce_admins: true`.
Without it, a pull request authored or merged by an admin can merge while the
check is missing or red. Whether a non-admin contributor is blocked without it
has not been tested as part of this recipe; treat `enforce_admins` as required
rather than assuming the exemption only covers admins.

### 4. The check name is fixed

The context is `farna-control/verdict`, exposed as
`farna.connectors.github.REQUIRED_CHECK_CONTEXT` and pinned by a unit test.
Branch protection stores that exact string, so renaming it un-blocks merges
until the rule is updated. Keep the `context` value in the config as written.

Two operational prerequisites round these out:

- **A sandbox runtime and git credentials for the gate.** The gate runs in a
  `sandbox_agent` node, so the deployment needs a working sandbox provider.
  Cloning a private repository needs `git_credentials: scoped` (it provisions a
  credential helper limited to `github.com`) and outbound access to GitHub.
- **A webhook secret.** The trigger config references
  `${env:GITHUB_WEBHOOK_SECRET}`; the CLI resolves it from the process
  environment and blocks the entity when it is unset. Use the same value as the
  GitHub webhook secret.

## Why the base branch, not the head branch

A commit status is attached to a commit. GitHub enforces a required status
check from the protection rule of the branch the merge would create a commit on,
which is the pull request's **base** branch. Protecting the head branch, or
reading enforcement for the head branch, tells you nothing about the merge: the
check can be required on a branch the pull request never merges into and the
merge still goes through. The trigger therefore maps:

- `branch` from `pull_request.base.ref` (the merge target), and
- `sha` from `pull_request.head.sha` (the commit the status must be pinned to).

A status published against the head branch's name is still attached to the head
SHA, so it shows in the pull request; the point is that the **enforcement read
and the branch-protection rule** must both name the base branch.

## The verdict gates

The publishable verdict comes from the gate node. The product's blocking gates
cannot be the publishable verdict in this shape, and the reason is structural:

- A check or guardrail gate with `block` semantics raises `CheckBlockedError` /
  `GuardrailBlockedError` and terminalizes the run as `check_failed`. No
  downstream node runs, so a "publish failure" node on the same graph never
  executes. Check `failure_behaviour` is also internal-only since FAR-1103: the
  REST surface neither accepts it on write nor returns it on read, and the MCP
  surface does not return it either. The one write path that still accepts it is
  the MCP `create_check_definition` / `update_check_definition` tools, which persist
  it through the shared check write helper.
- `warn` and `observe` gates record a result and continue, but check and guardrail
  results are not exposed in pipeline state, so a conditional edge cannot branch
  on them.

So the gate node itself produces the verdict: it checks out the pull request
head, runs the repository's own checks (tests, lint, type-check, security scan),
and writes a verdict object to `/home/user/output.json`. The engine exposes that
object as the node's `output`, so the branch is a plain JMESPath test on
`output.verdict`.

If you also want the product's hard stops, attach a `policy_gate` or a `block`
guardrail to the gate node. A gate block stops the run **before** the publish
node, so no verdict node runs for the head commit. Opt the pipeline into the
hard-stop publish (next section) and the engine reports the failure itself; the
merge stays blocked either way, because a required check that was never reported
is not satisfied. Without the opt-in the pull request shows a missing check
rather than a red one with a reason.

A guardrail block applied at the ingestion edge, where a webhook payload is
refused before dispatch and the run is created terminal, publishes the same
hard-stop verdict. `dispatch_run` (`core/dispatch.py`) is that path's
post-commit seam: the run and its frozen snapshot are committed before dispatch
runs, so the terminal branch publishes from the same snapshot config with the
same forced `state="failure"` semantics as the in-execution path. The run
remains terminal and is never dispatched or enqueued. The publish is
failure-isolated: an ordinary error is logged and never changes the committed
run status or the dispatch outcome; cancellation alone propagates.

## Hard-stop verdicts: the engine publishes

A `block` check or guardrail gate raises `CheckBlockedError` /
`GuardrailBlockedError` and terminalizes the run as `check_failed` with
`error_code=check_blocked`. The graph ends there, so no downstream node, the
"publish failure" node above included, can run. Since FAR-2888 the engine
publishes the verdict itself once the terminal status has committed. For a gate
that ends the graph, that is the single post-commit finalization tail (the one
path `execute()` and `resume()` both converge on); a policy-gate pin-mismatch
hard stop (which returns from `execute()` / `resume()` before finalize)
publishes from the entry point immediately after its own terminalizing
transaction commits, never before it:

```text
run commits check_failed / check_blocked
        |
        v
read the run's FROZEN pipeline snapshot
        |
        v
resolve run_context_defaults.terminal_verdict.node_id
   (must be a connector node whose binding routes "write")
        |
        v
write: state=failure,
       description="Blocked by gate: <run error_detail, sanitised and capped>"
```

The opt-in is a pipeline setting, set once and frozen onto every run's snapshot:

```json
{"terminal_verdict": {"node_id": "11111111-1111-1111-1111-111111111104"}}
```

`node_id` names the graph node, not an inline instance id, so the connector
instance is configured once in the graph and no instance id enters run context.
The referenced node must be a `connector` node whose `connector_binding` routes
the `write` operation with `resource: commit_status` (the only implemented
forge-status write resource); any other write resource is refused so a verdict is
never injected into an unrelated write. Its binding supplies the instance id,
connector type, resource, filters and data.

The contract, in full:

- **Save-time validation.** A `terminal_verdict` that is present must be an
  object with a string `node_id` naming a connector node with a write binding.
  Anything else is refused with HTTP 422 on the pipeline create/update write
  rather than being ignored. A newly created pipeline has no graph, so a create
  that carries `terminal_verdict` is refused: save the graph first (apply below
  does), then set the defaults, or send the graph and the defaults in one
  `PATCH /api/v1/pipelines/{id}`. The same gate runs on EVERY graph write: the
  REST full-replace (`PUT /{id}/graph`), the `graph_json` form of `PATCH
  /{id}`, the node-conversion save (`convert-to-agent` / `revert-to-manual`), the
  MCP full-graph replacement, the MCP connector-bind path and the snapshot
  rollback, so an edit that removes, re-types or re-binds the publisher node is
  refused while the opt-in is still set. The MCP bind and the rollback keep the
  pipeline's `run_context_defaults`, so a write that would strand the opt-in is
  refused rather than silently clearing the config.
- **Snapshot, not live pipeline.** The publisher reads the graph and the setting
  from the run's frozen `pipeline_snapshots` row. Editing the pipeline after a
  run started never changes what that run published.
- **Inputs.** The run's committed `input_payload` is merged into the binding's
  `data` with the same rule a connector node uses (run input fills the values
  the binding declares; anything else is a filter). That is why the publish
  nodes above declare `repo`, `sha` and `branch` placeholders in `data`.
- **Forced verdict.** `state` is forced to `failure` and `description` names the
  blocking gate, derived from the run's `error_detail`. A `state: success` value
  in the binding or in the trigger payload cannot turn a hard stop green. Every
  other configured value survives, `context` included.
- **Failure isolation.** The run is already terminal: a missing hub, a
  connector refusal or a failed HTTP call is logged with the run id and the
  reason, and never raises out of the tail or changes the committed status. A
  malformed config, or one the frozen graph no longer satisfies, is logged and
  skipped, never published half-way. Cancellation alone propagates.
- **Only `check_blocked`.** The publish fires for `check_failed` /
  `check_blocked` only. Other terminal states (a HITL rejection, a `failed` run)
  do not publish, so the check stays absent for them.

`farna-control apply` does not manage `run_context_defaults`, so the opt-in is
set with one API call after the apply:

```text
curl -X PATCH https://<your-deployment>/api/v1/pipelines/<pipeline_id> \
  -H 'Authorization: Bearer <token>' -H 'Content-Type: application/json' \
  -d '{"run_context_defaults": {"terminal_verdict": {"node_id": "11111111-1111-1111-1111-111111111104"}}}'
```

The node id above is the config's `Publish failure` node. Point at the failure
node, not the success node: the engine publishes only the failure verdict.

## Security: the gate runs untrusted pull request code

The verdict gate checks out the pull request **head** and runs
`./scripts/run-checks.sh` from it. That script ships in the pull request under
review, so the gate executes code the pull request author controls. The node sets
`git_credentials: scoped`, which installs a credential helper that returns the
sandbox's GitHub token for `github.com`, and the sandbox has unrestricted egress
by default. Together, a hostile pull request can read or exfiltrate that token, or
act through the scoped helper.

This is the sandbox git credential, not the connector token from prerequisite 1.
The connector token stays on the Farna Control server and never enters the
sandbox; the git credential the gate clones with does.

Mitigations, in order of value:

- **Use a dedicated, least-privilege token for the sandbox git credential.** Give
  the sandbox its own token, scoped to the one repository the gate clones, with
  none of the scopes a check run does not need. Treat that token as exposed the
  moment an untrusted head runs.
- **Restrict the trigger to trusted, same-repository heads.** The payload mapping
  reads the base `repository.full_name` and the head `pull_request.head.sha`, so
  the trigger accepts fork pull requests as well as same-repository ones. Add an
  `event_filters` entry that pins the head repository to yours, for example:

  ```text
  event_filters:
    action: [opened, synchronize, reopened]
    pull_request.head.repo.full_name:
      - <owner>/<repo>
  ```

  A `pull_request.head.repo.fork: [false]` filter also rejects forks, but it also
  rejects every pull request on a repository that is itself a fork, so prefer the
  explicit full-name allowlist.
- **Pin egress.** Set the gate node's `egress_policy: selected` with an
  `egress_allowlist` covering only the hosts the checks need (GitHub, your
  package registry), so a compromised check cannot reach an arbitrary
  exfiltration endpoint.

The credential available to the check is only as safe as the weakest code the
gate runs. Do not gate untrusted pull request heads with a token that can write
to the repository or read branch protection.

## Declarative config

Save this as `github-pr-verdict.yaml` and apply it with
`farna-control apply -f github-pr-verdict.yaml` (see
`docs/product-map/configure/apply.md`). Replace the connector `instance_id`
placeholder and the check commands with the repository's own.

```yaml
api_version: farna.dev/v1

entities:
  pipelines:
    - name: GitHub PR verdict
      workspace: Default
      description: >-
        Publishes a Farna Control delivery verdict as the required
        farna-control/verdict commit status on a pull request head, and reports
        whether that check is enforced or advisory on the merge target branch.
      graph:
        nodes:
          - id: 11111111-1111-1111-1111-111111111101
            node_type: connector
            label: Read required-check enforcement
            position: {x: 0, y: 0}
            connector_binding:
              type: github
              instance_id: 99999999-9999-9999-9999-999999999999
              operation: query
              resource: branch_protection
              # repo and branch are supplied by the trigger payload; context
              # defaults to farna-control/verdict, restated here so the read is
              # explicit.
              filters:
                context: farna-control/verdict

          - id: 11111111-1111-1111-1111-111111111102
            node_type: sandbox_agent
            label: Verdict gate
            position: {x: 320, y: 0}
            template_id: opencode
            agent_prompt: >-
              Check out the pull request head, run the repository checks, and
              write a pass or fail verdict to /home/user/output.json.
            agent_commands:
              # One command string, deliberately: a list is joined with " && ",
              # so a failing check would abort the chain before the verdict is
              # written and a failing verdict would never publish. "set +e" plus
              # explicit exit-code capture keeps the verdict write reaching
              # output.json for both outcomes, and a failed clone or checkout
              # becomes a fail verdict instead of running checks on an empty tree.
              - |
                set +e
                git clone --no-checkout "https://github.com/{{ input.repo }}.git" /home/user/pr
                clone_rc=$?
                git -C /home/user/pr fetch --depth 1 origin "{{ input.sha }}"
                fetch_rc=$?
                git -C /home/user/pr checkout "{{ input.sha }}"
                checkout_rc=$?
                rc=1
                if [ "$clone_rc" -eq 0 ] && [ "$fetch_rc" -eq 0 ] && [ "$checkout_rc" -eq 0 ]; then
                  ( cd /home/user/pr && ./scripts/run-checks.sh )
                  rc=$?
                fi
                if [ "$rc" -eq 0 ]; then verdict=pass; else verdict=fail; fi
                printf '{"verdict":"%s","reason":"repository checks exited %s"}\n' "$verdict" "$rc" > /home/user/output.json
                exit 0
            git_credentials: scoped
            timeout_seconds: 1800
            output_schema_json:
              type: object
              required: [verdict]
              properties:
                verdict:
                  type: string
                  enum: [pass, fail]
                reason:
                  type: string

          - id: 11111111-1111-1111-1111-111111111103
            node_type: connector
            label: Publish success
            position: {x: 640, y: -120}
            connector_binding:
              type: github
              instance_id: 99999999-9999-9999-9999-999999999999
              operation: write
              resource: commit_status
              # repo / sha / branch are placeholders so the trigger payload
              # overrides them into data; the connector reads repo, sha, state,
              # branch and context from data, never from filters.
              data:
                repo: ""
                sha: ""
                branch: ""
                state: success
                context: farna-control/verdict
                description: Farna Control delivery verdict passed

          - id: 11111111-1111-1111-1111-111111111104
            node_type: connector
            label: Publish failure
            position: {x: 640, y: 120}
            connector_binding:
              type: github
              instance_id: 99999999-9999-9999-9999-999999999999
              operation: write
              resource: commit_status
              data:
                repo: ""
                sha: ""
                branch: ""
                state: failure
                context: farna-control/verdict
                description: Farna Control delivery verdict failed

        edges:
          - id: 11111111-1111-1111-1111-111111111201
            source_node_id: 11111111-1111-1111-1111-111111111101
            target_node_id: 11111111-1111-1111-1111-111111111102
            edge_type: normal

          - id: 11111111-1111-1111-1111-111111111202
            source_node_id: 11111111-1111-1111-1111-111111111102
            target_node_id: 11111111-1111-1111-1111-111111111103
            edge_type: conditional
            condition_expression: "output.verdict == 'pass'"

          - id: 11111111-1111-1111-1111-111111111203
            source_node_id: 11111111-1111-1111-1111-111111111102
            target_node_id: 11111111-1111-1111-1111-111111111104
            edge_type: conditional
            condition_expression: "output.verdict != 'pass'"

  triggers:
    - pipeline: GitHub PR verdict
      name: pull-request
      trigger_type: webhook
      # A webhook trigger refuses a delivery at the cap (429), so leave headroom
      # for concurrent pull requests rather than 1.
      max_concurrent_runs: 5
      config_json:
        # The payload-presence filter: a GitHub pull_request delivery carries a
        # pull_request object.
        accepted_events:
          - pull_request
        event_filters:
          action:
            - opened
            - synchronize
            - reopened
        # target key: dotted source path in the GitHub payload
        payload_mapping:
          repo: repository.full_name
          sha: pull_request.head.sha
          branch: pull_request.base.ref
          pr_number: pull_request.number
        hmac_secret: ${env:GITHUB_WEBHOOK_SECRET}
```

The failure edge is written as `output.verdict != 'pass'`, not `== 'fail'`, so
any verdict that is present but not `pass` publishes `failure`. That is
fail-closed: an unverifiable pull request never presents a green check. Under the
default lenient validator mode, an empty, unexpected or wrong-type verdict is a
non-required violation, so it is warning-only and still reaches the edge; under
strict mode those values terminalise instead.

A genuinely missing verdict behaves differently. If the gate writes no
`output.json`, a JSON null, or an object with no `verdict` key, schema validation
(or the sandbox's unusable-output check) fails the node before any edge is
evaluated. Neither publish node runs, so no `farna-control/verdict` status is
reported and the required check is absent rather than red. The merge is still
blocked, because branch protection does not treat a missing required check as
satisfied; the operator sees a missing check and the run detail shows the
validation failure. Dropping `verdict` from `output_schema_json.required` would
make a missing verdict publish `failure` instead, at the cost of accepting any
object the gate emits; this recipe keeps the field required and states the
missing-check outcome.

## Deploy and wire

1. Create the GitHub connector and copy its `instance_id` into both publish
   nodes and the enforcement node.
2. `export GITHUB_WEBHOOK_SECRET=...` with the same value you will paste into
   GitHub, then run `farna-control apply -f github-pr-verdict.yaml`. Use
   `farna-control apply -f github-pr-verdict.yaml --plan` first to see the
   create/update decisions without writing.
3. Read the trigger id from the apply output (or `GET /api/v1/triggers`), then add
   a GitHub repository webhook (**Settings, Webhooks, Add webhook**):
   - Payload URL: `https://<your-deployment>/api/v1/triggers/<trigger_id>/webhook`
   - Content type: `application/json`
   - Secret: the same `GITHUB_WEBHOOK_SECRET`
   - Events: **Let me select individual events**, then **Pull requests** only.
4. If the pipeline carries a blocking gate, opt into the hard-stop publish:
   `PATCH /api/v1/pipelines/<pipeline_id>` with the `run_context_defaults`
   body from "Hard-stop verdicts: the engine publishes" (apply does not manage
   `run_context_defaults`). A malformed or dangling `node_id` is refused with
   422, so a 200 here means the publisher resolved against the saved graph.
5. Run one pull request so at least one status exists, then add the required
   check rule on the target branch (prerequisite 2).

Farna Control accepts GitHub's own signature scheme on this endpoint: a request
that carries no Farna Control timestamp header is authenticated with
`X-Hub-Signature-256` over the raw body, using the trigger's `hmac_secret`. No
relay or header rewrite is needed.

## What the operator sees

**Enforced.** The enforcement node's output, and the `enforcement` object on each
publish result, reports `state: enforced`, `enforced: true`,
`status_checks_required: true` and `reason: required`. The published check gates
the merge.

**Advisory.** The status is still attached to the commit and visible in the pull
request's checks list, but branch protection does not wait for it, so a red
`farna-control/verdict` does not stop the merge. The read says so, with the
reason:

| `state` | `reason` | Meaning |
|---|---|---|
| `advisory` | `not_required` | Protection exists and requires status checks, but not this context. |
| `advisory` | `status_checks_not_required` | The branch is protected but "Require status checks to pass" is off. |
| `advisory` | `branch_not_protected` | No protection rule on the branch. |
| `advisory` | `required_by_app_only` | Required only through a GitHub App pinned entry, which a plain commit status cannot satisfy. |
| `unknown` | `protection_unreadable` | A 200 whose configuration could not be interpreted. Fail closed on this, do not read it as advisory. |

Treat `unknown` as not enforced and fix the read; it is deliberately distinct
from advisory. The full reason table and error semantics are in
`docs/github-required-status-check.md`.

The run detail view (`/runs/:id`) shows the same block above the execution trace,
read from the enforcement node's output or the publish result. It renders a green
enforced notice, or a warning that names the advisory reason in plain words and
the exact remediation: mark the `farna-control/verdict` status check as required
on the merge target branch, and enable `enforce_admins` so repository owners
cannot bypass it. `required_by_app_only` and `protection_unreadable` render as
their own states (an App pin and an unreadable configuration), never as an
unexplained advisory. The notice is forge-aware: it selects its copy from the
record's `connector_type`, and a record whose `connector_type` is absent or
unrecognised keeps this GitHub copy (Gitea, Forgejo and GitLab records render
forge-specific remediation). The mapping is pinned for every reason value by
`frontend/src/__tests__/ForgeEnforcement.spec.ts`.

## Failure behaviour

- **A failing verdict publishes `failure`.** The gate always writes its verdict
  before the node ends (`set +e`, then an explicit exit-code capture), and the
  failure edge catches any non-pass value, so a failing run of the checks reaches
  the `failure` publish node.
- **A publish failure is not swallowed.** The publish node is a connector `write`
  node with no `warn` wrapper: a malformed value (for example an empty `sha` if
  the payload mapping did not resolve) raises before any network call, and a
  rejected or failed HTTP call raises through the node, failing the run. The
  status is either published or the run fails loudly; there is no best-effort
  path where a missing status looks like success.
- **A missing read permission fails before publishing.** With `branch` supplied,
  the connector reads branch protection first. A token that can write statuses
  but not read protection fails on the read before the status is posted, so a
  retry cannot duplicate a real side effect.
- **A terminal block publishes `failure` when opted in, and is absent otherwise.**
  With `run_context_defaults.terminal_verdict` set (see "Hard-stop verdicts:
  the engine publishes"), a `block` gate's `check_failed` run publishes a red
  `farna-control/verdict` naming the gate, from the engine's shared
  finalization tail, with the run's own input (repo, sha) as the status target.
  Without the opt-in, no status is reported for that commit. Branch protection
  does not treat a missing required check as satisfied, so the merge stays
  blocked in both cases; the difference is whether the operator sees a red check
  with a gate reason or a missing one.

## Scope and limits

- GitHub only. No merge is performed or invoked; the recipe publishes a verdict
  and reports enforcement.
- Fork pull requests are not supported by default. The payload mapping reads the
  base `repository.full_name` and the head `pull_request.head.sha`, so the
  shipped trigger accepts fork deliveries as well as same-repository ones, and
  nothing in the config above rejects a fork. Because the gate then executes the
  fork author's code with the sandbox git credential available, add the
  same-repository `event_filters` entry from the security section before running
  the recipe on any repository that accepts external contributions. Until you do,
  treat fork pull requests as intentionally unsupported rather than gated.
- The status is pinned to `pull_request.head.sha`. When the pull request is
  synchronised, GitHub fires a new delivery and the recipe publishes a new status
  for the new head commit.
- The `description` on each publish node is static. Connector `data` accepts the
  static binding values plus the trigger payload keys, not an upstream node's
  output, so the verdict reason cannot be interpolated into the status
  description. The reason lives in the gate node's output and the run detail.
  The one exception is the hard-stop publish, whose `description` the engine
  derives from the blocking gate's own error detail.
- This doc has not been exercised end to end against a live GitHub repository as
  part of writing it. The behaviour above follows from the connector's contract
  (`docs/github-required-status-check.md`) and branch protection's documented
  semantics; it is stated as expected behaviour, not as an observed run.

## Why this is a config recipe and not a library template

The repository's first-class pipeline template is a `LibraryPrimitive` with
`primitive_type="pipeline_template"`, seeded from
`backend/src/farna/core/library_service/_seed_data.py` and materialised by
`backend/src/farna/core/library_service/install.py`. It cannot express this
recipe today:

- `_template_node_entry` copies only `id`, `node_type`, `position`, `label`,
  `agent_id` and `output_schema_id`. It drops `connector_binding` (so no publish
  or enforcement node), `router_config`, `hitl_config`, `policy_gate` and the
  sandbox fields.
- `_template_edge_entry` preserves `hitl_review_config` but drops
  `condition_expression`, so the success/failure branch is lost.
- The REST instantiate route
  (`backend/src/farna/api/routes/templates.py`) has its own resolver,
  `_resolve_template_nodes`, which also drops connector bindings and allocates
  agent ids without creating `Agent` rows.
- A template carries no trigger, so the pull request trigger would still be
  manual.

A first-class recipe needs, in the template materialiser: pass-through of
`connector_binding` and `condition_expression` (or `router_config`) on nodes and
edges, a declared trigger (or a documented "create the trigger" step that the
template can own), and a way to prompt for the connector instance id at install.
Until then, the error you would get from a seeded template is the worst kind: it
installs cleanly and silently produces a graph with no publish nodes. The
declarative `farna-control apply` config above is the runnable form today; it is
kept valid by `backend/tests/unit/cli/test_apply_github_pr_verdict_recipe.py`,
which loads this document's config through the real `ApplyConfig` model.
