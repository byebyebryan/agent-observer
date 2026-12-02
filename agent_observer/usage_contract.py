"""Pure, source-local Codex usage snapshot admission and projection."""

from __future__ import annotations

import json
import re
from datetime import date
from importlib.resources import files

from .bounded_json import WireError, decode_document

MAX_BYTES = 256 * 1024
MAX_WINDOWS = 64
MAX_DAYS = 512
MAX_TIME = 253402300799999
MAX_TOKENS = 2**53 - 1
MAX_VALIDITY_MS = 30 * 60 * 1000
CLOCK_SLOP_MS = 2000
BINDINGS = {"unverified", "bracketed", "workspace_matched"}
REASONS = {
    "warming",
    "endpoint_unavailable",
    "wrong_home",
    "endpoint_changed",
    "auth_changed",
    "identity_mismatch",
    "unsupported_auth",
    "native_read_failed",
    "timeout",
    "invalid_response",
    "invalid_fields",
    "missing_product",
    "unsupported_method",
    "cache_unavailable",
    "unsafe_cache",
    "source_mismatch",
    "clock_unavailable",
    "clock_changed",
    "expired",
    "identity_unverified",
    "internal_error",
}
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
NAMESPACE = re.compile(r"sha256:[a-f0-9]{64}")
_BUCKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_BOOT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CLOCK = re.compile(r"time:\[[1-9][0-9]{0,19}\]")
_FIELDS = {
    "schemaVersion",
    "product",
    "delivery",
    "source",
    "status",
    "reason",
    "binding",
    "observedAtMs",
    "observedBoottimeMs",
    "clock",
    "windows",
    "days",
}


class UsageError(ValueError):
    """Bounded failure code for a usage view."""


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _between_or_none(value, minimum, maximum):
    return value is None or _integer(value, minimum, maximum)


