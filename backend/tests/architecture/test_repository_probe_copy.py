"""Architecture check: buyer-facing copy never claims arbitrary repository support.

STACK-03 and invariant 8 limit repository support to named stack tuples. The
repository probe either passes for a named tuple or declines loudly with a
reason, so buyer-facing copy and templates must never promise that the product
works with any repository, any codebase or any stack. This check scans the
buyer-facing frontend source (locale copy and Vue templates, excluding tests and
the generated API schema) plus the repository probe's own user-facing decline
strings, and proves the detector itself fails on the forbidden wording.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

_COPY_ROOTS = (
    REPO_ROOT / "frontend" / "src",
    REPO_ROOT / "backend" / "src" / "farna" / "core" / "repository_probe",
)
_SCAN_SUFFIXES = frozenset({".vue", ".ts", ".js", ".py"})
_EXCLUDED_RELATIVE_PATHS = frozenset({"frontend/src/lib/api/schema.ts"})

_PATTERNS = (
    re.compile(r"\bany\s+repos?\b", re.IGNORECASE),
    re.compile(r"\bany\s+repositor(?:y|ies)\b", re.IGNORECASE),
    re.compile(r"\ball\s+repositor(?:y|ies)\b", re.IGNORECASE),
    re.compile(r"\bevery\s+repositor(?:y|ies)\b", re.IGNORECASE),
    re.compile(r"\bany\s+codebase\b", re.IGNORECASE),
    re.compile(r"\bany\s+stack\b", re.IGNORECASE),
    re.compile(r"\ball\s+stacks\b", re.IGNORECASE),
    re.compile(r"\barbitrary\s+repositor(?:y|ies)\b", re.IGNORECASE),
    re.compile(r"\barbitrary\s+repo\b", re.IGNORECASE),
    re.compile(r"\bworks?\s+(?:with\s+|on\s+)?any\s+(?:repo|repositor(?:y|ies)|codebase|stack|project)\b", re.IGNORECASE),
    re.compile(r"\buniversal\s+repositor(?:y|ies)?\s+support\b", re.IGNORECASE),
    re.compile(r"\bsupports?\s+(?:any|all|every)\s+(?:repo|repositor(?:y|ies)|codebase|stack)\b", re.IGNORECASE),
)


def find_arbitrary_support_claims(text: str) -> list[str]:
    """Return every forbidden arbitrary-support phrase in *text*, with its line."""
    findings: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern in _PATTERNS:
            match = pattern.search(line)
            if match is not None:
                findings.append(f"line {number}: {match.group(0)!r}")
    return findings


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for root in _COPY_ROOTS:
        if not root.is_dir():
            raise AssertionError(f"repository probe copy scan root is missing: {root.relative_to(REPO_ROOT).as_posix()}")
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in _SCAN_SUFFIXES:
                continue
            relative = path.relative_to(REPO_ROOT).as_posix()
            if relative in _EXCLUDED_RELATIVE_PATHS:
                continue
            if "/__tests__/" in f"/{relative}":
                continue
            files.append(path)
    return files


def test_buyer_facing_copy_makes_no_arbitrary_repository_support_claim() -> None:
    files = _scanned_files()

    assert files
    findings: list[str] = []
    for path in files:
        relative = path.relative_to(REPO_ROOT).as_posix()
        for finding in find_arbitrary_support_claims(path.read_text(encoding="utf-8")):
            findings.append(f"{relative}: {finding}")

    assert not findings, "buyer-facing copy must not claim support for arbitrary repositories:\n" + "\n".join(f"  {finding}" for finding in findings)


@pytest.mark.parametrize(
    "phrase",
    [
        "Works with any repo",
        "Supports any repository",
        "Runs on any codebase",
        "Any stack is supported",
        "Handles every repository",
        "Works on arbitrary repository layouts",
    ],
)
def test_detector_flags_arbitrary_repository_support_phrases(phrase: str) -> None:
    assert find_arbitrary_support_claims(phrase)


def test_detector_accepts_named_stack_copy() -> None:
    text = "Python with uv and pytest is the named stack. The repository check declines for other repositories."

    assert not find_arbitrary_support_claims(text)
