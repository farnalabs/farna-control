"""Unit tests for the check-definition management MCP tools.

Mirrors backend/tests/unit/mcp/test_get_run_output.py: we patch
``validate_current_auth`` and ``_session`` and use an ``AsyncMock`` session that
returns scripted scalars so the tools can run without a real database.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from farna.api.mcp_server import (
    create_check_definition,
    delete_check_definition,
    update_check_definition,
)

_PLACEHOLDER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PLACEHOLDER_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_API_KEY = "mk_testprefix_testsecretkey1234567890abc"
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


def _make_pipeline(*, owner_team_id: uuid.UUID | None = None) -> SimpleNamespace:
    """A pipeline row fake carrying the ``owner_team_id`` the create gate reads."""
    return SimpleNamespace(owner_team_id=owner_team_id)


def _make_check_def(**kwargs: object) -> SimpleNamespace:
    """Build a mutable fake CheckDefinition whose attributes are readable/writable."""
    defaults = {
        "id": uuid.uuid4(),
        "pipeline_id": uuid.uuid4(),
        "node_id": None,
        "name": "check",
        "check_type": "regex",
        "config_json": {},
        "pass_threshold": None,
        "suite_id": None,
        "account_id": _PLACEHOLDER_USER_ID,
        "version": 1,
        "pre_version_raw": None,
        "deleted_at": None,
        "deleted_by": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _make_session_cm(return_obj: object, side_effect: list[object] | None = None) -> AsyncMock:
    """Return an ``_session``-compatible async context manager yielding a mock session.

    ``side_effect`` scripts one ``scalar_one_or_none`` result per ``execute``
    call in order (used by the redirect path, which issues several selects);
    when omitted every ``execute`` returns ``return_obj``.
    """
    sess = AsyncMock()
    if side_effect is not None:
        results = []
        for value in side_effect:
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=value)
            results.append(r)
        sess.execute = AsyncMock(side_effect=results)
    else:
        execute_result = MagicMock()
        execute_result.scalar_one_or_none = MagicMock(return_value=return_obj)
        sess.execute = AsyncMock(return_value=execute_result)
    sess.add = MagicMock()
    sess.delete = AsyncMock()
    sess.flush = AsyncMock()
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=sess)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _set_context(role: str) -> None:
    from farna.api.mcp_server import (
        _ctx_auth_token,
        _ctx_auth_type,
        _ctx_org_id,
        _ctx_role,
        _ctx_user_id,
    )

    _ctx_org_id.set(_PLACEHOLDER_ORG_ID)
    _ctx_user_id.set(_PLACEHOLDER_USER_ID)
    _ctx_role.set(role)
    _ctx_auth_token.set(_API_KEY)
    _ctx_auth_type.set("api_key")


def _clear_context() -> None:
    from farna.api.mcp_server import (
        _ctx_auth_token,
        _ctx_auth_type,
        _ctx_org_id,
        _ctx_role,
        _ctx_user_id,
    )

    _ctx_org_id.set(None)
    _ctx_user_id.set(None)
    _ctx_role.set(None)
    _ctx_auth_token.set(None)
    _ctx_auth_type.set(None)


# ---------------------------------------------------------------------------
# create_check_definition
# ---------------------------------------------------------------------------


class TestCreateCheckDefinition:
    def setup_method(self) -> None:
        _set_context("admin")

    def teardown_method(self) -> None:
        _clear_context()

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_create_persists_and_returns_dict(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        # pipeline existence check must resolve to a truthy pipeline
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
            config_json={"k": "v"},
        )

        assert "error" not in result, result
        assert result["name"] == "my-check"
        assert result["check_type"] == "regex"
        assert result["config_json"] == {"k": "v"}
        assert result["version"] == 1

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_operator_can_create(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        """FAR-735: operators may create check definitions (admin no longer required)."""
        _set_context("operator")
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
            config_json={"k": "v"},
        )

        assert "error" not in result, result
        assert result["name"] == "my-check"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_runner_gets_insufficient_scope(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        _set_context("runner")
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
        )

        assert result["error"] == "insufficient_scope"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_viewer_gets_insufficient_scope(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        _set_context("viewer")
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
        )

        assert result["error"] == "insufficient_scope"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_invalid_check_type_rejected(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="not_a_type",
        )

        assert result["error"] == "invalid_check_type"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_unknown_pipeline_returns_not_found(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        # pipeline existence check returns None -> not found
        mock_session.return_value = _make_session_cm(None)

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
        )

        assert result["error"] == "pipeline_not_found"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_check_type_trailing_newline_rejected(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        # Pins re.fullmatch semantics: a trailing newline would be accepted by
        # re.match/$ anchors but must be rejected here.
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex\n",
        )

        assert result["error"] == "invalid_check_type"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_oversized_name_rejected(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        mock_session.return_value = _make_session_cm(_make_pipeline())

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="x" * 256,
            check_type="regex",
        )

        assert result["error"] == "invalid_name"


class TestCreateCheckDefinitionTeamScope:
    """FAR-3176: a team-scoped ``mk_`` key may only attach an check to its own team.

    DB ``rls_team_isolation`` keys on the ACCOUNT's memberships, not the key's
    ``team_id``, so a team-A key whose owning account is also in team B would
    otherwise attach an check to a team-B pipeline. The guard is
    ``_team_scoped_key_mismatch(pipeline.owner_team_id)``.
    """

    def setup_method(self) -> None:
        from farna.api.mcp_server import _ctx_team_id

        _set_context("operator")
        _ctx_team_id.set(None)

    def teardown_method(self) -> None:
        from farna.api.mcp_server import _ctx_team_id

        _ctx_team_id.set(None)
        _clear_context()

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_team_scoped_key_cannot_attach_check_to_other_teams_pipeline(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        from farna.api.mcp_server import _ctx_team_id

        _ctx_team_id.set(_TEAM_A)
        mock_session.return_value = _make_session_cm(_make_pipeline(owner_team_id=_TEAM_B))
        with patch("farna.core.check_engine.check_definition_write.create_or_update_check") as mock_create:
            result = await create_check_definition(
                pipeline_id=str(uuid.uuid4()),
                name="my-check",
                check_type="regex",
            )

        assert result["error"] == "team_boundary_violation"
        assert str(_TEAM_A) in result["detail"]
        mock_create.assert_not_called()

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_team_scoped_key_can_attach_check_to_own_teams_pipeline(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        from farna.api.mcp_server import _ctx_team_id

        _ctx_team_id.set(_TEAM_A)
        mock_session.return_value = _make_session_cm(_make_pipeline(owner_team_id=_TEAM_A))

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
        )

        assert "error" not in result, result
        assert result["name"] == "my-check"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_org_wide_key_can_attach_check_to_any_teams_pipeline(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        from farna.api.mcp_server import _ctx_team_id

        _ctx_team_id.set(None)  # org-wide key carries no team boundary
        mock_session.return_value = _make_session_cm(_make_pipeline(owner_team_id=_TEAM_B))

        result = await create_check_definition(
            pipeline_id=str(uuid.uuid4()),
            name="my-check",
            check_type="regex",
        )

        assert "error" not in result, result


# ---------------------------------------------------------------------------
# update_check_definition
# ---------------------------------------------------------------------------


class TestUpdateCheckDefinition:
    def setup_method(self) -> None:
        _set_context("admin")

    def teardown_method(self) -> None:
        _clear_context()

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_update_bumps_version_and_snapshots_pre_version_raw(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        existing = _make_check_def(name="old", version=1, config_json={"foo": "bar"})
        # execute order: load check, current PolicyGate (none), load check for the
        # update, reload PolicyGate (none) — the new model has no gate for this
        # suite-scoped check.
        mock_session.return_value = _make_session_cm(None, side_effect=[existing, None, existing, None])

        result = await update_check_definition(
            check_id=str(existing.id),
            name="new",
        )

        assert "error" not in result, result
        assert result["name"] == "new"
        assert result["version"] == 2
        assert result["pre_version_raw"] == {"config_json": {"foo": "bar"}}
        # the persisted object was mutated in place
        assert existing.version == 2

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_operator_can_update(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        """FAR-735: operators may update check definitions."""
        _set_context("operator")
        existing = _make_check_def(name="old", version=1, config_json={"foo": "bar"})
        mock_session.return_value = _make_session_cm(None, side_effect=[existing, None, existing, None])

        result = await update_check_definition(
            check_id=str(existing.id),
            name="new",
        )

        assert "error" not in result, result
        assert result["name"] == "new"
        assert result["version"] == 2

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_runner_gets_insufficient_scope(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        _set_context("runner")
        mock_session.return_value = _make_session_cm(_make_check_def())

        result = await update_check_definition(check_id=str(uuid.uuid4()), name="new")

        assert result["error"] == "insufficient_scope"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_viewer_gets_insufficient_scope(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        _set_context("viewer")
        mock_session.return_value = _make_session_cm(_make_check_def())

        result = await update_check_definition(check_id=str(uuid.uuid4()), name="new")

        assert result["error"] == "insufficient_scope"


# ---------------------------------------------------------------------------
# delete_check_definition
# ---------------------------------------------------------------------------


class TestDeleteCheckDefinition:
    def setup_method(self) -> None:
        _set_context("admin")

    def teardown_method(self) -> None:
        _clear_context()

    @patch("farna.core.audit_logger.append_audit_event", new_callable=AsyncMock)
    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_guardrail_soft_deletes_by_default(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
        mock_audit: AsyncMock,
    ) -> None:
        guardrail = _make_check_def(check_type="guardrail")
        mock_session.return_value = _make_session_cm(guardrail)

        result = await delete_check_definition(check_id=str(guardrail.id), hard=False)

        assert "error" not in result, result
        assert result["soft_deleted"] is True
        assert result["hard_deleted"] is False
        assert guardrail.deleted_at is not None
        assert guardrail.deleted_by == _PLACEHOLDER_USER_ID
        assert mock_audit.await_count == 1
        _, kwargs = mock_audit.call_args
        assert kwargs["event_type"] == "check_definition.soft_deleted"
        assert kwargs["payload_json"] == {
            "check_id": str(guardrail.id),
            "name": "check",
            "purge": False,
        }

    @patch("farna.core.audit_logger.append_audit_event", new_callable=AsyncMock)
    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_non_guardrail_hard_purges_with_audit(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
        mock_audit: AsyncMock,
    ) -> None:
        plain = _make_check_def(check_type="regex")
        cm = _make_session_cm(plain)
        mock_session.return_value = cm

        result = await delete_check_definition(check_id=str(plain.id), hard=True)

        assert "error" not in result, result
        assert result["hard_deleted"] is True
        assert cm.__aenter__.return_value.delete.called
        # Hard purge of a non-guardrail is not audited (only guardrails are).
        assert mock_audit.await_count == 0

    @patch("farna.core.audit_logger.append_audit_event", new_callable=AsyncMock)
    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_guardrail_hard_purges_with_audit(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
        mock_audit: AsyncMock,
    ) -> None:
        guardrail = _make_check_def(check_type="guardrail")
        cm = _make_session_cm(guardrail)
        mock_session.return_value = cm

        result = await delete_check_definition(check_id=str(guardrail.id), hard=True)

        assert "error" not in result, result
        assert result["hard_deleted"] is True
        assert cm.__aenter__.return_value.delete.called
        assert mock_audit.await_count == 1
        _, kwargs = mock_audit.call_args
        assert kwargs["event_type"] == "check_definition.purged"
        assert kwargs["payload_json"] == {
            "check_id": str(guardrail.id),
            "name": "check",
            "purge": True,
        }

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_operator_gets_insufficient_scope(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        """FAR-735: delete stays admin-only — operators are still denied."""
        _set_context("operator")
        mock_session.return_value = _make_session_cm(_make_check_def())

        result = await delete_check_definition(check_id=str(uuid.uuid4()))

        assert result["error"] == "insufficient_scope"

    @patch("farna.api.mcp_server.validate_current_auth", return_value=True)
    @patch("farna.api.mcp_server._session")
    async def test_missing_check_definition_returns_not_found(
        self,
        mock_session: AsyncMock,
        mock_validate_auth: AsyncMock,
    ) -> None:
        mock_session.return_value = _make_session_cm(None)

        result = await delete_check_definition(check_id=str(uuid.uuid4()))

        assert result["error"] == "check_definition_not_found"
