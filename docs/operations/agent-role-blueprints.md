# Agent Role Blueprints and Specialization

Abstract role blueprints are non-executable harness agents that hold the shared role rules for a family of concrete agents. A concrete agent version extends exactly one published parent version and adds only the small amount of role or stack content that is genuinely useful; the built-in role blueprints are the non-executable base versions for the shipped role families. The default starter roles are three stack-independent executable agents (`implementer`, `reviewer` and `fixer`) that extend those bases; stack specializations are optional presets layered on the same bases.

The three built-in blueprints live in the built-in library catalogue (`backend/src/farna/core/library_service/_seed_data.py`). A bare `agent` primitive is not installable as a library item: the library item installer accepts only collections, pipeline templates and legacy workflows. Built-in blueprints reach an organisation through a versioned agent-entry path that does not bind them to a pipeline node: an agent entry in a workflow bundle that no graph node references, or a non-executable agent pin in a library collection that also carries graph-producing pins (a collection pinning only the blueprint assembles no graph node; preflight and the library-item installer refuse it as an empty pipeline). Template companion-agent materialisation can create the non-executable agent, but a template node that binds it is then rejected by graph save and the transaction rolls back. Those paths preserve `is_executable: false`, and for a versioned entry materialise the non-executable agent with its published version:

| Base slug | Role | Expected permission posture |
|---|---|---|
| `implementer-base` | Turn a requested change into a complete implementation | read, edit and write allowed; shell and MCP ask; network and task denied |
| `reviewer-base` | Review a change and return a structured verdict | read allowed; edit and write denied; shell and MCP ask; network and task denied |
| `fixer-base` | Diagnose a failure and apply the smallest safe fix | read, edit and write allowed; shell and MCP ask; network and task denied |

Each base is a `kind: harness` agent version at `agent_version: 1` with `agent_version_status: published` and `is_executable: false`. A base carries:

- an identity-only prompt (`You are an Implementer.`, `You are a Reviewer.`, `You are a Fixer.`);
- a short role contract in the role snippet with only the rules genuinely specific to that role;
- the shared delivery work contract, evidence and honesty rules, scope discipline, and stop and safety rules;
- least-privilege permission defaults;
- the Reviewer base alone carries the structured verdict contract (`decision`, `summary`, and `findings` with severity, file, line, and comment), including the blocking standard below.

A base carries no stack vocabulary, repository path, model backend, secret reference, MCP server, or company-specific instruction.

## Minimum sufficient harness

The shipped role definitions follow a minimum sufficient harness rule: include only the context that changes the agent's behaviour or encodes a rule the role genuinely needs, and keep one canonical place per rule.

- **One canonical place per rule.** A rule appears once across an agent definition. The prompt carries only the identity; rules live in the role snippet or one guidance snippet, never copied into the prompt, another snippet, or a skill file. Within one definition no rule line is repeated across snippets.
- **Short role contract.** Each base role snippet is a small number of role-defining bullets. Shared delivery rules stay in the shared snippets instead of being repeated per role.
- **Small opinionated stack presets.** A stack specialization carries a small preset whose assumptions are explicitly labelled and that a customer can override for their repository. The preset is discover-first: it tells the agent to inspect the project configuration and CI workflows for the actual commands and conventions before falling back to common defaults. It never states one company's stack choices as universal facts.
- **No generic always-on lenses.** Generic baseline-model checks are not attached as unconditional guidance. Only non-obvious or role-defining checks remain, and where they only matter for some paths they use scoped guidance (`load: scoped`) so the harness reads them only when the work touches those paths.
- **Skill files only for real procedures.** A skill file is kept only when it carries a genuine multi-step procedure. One-line pseudo-skills that repeat the prompt or snippet are removed. The three generic default roles and the six shipped stack specializations attach no skill files.

### Reviewer blocking standard

The Reviewer base's verdict contract defines an explicit bar rather than a tautology:

