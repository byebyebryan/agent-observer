"""Public passive read client and on-demand sampled watch."""

from __future__ import annotations

import argparse
import math
import os
import select
import sys
import time
from pathlib import Path

from . import __version__
from .bounded_json import WireError, decode_document
from .contract import (
    MAX_BYTES,
    SCHEMA_VERSION,
    ContractError,
    canonical,
    parse_snapshot,
    schema_document,
)
from .native_contracts import CONTRACTS
from .read_client import diagnostic, human_rows, listing
from .read_client import select as select_session
from .watch import MIN_INTERVAL, SampledWatch

VERSION = __version__


def _input(path, limit=MAX_BYTES):
    if str(path) == "-":
        data = sys.stdin.buffer.read(limit + 1)
    else:
        with Path(path).open("rb") as stream:
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ContractError("byte_limit")
    return data


def _scope(parser):
    parser.add_argument("--host-scope")
    parser.add_argument("--provider", choices=("codex",), action="append")
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))),
    )
    parser.add_argument(
        "--input", type=Path, help="public snapshot file or - for stdin; does not collect"
    )
    parser.add_argument("--workspace-config", type=Path, help="local root/project mapping JSON")


def _profile_routes_text(value):
    lines = [f"{value['host']} (uid={value['uid']}; runtime={value['runtimeDir']})"]
    for profile in value["profiles"]:
        collector = profile["collector"]
        mesh = profile["mesh"]
        lines.append(
            f"{profile['id']} ({profile['label']}): home={profile['codexHome']} "
            f"namespace={profile['namespace']} window={profile['windowMs']}ms"
        )
        lines.append(
            f"  collector: {collector['unit']} socket={collector['socket']}"
        )
        lines.append(
            f"  mesh: source={mesh['source']} unit={mesh['publisherUnit']} "
            f"socket={mesh['socket']}"
        )
    return "\n".join(lines)


def _snapshot(args):
    if args.input is not None:
        value = parse_snapshot(_input(args.input))
        if args.host_scope is not None and value["host"]["authority"] != args.host_scope:
            raise ContractError("provenance_mismatch")
        return value
    if args.host_scope is None:
        raise ContractError("host_scope_required")
    from .collection import collect

    config = (
        decode_document(_input(args.workspace_config, 128 * 1024))
        if args.workspace_config
        else None
    )
    return collect(
        host_scope=args.host_scope,
        providers=args.provider or ["codex"],
        codex_home=args.codex_home,
        workspace_config=config,
    )


def _watch_output(frame):
    """Bound stdout backpressure; reconnect starts a new epoch/snapshot."""
    data = (canonical(frame) + "\n").encode()
    _write_output(data)


