"""Private, finite same-UID transport for opaque cached quota bytes.

This module owns only a local cache socket and a refresh worker. It does not
import providers, sessions, optional dependencies, or the Observer runtime.
The caller owns the cached model and decides when its contents expire.
"""

from __future__ import annotations

import fcntl
import math
import os
import random
import signal
import socket
import stat
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path

MAX_PAYLOAD_BYTES = 256 * 1024
DEFAULT_TIMEOUT_SECONDS = 2.0
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_INTERVAL_SECONDS = 900.0
MIN_INTERVAL_SECONDS = 900.0
MAX_INTERVAL_SECONDS = 24 * 60 * 60.0
_JITTER_SECONDS = 5.0
_ACCEPT_TIMEOUT_SECONDS = 0.2
_SEND_TIMEOUT_SECONDS = 1.0
_WORKER_JOIN_SECONDS = 11.0
_UNIX_PATH_MAX = 107

_REASONS = frozenset({"cache_unavailable", "unsafe_cache", "timeout", "invalid_response"})


class CacheError(RuntimeError):
    """A content-free cache failure with a stable reason code."""

    def __init__(self, reason: str):
        if reason not in _REASONS:
            reason = "unsafe_cache"
        self.reason = reason
        super().__init__(reason)


def _path_shape(path: Path) -> None:
    if not isinstance(path, Path) or not path.is_absolute() or ".." in path.parts:
        raise CacheError("unsafe_cache")
    try:
        encoded = os.fsencode(path)
    except (OSError, UnicodeError, TypeError):
        raise CacheError("unsafe_cache") from None
    if (
        len(encoded) > _UNIX_PATH_MAX
        or b"\x00" in encoded
        or not path.name
        or path.name in {".", ".."}
    ):
        raise CacheError("unsafe_cache")


def _private_parent(path: Path, *, missing_reason: str) -> None:
    parent = path.parent
    try:
        if parent.resolve(strict=True) != parent:
            raise CacheError("unsafe_cache")
        info = parent.lstat()
    except FileNotFoundError:
        raise CacheError(missing_reason) from None
    except OSError:
        raise CacheError("unsafe_cache") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise CacheError("unsafe_cache")


def _socket_node(path: Path, *, missing_reason: str):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise CacheError(missing_reason) from None
    except OSError:
        raise CacheError("unsafe_cache") from None
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise CacheError("unsafe_cache")
    return info


def _peer_uid(connection: socket.socket) -> int:
    try:
        _pid, uid, _gid = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
    except (AttributeError, OSError, struct.error):
        raise CacheError("unsafe_cache") from None
    return uid


def _timeout_value(timeout: float) -> float:
    if (
        type(timeout) not in (int, float)
        or not math.isfinite(timeout)
        or not 0 < timeout <= MAX_TIMEOUT_SECONDS
    ):
        raise CacheError("unsafe_cache")
    return float(timeout)


def _snapshot_bytes(snapshot: Callable[[], bytes]) -> bytes:
    try:
        value = snapshot()
    except Exception:
        raise CacheError("invalid_response") from None
    if type(value) is not bytes or not value or len(value) > MAX_PAYLOAD_BYTES:
        raise CacheError("invalid_response")
    return value


def _backoff_failures(current: int, *, succeeded: bool) -> int:
    if succeeded:
        return 0
    return min(current + 1, 2)


def _refresh_succeeded(outcome: object) -> bool:
    return outcome is None or outcome is True


def _retry_delay(interval_seconds: float, consecutive_failures: int) -> float:
    multiplier = 1 << min(max(consecutive_failures, 0), 2)
    return interval_seconds * multiplier + random.uniform(0.0, _JITTER_SECONDS)


