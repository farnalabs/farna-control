"""Branch-only write invariants for onboarding jobs."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

_DEFAULT_BRANCHES = frozenset({"main", "master", "trunk", "develop"})
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,180}$")

# Paths an onboarding job must never write, even when a caller supplies an
# otherwise-empty or wide changed-path scope: repository workflow/CI settings
# can execute arbitrary code or widen permissions, and git metadata controls
# what a checkout records.
_FORBIDDEN_CHANGED_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/actions/",
    ".gitlab/",
    ".circleci/",
    ".buildkite/",
)
_FORBIDDEN_CHANGED_FILES: frozenset[str] = frozenset(
    {
        ".gitlab-ci.yml",
        ".github/dependabot.yml",
        ".github/settings.yml",
        ".github/codeowners",
        "codeowners",
        "azure-pipelines.yml",
        "bitbucket-pipelines.yml",
        "jenkinsfile",
        ".travis.yml",
        "appveyor.yml",
        ".drone.yml",
    }
)


def _normalised_changed_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lower()


class BranchSafetyError(ValueError):
    """Raised when a job would violate branch or preservation rules."""


def generate_branch_name(*, job: str, run_id: str, target: str) -> str:
    """Generate a stable collision-resistant branch name without trusting target text."""
    digest = hashlib.sha256(f"{job}\0{run_id}\0{target}".encode()).hexdigest()[:20]
    slug = re.sub(r"[^a-z0-9]+", "-", job.lower()).strip("-") or "job"
    return f"onboarding/{slug}/{digest}"


def assert_valid_ref_name(branch: str) -> None:
    """Reject empty or unsafe repository ref names.

    Fail-closed on full-ref forms: a ``refs/`` prefix and the ``HEAD``
    pseudo-ref are never accepted as a writable branch name, so a caller
    cannot smuggle ``refs/heads/main`` past a short-name default-branch check.
    """
    lowered = branch.lower()
    parts = branch.split("/")
    unsafe_part = any(part.startswith(".") or part.endswith((".", ".lock")) for part in parts)
    if not branch or not _SAFE_REF.fullmatch(branch) or ".." in branch or lowered.startswith("refs/") or lowered == "head" or branch.endswith(("/", ".")) or "//" in branch or unsafe_part:
        raise BranchSafetyError("branch name is not a safe repository ref")


def assert_not_default_branch(branch: str, defaults: Iterable[str] = _DEFAULT_BRANCHES) -> None:
    """Fail closed if a branch could write to a default branch."""
    assert_valid_ref_name(branch)
    default_names = {defaults.strip().lower()} if isinstance(defaults, str) else {item.strip().lower() for item in defaults}
    if branch.strip().lower() in default_names:
        raise BranchSafetyError(f"writes to default branch are forbidden: {branch!r}")


def assert_clean_start(*, is_clean: bool) -> None:
    """Require a clean starting tree before any branch work begins."""
    if not is_clean:
        raise BranchSafetyError("workspace must be clean before an onboarding job starts")


def assert_changed_paths_in_scope(changed_paths: Iterable[str], allowed_prefixes: Iterable[str]) -> None:
    """Require every changed path to stay inside the declared relative scope."""
    prefixes = tuple(prefix.rstrip("/") + "/" for prefix in allowed_prefixes)
    for path in changed_paths:
        normalized = path.replace("\\", "/")
        if not normalized or normalized.startswith("/") or ":" in normalized or ".." in normalized.split("/") or not any(normalized.startswith(prefix) for prefix in prefixes):
            raise BranchSafetyError(f"changed path is outside the declared scope: {path!r}")


def assert_changed_paths_not_forbidden(changed_paths: Iterable[str]) -> None:
    """Refuse workflow, CI-settings and git-metadata paths regardless of scope.

    Runs on every changed path before any branch write, so an empty or wide
    caller-supplied scope can never authorise repository workflow/settings
    edits.
    """
    for path in changed_paths:
        normalized = _normalised_changed_path(path)
        parts = normalized.split("/")
        if any(prefix in normalized for prefix in _FORBIDDEN_CHANGED_PREFIXES) or normalized in _FORBIDDEN_CHANGED_FILES or ".git" in parts:
            raise BranchSafetyError(f"changed path is a protected workflow, setting or git metadata path: {path!r}")


def assert_no_merge_capability(granted: Iterable[str]) -> None:
    """Onboarding jobs never merge."""
    if any("merge" in capability.lower() for capability in granted):
        raise BranchSafetyError("onboarding jobs cannot merge branches")


def assert_preserve_on_failure(*, delete_branch: bool = False) -> None:
    """A failed job preserves its branch and artefacts and never deletes user work."""
    if delete_branch:
        raise BranchSafetyError("onboarding jobs must preserve branches after failure")
