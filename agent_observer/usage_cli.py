"""Explicit Codex quota, daily history and local quota-cache commands."""

from __future__ import annotations

import argparse
import shutil
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .terminal.render import _cells, _finish, _style, color_enabled, light_background
from .usage_contract import HOST, NAMESPACE, UsageError, dump_view, empty_view, schema_document

# xterm foregrounds for capacity, pace and reading health.
_DARK = {
    "capacity": "38;5;80",
    "within": "38;5;114",
    "headroom": "38;5;151",
    "excess": "38;5;210",
    "remainder": "38;5;244",
    "warning": "38;5;215",
}
_LIGHT = {
    "capacity": "38;5;23",
    "within": "38;5;22",
    "headroom": "38;5;28",
    "excess": "38;5;124",
    "remainder": "38;5;242",
    "warning": "38;5;130",
}

_QUOTA_MESSAGES = {
    "warming": "Waiting for the first quota reading.",
    "endpoint_unavailable": "The Codex daemon for this home is unavailable.",
    "cache_unavailable": "The quota cache is unavailable.",
    "auth_changed": "The Codex account changed during the read.",
    "identity_unverified": "The Codex account could not be verified.",
    "identity_mismatch": "The quota came from a different Codex workspace.",
    "unsupported_auth": "Quota is unavailable for this sign-in method.",
    "missing_product": "Codex did not report any quota windows.",
    "source_mismatch": "The quota reading came from a different source.",
    "timeout": "The quota read timed out.",
    "clock_changed": "The clock changed. Waiting for a fresh reading.",
    "expired": "Waiting for a fresh quota reading.",
}


def _match(value, pattern):
    if not pattern.fullmatch(value):
        raise argparse.ArgumentTypeError("invalid source identifier")
    return value


def _absolute(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("an absolute path is required")
    return path


def _parser():
    parser = argparse.ArgumentParser(
        prog="agent-observer usage",
        description="Read Codex quota and provider-reported daily token activity.",
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    quota = commands.add_parser("quota", help="read one quota snapshot")
    quota_input = quota.add_mutually_exclusive_group(required=True)
    quota_input.add_argument("--codex-home", type=_absolute, help="query this existing Codex home")
    quota_input.add_argument(
        "--socket", type=_absolute, help="read the existing private quota cache"
    )
    quota.add_argument("--namespace", type=lambda value: _match(value, NAMESPACE))
    quota.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="terminal colors (default auto; pipes and NO_COLOR stay plain)",
    )
    history = commands.add_parser("history", help="read available provider daily token buckets")
    history.add_argument("--codex-home", required=True, type=_absolute)
    for command in (quota, history):
        command.add_argument("--host-scope", required=True, type=lambda value: _match(value, HOST))
        command.add_argument("--format", choices=("text", "json"), default="text")
    serve = commands.add_parser("serve", help="host an opted-in private foreground quota cache")
    serve.add_argument("--codex-home", required=True, type=_absolute)
    serve.add_argument("--host-scope", required=True, type=lambda value: _match(value, HOST))
    serve.add_argument("--namespace", required=True, type=lambda value: _match(value, NAMESPACE))
    serve.add_argument("--socket", required=True, type=_absolute)
    serve.add_argument(
        "--allow-provider-auth-refresh",
        action="store_true",
        required=True,
        help="authorize the provider-owned authentication refresh that may occur during reads",
    )
    commands.add_parser(
        "schema", help="print the bundled usage JSON schema without contacting Codex"
    )
    return parser


def _utc(milliseconds):
    return (
        (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds))
        .isoformat(
            timespec="seconds",
        )
        .replace("+00:00", "Z")
    )


def _duration(minutes):
    for length, suffix in ((1440, "d"), (60, "h")):
        if minutes % length == 0:
            return f"{minutes // length}{suffix}"
    return f"{minutes} min"


