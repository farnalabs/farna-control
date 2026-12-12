"""Proving tests for the FAR-3163 ``node_runner_common`` extraction (slice 2).

The extraction moves low-level internals out of ``node_runner`` into
``node_runner_common`` and re-exports them so the 160+ intra-module references
and every test monkeypatch string target (``...node_runner._parse_uuid_opt``,
etc.) keep resolving unchanged. These tests pin the two properties that make
the move behaviour-preserving:

* every extracted name is the SAME object whether imported from
  ``node_runner_common`` or through the ``node_runner`` re-export, and
* the extracted logger keeps the original dotted name
  ``farna.core.pipeline_engine.node_runner``. A ``__name__``-based logger would
  have silently become ``...node_runner_common`` and broken every caplog filter
  and logger-name assertion that targets the pre-extraction name.
"""

import logging
import uuid

from farna.core.pipeline_engine import node_runner, node_runner_common


class TestReExportIdentity:
    def test_logger_is_the_same_object(self) -> None:
        assert node_runner._log is node_runner_common._log

    def test_logger_keeps_original_dotted_name(self) -> None:
        assert node_runner_common._log.name == "farna.core.pipeline_engine.node_runner"
        assert logging.getLogger("farna.core.pipeline_engine.node_runner") is node_runner_common._log

    def test_extracted_callables_are_re_exported_by_identity(self) -> None:
        for name in (
            "_parse_uuid_opt",
            "_path_matches_any_glob",
            "_refuse_e2b_probe_when_air_gapped",
            "_runner_binding_env_profile_id",
            "get_conformance_ctx",
        ):
            assert getattr(node_runner, name) is getattr(node_runner_common, name)

    def test_conformance_context_var_is_the_same_object(self) -> None:
        assert node_runner._conformance_ctx_cv is node_runner_common._conformance_ctx_cv


class TestParseUuidOpt:
    def test_none_returns_none(self) -> None:
        assert node_runner_common._parse_uuid_opt(None) is None

    def test_unparseable_returns_none(self) -> None:
        assert node_runner_common._parse_uuid_opt("not-a-uuid") is None

    def test_valid_uuid_string_parses(self) -> None:
        value = uuid.uuid4()
        assert node_runner_common._parse_uuid_opt(str(value)) == value

    def test_uuid_passthrough(self) -> None:
        value = uuid.uuid4()
        assert node_runner_common._parse_uuid_opt(value) == value


class TestPathMatchesAnyGlob:
    def test_basename_glob_matches(self) -> None:
        assert node_runner_common._path_matches_any_glob("/home/user/out.txt", ["*.txt"]) is True

    def test_no_match_returns_false(self) -> None:
        assert node_runner_common._path_matches_any_glob("/home/user/out.txt", ["*.json"]) is False
