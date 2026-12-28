#!/usr/bin/env python3
"""FAR-3022: decide whether a package version is published on PyPI.

A single 404 from either PyPI endpoint is NOT proof that a version is absent.
The JSON endpoint can lag the simple index, which is what happened on the 0.4.0
promote: the upload succeeded (``... 200 OK`` for the wheel and the sdist),
``/pypi/farna-control/0.4.0/json`` returned 404 for a short window, while
``/simple/farna-control/`` already listed 0.4.0. A re-run of the publish job
during that window would attempt a duplicate upload, which PyPI rejects with
``File already exists``.

This helper queries BOTH endpoints, retries a bounded number of times, and only
reports ABSENT when both endpoints agree the version is absent on the final
attempt. A clean JSON 404 plus a clean simple-index 404 is conclusive for a
package that has never been published. States and exit codes:

  PUBLISHED  exit 0  version present. The published filenames print to stdout,
                     one per line, so the caller can compare them to its build.
  ABSENT     exit 1  both endpoints cleanly report the version absent on the
                     final attempt (JSON 404 plus simple 200 with no matching
                     file, or JSON 404 plus simple 404 for a never-published
                     package). The explicit marker line ``ABSENT`` prints to
                     stdout so a caller can tell a conclusive absence from a
                     crash that merely exited non-zero.
  UNKNOWN    exit 2  a network error or 5xx prevented a conclusive answer, or
                     the helper hit an unexpected error. This fails closed: an
                     unknown state is never absence, and an unexpected helper
                     crash maps here too, never to exit 1 (ABSENT).

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, unquote

JSON_URL = "https://pypi.org/pypi/{package}/{version}/json"
SIMPLE_URL = "https://pypi.org/simple/{package}/"
DEFAULT_ATTEMPTS = 6
DEFAULT_DELAY_SECONDS = 10.0
DEFAULT_TIMEOUT_SECONDS = 15.0
#: Retry sleeps increase linearly with the attempt number and stop growing here,
#: so a caller's --delay-seconds bounds the whole retry budget rather than an
#: exponential curve blowing past the workflow's step budget.
MAX_BACKOFF_MULTIPLIER = 4
USER_AGENT = "farna-pypi-publication-state/1.0"
#: Printed on stdout for a conclusive ABSENT verdict (exit 1). Callers must
#: require this exact marker before treating exit 1 as absent, so a crash or
#: unrelated non-zero exit can never be misread as "not published".
ABSENT_MARKER = "ABSENT"

#: The simple index renders one anchor per distribution file. The anchor text is
#: normally the filename; the href path's basename is a fallback in case the
#: anchor text is ever changed to a label.
_SIMPLE_ANCHOR = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)  # NOSONAR python:S8786 — runs once per trusted PyPI simple-index page (bounded, no user input); rewrite to an atomic/possessive form would change multi-attribute anchor matching
_TAG_RE = re.compile(r"<[^>]+>")
_DISTRIBUTION_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".whl", ".zip")


@dataclass(frozen=True)
class EndpointResult:
    """One observation of one endpoint (or one attempt at it)."""

    status: int | None
    files: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class PublicationResult:
    """The settled publication state after all attempts."""

    state: str
    files: tuple[str, ...]
    source: str | None
    attempts: int
    errors: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.state]


_EXIT_CODES = {"PUBLISHED": 0, "ABSENT": 1, "UNKNOWN": 2}


def _normalize_version(value: str) -> str:
    # Only the distribution filename's version token is compared, so a light
    # normalisation is enough: PyPI's own filenames are already canonical.
    return value.strip().lower()


def _name_prefixes(package: str) -> tuple[str, ...]:
    raw = package.strip()
    # A wheel filename uses the PEP 503 normalized name (``farna_control``); an
    # older sdist may use dashes (``farna-control``). Accept both shapes.
    return tuple(dict.fromkeys((raw.lower(), raw.replace("-", "_").lower(), raw.replace("_", "-").lower())))


def _strip_distribution_extension(filename: str) -> tuple[str, str]:
    lowered = filename.lower()
    for extension in _DISTRIBUTION_EXTENSIONS:
        if lowered.endswith(extension):
            return filename[: -len(extension)], extension
    return filename, ""


def _version_from_filename(filename: str, package: str) -> str | None:
    stem, extension = _strip_distribution_extension(filename)
    if not extension:
        return None
    lowered = stem.lower()
    for prefix in _name_prefixes(package):
        marker = f"{prefix}-"
        if not lowered.startswith(marker):
            continue
        remainder = stem[len(marker) :]
        # A wheel carries tags after the version (``0.4.0-py3-none-any``); an
        # sdist carries nothing. PEP 440 versions never contain a dash, so the
        # first dash terminates the version token in both shapes.
        version = remainder.split("-", 1)[0]
        if version:
            return version
    return None


def _simple_filenames(html: str) -> set[str]:
    names: set[str] = set()
    for href, anchor_text in _SIMPLE_ANCHOR.findall(html):
        without_fragment = unquote(href.strip()).split("#", 1)[0].split("?", 1)[0]
        basename = without_fragment.rsplit("/", 1)[-1]
        if basename:
            names.add(basename)
        text = unquote(_TAG_RE.sub("", anchor_text)).strip()
        if text:
            names.add(text)
    return names


def files_for_version(html: str, package: str, version: str) -> tuple[str, ...]:
    """Return the simple-index filenames that belong to ``version``."""
    target = _normalize_version(version)
    matched = {filename for filename in _simple_filenames(html) if (candidate := _version_from_filename(filename, package)) is not None and _normalize_version(candidate) == target}
    return tuple(sorted(matched))


def fetch_json(package: str, version: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> EndpointResult:
    """Query the JSON API once."""
    url = JSON_URL.format(package=quote(package, safe=""), version=quote(version, safe=""))
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}, method="GET")  # noqa: S310
    try:
        # S310: the URL is a fixed https://pypi.org host built from the package
        # and version arguments; no other scheme or host can reach urlopen.
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read()
    except urllib.error.HTTPError as exc:
        return EndpointResult(status=exc.code)
    except OSError as exc:
        return EndpointResult(status=None, error=f"json endpoint request failed: {exc}")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return EndpointResult(status=200, error=f"json endpoint returned undecodable body: {exc}")
    urls = payload.get("urls") if isinstance(payload, dict) else None
    if not isinstance(urls, list):
        return EndpointResult(status=200, error="json endpoint returned no urls list")
    files = {entry["filename"] for entry in urls if isinstance(entry, dict) and isinstance(entry.get("filename"), str) and entry["filename"]}
    return EndpointResult(status=200, files=tuple(sorted(files)))


def fetch_simple(package: str, version: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> EndpointResult:
    """Query the simple index once and keep only this version's filenames."""
    url = SIMPLE_URL.format(package=quote(package, safe=""))
    request = urllib.request.Request(url, headers={"Accept": "text/html", "User-Agent": USER_AGENT}, method="GET")  # noqa: S310
    try:
        # S310: the URL is a fixed https://pypi.org host built from the package
        # argument; no other scheme or host can reach urlopen.
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            charset = response.headers.get_content_charset() or "utf-8"
            raw = response.read()
    except urllib.error.HTTPError as exc:
        return EndpointResult(status=exc.code)
    except OSError as exc:
        return EndpointResult(status=None, error=f"simple index request failed: {exc}")
    html = raw.decode(charset, errors="replace")
    return EndpointResult(status=200, files=files_for_version(html, package, version))