def _reset_text(reset_ms, now_ms):
    if reset_ms is None:
        return "reset time unavailable"
    remaining_ms = reset_ms - now_ms
    if remaining_ms <= 0:
        return "reset due"
    minutes = remaining_ms // 60_000
    days, hours = divmod(minutes // 60, 24)
    if days:
        countdown = f"{days}d {hours}h" if hours else f"{days}d"
    elif hours:
        minutes %= 60
        countdown = f"{hours}h {minutes}m" if minutes else f"{hours}h"
    else:
        countdown = f"{minutes}m" if minutes else "<1m"
    return f"resets in {countdown}"


def _window_label(window):
    minutes = window["durationMinutes"]
    if minutes == 10080:
        label = "Weekly"
    elif minutes is None:
        label = "Quota window"
    else:
        label = f"{_duration(minutes)} window"
    return label if window["bucket"] == "codex" else f"{window['bucket']} / {label}"


def _detail_lines(first, second, width):
    line = f"  {first} · {second}"
    if width is not None and _cells(line) > width:
        return [f"  {first}", f"  {second}"]
    return [line]


def _expected_used(window, observed_ms):
    duration = window["durationMinutes"]
    reset = window["resetsAtMs"]
    if duration is None or reset is None:
        return None
    window_ms = duration * 60_000
    elapsed_ms = observed_ms - (reset - window_ms)
    if not 0 <= elapsed_ms < window_ms:
        return None
    return 100 * elapsed_ms // window_ms


def _pace_lines(used, expected, width, color, palette):
    if expected is None:
        return [f"  Usage only · {used}% used"]
    difference = used - expected
    if difference == 0:
        comparison = "on pace"
    else:
        points = abs(difference)
        unit = "point" if points == 1 else "points"
        direction = "over" if difference > 0 else "under"
        tone = palette["excess" if difference > 0 else "within"]
        comparison = _style(f"{points} {unit} {direction} pace", tone, color)
    return _detail_lines(f"{used}% used · {expected}% expected", comparison, width)


def _progress_cells(percent, cells):
    rounded = (percent * cells + 50) // 100
    if cells > 1 and 0 < percent < 100:
        return min(cells - 1, max(1, rounded))
    return rounded


def _progress_bar(used, expected, cells, color, palette):
    used_cells = _progress_cells(used, cells)
    # With unknown timing, the same used-quota scale carries just usage.
    elapsed_cells = used_cells if expected is None else _progress_cells(expected, cells)
    segments = (
        ("#", min(used_cells, elapsed_cells), "capacity" if expected is None else "within"),
        ("=", max(0, elapsed_cells - used_cells), "headroom"),
        ("*", max(0, used_cells - elapsed_cells), "excess"),
        ("-", cells - max(used_cells, elapsed_cells), "remainder"),
    )
    bar = "".join(
        _style(glyph * count, palette[tone], color) for glyph, count, tone in segments if count
    )
    return f"  [{bar}]"


def _quota_text(value, *, now_ms, now_boot_ms=None, width=None, color=False, light=False):
    palette = _LIGHT if light else _DARK
    lines = [f"{_style('Codex quota', '1', color)} on {value['source']['host']}"]
    if value["status"] in ("unavailable", "stale"):
        message = _QUOTA_MESSAGES.get(
            value["reason"], f"No current quota reading ({value['reason']})."
        )
        status = _style(value["status"].capitalize(), palette["warning"], color)
        return _finish([*lines, f"{status}  {message}"], width)
    if value["delivery"] == "cached" and now_boot_ms is not None:
        age_minutes = (now_boot_ms - value["observedBoottimeMs"]) // 60_000
        if age_minutes >= 0:
            age = f"{age_minutes}m" if age_minutes else "<1m"
            lines[0] += f" · sampled {age} ago"
    if value["status"] == "partial":
        lines.append(
            _style(
                "Partial reading. Some quota windows could not be shown.", palette["warning"], color
            )
        )
    if value["binding"] == "unverified":
        lines.append(_style(_QUOTA_MESSAGES["identity_unverified"], palette["warning"], color))
    windows = value["windows"]
    labels = [_window_label(window) for window in windows]
    counts = Counter(labels)
    cells = 30 if width is None else max(1, min(30, width - 4))
    for label, window in zip(labels, windows, strict=True):
        if counts[label] > 1:
            label = f"{label} ({window['slot']})"
        used = window["usedPercent"]
        left = 100 - used
        tone = palette["capacity" if left else "excess"]
        remaining = _style(f"{left}% left", f"1;{tone}", color)
        reset = _reset_text(window["resetsAtMs"], now_ms)
        label = _style(label, "1", color)
        summary = f"{label} · {remaining} · {reset}"
        lines.append("")
        if width is not None and _cells(summary) > width:
            lines.append(label)
            lines.extend(_detail_lines(remaining, reset, width))
        else:
            lines.append(summary)
        expected = _expected_used(window, value["observedAtMs"])
        lines.append(_progress_bar(used, expected, cells, color, palette))
        lines.extend(_pace_lines(used, expected, width, color, palette))
    return _finish(lines, width)


def _history_text(value):
    heading = f"{value['source']['host']} · Codex daily ({value['delivery']})"
    if value["status"] in ("unavailable", "stale"):
        return f"{heading} · {value['status']} ({value['reason']})"
    lines = [heading + f" · observed {_utc(value['observedAtMs'])}"]
    binding = (
        "account unverified" if value["binding"] == "unverified" else "meter ownership unverified"
    )
    lines.append(f"Observed via this home · {binding}")
    if value["reason"]:
        lines.append("Partial · " + value["reason"])
    days = value["days"]
    lines.append(
        f"{len(days)} provider dates from {days[0]['date']} through {days[-1]['date']}"
        if days
        else "Provider returned an empty daily series."
    )
    lines.append("Unreturned dates are unknown.")
    lines.extend(f"{row['date']}  {row['tokens']:,} tokens" for row in days)
    return "\n".join(lines)


def _print_text(text):
    encoding = sys.stdout.encoding
    if encoding:
        try:
            "·".encode(encoding)
        except UnicodeEncodeError:
            text = text.replace("·", "|")
    print(text)


def main(argv):
    parser = _parser()
    if argv and argv[0] not in ("quota", "history", "serve", "schema", "-h", "--help"):
        argv = ["quota", *argv]
    if not argv:
        parser.print_help()
        return 2
    args = parser.parse_args(argv)
    if args.operation == "schema":
        print(schema_document(), end="")
        return 0

    from .usage_runtime import _now, host_quota, read_direct, read_local_quota, source_ref

    namespace = getattr(args, "namespace", None)
    if args.operation == "quota" and (args.socket is None) != (namespace is None):
        parser.error("--namespace is required with --socket and is specific to cached reads")
    source = source_ref(args.host_scope, namespace)
    if args.operation == "serve":
        from .usage_cache import CacheError

        try:
            host_quota(args.socket, home=args.codex_home, source=source)
        except (CacheError, UsageError) as error:
            print(f"usage cache: {error}", file=sys.stderr)
            return 3
        except KeyboardInterrupt:
            return 0
        return 0

    product = "daily" if args.operation == "history" else "quota"
    cached = args.operation == "quota" and args.socket is not None
    try:
        if cached:
            value = read_local_quota(args.socket, source=source)
        else:
            value = read_direct(args.codex_home, source=source, product=product)
    except UsageError as error:
        value = empty_view(product, source, str(error), delivery="cached" if cached else "direct")
    if args.format == "json":
        print(dump_view(value).decode(), end="")
    elif product == "quota":
        tty = sys.stdout.isatty()
        display_clock = _now()
        _print_text(
            _quota_text(
                value,
                now_ms=display_clock["now_wall_ms"],
                now_boot_ms=display_clock["now_boot_ms"],
                width=shutil.get_terminal_size().columns if tty else None,
                color=color_enabled(args.color, isatty=tty),
                light=light_background(),
            )
        )
    else:
        _print_text(_history_text(value))
    return 0 if value["status"] == "current" else 3
