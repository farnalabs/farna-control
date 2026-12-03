"""FAR-2935 — the deterministic licence and dependency gate.

These tests prove the acceptance criteria at the decision layer (no DB, no
network): an introduced forbidden licence or blocking severity fails, a
baseline violation does not fail and appears in the output, an expired waiver
stops suppressing, the same manifest and policy produce the same verdict twice,
and a baseline cannot be created without a real operator acceptance and owner.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from farna.core.licence_gate.baseline import (
    BaselineError,
    BaselineNotAcceptedError,
    BaselineOwnerError,
    baseline_output_section,
    build_baseline_specs,
)
from farna.core.licence_gate.content import entry_declares_licence_gate_baseline
from farna.core.licence_gate.policy import (
    SEVERITY_CRITICAL,
    SEVERITY_HIGH,
    SEVERITY_MEDIUM,
    LicencePolicy,
    default_policy,
    licence_alternatives,
    normalise_licence,
    policy_summary,
)
from farna.core.licence_gate.scanner import (
    Dependency,
    ManifestParseError,
    collect_dependencies,
    manifest_fingerprint,
    parse_licence_inventory,
    parse_manifest,
)
from farna.core.licence_gate.verdict import (
    KIND_BASELINE,
    KIND_WAIVER,
    WaiverView,
    baseline_findings_hash,
    evaluate,
    finding_key,
)

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_OWNER = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _waiver(
    *,
    package: str,
    licence: str,
    kind: str = KIND_WAIVER,
    expires_at: datetime | None = None,
) -> WaiverView:
    return WaiverView(
        finding_key=finding_key(package, licence),
        kind=kind,
        owner_account_id=str(_OWNER),
        owner_identity="operator@example.com",
        created_at=_NOW - timedelta(days=1),
        reason="reviewed and accepted",
        expires_at=expires_at or _NOW + timedelta(days=30),
    )


def _deps(**entries: str) -> tuple[Dependency, ...]:
    return tuple(Dependency(name=name, version="1.0.0", licence=licence, manifest="requirements.txt") for name, licence in entries.items())


class TestDeterministicVerdict:
    def test_same_manifest_and_policy_produce_the_same_verdict_twice(self) -> None:
        dependencies = _deps(agpl="AGPL-3.0", permissive="MIT")
        policy = default_policy()

        first = evaluate(dependencies, policy, (), now=_NOW)
        second = evaluate(dependencies, policy, (), now=_NOW)

        assert first.to_dict() == second.to_dict()
        assert first.verdict_hash == second.verdict_hash
        assert first.verdict == "fail"

    def test_the_policy_version_is_recorded_with_the_verdict(self) -> None:
        policy = default_policy()
        verdict = evaluate(_deps(permissive="MIT"), policy, (), now=_NOW)

        assert verdict.policy_version == policy.version
        assert verdict.to_dict()["policy_version"] == policy.version

    def test_a_changed_policy_changes_the_version(self) -> None:
        base = default_policy()
        stricter = LicencePolicy(forbidden_licences=base.forbidden_licences | {"MIT"})

        assert stricter.version != base.version

    def test_dependency_order_does_not_change_the_verdict(self) -> None:
        forward = _deps(a="MIT", b="AGPL-3.0")
        reverse = tuple(reversed(forward))

        assert evaluate(forward, default_policy(), (), now=_NOW).to_dict() == evaluate(reverse, default_policy(), (), now=_NOW).to_dict()


class TestIntroducedViolationsFail:
    def test_a_forbidden_licence_fails(self) -> None:
        verdict = evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW)

        assert verdict.verdict == "fail"
        assert [finding.package_name for finding in verdict.blocking] == ["package"]
        assert verdict.blocking[0].severity == SEVERITY_CRITICAL

    def test_a_blocking_severity_fails_even_when_not_forbidden(self) -> None:
        verdict = evaluate(_deps(package="GPL-3.0"), default_policy(), (), now=_NOW)

        assert verdict.verdict == "fail"
        assert verdict.blocking[0].severity == SEVERITY_HIGH

    def test_an_unknown_licence_fails_closed(self) -> None:
        verdict = evaluate(_deps(package=""), default_policy(), (), now=_NOW)

        assert verdict.verdict == "fail"
        assert not verdict.blocking[0].licence

    def test_a_permissive_only_manifest_passes(self) -> None:
        verdict = evaluate(_deps(a="MIT", b="Apache-2.0", c="BSD-3-Clause"), default_policy(), (), now=_NOW)

        assert verdict.verdict == "pass"
        assert not verdict.blocking


class TestBaselineAndWaivers:
    def test_a_baseline_violation_does_not_fail_and_appears_in_output(self) -> None:
        dependencies = _deps(package="AGPL-3.0")
        waiver = _waiver(package="package", licence="AGPL-3.0", kind=KIND_BASELINE)

        verdict = evaluate(dependencies, default_policy(), [waiver], now=_NOW)

        assert verdict.verdict == "pass"
        assert verdict.counts["baseline"] == 1
        assert verdict.to_dict()["baseline"][0]["package"] == "package"
        assert verdict.to_dict()["baseline"][0]["suppressed_by"] == KIND_BASELINE

    def test_an_introduced_violation_still_fails_alongside_a_baseline(self) -> None:
        baseline = _waiver(package="old", licence="AGPL-3.0", kind=KIND_BASELINE)
        dependencies = _deps(old="AGPL-3.0", new="AGPL-3.0")

        verdict = evaluate(dependencies, default_policy(), [baseline], now=_NOW)

        assert verdict.verdict == "fail"
        assert [finding.package_name for finding in verdict.blocking] == ["new"]
        assert [finding.package_name for finding in verdict.baseline] == ["old"]

    def test_an_active_waiver_suppresses(self) -> None:
        dependencies = _deps(package="GPL-3.0")
        waiver = _waiver(package="package", licence="GPL-3.0")

        verdict = evaluate(dependencies, default_policy(), [waiver], now=_NOW)

        assert verdict.verdict == "pass"
        assert verdict.counts["waived"] == 1
        assert verdict.waived[0].suppressed_by == KIND_WAIVER

    def test_an_expired_waiver_no_longer_suppresses(self) -> None:
        dependencies = _deps(package="GPL-3.0")
        expired = _waiver(
            package="package",
            licence="GPL-3.0",
            expires_at=_NOW - timedelta(seconds=1),
        )

        verdict = evaluate(dependencies, default_policy(), [expired], now=_NOW)

        assert verdict.verdict == "fail"
        assert verdict.counts["expired_waivers"] == 1
        assert verdict.expired[0].package_name == "package"

    def test_a_waiver_for_a_different_finding_does_not_suppress(self) -> None:
        dependencies = _deps(package="GPL-3.0")
        other = _waiver(package="another-package", licence="GPL-3.0")

        verdict = evaluate(dependencies, default_policy(), [other], now=_NOW)

        assert verdict.verdict == "fail"


class TestBaselineOwnership:
    def _findings(self) -> tuple:
        return evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW).findings

    def test_an_unaccepted_baseline_is_refused(self) -> None:
        with pytest.raises(BaselineNotAcceptedError, match="did not explicitly accept"):
            build_baseline_specs(
                self._findings(),
                policy=default_policy(),
                accepted=False,
                owner_account_id=_OWNER,
                owner_identity="operator@example.com",
                reason="accepted",
                now=_NOW,
            )

    def test_a_baseline_without_an_owner_account_is_refused(self) -> None:
        with pytest.raises(BaselineOwnerError, match="account id"):
            build_baseline_specs(
                self._findings(),
                policy=default_policy(),
                accepted=True,
                owner_account_id=None,
                owner_identity="operator@example.com",
                reason="accepted",
                now=_NOW,
            )

    def test_a_placeholder_owner_identity_is_refused(self) -> None:
        with pytest.raises(BaselineOwnerError, match="placeholder"):
            build_baseline_specs(
                self._findings(),
                policy=default_policy(),
                accepted=True,
                owner_account_id=_OWNER,
                owner_identity="unknown",
                reason="accepted",
                now=_NOW,
            )

    def test_a_nil_owner_uuid_is_refused(self) -> None:
        with pytest.raises(BaselineOwnerError, match="nil UUID"):
            build_baseline_specs(
                self._findings(),
                policy=default_policy(),
                accepted=True,
                owner_account_id=uuid.UUID(int=0),
                owner_identity="operator@example.com",
                reason="accepted",
                now=_NOW,
            )

    def test_a_real_acceptance_carries_owner_date_reason_and_expiry(self) -> None:
        specs = build_baseline_specs(
            self._findings(),
            policy=default_policy(),
            accepted=True,
            owner_account_id=_OWNER,
            owner_identity="operator@example.com",
            reason="reviewed at install",
            now=_NOW,
        )

        assert len(specs) == 1
        assert specs[0].owner_account_id == _OWNER
        assert specs[0].owner_identity == "operator@example.com"
        assert specs[0].created_at == _NOW
        assert specs[0].reason == "reviewed at install"
        assert specs[0].expires_at > _NOW


class TestScanner:
    def test_requirements_parse_and_are_sorted(self) -> None:
        text = "zeta==1.0\n# comment\nalpha>=2.0\n-r other.txt\n"
        dependencies = parse_manifest("requirements.txt", text)

        assert [dependency.name for dependency in dependencies] == ["zeta", "alpha"]

    def test_package_lock_supplies_licence_metadata(self) -> None:
        manifests = {
            "package.json": '{"dependencies": {"left-pad": "^1.0.0"}}',
            "package-lock.json": '{"lockfileVersion": 3, "packages": {"": {}, "node_modules/left-pad": {"version": "1.3.0", "license": "MIT"}}}',
        }

        dependencies = collect_dependencies(manifests)

        assert len(dependencies) == 1
        assert dependencies[0].licence == "MIT"

    def test_nested_lockfile_copy_with_a_different_licence_is_not_dropped(self) -> None:
        # A tree can lock the same package at two locations with different
        # licences (for example a nested copy that could not be deduped).
        # Merging by name alone kept the MIT row and silently dropped the
        # forbidden AGPL copy, so the gate passed a tree containing AGPL.
        text = '{"lockfileVersion": 3, "packages": {"node_modules/foo": {"version": "1.0.0", "license": "MIT"}, "node_modules/z/node_modules/foo": {"version": "2.0.0", "license": "AGPL-3.0"}}}'

        dependencies = collect_dependencies({"package-lock.json": text})

        rows = {(dependency.name, dependency.version, dependency.licence) for dependency in dependencies}
        assert ("foo", "1.0.0", "MIT") in rows
        assert ("foo", "2.0.0", "AGPL-3.0") in rows

    def test_merge_keeps_one_row_when_no_licence_metadata_is_present(self) -> None:
        # Two manifests describe the same package but neither carries a
        # licence, so the name collapses to a single fail-closed (unknown) row.
        manifests = {
            "package.json": '{"dependencies": {"left-pad": "^1.0.0"}}',
            "requirements.txt": "left-pad==1.3.0\n",
        }

        dependencies = collect_dependencies(manifests)

        rows = [dependency for dependency in dependencies if dependency.name == "left-pad"]
        assert len(rows) == 1
        assert not rows[0].licence

    def test_duplicate_same_licence_rows_collapse_to_one(self) -> None:
        # Two lock locations for one package with the SAME licence are one
        # obligation, so they collapse; only distinct licences stay separate.
        text = '{"lockfileVersion": 3, "packages": {"node_modules/foo": {"version": "1.0.0", "license": "MIT"}, "node_modules/z/node_modules/foo": {"version": "2.0.0", "license": "MIT"}}}'

        dependencies = collect_dependencies({"package-lock.json": text})

        rows = [dependency for dependency in dependencies if dependency.name == "foo"]
        assert len(rows) == 1
        assert rows[0].licence == "MIT"

    def test_explicit_inventory_wins_over_lockfile_metadata(self) -> None:
        manifests = {
            "package.json": '{"dependencies": {"left-pad": "^1.0.0"}}',
            "package-lock.json": '{"packages": {"node_modules/left-pad": {"version": "1.3.0", "license": "MIT"}}}',
            "licence-inventory.json": '{"left-pad": "AGPL-3.0"}',
        }

        dependencies = collect_dependencies(manifests)

        assert dependencies[0].licence == "AGPL-3.0"

    def test_two_resolved_versions_of_one_package_retain_the_forbidden_copy(self) -> None:
        # FAR-2935 regression: keying the merge by name only let the MIT 1.0.0
        # copy overwrite the AGPL-3.0 2.0.0 copy (fail-open). Both resolved
        # copies must survive, and the forbidden one must block.
        manifests = {"package-lock.json": ('{"lockfileVersion": 3, "packages": {"node_modules/foo": {"version": "1.0.0", "license": "MIT"},"node_modules/z/node_modules/foo": {"version": "2.0.0", "license": "AGPL-3.0"}}}')}

        dependencies = collect_dependencies(manifests)
        verdict = evaluate(dependencies, default_policy(), (), now=_NOW)

        assert [(dependency.version, dependency.licence) for dependency in dependencies] == [
            ("1.0.0", "MIT"),
            ("2.0.0", "AGPL-3.0"),
        ]
        assert verdict.verdict == "fail"
        assert [(finding.package_name, finding.version, finding.licence) for finding in verdict.blocking] == [("foo", "2.0.0", "AGPL-3.0")]

    def test_an_unsupported_manifest_is_refused_not_skipped(self) -> None:
        with pytest.raises(ManifestParseError, match="unsupported manifest"):
            parse_manifest("dependencies.unknown", "whatever")

    def test_a_malformed_manifest_is_refused(self) -> None:
        with pytest.raises(ManifestParseError, match="invalid JSON"):
            parse_manifest("package.json", "{not json")

    def test_licence_normalisation_is_case_insensitive(self) -> None:
        assert normalise_licence("apache-2.0") == "APACHE-2.0"


class TestSupportedManifests:
    def test_go_mod_parses_inline_and_block_requires(self) -> None:
        text = "module example\nrequire example.com/one v1.2.3\nrequire (\n    example.com/two v2.0.0 // indirect\n)\n"

        dependencies = parse_manifest("go.mod", text)

        assert [dependency.name for dependency in dependencies] == ["example.com/one", "example.com/two"]

    def test_cargo_toml_parses_tables(self) -> None:
        text = '[dependencies]\nserde = "1.0"\n[dependencies.tokio]\nversion = "1.0"\n[dev-dependencies]\ntempfile = "3"\n[workspace.dependencies]\nanyhow = "1"\n'

        dependencies = parse_manifest("Cargo.toml", text)

        assert {dependency.name for dependency in dependencies} == {"serde", "tokio", "tempfile", "anyhow"}

    def test_pyproject_parses_pep621_and_poetry_groups(self) -> None:
        text = '[project]\ndependencies = ["requests>=2", "urllib3"]\n[project.optional-dependencies]\ndev = ["pytest"]\n[tool.poetry.dependencies]\npython = "^3.12"\nhttpx = "^0.27"\n[tool.poetry.group.docs.dependencies]\nmkdocs = "^1"\n'

        dependencies = parse_manifest("pyproject.toml", text)

        assert {dependency.name for dependency in dependencies} == {"requests", "urllib3", "pytest", "httpx", "mkdocs"}

    def test_composer_json_parses_require_sections(self) -> None:
        text = '{"require": {"vendor/pkg": "^1.0"}, "require-dev": {"vendor/dev": "^2.0"}}'

        dependencies = parse_manifest("composer.json", text)

        assert {dependency.name for dependency in dependencies} == {"vendor/pkg", "vendor/dev"}

    def test_package_lock_legacy_nested_dependencies_are_parsed(self) -> None:
        text = '{"dependencies": {"root": {"version": "1", "license": {"type": "MIT"}, "dependencies": {"nested": {"version": "2", "license": "BSD-3-Clause"}}}}}'

        dependencies = parse_manifest("package-lock.json", text)

        assert {dependency.name for dependency in dependencies} == {"root", "nested"}

    def test_pep508_markers_and_extras_are_stripped(self) -> None:
        dependencies = parse_manifest("requirements.txt", "requests[security]>=2; python_version > '3.8'\n")

        assert dependencies[0].name == "requests"
        assert dependencies[0].version == ">=2"

    def test_a_requirement_line_with_no_package_name_is_skipped(self) -> None:
        dependencies = parse_manifest("requirements.txt", "==1.0\n")

        assert not dependencies

    def test_package_lock_ignores_a_non_object_entry_and_an_unclassifiable_licence(self) -> None:
        text = '{"packages": {"node_modules/bad": "not-an-object", "node_modules/pkg": {"version": "1", "license": 7}}}'

        dependencies = parse_manifest("package-lock.json", text)

        assert [dependency.name for dependency in dependencies] == ["pkg"]
        assert not dependencies[0].licence

    def test_package_lock_reads_a_named_licence_object_and_falls_back_when_it_cannot(self) -> None:
        text = '{"packages": {"node_modules/named": {"version": "1", "license": {"name": "MIT"}}, "node_modules/bad": {"version": "1", "license": {"type": 7}}}}'

        dependencies = parse_manifest("package-lock.json", text)

        by_name = {dependency.name: dependency for dependency in dependencies}
        assert by_name["named"].licence == "MIT"
        assert not by_name["bad"].licence

    def test_legacy_lock_ignores_a_non_object_entry(self) -> None:
        dependencies = parse_manifest("package-lock.json", '{"dependencies": {"bad": "nope", "good": {"version": "1"}}}')

        assert [dependency.name for dependency in dependencies] == ["good"]

    def test_pyproject_ignores_a_non_list_dependency_block_and_non_string_entries(self) -> None:
        text = '[project]\ndependencies = "not-a-list"\n[project.optional-dependencies]\ndev = [1, "pytest"]\n'

        dependencies = parse_manifest("pyproject.toml", text)

        assert [dependency.name for dependency in dependencies] == ["pytest"]

    def test_pyproject_without_project_or_tool_sections_yields_nothing(self) -> None:
        assert not parse_manifest("pyproject.toml", "[build-system]\nrequires = []\n")

    def test_pyproject_ignores_a_non_object_optional_dependency_block(self) -> None:
        assert not parse_manifest("pyproject.toml", '[project]\noptional-dependencies = "nope"\n')

    def test_pyproject_ignores_non_object_poetry_groups(self) -> None:
        text = '[tool.poetry]\ngroup = "nope"\n'

        assert not parse_manifest("pyproject.toml", text)

    def test_pyproject_ignores_a_non_object_poetry_group_entry(self) -> None:
        text = "[tool.poetry.group.docs]\n"

        assert not parse_manifest("pyproject.toml", text)

    def test_pyproject_skips_a_requirement_that_cannot_be_parsed(self) -> None:
        dependencies = parse_manifest("pyproject.toml", '[project]\ndependencies = ["==1.0", "pytest"]\n')

        assert [dependency.name for dependency in dependencies] == ["pytest"]

    def test_go_mod_skips_a_short_require_line(self) -> None:
        dependencies = parse_manifest("go.mod", "require single\n")

        assert not dependencies

    def test_cargo_toml_handles_a_non_string_non_table_value(self) -> None:
        dependencies = parse_manifest("Cargo.toml", "[dependencies]\nweird = 1\n")

        assert not dependencies[0].version

    def test_go_mod_skips_blank_and_comment_only_lines(self) -> None:
        text = "module example\n\n// a comment\nrequire example.com/one v1.0.0\n"

        dependencies = parse_manifest("go.mod", text)

        assert [dependency.name for dependency in dependencies] == ["example.com/one"]

    def test_composer_handles_a_missing_section(self) -> None:
        dependencies = parse_manifest("composer.json", '{"require": {"vendor/pkg": "^1"}}')

        assert [dependency.name for dependency in dependencies] == ["vendor/pkg"]

    def test_an_inventory_file_parsed_as_a_manifest_yields_no_dependency_rows(self) -> None:
        assert not parse_manifest("licence-inventory.json", '{"pkg": "MIT"}')


class TestMalformedManifests:
    def test_package_json_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be a JSON object"):
            parse_manifest("package.json", "[]")

    def test_package_json_dependency_section_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be an object"):
            parse_manifest("package.json", '{"dependencies": []}')

    def test_package_lock_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be a JSON object"):
            parse_manifest("package-lock.json", "[]")

    def test_composer_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be a JSON object"):
            parse_manifest("composer.json", "[]")

    def test_composer_dependency_section_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be an object"):
            parse_manifest("composer.json", '{"require": []}')

    def test_invalid_toml_is_refused(self) -> None:
        with pytest.raises(ManifestParseError, match="invalid TOML"):
            parse_manifest("pyproject.toml", "[project\n")

    def test_a_licence_inventory_must_be_an_object(self) -> None:
        with pytest.raises(ManifestParseError, match="must be a JSON object"):
            parse_licence_inventory("[]")

    def test_a_licence_inventory_value_must_be_a_string(self) -> None:
        with pytest.raises(ManifestParseError, match="must be a string"):
            parse_licence_inventory('{"pkg": 1}')


class TestPolicyBranches:
    def test_or_expression_alternatives_split_on_or(self) -> None:
        assert licence_alternatives("MIT OR GPL-3.0") == ("MIT", "GPL-3.0")

    def test_an_or_expression_takes_the_worst_severity(self) -> None:
        assert default_policy().severity_for("MIT OR GPL-3.0") == SEVERITY_HIGH

    def test_an_empty_licence_takes_the_unknown_severity(self) -> None:
        assert default_policy().severity_for("") == SEVERITY_HIGH

    def test_a_medium_licence_does_not_block(self) -> None:
        policy = default_policy()

        assert policy.blocks("MPL-2.0", SEVERITY_MEDIUM) is False
        assert policy.requires_waiver("MPL-2.0", SEVERITY_MEDIUM) is False
        assert policy.requires_waiver("AGPL-3.0", SEVERITY_CRITICAL) is True

    def test_an_unknown_severity_string_is_refused_by_the_policy(self) -> None:
        with pytest.raises(ValueError, match="not a known severity"):
            LicencePolicy(unknown_licence_severity="nope")

    def test_an_empty_unknown_severity_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            LicencePolicy(unknown_licence_severity="")

    def test_a_negative_baseline_expiry_is_refused(self) -> None:
        with pytest.raises(ValueError, match=">= 0"):
            LicencePolicy(baseline_expiry_days=-1)

    def test_the_policy_summary_names_the_version_and_rules(self) -> None:
        summary = policy_summary()

        assert summary["policy_version"] == default_policy().version
        assert summary["forbidden_licences"]


class TestSmallHelpers:
    def test_manifest_fingerprint_is_stable(self) -> None:
        dependencies = _deps(a="MIT", b="AGPL-3.0")

        assert manifest_fingerprint(dependencies) == manifest_fingerprint(tuple(reversed(dependencies)))

    def test_baseline_findings_hash_is_order_independent(self) -> None:
        findings = evaluate(_deps(a="AGPL-3.0", b="GPL-3.0"), default_policy(), (), now=_NOW).blocking

        assert baseline_findings_hash(findings) == baseline_findings_hash(tuple(reversed(findings)))

    def test_baseline_output_section_puts_the_baseline_at_the_top(self) -> None:
        verdict = evaluate(_deps(package="MIT"), default_policy(), (), now=_NOW)

        section = baseline_output_section(verdict)

        assert section["baseline_count"] == 0
        assert section["policy_version"] == default_policy().version

    def test_entry_declaration_detection_handles_none(self) -> None:
        assert entry_declares_licence_gate_baseline(None) is False

    def test_an_advisory_finding_is_not_captured_in_a_baseline(self) -> None:
        findings = evaluate(_deps(package="MPL-2.0"), default_policy(), (), now=_NOW).findings

        specs = build_baseline_specs(
            findings,
            policy=default_policy(),
            accepted=True,
            owner_account_id=_OWNER,
            owner_identity="operator@example.com",
            reason="reviewed",
            now=_NOW,
        )

        assert not specs

    def test_a_baseline_reason_is_required(self) -> None:
        findings = evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW).findings
        with pytest.raises(BaselineError, match="reason"):
            build_baseline_specs(
                findings,
                policy=default_policy(),
                accepted=True,
                owner_account_id=_OWNER,
                owner_identity="operator@example.com",
                reason=" ",
                now=_NOW,
            )

    def test_a_baseline_expiry_must_be_in_the_future(self) -> None:
        findings = evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW).findings
        with pytest.raises(BaselineError, match="future"):
            build_baseline_specs(
                findings,
                policy=default_policy(),
                accepted=True,
                owner_account_id=_OWNER,
                owner_identity="operator@example.com",
                reason="reviewed",
                now=_NOW,
                expires_at=_NOW,
            )

    def test_a_blank_owner_identity_is_refused(self) -> None:
        findings = evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW).findings
        with pytest.raises(BaselineOwnerError, match="requires the operator's identity"):
            build_baseline_specs(
                findings,
                policy=default_policy(),
                accepted=True,
                owner_account_id=_OWNER,
                owner_identity="   ",
                reason="reviewed",
                now=_NOW,
            )

    def test_an_over_long_owner_identity_is_refused(self) -> None:
        findings = evaluate(_deps(package="AGPL-3.0"), default_policy(), (), now=_NOW).findings
        with pytest.raises(BaselineOwnerError, match="too long"):
            build_baseline_specs(
                findings,
                policy=default_policy(),
                accepted=True,
                owner_account_id=_OWNER,
                owner_identity="x" * 321,
                reason="reviewed",
                now=_NOW,
            )


class TestWaiverValidation:
    def _valid(self, **overrides: object) -> dict[str, object]:
        values: dict[str, object] = {
            "finding_key": "key",
            "kind": KIND_WAIVER,
            "owner_account_id": str(_OWNER),
            "owner_identity": "operator@example.com",
            "created_at": _NOW,
            "reason": "reviewed",
            "expires_at": _NOW + timedelta(days=1),
        }
        values.update(overrides)
        return values

    def test_an_unknown_kind_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown waiver kind"):
            WaiverView(**self._valid(kind="other"))

    def test_an_empty_finding_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="finding_key"):
            WaiverView(**self._valid(finding_key=""))

    def test_an_empty_owner_identity_is_refused(self) -> None:
        with pytest.raises(ValueError, match="owner_identity"):
            WaiverView(**self._valid(owner_identity=" "))

    def test_an_empty_reason_is_refused(self) -> None:
        with pytest.raises(ValueError, match="reason"):
            WaiverView(**self._valid(reason=" "))