def _backoff_seconds(attempt: int, delay_seconds: float) -> float:
    """Sleep after ``attempt`` (1-based) before the next attempt."""
    if delay_seconds <= 0:
        return 0.0
    return delay_seconds * min(attempt, MAX_BACKOFF_MULTIPLIER)


def _endpoint_error(result: EndpointResult, label: str) -> str | None:
    """The message to record for one endpoint observation, or ``None``.

    A recorded transport error takes precedence over an inferred 5xx message,
    matching the order the caller reports them in.
    """
    if result.error is not None:
        return result.error
    if result.status is not None and result.status >= 500:
        return f"{label} returned HTTP {result.status}"
    return None


def _record_endpoint_errors(errors: list[str], last_json: EndpointResult, last_simple: EndpointResult) -> None:
    """Append any recordable error from each endpoint observation, JSON first."""
    json_error = _endpoint_error(last_json, "json endpoint")
    if json_error is not None:
        errors.append(json_error)
    simple_error = _endpoint_error(last_simple, "simple index")
    if simple_error is not None:
        errors.append(simple_error)


def _both_endpoints_report_absent(last_json: EndpointResult, last_simple: EndpointResult) -> bool:
    """True only when BOTH endpoints cleanly report the version absent.

    Two clean shapes are conclusive absence: JSON 404 plus a simple 200 that
    lists no file for the requested version (an unpublished version of an
    existing project), and JSON 404 plus a simple 404 (a project that has never
    been published, so its simple index does not exist yet). Anything else (a
    transport error, a 5xx, a malformed body, an odd status) is not.
    """
    json_absent = last_json.status == 404 and last_json.error is None
    simple_absent = last_simple.error is None and (last_simple.status == 404 or (last_simple.status == 200 and not last_simple.files))
    return json_absent and simple_absent


