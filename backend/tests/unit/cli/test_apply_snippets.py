"""Unit tests for declarative snippet apply (FAR-3524)."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from farna.cli.apply.executor import ApplyExecutor
from farna.cli.apply.loader import ApplyLoadError, parse_apply_documents
from farna.cli.apply.models import SnippetEntity
from farna.cli.apply.plan import KIND_SNIPPET
from tests.unit.cli._http_mock import respx
from tests.unit.cli.test_apply_executor import PAGE_SIZE
from tests.unit.cli.test_apply_executor import _mock_current as _base_mock

_BASE = "https://api.test"
_CURSOR_PARAMS = {"limit": str(PAGE_SIZE)}

_SNIPPET_CONFIG = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      folder: Guides
      tags: [Python, Review]
      versions:
        - version: 1
          body: "Base role.\\n"
"""

_BASE_SNIPPET_ID = "00000000-0000-0000-0000-000000000101"
_FOLDER_ID = "00000000-0000-0000-0000-000000000201"
_VERSION_ID = "00000000-0000-0000-0000-000000000301"
_DEFAULT_WORKSPACE_ID = "00000000-0000-0000-0000-0000000000a0"


def _snippet_item(
    *,
    slug: str = "role-base",
    name: str = "Base role",
    kind: str = "role",
    snippet_id: str = _BASE_SNIPPET_ID,
    folder_id: str | None = _FOLDER_ID,
    tags: list[str] | None = None,
) -> dict:
    return {
        "id": snippet_id,
        "organisation_id": str(uuid.uuid4()),
        "folder_id": folder_id,
        "name": name,
        "slug": slug,
        "kind": kind,
        "tags": tags if tags is not None else ["Python", "Review"],
        "latest_version": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _snippet_version_item(
    *,
    version_no: int = 1,
    body: str = "Base role.\n",
    config_json: dict | None = None,
    version_id: str = _VERSION_ID,
    snippet_id: str = _BASE_SNIPPET_ID,
) -> dict:
    return {
        "id": version_id,
        "organisation_id": str(uuid.uuid4()),
        "snippet_id": snippet_id,
        "version_no": version_no,
        "body": body,
        "body_sha256": "a" * 64,
        "config_json": config_json or {},
        "created_by": None,
        "created_at": "2026-01-01T00:00:00Z",
    }


def _mock_lists(
    snippets: list[dict] | None = None,
    *,
    folders: list[dict] | None = None,
    versions: dict[str, list[dict]] | None = None,
) -> None:
    _base_mock([], [])
    items = snippets or []
    respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": items, "total": len(items), "next_cursor": None, "has_more": False})
    for snippet_id, version_items in (versions or {}).items():
        respx.get(f"{_BASE}/api/v1/snippets/{snippet_id}/versions", params=_CURSOR_PARAMS).respond(json={"items": version_items, "total": len(version_items), "next_cursor": None, "has_more": False})
    if folders is not None:
        respx.get(f"{_BASE}/api/v1/snippet-folders").respond(json=[{"workspace_id": _DEFAULT_WORKSPACE_ID, **folder} for folder in folders])


def _run(config_text: str, *, dry_run: bool) -> dict:
    config = parse_apply_documents(config_text)
    with httpx.Client() as client:
        executor = ApplyExecutor(_BASE, "key", client=client)
        return executor.run(config, dry_run=dry_run)


def _names(report: dict, status: str) -> list[str]:
    return [entry["name"] for entry in report[status] if entry["kind"] == KIND_SNIPPET]


class TestSnippetModel:
    def test_guidance_config_is_normalised(self) -> None:
        entity = SnippetEntity.model_validate(
            {
                "slug": "guide-one",
                "name": "Guide",
                "kind": "guidance",
                "versions": [{"version": 1, "body": "Guidance body\n", "config_json": {"scope": ["backend/**"], "load": "scoped"}}],
            }
        )
        version = entity.versions[0]
        assert version.body == "Guidance body\n"
        assert version.config_json == {"load": "scoped", "emit": "router", "scope": ["backend/**"], "safety": False}

    def test_role_config_and_literal_secret_rejected(self) -> None:
        with pytest.raises(ValueError, match="role snippet must not carry guidance config"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "versions": [{"version": 1, "body": "x\n", "config_json": {"load": "always"}}]})
        with pytest.raises(ValueError, match="credential-shaped"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "versions": [{"version": 1, "body": "token ghp_00112233445566778899aabbccddeeff00112233\n"}]})

    def test_duplicate_versions_and_bad_slug_rejected(self) -> None:
        with pytest.raises(ValueError, match="lower-case kebab-case identifier"):
            SnippetEntity.model_validate({"slug": "Bad Slug", "name": "Role", "kind": "role", "versions": [{"version": 1, "body": "x\n"}]})
        with pytest.raises(ValueError, match="declared more than once"):
            SnippetEntity.model_validate(
                {
                    "slug": "role-one",
                    "name": "Role",
                    "kind": "role",
                    "versions": [{"version": 1, "body": "one\n"}, {"version": 1, "body": "two\n"}],
                }
            )

    def test_tags_and_blank_names_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"tag.*declared more than once"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "tags": ["Python", "python"], "versions": [{"version": 1, "body": "x\n"}]})
        with pytest.raises(ValueError, match="must not be blank"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "   ", "kind": "role", "versions": [{"version": 1, "body": "x\n"}]})
        with pytest.raises(ValueError, match=r"tag.*1\.\.255"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "tags": ["  "], "versions": [{"version": 1, "body": "x\n"}]})
        with pytest.raises(ValueError, match="folder must not be blank"):
            SnippetEntity.model_validate({"slug": "role-one", "name": "Role", "kind": "role", "folder": "  ", "versions": [{"version": 1, "body": "x\n"}]})

    def test_loader_rejects_duplicate_snippet_slugs(self) -> None:
        with pytest.raises(ApplyLoadError, match="duplicate snippets"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: one
      name: One
      kind: role
      versions: [{version: 1, body: "one\\n"}]
    - slug: one
      name: Two
      kind: role
      versions: [{version: 1, body: "two\\n"}]
"""
            )


class TestSnippetPlanAndApply:
    @respx.mock
    def test_dry_run_reports_create_without_writes(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}])
        post_route = respx.post(f"{_BASE}/api/v1/snippets").respond(json=_snippet_item())
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        assert _names(report, "created") == ["role-base"]
        assert report["dry_run"] is True
        assert post_route.call_count == 0

    @respx.mock
    def test_create_snippet_and_version_then_rerun_unchanged(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "guides", "parent_id": None}])
        created_snippet = _snippet_item()
        version_route = respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(status_code=201, json=_snippet_version_item())
        create_route = respx.post(f"{_BASE}/api/v1/snippets").respond(status_code=201, json=created_snippet)
        report = _run(_SNIPPET_CONFIG, dry_run=False)
        assert _names(report, "created") == ["role-base"]
        assert not report["failed"]
        payload = json.loads(version_route.calls.last.request.content)
        assert payload == {"body": "Base role.\n", "config_json": {}}
        create_payload = json.loads(create_route.calls.last.request.content)
        assert create_payload["folder_id"] == _FOLDER_ID
        assert create_payload["tags"] == ["Python", "Review"]
        assert create_payload["workspace_id"] == "00000000-0000-0000-0000-0000000000a0"

    @respx.mock
    def test_existing_matching_snippet_is_unchanged(self) -> None:
        _mock_lists(
            [_snippet_item(tags=["python", "review"])],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item()]},
        )
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        assert _names(report, "unchanged") == ["role-base"]
        assert not report["updated"]

    @respx.mock
    def test_metadata_update_and_missing_version_append(self) -> None:
        _mock_lists(
            [_snippet_item(name="Old name", tags=["python"])],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item(version_no=1, body="Different\n")]},
        )
        patch_route = respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}").respond(json=_snippet_item(name="Base role", tags=["python"]))
        tags_route = respx.put(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/tags").respond(json={"snippet_id": _BASE_SNIPPET_ID, "tags": ["Python", "Review"]})
        version_route = respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(json=_snippet_version_item(version_no=2, body="Base role.\n", version_id="00000000-0000-0000-0000-000000000302"))
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      folder: Guides
      tags: [Python, Review]
      versions:
        - version: 2
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert not report["failed"]
        assert tags_route.called
        assert version_route.called
        assert patch_route.called

    @respx.mock
    def test_same_version_different_content_conflicts(self) -> None:
        _mock_lists(
            [_snippet_item()],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item(body="Other content\n")]},
        )
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_SNIPPET]
        assert len(blocked) == 1
        assert "immutable" in blocked[0]["reason"]

    @respx.mock
    def test_kind_mismatch_blocks(self) -> None:
        _mock_lists(
            [_snippet_item(kind="guidance")],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item()]},
        )
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        assert "kind" in report["blocked"][0]["reason"]

    @respx.mock
    def test_non_contiguous_versions_block(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}])
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      folder: Guides
      versions:
        - version: 2
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=True)
        assert "contiguous" in report["blocked"][0]["reason"]

    @respx.mock
    def test_missing_ambiguous_and_failed_folder_block(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Other", "parent_id": None}])
        missing = _run(_SNIPPET_CONFIG, dry_run=True)
        assert "not found" in missing["blocked"][0]["reason"]

        _mock_lists([], folders=[{"id": "1", "name": "Guides"}, {"id": "2", "name": "guides"}])
        ambiguous = _run(_SNIPPET_CONFIG, dry_run=True)
        assert "ambiguous" in ambiguous["blocked"][0]["reason"]

        _base_mock([], [])
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        respx.get(f"{_BASE}/api/v1/snippet-folders").respond(status_code=500, json={"detail": "boom"})
        failed = _run(_SNIPPET_CONFIG, dry_run=True)
        assert "cannot resolve snippet folder" in failed["blocked"][0]["reason"]

    @respx.mock
    def test_folder_resolution_is_scoped_to_the_declared_workspace(self) -> None:
        _mock_lists(
            [],
            folders=[
                {"id": "00000000-0000-0000-0000-000000000999", "name": "Guides", "workspace_id": "00000000-0000-0000-0000-000000000099"},
                {"id": _FOLDER_ID, "name": "Guides", "workspace_id": _DEFAULT_WORKSPACE_ID},
            ],
        )
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        assert _names(report, "created") == ["role-base"]
        assert not report["blocked"]

    @respx.mock
    def test_folder_without_workspace_id_does_not_match_the_default_workspace(self) -> None:
        _base_mock([], [])
        respx.get(f"{_BASE}/api/v1/snippets", params=_CURSOR_PARAMS).respond(json={"items": [], "total": 0, "next_cursor": None, "has_more": False})
        respx.get(f"{_BASE}/api/v1/snippet-folders").respond(json=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}])
        report = _run(_SNIPPET_CONFIG, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_SNIPPET]
        assert len(blocked) == 1
        assert "not found in this workspace" in blocked[0]["reason"]

    @respx.mock
    def test_unresolvable_declared_workspace_blocks_folder_resolution(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Guides"}])
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      workspace: Missing Workspace
      folder: Guides
      versions:
        - version: 1
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=True)
        blocked = [entry for entry in report["blocked"] if entry["kind"] == KIND_SNIPPET]
        assert len(blocked) == 1
        assert "cannot resolve snippet workspace" in blocked[0]["reason"]

    @respx.mock
    def test_version_allocation_mismatch_fails_entity(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}])
        respx.post(f"{_BASE}/api/v1/snippets").respond(status_code=201, json=_snippet_item())
        respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(json=_snippet_version_item(version_no=2))
        report = _run(_SNIPPET_CONFIG, dry_run=False)
        failed = [entry for entry in report["failed"] if entry["kind"] == KIND_SNIPPET]
        assert len(failed) == 1
        assert "allocation mismatch" in failed[0]["error"]

    @respx.mock
    def test_update_without_changes_still_creates_missing_version(self) -> None:
        _mock_lists(
            [_snippet_item(tags=["python", "review"])],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: []},
        )
        patch_route = respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}")
        tags_route = respx.put(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/tags")
        version_route = respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(json=_snippet_version_item())
        report = _run(_SNIPPET_CONFIG, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert version_route.called
        assert not patch_route.called
        assert not tags_route.called

    @respx.mock
    def test_apply_failure_is_isolated(self) -> None:
        _mock_lists([], folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}])
        respx.post(f"{_BASE}/api/v1/snippets").respond(status_code=422, json={"detail": "bad snippet"})
        report = _run(_SNIPPET_CONFIG, dry_run=False)
        failed = [entry for entry in report["failed"] if entry["kind"] == KIND_SNIPPET]
        assert len(failed) == 1
        assert "bad snippet" in failed[0]["error"]

    @respx.mock
    def test_update_missing_current_state_fails_entity(self) -> None:
        _mock_lists(
            [],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
        )
        config = parse_apply_documents(_SNIPPET_CONFIG)
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            current = executor.fetch_current(config)
        from farna.cli.apply.snippet_apply import apply_snippets

        report = {
            "created": [],
            "updated": [{"kind": KIND_SNIPPET, "name": "role-base"}],
            "unchanged": [],
            "blocked": [],
            "failed": [],
        }
        apply_snippets(executor, {"snippet": [("role-base", config.entities.snippets[0])]}, current, report)
        assert report["failed"]
        assert "missing from the fetched state" in report["failed"][0]["error"]

    @respx.mock
    def test_tags_and_name_patch_on_updated_snippet(self) -> None:
        _mock_lists(
            [_snippet_item(name="Old", tags=["python"])],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: []},
        )
        respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}").respond(json=_snippet_item(name="Base role"))
        respx.put(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/tags").respond(json={"snippet_id": _BASE_SNIPPET_ID, "tags": ["Python", "Review"]})
        respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(json=_snippet_version_item())
        report = _run(_SNIPPET_CONFIG, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert not report["failed"]


class TestSnippetAdditionalCoverage:
    def test_skip_pre_blocked_and_execution_folder_reason(self) -> None:
        from farna.cli.apply import snippet_apply

        config = parse_apply_documents(_SNIPPET_CONFIG)
        desired: dict = {KIND_SNIPPET: []}
        blocked: list = []
        snippet_apply.build_desired_views(config.entities, {}, desired, blocked, {(KIND_SNIPPET, "role-base")})
        assert not desired[KIND_SNIPPET]
        assert not blocked
        with httpx.Client() as client:
            executor = ApplyExecutor(_BASE, "key", client=client)
            with pytest.raises(ValueError, match="not found"):
                snippet_apply._apply_one_snippet(
                    executor,
                    config.entities.snippets[0],
                    "created",
                    {
                        "snippet_folders": {},
                        "workspace_ids_by_name": {"default": _DEFAULT_WORKSPACE_ID},
                        "workspace_ids_by_id": {_DEFAULT_WORKSPACE_ID: _DEFAULT_WORKSPACE_ID},
                    },
                )

    @respx.mock
    def test_folder_change_is_patched_and_existing_version_skipped(self) -> None:
        _mock_lists(
            [_snippet_item(folder_id=None)],
            folders=[{"id": _FOLDER_ID, "name": "Guides", "parent_id": None}],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item(version_no=1)]},
        )
        patch = respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}").respond(json=_snippet_item(folder_id=_FOLDER_ID))
        respx.put(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/tags").respond(json={"snippet_id": _BASE_SNIPPET_ID, "tags": ["Python", "Review"]})
        respx.post(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/versions").respond(json=_snippet_version_item(version_no=2, version_id="00000000-0000-0000-0000-000000000303"))
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      folder: Guides
      tags: [Python, Review]
      versions:
        - version: 1
          body: "Base role.\\n"
        - version: 2
          body: "Base role v2.\\n"
"""
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert not report["failed"]
        payload = json.loads(patch.calls.last.request.content)
        assert payload["folder_id"] == _FOLDER_ID


class TestSnippetAdditiveFixes:
    @respx.mock
    def test_omitted_folder_is_unmanaged_and_tags_are_added_additively(self) -> None:
        _mock_lists(
            [_snippet_item(folder_id=_FOLDER_ID, tags=["python", "extra"])],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item()]},
        )
        patch_route = respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}")
        tags_route = respx.put(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}/tags").respond(json={"snippet_id": _BASE_SNIPPET_ID, "tags": ["python", "extra", "Python", "Review"]})
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      tags: [Python, Review]
      versions:
        - version: 1
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert not report["failed"]
        assert not patch_route.called
        payload = json.loads(tags_route.calls.last.request.content)
        assert payload["tags"] == ["python", "extra", "Review"]

    @respx.mock
    def test_sheet_of_declared_tags_already_live_is_unchanged(self) -> None:
        _mock_lists(
            [_snippet_item(folder_id=_FOLDER_ID, tags=["python", "Extra", "review"])],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item()]},
        )
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      tags: [Python, Review]
      versions:
        - version: 1
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=True)
        assert _names(report, "unchanged") == ["role-base"]

    @respx.mock
    def test_explicit_null_folder_clears_binding(self) -> None:
        _mock_lists(
            [_snippet_item(folder_id=_FOLDER_ID, tags=["python", "review"])],
            versions={_BASE_SNIPPET_ID: [_snippet_version_item()]},
        )
        patch_route = respx.patch(f"{_BASE}/api/v1/snippets/{_BASE_SNIPPET_ID}").respond(json=_snippet_item(folder_id=None))
        config = """
api_version: farna.dev/v1
entities:
  snippets:
    - slug: role-base
      name: Base role
      kind: role
      folder: null
      tags: [Python, Review]
      versions:
        - version: 1
          body: "Base role.\\n"
"""
        report = _run(config, dry_run=False)
        assert _names(report, "updated") == ["role-base"]
        assert not report["failed"]
        payload = json.loads(patch_route.calls.last.request.content)
        assert payload["folder_id"] is None
