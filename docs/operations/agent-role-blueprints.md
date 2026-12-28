# Agent Role Blueprints and Specialization

Abstract role blueprints are non-executable harness agents that hold the shared role rules for a family of concrete agents. A concrete agent version extends exactly one published parent version and adds only stack-specific content; the built-in role blueprints are the non-executable base versions for the shipped role families.

The three built-in blueprints live in the built-in library catalogue (`backend/src/farna/core/library_service/_seed_data.py`). A bare `agent` primitive is not installable as a library item: the library item installer accepts only collections, pipeline templates and legacy workflows. Built-in blueprints reach an organisation through a versioned agent-entry path that does not bind them to a pipeline node: an agent entry in a workflow bundle that no graph node references, or a non-executable agent pin in a library collection that also carries graph-producing pins (a collection pinning only the blueprint assembles no graph node; preflight and the library-item installer refuse it as an empty pipeline). Template companion-agent materialisation can create the non-executable agent, but a template node that binds it is then rejected by graph save and the transaction rolls back. Those paths preserve `is_executable: false`, and for a versioned entry materialise the non-executable agent with its published version:

| Base slug | Role | Expected permission posture |
|---|---|---|
| `implementer-base` | Turn a requested change into a complete implementation | read, edit and write allowed; shell and MCP ask; network and task denied |
| `reviewer-base` | Review a change and return a structured verdict | read allowed; edit and write denied; shell and MCP ask; network and task denied |
| `fixer-base` | Diagnose a failure and apply the smallest safe fix | read, edit and write allowed; shell and MCP ask; network and task denied |

Each base is a `kind: harness` agent version at `agent_version: 1` with `agent_version_status: published` and `is_executable: false`. A base carries only role-wide content: the role prompt, the shared work contract, evidence and honesty rules, scope discipline, stop and safety rules, least-privilege permission defaults, and the role output contract where one applies. The Reviewer base includes the structured verdict contract (`decision`, `summary`, and `findings` with severity, file, line, and comment). A base carries no stack vocabulary, repository path, model backend, secret reference, MCP server, or company-specific instruction.

## Built-in stack specializations

Six executable harness specializations ship in the same built-in catalogue. Each extends exactly one published base version (`v1`) through the portable `extends: {agent: <base-slug>, version: 1}` reference in its seed content, and materialisation resolves that reference to `parent_version_id` when the base version already exists in the organisation. The child sets its own stack prompt, snippets, skill file, the harness launch `agent_commands` (`opencode run --model {{ model }}`) and permission refinements. The stack check commands live in the stack guidance and skill, never in `agent_commands`, because `agent_commands` is the command the sandbox runs to launch the harness. The child does not copy the base role prompt, work contract or role guidance, which are inherited through composition.

| Slug | Name | Extends | Stack additions |
|---|---|---|---|
| `python-implementer` | Python Implementer | `implementer-base` v1 | pytest, ruff and mypy guidance, FastAPI and PostgreSQL conventions, SQL and security lenses, Python implementation skill and stack check guidance |
| `python-reviewer` | Python Reviewer | `reviewer-base` v1 | Python correctness and typing lenses, SQL and security lenses, Python review skill and stack check guidance |
| `python-fixer` | Python Fixer | `fixer-base` v1 | Python failure-to-fix guidance, SQL and security lenses, Python fix skill and stack check guidance |
| `vue-typescript-implementer` | TypeScript/Vue Implementer | `implementer-base` v1 | vitest, eslint and vue-tsc guidance, Vue 3 conventions, accessibility and security lenses, TypeScript and Vue implementation skill and stack check guidance |
| `vue-typescript-reviewer` | TypeScript/Vue Reviewer | `reviewer-base` v1 | TypeScript and Vue correctness lens, frontend performance lens, accessibility and security lenses, TypeScript and Vue review skill and stack check guidance |
| `vue-typescript-fixer` | TypeScript/Vue Fixer | `fixer-base` v1 | frontend failure-to-fix guidance, accessibility and security lenses, TypeScript and Vue fix skill and stack check guidance |