def read_cached(path: Path, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> bytes:
    """Read one bounded close-delimited payload from an owned local endpoint."""
    timeout = _timeout_value(timeout)
    _path_shape(path)
    _private_parent(path, missing_reason="cache_unavailable")
    expected = _socket_node(path, missing_reason="cache_unavailable")
    deadline = time.monotonic() + timeout

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(os.fspath(path))
            current = _socket_node(path, missing_reason="cache_unavailable")
            if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
                raise CacheError("unsafe_cache")
            if _peer_uid(connection) != os.geteuid():
                raise CacheError("unsafe_cache")

            payload = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CacheError("timeout")
                connection.settimeout(remaining)
                try:
                    part = connection.recv(min(65536, MAX_PAYLOAD_BYTES + 1 - len(payload)))
                except TimeoutError:
                    raise CacheError("timeout") from None
                except OSError:
                    raise CacheError("cache_unavailable") from None
                if not part:
                    if not payload:
                        raise CacheError("invalid_response")
                    return bytes(payload)
                payload.extend(part)
                if len(payload) > MAX_PAYLOAD_BYTES:
                    raise CacheError("invalid_response")
    except CacheError:
        raise
    except TimeoutError:
        raise CacheError("timeout") from None
    except OSError:
        raise CacheError("cache_unavailable") from None


class _Endpoint:
    """Owned endpoint and process lock; existing socket paths are never removed."""

    def __init__(self, path: Path):
        self.path = path
        self.listener: socket.socket | None = None
        self.lock_fd: int | None = None
        self.identity: tuple[int, int] | None = None

    def __enter__(self) -> socket.socket:
        try:
            _path_shape(self.path)
            _private_parent(self.path, missing_reason="unsafe_cache")
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
            self.lock_fd = os.open(os.fspath(self.path) + ".lock", flags, 0o600)
            lock_info = os.fstat(self.lock_fd)
            if (
                not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_uid != os.geteuid()
                or lock_info.st_nlink != 1
            ):
                raise CacheError("unsafe_cache")
            os.fchmod(self.lock_fd, 0o600)
            try:
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CacheError("unsafe_cache") from None

            try:
                self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                # A stale socket is still evidence at this path. Do not remove or replace it.
                raise CacheError("unsafe_cache")

            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(os.fspath(self.path))
            os.chmod(self.path, 0o600)
            info = _socket_node(self.path, missing_reason="unsafe_cache")
            self.identity = info.st_dev, info.st_ino
            self.listener.listen(16)
            self.listener.settimeout(_ACCEPT_TIMEOUT_SECONDS)
            return self.listener
        except CacheError:
            self.__exit__(None, None, None)
            raise
        except OSError:
            self.__exit__(None, None, None)
            raise CacheError("unsafe_cache") from None

    def __exit__(self, *_args) -> None:
        if self.listener is not None:
            self.listener.close()
            self.listener = None
        if self.identity is not None:
            try:
                current = self.path.lstat()
                if (
                    (current.st_dev, current.st_ino) == self.identity
                    and stat.S_ISSOCK(current.st_mode)
                    and current.st_uid == os.geteuid()
                ):
                    self.path.unlink()
            except OSError:
                pass
            self.identity = None
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def serve_cache(
    path: Path,
    *,
    refresh: Callable[[], bool | None],
    snapshot: Callable[[], bytes],
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
) -> None:
    """Serve finite snapshots in the foreground and refresh in one owner worker.

    The owner's ``snapshot`` callback runs for every admitted read, so quiet
    expiry and latching remain owned by the caller. Refreshes start no more
    often than once per configured interval after the prior refresh completes,
    with up to five seconds of scheduling jitter.
    `None` and `True` mean success; `False`, other return values, and callback
    exceptions are sanitized failures. Consecutive failures use 2x then 4x
    backoff; a successful refresh resets the delay to the configured interval.
    SIGTERM asks the foreground loop to stop, removes only its own socket, and
    holds the endpoint lock through an 11-second bounded worker join. The
    primary refresh callback must finish its native read within nine seconds.
    If a callback violates that bound, the daemon worker may outlive this call
    until the callback returns; it cannot keep the foreground process alive.
    The private sibling lock file remains after shutdown to prevent lock-inode
    replacement races. Existing endpoint paths, including stale sockets, are
    never removed or replaced.
    """
    if (
        not callable(refresh)
        or not callable(snapshot)
        or type(interval_seconds) not in (int, float)
        or not math.isfinite(interval_seconds)
        or not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS
        or threading.current_thread() is not threading.main_thread()
    ):
        raise CacheError("unsafe_cache")

    stopping = threading.Event()
    worker: threading.Thread | None = None
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def request_stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    try:
        with _Endpoint(path) as listener:

            def refresh_loop() -> None:
                failures = 0
                while not stopping.is_set():
                    try:
                        outcome = refresh()
                    except Exception:
                        succeeded = False
                    else:
                        succeeded = _refresh_succeeded(outcome)
                    failures = _backoff_failures(failures, succeeded=succeeded)
                    delay = _retry_delay(float(interval_seconds), failures)
                    if stopping.wait(delay):
                        return

            try:
                worker = threading.Thread(
                    target=refresh_loop,
                    name="usage-cache-refresh",
                    daemon=True,
                )
                worker.start()

                while not stopping.is_set():
                    try:
                        connection, _address = listener.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        if stopping.is_set():
                            break
                        raise CacheError("cache_unavailable") from None
                    with connection:
                        try:
                            if _peer_uid(connection) != os.geteuid():
                                continue
                            payload = _snapshot_bytes(snapshot)
                            connection.settimeout(_SEND_TIMEOUT_SECONDS)
                            connection.sendall(payload)
                        except (CacheError, OSError, TimeoutError):
                            # No callback or peer error text is sent to local readers.
                            continue
            finally:
                stopping.set()
                if worker is not None:
                    worker.join(_WORKER_JOIN_SECONDS)
    finally:
        stopping.set()
        signal.signal(signal.SIGTERM, previous_sigterm)