def _write_output(data):
    fd = sys.stdout.fileno()
    blocking = os.get_blocking(fd)
    deadline = time.monotonic() + 5
    try:
        os.set_blocking(fd, False)
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], max(0, remaining))[1]:
                raise ContractError("watch_output_timeout")
            try:
                size = os.write(fd, data)
            except BlockingIOError:
                continue
            data = data[size:]
    finally:
        os.set_blocking(fd, blocking)


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] == "usage":
        from .usage_cli import main as usage_main

        return usage_main(arguments[1:])
    if arguments and arguments[0] == "service":
        from .service_cli import main as service_main
        return service_main(arguments[1:])
    if arguments and arguments[0] == "mesh":
        from .mesh_cli import main as mesh_main
        return mesh_main(arguments[1:])
    if arguments and arguments[0] == "working-set":
        from .working_set_cli import main as working_set_main
        return working_set_main(arguments[1:])
    if arguments and arguments[0] == "dashboard":
        from .terminal.dashboard_cli import main as dashboard_main

        return dashboard_main(arguments[1:])
    if not arguments or arguments[0] == "sessions":
        from .terminal.cli import main as sessions_main

        return sessions_main(arguments[1:])
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Codex observation. Run without arguments for the\n"
            "configured cached session overview. Use sessions commands and the\n"
            "dashboard for everyday configured sources. Top-level snapshot, list,\n"
            "show, doctor and watch are separate local native diagnostics."
        ),
        epilog=(
            "Everyday configured cached sessions:\n"
            "  agent-observer                                      quick overview\n"
            "  agent-observer sessions list                       all matching sessions\n"
            "  agent-observer sessions show THREAD --host HOST --home HOME\n"
            "                                                     inspect one exact session\n"
            "  agent-observer dashboard                            persistent view\n"
            "  agent-observer usage --help                         quota and daily tokens\n"
            "\n"
            "The top-level snapshot, list, show, doctor and watch commands inspect one\n"
            "local Codex runtime or an explicit snapshot input. They do not read the\n"
            "configured fleet sources used by the sessions commands. For sessions\n"
            "filters and source selection: agent-observer sessions --help"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"agent-observer {VERSION}")
    commands = parser.add_subparsers(
        dest="command", required=True, title="commands", metavar="COMMAND"
    )
    commands.add_parser("sessions", help="read configured cached sessions and source health")
    commands.add_parser("dashboard", help="open the persistent configured cached sessions view")
    commands.add_parser("usage", help="read Codex quota and provider daily tokens")
    commands.add_parser("service", help="explicit cached service read client (service --help)")
    commands.add_parser("mesh", help="optional Mesh Plus cached state client (mesh --help)")
    commands.add_parser("working-set", help="cached working-set list or bounded watch")
    profiles = commands.add_parser("profiles", help="list explicit Codex home profile routes")
    profiles.add_argument("--config", type=Path, required=True)
    profiles.add_argument(
        "--runtime-dir",
        type=Path,
        default=Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"),
        help="runtime root for derived sockets (default: XDG_RUNTIME_DIR or /run/user/<uid>)",
    )
    profiles.add_argument("--profile", help="list one exact configured profile ID")
    profiles.add_argument("--json", action="store_true")
    commands.add_parser("api", help="describe the versioned public interface")
    schemas = commands.add_parser("schema", help="emit a bundled public JSON schema")
    schemas.add_argument("--kind", choices=("snapshot", "watch"), required=True)
    diagnostic_help = {
        "snapshot": "local native diagnostic snapshot",
        "list": "list one local native diagnostic snapshot",
        "show": "inspect one exact local native diagnostic row",
        "doctor": "diagnose one local native runtime",
        "watch": "sample one local native runtime",
    }
    diagnostic_descriptions = {
        "snapshot": "Read one existing local Codex runtime or an explicit snapshot input.",
        "list": "List rows from one local Codex diagnostic snapshot.",
        "show": "Inspect one exact row from one local Codex diagnostic snapshot.",
        "doctor": "Check one local Codex diagnostic snapshot.",
        "watch": "Sample one local Codex runtime or an explicit snapshot input.",
    }
    for command in ("snapshot", "list", "show", "doctor", "watch"):
        command_parser = commands.add_parser(
            command,
            help=diagnostic_help[command],
            description=diagnostic_descriptions[command],
            epilog=(
                "Local native diagnostics read an existing runtime or --input snapshot; "
                "they do not read configured fleet sources."
            ),
        )
        _scope(command_parser)
        command_parser.add_argument("--json", action="store_true")
        if command in {"list", "watch"}:
            command_parser.add_argument("--include-children", action="store_true")
            command_parser.add_argument("--include-system", action="store_true")
            command_parser.add_argument(
                "--order", choices=("activity", "created"), default="activity"
            )
        if command == "show":
            command_parser.add_argument(
                "--ref", required=True, help="exact JSON identity from a snapshot row"
            )
        if command == "watch":
            command_parser.add_argument("--interval", type=float, default=2.0)
            command_parser.add_argument("--count", type=int, help="stop after this many samples")
    args = parser.parse_args(argv)
    try:
        if args.command == "api":
            from .public import interface
            print(canonical(interface()))
            return 0
        if args.command == "schema":
            print(canonical(schema_document(args.kind)))
            return 0
        if args.command == "profiles":
            from .home_profiles import load_home_profiles, routes_document

            manifest = load_home_profiles(
                args.config,
                uid=os.geteuid(),
                runtime_dir=args.runtime_dir,
            )
            selected = None if args.profile is None else [args.profile]
            routes = routes_document(manifest, selected)
            print(canonical(routes) if args.json else _profile_routes_text(routes))
            return 0
        if args.command == "watch":
            if (
                not math.isfinite(args.interval)
                or not MIN_INTERVAL <= args.interval <= 3600
                or (args.count is not None and not 1 <= args.count <= 100000)
            ):
                raise ContractError("invalid_watch_limits")
            watch = SampledWatch()
            count = 0
            while args.count is None or count < args.count:
                started = time.monotonic()
                sampled_ms = watch.clock()
                try:
                    snapshot = _snapshot(args)
                    frames = watch.sample(
                        snapshot, include_children=args.include_children, include_system=args.include_system,
                        providers=args.provider, order=args.order,
                        sampled_ms=sampled_ms,
                    )
                except (ContractError, WireError, ValueError, OSError):
                    frames = [watch.gap()]
                for frame in frames:
                    _watch_output(frame)
                count += 1
                if args.count is None or count < args.count:
                    time.sleep(max(0, args.interval - (time.monotonic() - started)))
            return 0
        value = _snapshot(args)
        if args.command == "list":
            options = dict(
                include_children=args.include_children, include_system=args.include_system, providers=args.provider, order=args.order
            )
            print(
                canonical(listing(value, **options)) if args.json else human_rows(value, now_ms=time.time_ns() // 1_000_000, **options)
            )
        elif args.command == "show":
            reference = decode_document(args.ref.encode(), max_bytes=8192)
            row = select_session(value, reference)
            print(
                canonical(row)
                if args.json
                else human_rows({**value, "sessions": [row]}, now_ms=time.time_ns() // 1_000_000, include_children=True, include_system=True)
            )
        elif args.command == "doctor":
            report = diagnostic(value)
            if args.json:
                print(canonical(report))
            else:
                print(
                    f"{report['host']['authority']}: {report['sourceHealth']}; {report['sessionCount']} sessions; Observer {VERSION}"
                )
                for source in report["sources"]:
                    runtime_version = source["runtime"]["version"] if source["runtime"] else "unavailable"
                    print(
                        f"{source['provider']}: {source['sourceHealth']}; saved={source['coverage']['saved']['status']}; runtime={source['coverage']['runtime']['status']}; version={runtime_version}; contracts={','.join(c.name for c in CONTRACTS if c.provider == source['provider'])}; limits={','.join(source['limitations'])}"
                    )
                    for code in source["errors"]:
                        detail = {
                            "runtime_artifact_unavailable": "installed runtime executable could not be read",
                            "runtime_peer_identity_mismatch": "kernel peer does not match the configured managed endpoint owner",
                            "runtime_binary_not_accepted": "owning runtime image differs from the explicitly requested artifact",
                            "runtime_version_mismatch": "runtime release path conflicts with its verified artifact version",
                            "runtime_image_ownership_mismatch": "owning runtime executable path or permissions are unsafe",
                            "saved_metadata_unavailable": "independent saved metadata is unavailable or outside its accepted store schema",
                            "history_ambiguous": "conflicting saved identity metadata was excluded",
                            "native_blocked_phase_unproved": "native blocked job phase is unproved; verified identity facts remain usable",
                            "file_unavailable": "a native metadata file could not be read; check retained target evidence",
                        }.get(code, "observation requirement unavailable")
                        print(f"  {code}: {detail}")
        else:
            print(canonical(value))
        return 0
    except (ContractError, WireError, ValueError) as exc:
        code = str(exc)
        if not code.replace("_", "").isalnum() or len(code) > 128:
            code = "invalid_request"
        print(canonical({"schemaVersion": SCHEMA_VERSION, "error": code}), file=sys.stderr)
        return 2
    except OSError:
        print(canonical({"schemaVersion": SCHEMA_VERSION, "error": "io_unavailable"}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