- **Severity definitions.** `critical` is data loss or corruption, a security vulnerability or credential exposure, a crash or wrong result on a real path, or a broken external contract. `major` is a correctness bug, missing required behaviour, a broken interface or migration, a test that cannot fail, or a required check with no evidence. `minor` is a style preference, optional refactor, hardening idea or nit with no correctness consequence.
- **Must block.** Any critical or major finding requires `REQUEST_CHANGES`, listing every blocking finding and the evidence needed to clear it.
- **Must not block.** Style preferences, naming taste, optional refactors and non-blocking suggestions do not block.
- **Evidence sufficiency.** Every finding is based on the observed diff, code or command output, with file and line where applicable. A behavioural claim needs proof: a test that fails without the change or a traced code path. An unverifiable suspicion becomes a question or a minor note, never a blocking finding.
- **When to approve.** `APPROVE` is correct when no critical or major finding remains, even when minor notes are listed; the summary says the approval carries minor notes.

### Deliberately removed

The trimmed catalogue deliberately removes:

- the one-line pseudo-skill files (the six stack skill files and the starter example skill) that repeated snippet or prompt content;
- duplicated role instructions from prompts, role snippets, guidance snippets and skill files;
- generic always-on lenses (security review, SQL/migration safety, accessibility review, Python correctness and typing, and frontend performance) as unconditional attachments;
- absolute company-specific stack rules: tenant scoping, specific frameworks (FastAPI, Pydantic), async PostgreSQL mandates, Vue 3 script-setup and `avoid any` rules, and mandatory locale-file rules;
- fixed root-relative commands (`ruff check .`, `uv run mypy .`, `pnpm exec eslint .`) as instructions instead of repository-discovered commands.

One non-obvious migration check survives as scoped guidance loaded only when the work touches migration paths.

## Generic default roles

Three executable generic default roles ship in the built-in catalogue: `implementer` (Implementer), `reviewer` (Reviewer) and `fixer` (Fixer). Each is `kind: harness`, `is_executable: true`, `agent_version: 1`, `agent_version_status: published`, and extends the matching published base version (`implementer-base`, `reviewer-base`, `fixer-base` at `v1`) through the portable `extends: {agent: <base-slug>, version: 1}` reference. They are stack-independent and contain no stack preset, skill file or stack-specific snippet; they do not assume a language, framework or company convention.

Each generic role adds only its identity prompt, the harness launch `agent_commands` (`opencode run --model {{ model }}`) and one shared discover-first guidance snippet (`generic-check-discovery-guidance`) that tells the agent to inspect the repository's own configuration, package scripts, CI workflows and documentation for its real test, lint, type-check and format commands and conventions before running or recommending one. The base role contract, work contract, evidence, scope, safety guidance and verdict contract are inherited through composition and never copied into the child. Each child sets its own `permissions_json` matching the inherited posture or narrowing it (the generic reviewer narrows MCP to deny); it cannot widen an inherited permission.

| Slug | Name | Extends | Permissions |
|---|---|---|---|
| `implementer` | Implementer | `implementer-base` v1 | read, edit and write allowed; shell and MCP ask; network and task denied |
| `reviewer` | Reviewer | `reviewer-base` v1 | read allowed; edit and write denied; shell ask; MCP, network and task denied (keeps the inherited verdict contract) |
| `fixer` | Fixer | `fixer-base` v1 | read, edit and write allowed; shell and MCP ask; network and task denied |

Their built-in tags identify them as `agent`, `harness`, `generic`, `starter`, `default` and the role name. The descriptions state that each is a generic default role and stack-independent, and that stack specializations are optional presets.

## Built-in stack specializations

The stack specializations are optional presets that ship in the same built-in catalogue alongside the generic default roles. Six executable harness specializations ship. Each extends exactly one published base version (`v1`) through the portable `extends: {agent: <base-slug>, version: 1}` reference in its seed content, and materialisation resolves that reference to `parent_version_id` when the base version already exists in the organisation. The child sets its own identity prompt, its small stack preset and any scoped guidance, the harness launch `agent_commands` (`opencode run --model {{ model }}`) and permission refinements. Stack check commands are never placed in `agent_commands`, because `agent_commands` is the command the sandbox runs to launch the harness; the preset tells the agent to discover the repository's real commands. The child does not copy the base role prompt, work contract or role guidance, which are inherited through composition.