def determine_state(
    package: str,
    version: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    fetch_json: Callable[..., EndpointResult] = fetch_json,
    fetch_simple: Callable[..., EndpointResult] = fetch_simple,
    sleep: Callable[[float], None] = time.sleep,
) -> PublicationResult:
    """Settle the publication state by querying both endpoints with retries."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    errors: list[str] = []
    last_json = EndpointResult(status=None, error="no attempt made")
    last_simple = EndpointResult(status=None, error="no attempt made")
    for attempt in range(1, attempts + 1):
        last_json = fetch_json(package, version, timeout=timeout)
        if last_json.status == 200 and last_json.files:
            return PublicationResult("PUBLISHED", last_json.files, "json", attempt, tuple(errors))
        # The JSON answer is not conclusive (404, 5xx, network, or a 200 with no
        # files). The simple index can be AHEAD of it, so always check it.
        last_simple = fetch_simple(package, version, timeout=timeout)
        if last_simple.files:
            return PublicationResult("PUBLISHED", last_simple.files, "simple", attempt, tuple(errors))
        _record_endpoint_errors(errors, last_json, last_simple)
        if attempt < attempts:
            sleep(_backoff_seconds(attempt, delay_seconds))
    # Never PUBLISHED. ABSENT needs the FINAL attempt to observe both endpoints
    # cleanly reporting absence: JSON 404 and simple 200 with no matching file,
    # or JSON 404 and simple 404 for a never-published package. Anything else
    # (an error, a 5xx, an odd status) is UNKNOWN and fails closed.
    if _both_endpoints_report_absent(last_json, last_simple):
        return PublicationResult("ABSENT", (), None, attempts, tuple(errors))
    return PublicationResult("UNKNOWN", (), None, attempts, tuple(errors))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--package", required=True, help="PyPI project name, e.g. farna-control")
    parser.add_argument("--version", required=True, help="exact version to look for, e.g. 0.4.0")
    parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS, help=f"number of polls (default {DEFAULT_ATTEMPTS})")
    parser.add_argument("--delay-seconds", type=float, default=DEFAULT_DELAY_SECONDS, help=f"base retry delay in seconds (default {DEFAULT_DELAY_SECONDS:g})")
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS, help=f"per-request timeout in seconds (default {DEFAULT_TIMEOUT_SECONDS:g})")
    parser.add_argument("--json", action="store_true", dest="as_json", help="emit a machine-readable object instead of the filename list")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.attempts < 1:
        parser.error("--attempts must be at least 1")
    try:
        result = determine_state(
            args.package,
            args.version,
            attempts=args.attempts,
            delay_seconds=args.delay_seconds,
            timeout=args.timeout_seconds,
        )
    except Exception as exc:
        print(
            f"{args.package} {args.version}: pypi_publication_state failed unexpectedly ({type(exc).__name__}: {exc}); reporting UNKNOWN (exit {_EXIT_CODES['UNKNOWN']}) so the failure is never read as ABSENT.",
            file=sys.stderr,
        )
        return _EXIT_CODES["UNKNOWN"]
    if args.as_json:
        json.dump(
            {
                "state": result.state,
                "package": args.package,
                "version": args.version,
                "files": list(result.files),
                "source": result.source,
                "attempts": result.attempts,
                "errors": list(result.errors),
            },
            sys.stdout,
            sort_keys=True,
        )
        sys.stdout.write("\n")
    elif result.state == "PUBLISHED":
        for filename in result.files:
            print(filename)
    if result.state == "ABSENT":
        if not args.as_json:
            print(ABSENT_MARKER)
        print(
            f"{args.package} {args.version} is ABSENT from both the JSON API and the simple index after {result.attempts} attempt(s).",
            file=sys.stderr,
        )
    elif result.state == "UNKNOWN":
        print(
            f"{args.package} {args.version}: publication state is UNKNOWN after {result.attempts} attempt(s); refusing to treat it as absent.",
            file=sys.stderr,
        )
        for error in result.errors[-5:]:
            print(f"  {error}", file=sys.stderr)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
