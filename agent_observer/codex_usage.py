"""Bounded passive account-usage reads from an existing Codex daemon.

Usage RPCs use a separate transport client and a single authenticated account
bracket. This module never starts Codex, refreshes credentials, answers native
refresh requests, or retains native identifiers in its public result.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from .codex_endpoint import EndpointError, inspect_managed_endpoint, validate_incarnation
from .codex_snapshot import SnapshotError, _namespace
from .codex_transport import TransportError, UsageClient
from .usage_contract import normalize_daily, normalize_quota

_TIMEOUT_SECONDS = 8.0
_IDENTIFIER_LIMIT = 512


@dataclass
class NativeUsage:
    namespace: str | None
    owner_uid: int
    observed_at_ms: int | None
    observed_boot_ms: int | None
    binding: str | None
    rows: list[dict]
    reason: str | None


@dataclass(frozen=True)
class _AccountIdentity:
    account_type: str
    plan_type: str
    requires_openai_auth: bool
    user_id: str | None
    workspace_id: str | None
    backend_origin: str | None
    routing_override: str | None


class _UsageFailure(ValueError):
    """Finite adapter reason, never native response text."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _clock_ms() -> int:
    return time.time_ns() // 1_000_000


def _boot_ms() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def _remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise _UsageFailure("timeout")
    return value


def _native_text(value, *, optional=False) -> str | None:
    if optional and value is None:
        return None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= _IDENTIFIER_LIMIT
        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)
    ):
        raise _UsageFailure("invalid_response")
    return value


def _account_identity(value) -> _AccountIdentity | None:
    if not isinstance(value, dict) or type(value.get("requiresOpenaiAuth")) is not bool:
        raise _UsageFailure("invalid_response")
    account = value.get("account")
    if account is None:
        return None
    if not isinstance(account, dict):
        raise _UsageFailure("invalid_response")
    account_type = account.get("type")
    if account_type != "chatgpt":
        return None

    plan_type = _native_text(account.get("planType"))
    raw_user_id = value.get("userId")
    user_id = None if raw_user_id in (None, "") else _native_text(raw_user_id)
    workspace = value.get("workspaceRouting")
    if workspace is None:
        workspace_id = backend_origin = routing_override = None
    elif isinstance(workspace, dict):
        workspace_id = _native_text(workspace.get("chatgptAccountId"))
        backend_origin = _native_text(workspace.get("backendOrigin"))
        routing_override = _native_text(workspace.get("accountRoutingOverride"))
    else:
        raise _UsageFailure("invalid_response")
    return _AccountIdentity(
        account_type="chatgpt",
        plan_type=plan_type,
        requires_openai_auth=value["requiresOpenaiAuth"],
        user_id=user_id,
        workspace_id=workspace_id,
        backend_origin=backend_origin,
        routing_override=routing_override,
    )


def _same_when_known(first: str | None, second: str | None) -> bool:
    return first is None or second is None or first == second


def _binding(before: _AccountIdentity, after: _AccountIdentity) -> str:
    if (
        before.account_type != after.account_type
        or before.plan_type != after.plan_type
        or before.requires_openai_auth != after.requires_openai_auth
    ):
        raise _UsageFailure("auth_changed")
    if not _same_when_known(before.user_id, after.user_id):
        raise _UsageFailure("auth_changed")
    if not _same_when_known(before.workspace_id, after.workspace_id):
        raise _UsageFailure("auth_changed")
    if not _same_when_known(before.backend_origin, after.backend_origin):
        raise _UsageFailure("auth_changed")
    if not _same_when_known(before.routing_override, after.routing_override):
        raise _UsageFailure("auth_changed")
    if (
        before.user_id is None
        or after.user_id is None
        or before.workspace_id is None
        or after.workspace_id is None
    ):
        return "unverified"
    return "bracketed"


