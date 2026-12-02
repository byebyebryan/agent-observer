"""Local acquisition and opted-in hosting for usage snapshots."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .usage_contract import (
    UsageError,
    current_quota,
    dump_view,
    empty_view,
    make_view,
    parse_view,
)


def _clock():
    return {
        "bootId": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "timeNamespace": os.readlink("/proc/self/ns/time"),
    }


def _now():
    return {
        "now_boot_ms": time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000,
        "now_wall_ms": time.time_ns() // 1_000_000,
    }


def source_ref(host, namespace=None):
    return {"host": host, "namespace": namespace, "ownerUid": os.geteuid()}


def read_direct(home, *, source, product):
    """Explicit one-shot read. The native Codex daemon owns authentication."""
    from .codex_usage import read_native

    try:
        clock = _clock()
    except OSError:
        return empty_view(product, source, "clock_unavailable")
    sample = read_native(home, product, expected_namespace=source["namespace"])
    if sample.owner_uid != source["ownerUid"]:
        return empty_view(product, source, "source_mismatch")
    expected_namespace = source["namespace"]
    if (
        expected_namespace is not None
        and sample.namespace is not None
        and sample.namespace != expected_namespace
    ):
        return empty_view(product, source, "source_mismatch")
    source = {**source, "namespace": sample.namespace or expected_namespace}
    view = make_view(product, source, sample, clock=clock)
    if product == "quota":
        return current_quota(view, clock=clock, **_now())
    return view


def read_local_quota(path, *, source):
    """Read and verify one finite snapshot. Cache failure never triggers a direct read."""
    from .usage_cache import CacheError, read_cached

    try:
        value = parse_view(read_cached(path))
    except CacheError as exc:
        reason = str(exc)
        if reason not in ("cache_unavailable", "unsafe_cache", "timeout", "invalid_response"):
            reason = "cache_unavailable"
        return empty_view("quota", source, reason, delivery="cached")
    if value["product"] != "quota" or value["delivery"] != "cached" or value["source"] != source:
        raise UsageError("source_mismatch")
    try:
        return current_quota(value, clock=_clock(), **_now())
    except OSError:
        return empty_view("quota", source, "clock_unavailable", delivery="cached")


def host_quota(path, *, home, source):
    """Sample separately from finite readers and latch withdrawals in the cached view."""
    from .usage_cache import serve_cache

    view = empty_view("quota", source, "warming", delivery="cached")
    lock = threading.Lock()

    def refresh():
        nonlocal view
        try:
            replacement = read_direct(home, product="quota", source=source)
        except UsageError:
            replacement = empty_view("quota", source, "invalid_response")
        if replacement["binding"] == "unverified":
            replacement = empty_view("quota", source, "identity_unverified")
        replacement["delivery"] = "cached"
        with lock:
            view = replacement
        return replacement["status"] in ("current", "partial")

    def snapshot():
        nonlocal view
        with lock:
            try:
                view = current_quota(view, clock=_clock(), **_now())
            except OSError:
                view = empty_view("quota", source, "clock_unavailable", delivery="cached")
            return dump_view(view)

    serve_cache(path, refresh=refresh, snapshot=snapshot)