def _date(value):
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _window(bucket, slot, raw):
    if not _matches(_BUCKET, bucket) or not isinstance(raw, dict):
        return None
    used = raw.get("usedPercent")
    duration = raw.get("windowDurationMins")
    reset = raw.get("resetsAt")
    if (
        not _integer(used, 0, 100)
        or not _between_or_none(duration, 1, 2**31 - 1)
        or not _between_or_none(reset, 1, MAX_TIME // 1000)
    ):
        return None
    return {
        "bucket": bucket,
        "slot": slot,
        "usedPercent": used,
        "durationMinutes": duration,
        "resetsAtMs": None if reset is None else reset * 1000,
    }


def _windows(bucket, value):
    if not isinstance(value, dict) or not _matches(_BUCKET, bucket):
        return [], True
    if value.get("limitId") is not None and value["limitId"] != bucket:
        return [], True
    rows = []
    invalid = False
    for slot in ("primary", "secondary"):
        raw = value.get(slot)
        if raw is None:
            continue
        admitted = _window(bucket, slot, raw)
        if admitted is None:
            invalid = True
        else:
            rows.append(admitted)
    return rows, invalid


def normalize_quota(payload):
    if not isinstance(payload, dict):
        return [], "invalid_response"
    mirror = payload.get("rateLimits")
    groups = payload.get("rateLimitsByLimitId")
    if groups is None:
        if mirror is None:
            return [], "missing_product"
        if not isinstance(mirror, dict):
            return [], "invalid_response"
        bucket = mirror.get("limitId")
        if bucket is not None and not _matches(_BUCKET, bucket):
            return [], "invalid_response"
        groups = {"codex" if bucket is None else bucket: mirror}
    if not isinstance(groups, dict) or len(groups) > MAX_WINDOWS // 2:
        return [], "invalid_response"
    rows = []
    invalid = False
    for bucket, value in groups.items():
        group_rows, group_invalid = _windows(bucket, value)
        invalid |= group_invalid
        rows.extend(group_rows)
    if isinstance(mirror, dict) and payload.get("rateLimitsByLimitId") is not None:
        bucket = mirror.get("limitId")
        if bucket is None:
            # An older backend can omit the ID on the single-bucket mirror. Its
            # projected windows must still match one of the supplied buckets.
            valid_mirror = any(
                _windows(key, mirror) == _windows(key, native)
                for key, native in groups.items()
                if _matches(_BUCKET, key)
            )
            invalid |= not valid_mirror
        else:
            if not _matches(_BUCKET, bucket) or bucket not in groups:
                invalid = True
            elif _windows(bucket, mirror) != _windows(bucket, groups[bucket]):
                rows = [row for row in rows if row["bucket"] != bucket]
                invalid = True
    elif mirror is not None and not isinstance(mirror, dict):
        invalid = True
    rows.sort(key=lambda row: (row["bucket"], row["slot"]))
    if invalid:
        return rows, "invalid_fields" if rows else "invalid_response"
    return rows, None if rows else "missing_product"


def normalize_daily(payload):
    if not isinstance(payload, dict):
        return [], "invalid_response"
    raw = payload.get("dailyUsageBuckets")
    if raw is None:
        return [], "missing_product"
    if not isinstance(raw, list) or len(raw) > MAX_DAYS:
        return [], "invalid_response"
    rows = {}
    seen = set()
    invalid = False
    for item in raw:
        if not isinstance(item, dict) or not _date(item.get("startDate")):
            invalid = True
            continue
        day = item["startDate"]
        if day in seen:
            rows.pop(day, None)
            invalid = True
            continue
        seen.add(day)
        tokens = item.get("tokens")
        if not _integer(tokens, 0, MAX_TOKENS):
            invalid = True
            continue
        rows[day] = {"date": day, "tokens": tokens}
    normalized = [rows[day] for day in sorted(rows)]
    if invalid:
        return normalized, "invalid_fields" if normalized else "invalid_response"
    return normalized, None


def empty_view(product, source, reason, *, status="unavailable", delivery="direct"):
    return {
        "schemaVersion": 1,
        "product": product,
        "delivery": delivery,
        "source": dict(source),
        "status": status,
        "reason": reason,
        "binding": None,
        "observedAtMs": None,
        "observedBoottimeMs": None,
        "clock": None,
        "windows": [],
        "days": [],
    }


def _window_deadline(observed_wall_ms, observed_boot_ms, reset_ms):
    ttl_deadline = observed_boot_ms + MAX_VALIDITY_MS
    if reset_ms is None:
        return ttl_deadline
    reset_deadline = observed_boot_ms + reset_ms - observed_wall_ms - CLOCK_SLOP_MS
    return max(0, min(ttl_deadline, reset_deadline))


def make_view(product, source, sample, *, clock):
    """Give accepted normalized rows a finite lifetime in their original domain."""
    view = empty_view(product, source, sample.reason)
    if sample.reason is not None and not sample.rows:
        return view
    view.update(
        status="partial" if sample.reason else "current",
        reason=sample.reason,
        binding=sample.binding,
        observedAtMs=sample.observed_at_ms,
        observedBoottimeMs=sample.observed_boot_ms,
        clock=dict(clock),
    )
    if product == "daily":
        view["days"] = [dict(row) for row in sample.rows]
    else:
        for window in sample.rows:
            until = _window_deadline(
                sample.observed_at_ms, sample.observed_boot_ms, window["resetsAtMs"]
            )
            view["windows"].append({**window, "validUntilBoottimeMs": until})
    return view


def _validate_window(value):
    if not isinstance(value, dict) or set(value) != {
        "bucket",
        "slot",
        "durationMinutes",
        "usedPercent",
        "resetsAtMs",
        "validUntilBoottimeMs",
    }:
        return False
    return (
        _matches(_BUCKET, value["bucket"])
        and value["slot"] in ("primary", "secondary")
        and _between_or_none(value["durationMinutes"], 1, 2**31 - 1)
        and _integer(value["usedPercent"], 0, 100)
        and _between_or_none(value["resetsAtMs"], 1, MAX_TIME)
        and _integer(value["validUntilBoottimeMs"], 0, MAX_TIME)
    )


def _validate_sources(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"host", "namespace", "ownerUid"}
        or not _matches(HOST, value["host"])
        or (value["namespace"] is not None and not _matches(NAMESPACE, value["namespace"]))
        or not _integer(value["ownerUid"], 0, 2**32 - 1)
    ):
        raise UsageError("invalid_response")


def _validate_receipt(value):
    clock = value["clock"]
    if (
        not isinstance(clock, dict)
        or set(clock) != {"bootId", "timeNamespace"}
        or not _matches(_BOOT, clock["bootId"])
        or not _matches(_CLOCK, clock["timeNamespace"])
        or not _integer(value["observedAtMs"], 1, MAX_TIME)
        or not _integer(value["observedBoottimeMs"], 0, MAX_TIME)
        or value["binding"] not in tuple(BINDINGS)
        or value["source"]["namespace"] is None
    ):
        raise UsageError("invalid_response")