All six specializations are `kind: harness`, `is_executable: true`, `harness: opencodev1`, `model_class: builder`, declare the `harness:opencodev1` capability and follow the base role permission posture. Reviewer specializations keep `edit` and `write` denied and narrow `mcp` to `deny`; implementer and fixer specializations keep the inherited edit and write posture.

Cross-cutting lenses are shared guidance snippets attached to the relevant specializations, never a second parent:

- `security-review-lens` — attached to all six specializations;
- `sql-migration-safety-lens` — attached to the Python implementer, reviewer and fixer;
- `accessibility-review-lens` — attached to the TypeScript/Vue implementer, reviewer and fixer.

The seed snippets for a shared lens carry the same slug, version and body wherever they are attached, so materialisation reuses one snippet version across the specializations.

## Adding another stack

To add a further stack, keep the one-parent rule and add only stack-specific material:

1. Add the stack guidance snippets (reuse the shared lens snippets above rather than redefining them) and one skill file per specialization in `backend/src/farna/core/library_service/_seed_data.py`.
2. Add the three agent seeds (`<stack>-implementer`, `<stack>-reviewer`, `<stack>-fixer`) with new deterministic seed ids, `is_executable: true`, the exact `extends: {agent: <role>-base, version: 1}` reference, the harness launch `agent_commands` (`["opencode run --model {{ model }}"]`), `harness:opencodev1`, `model_class: builder` and the `harness:opencodev1` capability. Put stack check commands in the stack guidance and skill, not in `agent_commands`. Do not include the base role or work-contract snippets, and refine permissions only in the narrowing direction.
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

The parent version must already exist in the target organisation, so materialise or install the base version before installing or importing a child entry (for a built-in blueprint, include it as a non-executable agent entry in a workflow bundle or a library collection with graph-producing pins, as described above). The parent version must already exist in the target organisation before the child entry is installed or imported; a bundle or collection that relies on a parent created earlier in the same bundle is not a supported configuration. The parent must be a published version of the same kind in the same organisation. The model rejects an unpublished parent (`agent_version_unpublished`), a wrong-kind parent (`agent_kind_mismatch`), and a parent cycle (`agent_parent_cycle`); the composition resolver and the version service enforce these rules (`backend/src/farna/core/agent_composition.py`, `backend/src/farna/core/agent_version_service.py`, `backend/src/farna/core/agent_version_transfer.py`).

A second parent is not supported. Cross-cutting lenses such as security review, accessibility review, and SQL or migration checks are attached as reusable snippets (guidance snippets) or published as dedicated specializations of the same base. They are never expressed as a second base.

## Specializing a base

A specialization adds only its stack-specific material:

- snippets or guidance for stack conventions and check commands, including cross-cutting lenses;
- skill files for stack-specific review or implementation procedures, including the stack check commands;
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
  "prompt_template": "Review the change using the inherited Reviewer contract and the Python guidance.",
  "required_environment_capabilities": ["harness:opencodev1"],
  "permissions_json": {"shell": "deny"},
  "agent_commands": ["opencode run --model {{ model }}"],
  "snippets": [
    {
      "mode": "include",
      "target_key": "python-review-guidance",
      "snippet_version_id": "<python-review-guidance version id>",
      "ordinal": 0
    },
    {
      "mode": "override",
      "target_key": "reviewer-verdict-contract",
      "snippet_version_id": "<python-verdict-contract version id>",
      "ordinal": 1
    }
  ],
  "files": [
    {
      "path": "skill/python-review/SKILL.md",
      "mode": "include",
      "content": "---\nkind: skill\nid: python-review\ndescription: Review the change.\n---\n\nInspect the change.\n"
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
      description: Reviews a change using the shared Reviewer role and stack-specific guidance.
      kind: harness
      is_executable: true
      versions:
        - version: 1
          extends: {agent: reviewer-base, version: 1}
          harness: opencodev1
          model_class: builder
          prompt_template: "Review the change using the inherited Reviewer contract and the Python guidance."
          permissions: {shell: deny}
          snippets:
            - snippet: python-review-guidance
              version: 1
          files:
            - path: skill/python-review/SKILL.md
              content: "Review the change.\n"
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