def _reason(error: Exception) -> str:
    if isinstance(error, _UsageFailure):
        return error.reason
    if isinstance(error, TransportError):
        code = error.args[0] if len(error.args) == 1 else None
        if code in ("timeout", "auth_changed", "native_read_failed", "unsupported_method"):
            return code
        if code in ("method_not_passive", "content_read_rejected"):
            return "unsupported_method"
        if code in (
            "invalid_handshake",
            "invalid_frame",
            "invalid_rpc_json",
            "invalid_rpc_response",
            "frame_limit",
            "message_limit",
            "message_count_limit",
            "handshake_limit",
        ):
            return "invalid_response"
        return "endpoint_unavailable"
    if isinstance(error, EndpointError):
        code = error.args[0] if len(error.args) == 1 else None
        if isinstance(code, str) and "changed" in code:
            return "endpoint_changed"
        return "endpoint_unavailable"
    if isinstance(error, SnapshotError):
        return "native_read_failed"
    return "internal_error"


def _empty(owner_uid: int, reason: str, *, namespace=None) -> NativeUsage:
    return NativeUsage(namespace, owner_uid, None, None, None, [], reason)


def read_native(
    home: Path,
    product: str,
    *,
    expected_namespace: str | None = None,
) -> NativeUsage:
    """Read one account metric product through one existing managed daemon.

    ``source_mismatch`` is returned when an explicitly selected producer
    namespace differs from the endpoint-attested home/process namespace.
    """
    owner_uid = os.geteuid()
    namespace = None
    if not isinstance(product, str) or product not in {"quota", "daily"}:
        return _empty(owner_uid, "unsupported_method")
    if not isinstance(home, Path) or not home.is_absolute():
        return _empty(owner_uid, "wrong_home")
    if expected_namespace is not None and not isinstance(expected_namespace, str):
        return _empty(owner_uid, "source_mismatch")

    deadline = time.monotonic() + _TIMEOUT_SECONDS
    try:
        identity = inspect_managed_endpoint(home, timeout=min(3.0, _remaining(deadline)))
        owner_uid = identity.uid
        namespace, _boot_id = _namespace(home, identity.pid)
        if expected_namespace is not None and namespace != expected_namespace:
            return _empty(owner_uid, "source_mismatch", namespace=namespace)

        with UsageClient.connect(
            identity.endpoint,
            expected_uid=identity.uid,
            expected_pid=identity.pid,
            timeout=_remaining(deadline),
            overall_deadline=deadline,
        ) as client:
            initialized = client.initialize()
            if not isinstance(initialized, dict) or initialized.get("codexHome") != str(home):
                return _empty(owner_uid, "wrong_home", namespace=namespace)

            client.begin_bracket()
            client.timeout = _remaining(deadline)
            before_value = client.account_read()
            before = _account_identity(before_value)
            if before is None:
                return _empty(owner_uid, "unsupported_auth", namespace=namespace)

            client.timeout = _remaining(deadline)
            observed_at_ms = _clock_ms()
            observed_boot_ms = _boot_ms()
            payload = client.rate_limits_read() if product == "quota" else client.daily_usage_read()

            client.timeout = _remaining(deadline)
            after_value = client.account_read()
            after = _account_identity(after_value)
            if after is None:
                raise _UsageFailure("auth_changed")
            binding = _binding(before, after)

            validate_incarnation(identity)
            _remaining(deadline)

            backend_account_id = None
            if product == "quota":
                if not isinstance(payload, dict):
                    return _empty(owner_uid, "invalid_response", namespace=namespace)
                backend_account_id = _native_text(payload.get("accountId"), optional=True)
                if backend_account_id is not None:
                    known_workspaces = {
                        item
                        for item in (before.workspace_id, after.workspace_id)
                        if item is not None
                    }
                    if any(item != backend_account_id for item in known_workspaces):
                        raise _UsageFailure("identity_mismatch")
                    if (
                        binding == "bracketed"
                        and before.workspace_id is not None
                        and after.workspace_id is not None
                        and before.workspace_id == after.workspace_id == backend_account_id
                    ):
                        binding = "workspace_matched"

            normalizer = normalize_quota if product == "quota" else normalize_daily
            rows, reason = normalizer(payload)
            _remaining(deadline)
            return NativeUsage(
                namespace,
                owner_uid,
                observed_at_ms,
                observed_boot_ms,
                binding,
                rows,
                reason,
            )
    except Exception as error:
        reason = _reason(error)
        return _empty(owner_uid, reason, namespace=namespace)
