"""Private quota-cache transport and lifecycle boundaries."""

from __future__ import annotations

import fcntl
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_observer.usage_cache import (
    CacheError,
    _backoff_failures,
    _refresh_succeeded,
    _retry_delay,
    read_cached,
    serve_cache,
)

ROOT = Path(__file__).resolve().parents[1]

_SERVER_SCRIPT = """
import sys
from pathlib import Path
from agent_observer.usage_cache import serve_cache

serve_cache(
    Path(sys.argv[1]),
    refresh=lambda: None,
    snapshot=lambda: b"quota-cache\\x00opaque",
)
"""

_BLOCKED_SERVER_SCRIPT = """
import sys
import threading
from pathlib import Path
import agent_observer.usage_cache as usage_cache
from agent_observer.usage_cache import serve_cache

usage_cache._WORKER_JOIN_SECONDS = 0.1
marker = Path(sys.argv[2])
def refresh():
    with marker.open("a", encoding="ascii") as output:
        output.write("start\\n")
        output.flush()
    threading.Event().wait(60)

serve_cache(Path(sys.argv[1]), refresh=refresh, snapshot=lambda: b"cached-before-refresh")
"""

_FALSE_REFRESH_SERVER_SCRIPT = """
import sys
from pathlib import Path
from agent_observer.usage_cache import serve_cache

state = Path(sys.argv[2])
calls = Path(sys.argv[3])
def refresh():
    state.write_bytes(b"latest-after-failed-refresh")
    return False

def snapshot():
    count = int(calls.read_text(encoding="ascii")) if calls.exists() else 0
    calls.write_text(str(count + 1), encoding="ascii")
    return state.read_bytes()

serve_cache(Path(sys.argv[1]), refresh=refresh, snapshot=snapshot)
"""

_FINITE_WORKER_SERVER_SCRIPT = """
import sys
import threading
from pathlib import Path
from agent_observer.usage_cache import serve_cache

marker = Path(sys.argv[2])
def refresh():
    marker.write_text("started", encoding="ascii")
    threading.Event().wait(0.4)
    return True

serve_cache(Path(sys.argv[1]), refresh=refresh, snapshot=lambda: b"cached")
"""


class UsageCacheTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="usage-cache-")
        self.directory = Path(self.temporary.name)
        self.path = self.directory / "quota.sock"

    def tearDown(self):
        self.temporary.cleanup()

    def start_server(
        self,
        path: Path,
        *,
        blocked_marker: Path | None = None,
        script: str | None = None,
    ):
        script = script or (
            _BLOCKED_SERVER_SCRIPT if blocked_marker is not None else _SERVER_SCRIPT
        )
        args = [sys.executable, "-B", "-c", script, str(path)]
        if blocked_marker is not None:
            args.append(str(blocked_marker))
        return subprocess.Popen(
            args,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_for_cache(self, process: subprocess.Popen, path: Path, *, expected: bytes) -> None:
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(f"cache owner exited early ({process.returncode}): {stdout}{stderr}")
            try:
                self.assertEqual(read_cached(path, timeout=0.5), expected)
                return
            except CacheError as error:
                if error.reason not in {"cache_unavailable", "timeout"}:
                    raise
                time.sleep(0.02)
        self.fail("cache owner did not publish a readable endpoint")

    def stop_server(self, process: subprocess.Popen, path: Path) -> None:
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=3.0)
        self.assertEqual(process.returncode, 0, f"owner output: {stdout}{stderr}")
        self.assertFalse(path.exists())

    def fake_server(self, payload: bytes, *, delay: float = 0.0):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        os.chmod(self.path, 0o600)
        listener.listen(1)

        def send_once():
            try:
                connection, _address = listener.accept()
                with connection:
                    if delay:
                        time.sleep(delay)
                    if payload:
                        connection.sendall(payload)
            except OSError:
                pass
            finally:
                listener.close()

        thread = threading.Thread(target=send_once, daemon=True)
        thread.start()
        return thread

    def test_import_does_not_load_provider_runtime_or_optional_dependency(self):
        code = """
import sys
import agent_observer.usage_cache
forbidden = (
    "agent_observer.service_runtime", "agent_observer.codex_transport",
    "agent_observer.codex_snapshot", "mesh_plus",
)
assert not any(name in sys.modules for name in forbidden)
"""
        subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_reads_one_opaque_bounded_payload_from_same_uid_peer(self):
        process = self.start_server(self.path)
        try:
            self.wait_for_cache(
                process,
                self.path,
                expected=b"quota-cache\x00opaque",
            )
        finally:
            self.stop_server(process, self.path)

    def test_failure_backoff_is_bounded_and_success_resets_to_floor(self):
        failures = 0
        with patch("agent_observer.usage_cache.random.uniform", return_value=5.0):
            for expected_failures, expected_delay in ((1, 1805.0), (2, 3605.0), (2, 3605.0)):
                self.assertFalse(_refresh_succeeded(False))
                failures = _backoff_failures(failures, succeeded=False)
                self.assertEqual(failures, expected_failures)
                self.assertEqual(_retry_delay(900.0, failures), expected_delay)

            self.assertTrue(_refresh_succeeded(None))
            failures = _backoff_failures(failures, succeeded=_refresh_succeeded(None))
            self.assertEqual(failures, 0)
            self.assertEqual(_retry_delay(900.0, failures), 905.0)
            self.assertTrue(_refresh_succeeded(True))
            self.assertFalse(_refresh_succeeded(1))

    def test_blocked_refresh_does_not_block_reads_or_start_duplicate_work(self):
        marker = self.directory / "refresh-starts"
        process = self.start_server(self.path, blocked_marker=marker)
        try:
            deadline = time.monotonic() + 4.0
            while not marker.exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    self.fail(f"cache owner exited early ({process.returncode}): {stdout}{stderr}")
                time.sleep(0.02)
            self.assertTrue(marker.exists())

            started = time.monotonic()
            for _ in range(4):
                self.assertEqual(read_cached(self.path, timeout=0.5), b"cached-before-refresh")
            self.assertLess(time.monotonic() - started, 1.0)
            time.sleep(0.25)
            self.assertEqual(marker.read_text(encoding="ascii").splitlines(), ["start"])

            with self.assertRaises(CacheError) as raised:
                serve_cache(self.path, refresh=lambda: None, snapshot=lambda: b"other")
            self.assertEqual(raised.exception.reason, "unsafe_cache")
        finally:
            self.stop_server(process, self.path)
        self.assertEqual(marker.read_text(encoding="ascii").splitlines(), ["start"])

    def test_each_read_gets_latest_snapshot_even_when_refresh_reports_failure(self):
        state = self.directory / "state"
        calls = self.directory / "snapshot-calls"
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                _FALSE_REFRESH_SERVER_SCRIPT,
                str(self.path),
                str(state),
                str(calls),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 4.0
            while not state.exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    self.fail(f"cache owner exited early ({process.returncode}): {stdout}{stderr}")
                time.sleep(0.02)
            self.assertTrue(state.exists())

            for expected_count in range(1, 4):
                self.assertEqual(
                    read_cached(self.path, timeout=0.5),
                    b"latest-after-failed-refresh",
                )
                self.assertEqual(int(calls.read_text(encoding="ascii")), expected_count)
        finally:
            self.stop_server(process, self.path)

    def test_owner_holds_lock_until_bounded_worker_finishes_on_sigterm(self):
        marker = self.directory / "refresh-started"
        process = self.start_server(
            self.path, blocked_marker=marker, script=_FINITE_WORKER_SERVER_SCRIPT
        )
        deadline = time.monotonic() + 4.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(marker.exists())

        process.send_signal(signal.SIGTERM)
        time.sleep(0.08)
        lock_fd = os.open(str(self.path) + ".lock", os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(self.path.exists())
        finally:
            os.close(lock_fd)

        stdout, stderr = process.communicate(timeout=3.0)
        self.assertEqual(process.returncode, 0, f"owner output: {stdout}{stderr}")
        self.assertFalse(self.path.exists())

    def test_sigterm_removes_only_owned_socket_and_exits_with_blocked_daemon_worker(self):
        marker = self.directory / "refresh-starts"
        process = self.start_server(self.path, blocked_marker=marker)
        deadline = time.monotonic() + 4.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(marker.exists())
        self.stop_server(process, self.path)
        self.assertTrue(marker.exists())

    def test_absent_invalid_and_untrusted_paths_have_stable_content_free_errors(self):
        with self.assertRaises(CacheError) as missing:
            read_cached(self.path)
        self.assertEqual(str(missing.exception), "cache_unavailable")

        self.path.write_text("preserve", encoding="ascii")
        with self.assertRaises(CacheError) as regular:
            read_cached(self.path)
        self.assertEqual(regular.exception.reason, "unsafe_cache")
        self.assertEqual(self.path.read_text(encoding="ascii"), "preserve")

        self.path.unlink()
        alias = self.directory / "alias"
        alias.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(CacheError) as parent_link:
            read_cached(alias / "quota.sock")
        self.assertEqual(parent_link.exception.reason, "unsafe_cache")

        with self.assertRaises(CacheError) as relative:
            read_cached(Path("relative.sock"))
        self.assertEqual(relative.exception.reason, "unsafe_cache")
        with self.assertRaises(CacheError) as timeout:
            read_cached(self.path, timeout=float("nan"))
        self.assertEqual(timeout.exception.reason, "unsafe_cache")

    def test_client_rejects_wrong_peer_uid(self):
        thread = self.fake_server(b"valid")
        with patch("agent_observer.usage_cache._peer_uid", return_value=os.geteuid() + 1):
            with self.assertRaises(CacheError) as raised:
                read_cached(self.path)
        thread.join(timeout=1.0)
        self.assertEqual(raised.exception.reason, "unsafe_cache")

    def test_timeout_empty_and_oversized_responses_are_bounded(self):
        thread = self.fake_server(b"", delay=0.2)
        with self.assertRaises(CacheError) as timeout:
            read_cached(self.path, timeout=0.05)
        thread.join(timeout=1.0)
        self.assertEqual(timeout.exception.reason, "timeout")
        self.path.unlink()

        thread = self.fake_server(b"")
        with self.assertRaises(CacheError) as empty:
            read_cached(self.path)
        thread.join(timeout=1.0)
        self.assertEqual(empty.exception.reason, "invalid_response")
        self.path.unlink()

        thread = self.fake_server(b"x" * (256 * 1024 + 1))
        with self.assertRaises(CacheError) as oversized:
            read_cached(self.path)
        thread.join(timeout=1.0)
        self.assertEqual(oversized.exception.reason, "invalid_response")

    def test_owner_rejects_short_refresh_interval_and_preserves_stale_paths(self):
        with self.assertRaises(CacheError) as interval:
            serve_cache(
                self.path,
                refresh=lambda: None,
                snapshot=lambda: b"cached",
                interval_seconds=899,
            )
        self.assertEqual(interval.exception.reason, "unsafe_cache")
        self.assertFalse(self.path.exists())

        self.path.write_bytes(b"preserve")
        with self.assertRaises(CacheError) as regular:
            serve_cache(self.path, refresh=lambda: None, snapshot=lambda: b"cached")
        self.assertEqual(regular.exception.reason, "unsafe_cache")
        self.assertEqual(self.path.read_bytes(), b"preserve")
        self.path.unlink()

        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(self.path))
        os.chmod(self.path, 0o600)
        stale.close()
        with self.assertRaises(CacheError) as stale_error:
            serve_cache(self.path, refresh=lambda: None, snapshot=lambda: b"cached")
        self.assertEqual(stale_error.exception.reason, "unsafe_cache")
        self.assertTrue(self.path.exists())


if __name__ == "__main__":
    unittest.main()
