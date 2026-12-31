"""Command-line interface for the SCIM conformance record/replay harness."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .core import (
    CaptureSession,
    FixtureError,
    SecretLeakError,
    dumps_fixture,
    load_fixture,
    replay,
    urllib_transport,
    write_fixture,
)
from .relay_import import import_relay_log
from .scenarios import SCENARIOS

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2
EXIT_FIXTURE_OR_TRANSPORT = 3


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser."""
    parser = argparse.ArgumentParser(
        prog="scim-conformance",
        description="Record SCIM 2.0 traffic into a redacted fixture and replay it against a live server.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    capture = subparsers.add_parser("capture", help="drive a live server and write a redacted fixture")
    _add_connection_args(capture)
    capture.add_argument("--out", required=True, help="path of the JSON fixture to write")
    source = capture.add_mutually_exclusive_group(required=True)
    source.add_argument("--scenario", choices=sorted(SCENARIOS), help="built-in IdP-shaped scenario")
    source.add_argument("--requests", help="JSON file holding a list of {name, method, path, query, body, headers}")
    capture.add_argument("--suffix", help="unique suffix for created users/groups (default: random)")
    capture.add_argument("--tenant", default="", help="IdP tenant label recorded in provenance (never a tenant id)")
    capture.add_argument("--build-sha", default="", help="build SHA of the install under test")
    capture.add_argument("--note", default="", help="free-text provenance note")

    replay_parser = subparsers.add_parser("replay", help="re-issue a fixture's requests against a live server")
    _add_connection_args(replay_parser)
    replay_parser.add_argument("--fixture", required=True, help="fixture JSON to replay")
    replay_parser.add_argument("--report", help="optional path for a JSON replay report")
    replay_parser.add_argument(
        "--assert-status",
        action="store_true",
        help="exit 1 when any replayed status differs from the recorded status",
    )

    subparsers.add_parser("scenarios", help="list the built-in capture scenarios")
    _add_import_args(subparsers.add_parser("import-relay", help="anonymise a logging-relay recording into a fixture"))
    return parser


def _add_import_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", required=True, help="relay recording (JSON Lines); never commit it")
    parser.add_argument("--out", required=True, help="path of the anonymised JSON fixture to write")
    parser.add_argument("--scenario", required=True, help="name recorded in provenance")
    parser.add_argument("--tenant", required=True, help="IdP tenant label (never a tenant id)")
    parser.add_argument("--build-sha", required=True, help="build SHA that served the recorded window")
    parser.add_argument("--since", default="", help="keep exchanges at or after this ISO 8601 time")
    parser.add_argument("--until", default="", help="keep exchanges before this ISO 8601 time")
    parser.add_argument("--note", default="", help="free-text provenance note")
    parser.add_argument(
        "--current-expectation",
        action="append",
        default=[],
        metavar="NAME=STATUS=REASON",
        help="label an exchange whose recorded status is superseded by a fix (repeatable)",
    )


def _import_relay(args: argparse.Namespace) -> int:
    count = import_relay_log(
        args.input,
        args.out,
        scenario=args.scenario,
        tenant=args.tenant,
        build_sha=args.build_sha,
        since=args.since,
        until=args.until,
        note=args.note,
        current_expectations=args.current_expectation,
    )
    print(f"imported {count} transaction(s) to {args.out}")
    return EXIT_OK


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", required=True, help="install base URL, for example https://control.example.test")
    parser.add_argument("--token", help="SCIM bearer token (prefer --token-env)")
    parser.add_argument(
        "--token-env",
        default="FARNA_CONTROL_SCIM_TOKEN",
        help="environment variable holding the bearer token (default: FARNA_CONTROL_SCIM_TOKEN)",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="per-request timeout in seconds (default: 30)")


def _resolve_token(args: argparse.Namespace) -> str:
    if args.token is not None:
        return args.token
    return os.environ.get(args.token_env, "")


def _transport(args: argparse.Namespace):
    def send(request):
        return urllib_transport(request, timeout=args.timeout)

    return send


def load_request_list(path: str | Path) -> list[dict[str, Any]]:
    """Load a request-list JSON file used by ``capture --requests``."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FixtureError(f"cannot read request list {source}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise FixtureError(f"request list {source} is not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise FixtureError(f"request list {source} must be a JSON array")
    return data


def _call_request_list(session: CaptureSession, entries: Sequence[Any]) -> None:
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, Mapping):
            raise FixtureError(f"request entry {index} must be an object")
        name = str(entry.get("name") or f"request-{index}")
        method = entry.get("method")
        path = entry.get("path")
        if not isinstance(method, str) or not isinstance(path, str):
            raise FixtureError(f"request entry {name!r} needs string 'method' and 'path'")
        query = entry.get("query")
        if query is not None and not isinstance(query, (str, Mapping)):
            raise FixtureError(f"request entry {name!r} has a non-object, non-string 'query'")
        headers = entry.get("headers")
        if headers is not None and not isinstance(headers, Mapping):
            raise FixtureError(f"request entry {name!r} has a non-object 'headers'")
        session.call(name, method, path, query=query, body=entry.get("body"), headers=headers)


def _capture(args: argparse.Namespace) -> int:
    token = _resolve_token(args)
    if not token:
        print("warning: no SCIM token supplied; requests will be recorded without Authorization", file=sys.stderr)
    provenance: dict[str, Any] = {}
    if args.tenant:
        provenance["tenant"] = args.tenant
    if args.note:
        provenance["note"] = args.note
    session = CaptureSession(
        base_url=args.base_url,
        token=token,
        transport=_transport(args),
        suffix=args.suffix or uuid.uuid4().hex[:8],
        provenance=provenance,
    )
    if args.scenario:
        scenario = SCENARIOS[args.scenario]
        scenario.run(session)
        scenario_name = scenario.name
    else:
        entries = load_request_list(args.requests)
        _call_request_list(session, entries)
        scenario_name = f"requests:{Path(args.requests).name}"
    fixture = session.build_fixture(scenario=scenario_name, build_sha=args.build_sha)
    destination = write_fixture(args.out, fixture, secrets=[token])
    _print_capture_summary(session, destination)
    return EXIT_OK


def _print_capture_summary(session: CaptureSession, destination: Path) -> None:
    print(f"captured {len(session.transactions)} transaction(s) to {destination}")
    for transaction in session.transactions:
        name = transaction.get("name", "<unnamed>")
        if transaction.get("skipped"):
            print(f"  SKIP {name}: {transaction['skipped']}")
            continue
        response = transaction.get("response") or {}
        print(f"  {response.get('status', '???')} {name}")


def _replay(args: argparse.Namespace) -> int:
    token = _resolve_token(args)
    fixture = load_fixture(args.fixture)
    results = replay(fixture, base_url=args.base_url, token=token, transport=_transport(args))
    mismatches = [result for result in results if not result.matches]
    print(f"replayed {len(results)} transaction(s); {len(results) - len(mismatches)} status match, {len(mismatches)} differ")
    for result in mismatches:
        detail = result.error or f"recorded {result.recorded_status}, replayed {result.replayed_status}"
        print(f"  MISMATCH {result.name}: {detail}")
    if args.report:
        report = {
            "schema": "scim-conformance/replay-report/v1",
            "fixture": str(args.fixture),
            "base_url": args.base_url.rstrip("/"),
            "results": [
                {
                    "name": result.name,
                    "recorded_status": result.recorded_status,
                    "replayed_status": result.replayed_status,
                    "matches": result.matches,
                    "error": result.error,
                }
                for result in results
            ],
        }
        report_path = Path(args.report)
        try:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(dumps_fixture(report, secrets=[token]), encoding="utf-8")
        except OSError as exc:
            raise FixtureError(f"cannot write replay report {report_path}: {exc}") from exc
        print(f"replay report written to {args.report}")
    if args.assert_status and mismatches:
        return EXIT_MISMATCH
    return EXIT_OK


def _print_scenarios() -> None:
    print("built-in scenarios:")
    for name in sorted(SCENARIOS):
        scenario = SCENARIOS[name]
        print(f"  {name}: {scenario.description}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            return _capture(args)
        if args.command == "replay":
            return _replay(args)
        if args.command == "import-relay":
            return _import_relay(args)
        if args.command == "scenarios":
            _print_scenarios()
            return EXIT_OK
    except SecretLeakError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except FixtureError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FIXTURE_OR_TRANSPORT
    parser.print_help()
    return EXIT_USAGE