def validate_view(value):
    if (
        not isinstance(value, dict)
        or set(value) != _FIELDS
        or type(value["schemaVersion"]) is not int
        or value["schemaVersion"] != 1
        or value["product"] not in ("quota", "daily")
        or value["delivery"] not in ("direct", "cached")
        or (value["product"] == "daily" and value["delivery"] == "cached")
        or value["status"] not in ("current", "partial", "unavailable", "stale")
        or (value["reason"] is not None and value["reason"] not in tuple(REASONS))
    ):
        raise UsageError("invalid_response")
    _validate_sources(value["source"])
    windows = value["windows"]
    days = value["days"]
    if (
        not isinstance(windows, list)
        or len(windows) > MAX_WINDOWS
        or not isinstance(days, list)
        or len(days) > MAX_DAYS
    ):
        raise UsageError("invalid_response")
    status = value["status"]
    if status != "current" and value["reason"] is None:
        raise UsageError("invalid_response")
    if status in ("unavailable", "stale"):
        if (
            windows
            or days
            or any(
                value[field] is not None
                for field in ("observedAtMs", "observedBoottimeMs", "clock", "binding")
            )
        ):
            raise UsageError("invalid_response")
        return value
    _validate_receipt(value)
    if (status == "current") != (value["reason"] is None):
        raise UsageError("invalid_response")
    if value["delivery"] == "cached" and value["binding"] == "unverified":
        raise UsageError("invalid_response")
    if value["product"] == "quota":
        if days or not windows or not all(map(_validate_window, windows)):
            raise UsageError("invalid_response")
        keys = [(row["bucket"], row["slot"]) for row in windows]
        if len(set(keys)) != len(keys):
            raise UsageError("invalid_response")
        for row in windows:
            latest = _window_deadline(
                value["observedAtMs"], value["observedBoottimeMs"], row["resetsAtMs"]
            )
            if row["validUntilBoottimeMs"] > latest:
                raise UsageError("invalid_response")
    else:
        if windows or not all(
            isinstance(row, dict)
            and set(row) == {"date", "tokens"}
            and _date(row["date"])
            and _integer(row["tokens"], 0, MAX_TOKENS)
            for row in days
        ):
            raise UsageError("invalid_response")
        keys = [row["date"] for row in days]
        if keys != sorted(set(keys)) or (status == "partial" and not days):
            raise UsageError("invalid_response")
    return value


def parse_view(data):
    try:
        return validate_view(decode_document(data, max_bytes=MAX_BYTES, max_depth=6))
    except WireError:
        raise UsageError("invalid_response") from None


def dump_view(value):
    return (
        json.dumps(validate_view(value), separators=(",", ":"), ensure_ascii=True) + "\n"
    ).encode()


def schema_document():
    return files("agent_observer").joinpath("contracts/usage-v1.schema.json").read_text()


def current_quota(value, *, clock, now_boot_ms, now_wall_ms):
    """Re-evaluate a same-clock snapshot after receipt, including during silence."""
    validate_view(value)
    if value["product"] != "quota":
        raise UsageError("invalid_response")
    if value["status"] in ("unavailable", "stale"):
        return value
    source = value["source"]
    delivery = value["delivery"]
    if clock != value["clock"] or now_boot_ms < value["observedBoottimeMs"]:
        return empty_view("quota", source, "clock_changed", status="stale", delivery=delivery)

    elapsed = now_boot_ms - value["observedBoottimeMs"]
    wall_changed = abs(now_wall_ms - value["observedAtMs"] - elapsed) >= CLOCK_SLOP_MS
    current = []
    reason = None
    for window in value["windows"]:
        reset = window["resetsAtMs"]
        if wall_changed and reset is not None:
            reason = "clock_changed"
        elif now_boot_ms >= window["validUntilBoottimeMs"] or (
            reset is not None and now_wall_ms >= reset
        ):
            reason = reason or "expired"
        else:
            current.append(window)
    if not current:
        return empty_view("quota", source, reason, status="stale", delivery=delivery)
    if reason:
        return {**value, "windows": current, "status": "partial", "reason": reason}
    return value


def project_window(value, *, source, bucket, slot, clock, now_boot_ms, now_wall_ms):
    """Bounded per-window facts for an exact local consumer binding, or None."""
    admitted = current_quota(value, clock=clock, now_boot_ms=now_boot_ms, now_wall_ms=now_wall_ms)
    if admitted["source"] != source or admitted["binding"] in (None, "unverified"):
        return None
    for window in admitted["windows"]:
        if (window["bucket"], window["slot"]) == (bucket, slot):
            reset = window["resetsAtMs"]
            return {
                "remainingPercent": 100 - window["usedPercent"],
                "resetInMs": None if reset is None else reset - now_wall_ms,
                "validForMs": window["validUntilBoottimeMs"] - now_boot_ms,
            }
    return None