| Slug | Name | Extends | Stack additions |
|---|---|---|---|
| `python-implementer` | Python Implementer | `implementer-base` v1 | Small labelled Python stack preset with discover-first check guidance, plus scoped migration safety guidance |
| `python-reviewer` | Python Reviewer | `reviewer-base` v1 | Small labelled Python stack preset with discover-first check guidance, plus scoped migration safety guidance |
| `python-fixer` | Python Fixer | `fixer-base` v1 | Small labelled Python stack preset with discover-first check guidance, plus scoped migration safety guidance |
| `vue-typescript-implementer` | TypeScript/Vue Implementer | `implementer-base` v1 | Small labelled TypeScript and Vue stack preset with discover-first check guidance |
| `vue-typescript-reviewer` | TypeScript/Vue Reviewer | `reviewer-base` v1 | Small labelled TypeScript and Vue stack preset with discover-first check guidance |
| `vue-typescript-fixer` | TypeScript/Vue Fixer | `fixer-base` v1 | Small labelled TypeScript and Vue stack preset with discover-first check guidance |

All six specializations are `kind: harness`, `is_executable: true`, `harness: opencodev1`, `model_class: builder`, declare the `harness:opencodev1` capability and follow the base role permission posture. Reviewer specializations keep `edit` and `write` denied and narrow `mcp` to `deny`; implementer and fixer specializations keep the inherited edit and write posture.

The reusable snippets are shared, never a second parent:

- `python-stack-preset` — attached to the three Python specializations;
- `vue-typescript-stack-preset` — attached to the three TypeScript/Vue specializations;
- `migration-safety-guidance` — scoped guidance (`load: scoped`, `emit: router`, scope `**/migrations/**` and `**/alembic/**`) attached to the three Python specializations.

The seed snippets for a shared preset or scoped guidance carry the same slug, version and body wherever they are attached, so materialisation reuses one snippet version across the specializations. No generic always-on lens is attached.

## Starter Factory collection and generic recipes

The default starter package is the **Starter Factory** collection (`starter-factory`) plus three recipe pipeline templates. The collection is the generic-role-first default; stack specializations remain separate optional primitives/packs and are never included in it.

| Primitive | Slug | Role |
|---|---|---|
| Collection | `starter-factory` | Pins `implementer-base`, `reviewer-base` and `fixer-base` v1 before `implementer`, `reviewer` and `fixer` v1. Installs the generic roles and their shared snippets; no connector requirement. |
| Pipeline template | `starter-issue-to-pr-pipeline` | Generic implementer -> generic reviewer (conditional request-changes branch) -> generic fixer loop, with a HITL approval gate. |
| Pipeline template | `starter-pr-review-pipeline` | Read-only generic reviewer. |
| Pipeline template | `starter-fix-ci-pipeline` | Generic fixer for a failing CI check. |

The collection carries the three non-executable blueprints and the three executable generic roles only. Its snippets are the shared delivery set: the role contracts (`implementer-role`, `reviewer-role`, `fixer-role`), `agent-work-contract`, `agent-evidence-honesty`, `agent-scope-discipline`, `agent-stop-safety`, `reviewer-verdict-contract` and the generic `generic-check-discovery-guidance` attached to the generic roles. No Python or TypeScript/Vue stack preset or stack agent is part of the default collection. The collection has one prerequisite, a model backend, and declares no connector requirement.

Install order puts each base blueprint before its child, so a fresh organisation materialises all three bases before the generic roles with the pinned `parent_version_id` links resolved. The installed agents are ordinary editable rows, the catalogue agent primitives remain copyable, and installation is idempotent per (organisation, collection, version).

Each recipe is a `pipeline_template` whose `sandbox_agent` nodes reference a generic role with `agent_slug` and `agent_version` (the generic role's published agent version). The installer resolves that reference at install time:

- when the target organisation already has an executable published harness agent with that slug and version number, the node pins that existing agent id and version id and the recipe installs no duplicate agent;
- otherwise the installer resolves the generic role's parent chain from the built-in catalogue, materialises each ancestor before the child (the same base-before-child order the planned-parent preflight validates), and binds the node to the materialised role.

Recipe graph nodes never bind a non-executable blueprint. Each recipe declares its GitHub connector requirement as install metadata (capabilities and a description) without a node `connector_binding`, so installation needs only a model backend; the connector checklist records the pending GitHub requirement after install. Recipes use the default Bundled Runner conventions on `sandbox_agent` nodes (`template_id: opencode`, `agent_commands: ["opencode run --model {{ model }}"]`, `model_class: builder`, `timeout_seconds: 1200`, no `environment_profile_id` so the deployment's default runner route applies) and an entry-node `input_schema_json` input contract. The Issue-to-PR conditional edge uses the reviewer verdict's `decision` from the run artifacts; the approval path ends at a HITL node with a description and `human_only: true`.

Packaging claim rule: these entries are published as a working configured starter factory. Do not claim benchmark-efficacy superiority for the Starter Factory or its generic roles; efficacy measurement is a separate gate and no claim may be invented ahead of it.

## Reviewer Starter optional stack pack and review pipeline

The optional reviewer-only stack pack also ships as an installable built-in collection so a
fresh organisation can install the reviewer specializations and a valid Review pipeline
with only a model backend; running the review step needs a sandbox runner. It is an
optional stack pack, not the default starter package (Starter Factory is the default), and
it makes no efficacy claim:

| Primitive | Slug | Notes |
|---|---|---|
| Collection | `reviewer-starter` | Name `Reviewer Starter`. Installs the reviewers only, not an implementer or fixer roster. |
| Pipeline template | `reviewer-starter-review-pipeline` | Name `Reviewer Starter Review Pipeline`. One `sandbox_agent` review node (`template_id: opencode`, `timeout_seconds: 1200`, `model_class: builder`, `read_only: true`) with no `environment_profile_id`, so the deployment default route applies: the legacy E2B default unless an environment profile binding is configured on the node or pipeline (the Bundled Runner needs a bound `runner_docker` environment profile). |

The collection pins the non-executable `reviewer-base` v1 blueprint first and then
the review pipeline template. The template's review node references
`python-reviewer` v1 by `agent_slug`/`agent_version` (the same library-agent
reference the Starter Factory recipes use), so the base-first chain materialises
from the catalogue and the node binds the Python reviewer; the template also
embeds the `vue-typescript-reviewer` v1 definition (with `extends: {agent:
reviewer-base, version: 1}`) so the collection installs both reviewers without an
unreferenced agent pin emitting a second, disconnected agent node in the review
pipeline. Because the bound reviewer is a slug/version reference rather than an
`agent_index` into an embedded agent, a fresh organisation can also create a
pipeline straight from the standalone template
(`POST /api/v1/libraries/{id}/create-pipeline`); that standalone path leaves the
node unbound, exactly as the Starter Factory recipes do, and creates no orphaned
child agent without its base. Materialisation of the collection creates
`reviewer-base` before the children and resolves each child's `parent_version_id`;
the base blueprint is never bound to a graph node. The bundle carries the shared
reviewer role, work, evidence, scope, safety and `reviewer-verdict-contract`
snippets through the base, the Python stack preset and scoped migration safety
guidance on the Python reviewer, and the TypeScript/Vue stack preset on the
TypeScript/Vue reviewer. It declares no connector requirement, no secret reference
and no MCP server, and ships no telemetry or hosted endpoint.

The review node binds the Python reviewer by default. Because one template cannot
choose Python or TypeScript/Vue for the repository automatically, both reviewers
are installed and the collection and template carry a documented `reviewer_picker`
mapping: `python` maps to `python-reviewer` v1 and `typescript-vue` maps to
`vue-typescript-reviewer` v1. The pipeline editor offers no agent switcher for a
bound `sandbox_agent` node (the picker only binds an unbound `agent` node), so
repointing an installed review pipeline to the TypeScript/Vue reviewer is a graph
edit: set the node's `agent_id` to the installed `vue-typescript-reviewer` (and
clear or repoint its `agent_version_id` when the node carries a version pin)
through `PUT /api/v1/pipelines/{pipeline_id}/graph` or the MCP
`update_pipeline_graph` tool. Install is idempotent per (organisation, collection,
version), and the
installed agents and versions are ordinary editable rows and the catalogue agent
primitives remain copyable. Preflight validates a bundle-internal parent (an
earlier bundle agent that a later bundle agent extends) against the earlier
agent's validated plan without writing, so a fresh organisation sees the
collection as installable; a child extending a missing, unpublished or wrong-kind
parent is still refused. Each planned parent is keyed on the slug the installer
derives for it in the target organisation (the same `derive_imported_agent_slug`
derivation, including the `-2`/`-3` suffix when an existing agent already holds
the declared slug), so preflight and install use the same slug derivation for a
bundle-internal parent.

Backing claim: this pack is the reviewer-only slice backed by the FAR-3705
per-target evidence — `python-reviewer` and `vue-typescript-reviewer` each passed
the paired A/B gate individually. It is not a claim that the full six-agent roster
is publishable: that baseline stays not publishable until the implementer and fixer
targets pass, and this pack changes none of their definitions, thresholds or
evidence.

## Permissions and interactive versus unattended runs

The agent permission schema has coarse per-category values only: `read`, `write`, `edit`, `shell`, `network`, `mcp` and `task`, each `allow`, `ask` or `deny`. It cannot express command-level rules such as "allow tests but deny destructive shell", and no product mechanism auto-approves or filters individual commands. The catalogue therefore states the limitation instead of pretending to enforce a narrower rule.

`shell: ask` means the harness may ask an approver before running a shell command. In an interactive session a person can approve the command; in an unattended run there may be no approver, so a shell command can stall or be refused depending on the runner's policy. The shipped implementer and fixer bases default to `shell: ask` as the safe choice. A child version extending a base cannot widen an inherited permission (see the one-parent rule below), so setting `shell: allow` on a child of a shipped base has no effect and the narrower inherited `shell: ask` remains. An unattended deployment that needs non-interactive shell must instead publish a standalone (non-extending) agent version with `shell: allow` (accepting the broader capability), provide approval through its runner policy outside the agent definition, or use a base or version whose shell permission is already `allow`. The Reviewer posture is read-only for code through `edit: deny` and `write: deny`; it is not a promise that the reviewer cannot run a shell command if an approver allows one.

## Adding another stack

To add a further stack, keep the one-parent rule and add only stack-specific material:

1. Add a small labelled stack preset guidance snippet in `backend/src/farna/core/library_service/_seed_data.py`, with discover-first instructions to inspect the project's configuration and CI for real commands and conventions, and only the non-obvious pitfalls that survive the minimum sufficient harness test. Reuse a shared preset snippet across roles instead of redefining it. Add scoped guidance only for checks that matter on specific paths (`load: scoped`). Do not attach generic always-on lenses, and do not add a skill file unless it carries a genuine multi-step procedure.
2. Add the three agent seeds (`<stack>-implementer`, `<stack>-reviewer`, `<stack>-fixer`) with new deterministic seed ids, `is_executable: true`, the exact `extends: {agent: <role>-base, version: 1}` reference, the harness launch `agent_commands` (`["opencode run --model {{ model }}"]`), `harness:opencodev1`, `model_class: builder` and the `harness:opencodev1` capability. Keep the prompt to the role identity; put stack rules only in the preset snippet and never in `agent_commands`. Do not include the base role or work-contract snippets, and refine permissions only in the narrowing direction.
3. Add the seeds to the catalogue counts and id pins, and add seed, composition, permission and round-trip tests in `backend/tests/unit/core/test_agent_role_blueprints.py` and `backend/tests/unit/library_service/test_catalogue_naming.py`.
4. Materialise the base version before the child version; the child's `extends` resolves through the parent link at publish time. Do not add a second parent for a cross-cutting concern and do not duplicate a base snippet body in the child.

## Naming

Use one base slug per role:

- `implementer-base`
- `reviewer-base`
- `fixer-base`

Concrete specializations use a stack-qualified role name, for example `python-reviewer`, `vue-typescript-reviewer`, `python-implementer`, or `vue-typescript-fixer`. The specialization slug and the agent slug should match.

## One-parent rule

A specialization extends exactly one published parent version through the existing Farna Agents parent link. The parent must be published and of the same kind in the same organisation; the shipped role blueprints are non-executable, while a published specialization can itself be extended by a further specialization.

- `agent_versions.parent_version_id` stores the exact parent version. The resolver accepts one parent and composes that parent's full chain.
- `farna-control apply` spells the same link as `extends: {agent: <parent-slug>, version: <parent-version-no>}` and resolves it to the parent version id.
- A library or bundle agent entry may declare `extends: {agent: <parent-slug>, version: <parent-version-no>}` or a `parent_version_id` UUID. The transfer planner resolves either form to `parent_version_id` before writing the version. An export emits both `parent_version_id` and the portable `extends` reference, and `extends` takes precedence when both are present. For a child version (`parent_version_id` set), the export carries only the child's own snippet, file, MCP and secret-reference operations from its database child rows, preserving their operation modes (`include`/`override`/`remove`, plus `append` for snippets and `repin` for MCP servers) and the child's own version fields (with the same agent-row fallback for unset `prompt_template`, `token_budget` and `agent_commands` that a parentless export uses); inherited composition is not flattened, so a published specialization export re-imports over its parent without duplicate-target errors. A parentless version exports its resolved composition.

The parent version must exist in the target organisation before the child entry is installed or imported, or be materialised earlier in the same bundle or collection with the base ordered before its child (for a built-in blueprint, include it as a non-executable agent entry in a workflow bundle or a library collection with graph-producing pins, as described above). A bundle or collection that orders a base before its child in the same install is supported: materialisation publishes the parent before the child, and preflight resolves each later child against the earlier bundle parent's validated plan without writing, keyed on the slug install will actually assign (including the org-collision suffix). A child that extends a missing, unpublished or wrong-kind parent is still refused. The parent must be a published version of the same kind in the same organisation. The model rejects an unpublished parent (`agent_version_unpublished`), a wrong-kind parent (`agent_kind_mismatch`), and a parent cycle (`agent_parent_cycle`); the composition resolver and the version service enforce these rules (`backend/src/farna/core/agent_composition.py`, `backend/src/farna/core/agent_version_service.py`, `backend/src/farna/core/agent_version_transfer.py`).

A second parent is not supported. Cross-cutting checks such as migration safety are attached as reusable guidance snippets (scoped where they apply to specific paths) or published as dedicated specializations of the same base. They are never expressed as a second base.

## Specializing a base

A specialization adds only its small stack-specific material:

- a short identity prompt (for example `You are the Python Reviewer.`) that does not repeat the inherited role rules;
- a small labelled stack preset with discover-first guidance, and scoped guidance only for checks that apply to specific paths;
- a skill file only when it carries a genuine multi-step procedure (the shipped specializations attach none);
- the harness launch `agent_commands` (`opencode run --model {{ model }}`), the command the sandbox runs to start the harness — never a test or lint command;
- the required environment capabilities and model class the specialization needs;
- permission refinements that tighten the inherited role posture.

A child composes the base's full resolved composition first, then applies its own additions, overrides, and removals. The resolved composition is stored on the published child version as `resolved_json` and recorded with per-item provenance (`version`, `parent`, `override`, `removed`). The inherited pieces are the base's snippets (role and guidance bodies), files, MCP server references, secret references, permission defaults, required capabilities, harness and model class. `prompt_template` is not inherited: a child version sets its own `prompt_template`, whose prompt can rely on the inherited role snippets instead of repeating their text.

Snippet operations are keyed by `target_key`:

- `include` adds a new snippet.
- `override` replaces an inherited snippet with a new snippet version.
- `remove` removes an inherited snippet.
- `append` adds an additional snippet ordered after same-version additions.

Permission rules merge by category. A child may add a category or narrow an inherited value (`allow` to `ask` to `deny`). A child cannot widen an inherited restriction; the narrower inherited value remains in the resolved composition.

### API example

Create the specialization as a normal executable harness agent, then create a version that pins the base version id:

```json
POST /api/v1/agents/{specialization_agent_id}/versions
{
  "parent_version_id": "<published reviewer-base version id>",
  "harness": "opencodev1",
  "model_class": "builder",
  "prompt_template": "You are the Python Reviewer.",
  "required_environment_capabilities": ["harness:opencodev1"],
  "permissions_json": {"shell": "deny"},
  "agent_commands": ["opencode run --model {{ model }}"],
  "snippets": [
    {
      "mode": "include",
      "target_key": "python-stack-preset",
      "snippet_version_id": "<python-stack-preset version id>",
      "ordinal": 0
    },
    {
      "mode": "override",
      "target_key": "reviewer-verdict-contract",
      "snippet_version_id": "<python-verdict-contract version id>",
      "ordinal": 1
    }
  ]
}
```

Publish the draft with `POST /api/v1/agents/{specialization_agent_id}/versions/{version_id}/publish`.

### Declarative apply example

```yaml
entities:
  agents:
    - slug: python-reviewer
      name: Python Reviewer
      description: Reviews a change using the shared Reviewer role and a small Python stack preset.
      kind: harness
      is_executable: true
      versions:
        - version: 1
          extends: {agent: reviewer-base, version: 1}
          harness: opencodev1
          model_class: builder
          prompt_template: "You are the Python Reviewer."
          permissions: {shell: deny}
          snippets:
            - snippet: python-stack-preset
              version: 1
```

`farna-control apply` creates the base version if both are declared in the same config, in dependency order.

## Non-executable blueprints

A base blueprint is never executed in a pipeline node. The base stays `is_executable: false`:

- A library install does not create a graph node for a standalone non-executable agent pin; when the collection also carries graph-producing pins it still materialises the base agent so a specialization can extend it. Legacy (non-versioned) bundle and template agent entries preserve `is_executable: false` through materialisation, as do versioned entries.
- A template or bundle that binds a non-executable blueprint in its pipeline graph is refused by the library bundle assembler and by workflow import; preflight reports the bundle as not installable.
- Graph save (`validate_node_agent_version_bindings`) and snapshot mint (`_materialize_agent_fields`) both reject a node that references a non-executable agent by `agent_version_id` or by `agent_id`, with the typed `agent_not_executable` error.
- A specialization is a separate executable agent. Its published version points at the base version as its parent, so the child runs in place of the base and the base never executes.

## Versioning

- Base `v1` is published before any specialization that extends it.
- An update to a base is a new base version (for example `implementer-base` v2). It does not mutate v1.
- A child pins an exact parent version through `parent_version_id`. Nothing resolves "latest" at run time or publish time, so a base update never silently changes an existing child.
- To move a child onto a newer base version, publish a new child version whose `parent_version_id` points at the new base version. Evaluate the new composition and republish deliberately.
- Archiving a base version is refused while a child version still extends it (`archive_agent_version_service`).

## Sources

- Built-in base definitions: `backend/src/farna/core/library_service/_seed_data.py`
- Composition and provenance: `backend/src/farna/core/agent_composition.py`
- Graph-save and snapshot-mint non-executable binding rejection: `backend/src/farna/core/agent_resolution.py`, `backend/src/farna/db/crud/pipeline_snapshot.py`
- Version draft, publish, archive, and resolution: `backend/src/farna/core/agent_version_service.py`, `backend/src/farna/core/agent_resolution.py`
- Bundle and library transfer fields (`parent_version_id`, `extends`, `is_executable`): `backend/src/farna/core/agent_version_transfer.py`
- Library bundle assembly and non-executable binding refusal: `backend/src/farna/core/library_service/install.py`
- Declarative `extends` mapping: `backend/src/farna/cli/apply/agent_apply.py`, `backend/src/farna/cli/apply/models.py`
- Blueprint, specialization, and negative parent tests: `backend/tests/unit/core/test_agent_role_blueprints.py`
