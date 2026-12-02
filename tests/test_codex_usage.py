"""Controlled usage RPC fixtures prove bounds and admission, not native support."""

import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_observer.codex_transport import PassiveClient, TransportError, UsageClient
from agent_observer.codex_usage import NativeUsage, read_native

HOME = Path("/home/fixture/.codex")
NAMESPACE = "sha256:" + "a" * 64
BOOT_ID = "01234567-89ab-cdef-0123-456789abcdef"


def account(*, user_id="private-user-id", workspace_id="private-workspace-id", requires=True):
    return {
        "account": {
            "type": "chatgpt",
            "planType": "plus",
            "email": "private@example.invalid",
        },
        "userId": user_id,
        "requiresOpenaiAuth": requires,
        "workspaceRouting": (
            None
            if workspace_id is None
            else {
                "chatgptAccountId": workspace_id,
                "backendOrigin": "https://api.example.invalid",
                "accountRoutingOverride": "NO_CONSTRAINT",
            }
        ),
    }


QUOTA = {
    "accountId": "private-workspace-id",
    "rateLimits": {
        "limitId": "codex",
        "primary": {
            "usedPercent": 42,
            "windowDurationMins": 300,
            "resetsAt": 2_000_000_000,
        },
    },
}
DAILY = {"dailyUsageBuckets": [{"startDate": "2026-11-30", "tokens": 1234}]}


class FakeUsageClient:
    def __init__(self, *, before=None, after=None, payload=None, failure=None, home=HOME):
        self.before = account() if before is None else before
        self.after = account() if after is None else after
        self.payload = QUOTA if payload is None else payload
        self.failure = failure
        self.home = home
        self.timeout = 0
        self.calls = []
        self.bracket_invalidated = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def initialize(self):
        self.calls.append("initialize")
        return {"codexHome": str(self.home)}

    def begin_bracket(self):
        self.calls.append("begin_bracket")

    def account_read(self):
        self.calls.append("account/read")
        if self.failure:
            raise self.failure
        return self.before if self.calls.count("account/read") == 1 else self.after

    def rate_limits_read(self):
        self.calls.append("account/rateLimits/read")
        return self.payload

    def daily_usage_read(self):
        self.calls.append("account/usage/read")
        return self.payload


class CodexUsageTest(unittest.TestCase):
    def setUp(self):
        self.identity = SimpleNamespace(
            endpoint="/managed/codex.sock",
            uid=1000,
            pid=5000,
        )

    def read(self, product="quota", *, expected_namespace=NAMESPACE, **client_options):
        client = FakeUsageClient(**client_options)
        connect_patch = patch("agent_observer.codex_usage.UsageClient.connect", return_value=client)
        patches = (
            patch(
                "agent_observer.codex_usage.inspect_managed_endpoint", return_value=self.identity
            ),
            patch("agent_observer.codex_usage._namespace", return_value=(NAMESPACE, BOOT_ID)),
            patch("agent_observer.codex_usage.validate_incarnation"),
            patch("agent_observer.codex_usage._clock_ms", return_value=1_800_000_000_000),
            patch("agent_observer.codex_usage._boot_ms", return_value=123_456),
        )
        with patches[0], patches[1], patches[2], connect_patch as connect, patches[3], patches[4]:
            result = read_native(HOME, product, expected_namespace=expected_namespace)
        return result, client, connect

    def test_quota_uses_chatgpt_account_bracket_and_matching_workspace(self):
        sample, client, connect = self.read()
        self.assertIsInstance(sample, NativeUsage)
        self.assertIsNone(sample.reason)
        self.assertEqual(sample.binding, "workspace_matched")
        self.assertEqual(sample.rows[0]["usedPercent"], 42)
        self.assertEqual(sample.namespace, NAMESPACE)
        self.assertEqual(sample.owner_uid, 1000)
        self.assertEqual(sample.observed_at_ms, 1_800_000_000_000)
        self.assertEqual(sample.observed_boot_ms, 123_456)
        self.assertEqual(
            client.calls,
            [
                "initialize",
                "begin_bracket",
                "account/read",
                "account/rateLimits/read",
                "account/read",
            ],
        )
        self.assertLessEqual(connect.call_args.kwargs["overall_deadline"] - time.monotonic(), 8.0)
        rendered = repr(sample)
        self.assertNotIn("private-user-id", rendered)
        self.assertNotIn("private-workspace-id", rendered)
        self.assertNotIn("private@example.invalid", rendered)

    def test_daily_usage_is_account_wide_and_only_user_bracketed(self):
        sample, client, _connect = self.read("daily", payload=DAILY)
        self.assertIsNone(sample.reason)
        self.assertEqual(sample.binding, "bracketed")
        self.assertEqual(sample.rows, [{"date": "2026-11-30", "tokens": 1234}])
        self.assertEqual(
            client.calls,
            [
                "initialize",
                "begin_bracket",
                "account/read",
                "account/usage/read",
                "account/read",
            ],
        )

    def test_missing_stable_identity_is_direct_only_unverified(self):
        sample, _client, _connect = self.read(
            before=account(user_id=None, workspace_id=None),
            after=account(user_id="", workspace_id=None),
        )
        self.assertIsNone(sample.reason)
        self.assertEqual(sample.binding, "unverified")

    def test_expected_namespace_mismatch_stops_before_connection(self):
        sample, client, connect = self.read(expected_namespace="sha256:" + "b" * 64)
        self.assertEqual(sample.reason, "source_mismatch")
        self.assertEqual(sample.namespace, NAMESPACE)
        connect.assert_not_called()
        self.assertEqual(client.calls, [])

    def test_initialize_home_mismatch_stops_before_account_reads(self):
        client = FakeUsageClient(home=Path("/another/home"))
        with (
            patch(
                "agent_observer.codex_usage.inspect_managed_endpoint", return_value=self.identity
            ),
            patch("agent_observer.codex_usage._namespace", return_value=(NAMESPACE, BOOT_ID)),
            patch("agent_observer.codex_usage.UsageClient.connect", return_value=client),
        ):
            sample = read_native(HOME, "quota")
        self.assertEqual(sample.reason, "wrong_home")
        self.assertEqual(client.calls, ["initialize"])

    def test_non_chatgpt_account_is_not_projected(self):
        response = {"account": {"type": "apiKey"}, "userId": None, "requiresOpenaiAuth": True}
        sample, client, _connect = self.read(before=response)
        self.assertEqual(sample.reason, "unsupported_auth")
        self.assertEqual(client.calls, ["initialize", "begin_bracket", "account/read"])

    def test_user_or_workspace_identity_change_discards_usage(self):
        for before, after in (
            (account(user_id="user-a"), account(user_id="user-b")),
            (account(workspace_id="workspace-a"), account(workspace_id="workspace-b")),
            (account(requires=True), account(requires=False)),
        ):
            with self.subTest(before=before):
                sample, _client, _connect = self.read(before=before, after=after)
                self.assertEqual(sample.reason, "auth_changed")
                self.assertEqual(sample.rows, [])

    def test_backend_workspace_mismatch_discards_quota(self):
        payload = {**QUOTA, "accountId": "different-private-workspace"}
        sample, _client, _connect = self.read(payload=payload)
        self.assertEqual(sample.reason, "identity_mismatch")
        self.assertEqual(sample.rows, [])

    def test_malformed_native_frame_is_invalid_not_offline(self):
        with patch.object(
            FakeUsageClient, "rate_limits_read", side_effect=TransportError("invalid_rpc_json")
        ):
            sample, _client, _connect = self.read()
        self.assertEqual(sample.reason, "invalid_response")
        self.assertEqual(sample.rows, [])

    def test_usage_transport_methods_are_exact_and_session_client_stays_narrow(self):
        client = UsageClient(Mock())
        client.initialized = True
        client._exchange = Mock(return_value={})
        client.account_read()
        client.rate_limits_read()
        client.daily_usage_read()
        self.assertEqual(
            [call.args for call in client._exchange.call_args_list],
            [
                ("account/read", {"refreshToken": False}),
                ("account/rateLimits/read", {"excludeResetCreditDetails": True}),
                ("account/usage/read", {}),
            ],
        )
        for method, params in (
            ("account/read", {"refreshToken": True}),
            (
                "account/rateLimits/read",
                {"excludeResetCreditDetails": True, "supportsLunaReserve": True},
            ),
            ("account/usage/read", {"threadId": "private-thread-id"}),
            ("account/rateLimitResetCredit/consume", {}),
        ):
            with self.assertRaises(TransportError):
                client._request(method, params)
        passive = PassiveClient(Mock())
        with self.assertRaisesRegex(TransportError, "^method_not_passive$"):
            passive._request("account/read", {})

    def test_unsolicited_refresh_request_aborts_immediately_without_leakage(self):
        client = UsageClient(Mock(), timeout=1)
        client.initialized = True
        client.begin_bracket()
        client._send_frame = Mock()
        client._message = Mock(
            return_value={
                "id": 77,
                "method": "account/chatgptAuthTokens/refresh",
                "params": {"accessToken": "private-token-value"},
            }
        )
        with self.assertRaisesRegex(TransportError, "^auth_changed$") as caught:
            client.account_read()
        self.assertEqual(client._message.call_count, 1)
        self.assertNotIn("private-token-value", str(caught.exception))
        self.assertTrue(client.bracket_invalidated)

    def test_account_updated_notification_aborts_immediately_without_leakage(self):
        client = UsageClient(Mock(), timeout=1)
        client.initialized = True
        client.begin_bracket()
        client._send_frame = Mock()
        client._message = Mock(
            return_value={
                "method": "account/updated",
                "params": {"email": "private@example.invalid"},
            }
        )
        with self.assertRaisesRegex(TransportError, "^auth_changed$") as caught:
            client.account_read()
        self.assertEqual(client._message.call_count, 1)
        self.assertNotIn("private@example.invalid", str(caught.exception))
        self.assertTrue(client.bracket_invalidated)

    def test_workspace_routing_ready_does_not_abort_the_account_read(self):
        client = UsageClient(Mock(), timeout=1)
        client.initialized = True
        client.begin_bracket()
        client._send_frame = Mock()
        ready = {
            "method": "account/updated",
            "params": {
                "authMode": "chatgpt",
                "planType": "plus",
                "reason": "workspaceRoutingReady",
            },
        }
        reply = account()
        client._message = Mock(side_effect=[ready, {"id": 1, "result": reply}])

        self.assertEqual(client.account_read(), reply)
        self.assertFalse(client.bracket_invalidated)
        self.assertEqual(client.ignored_messages, 1)

    def test_ready_reason_never_exempts_server_requests_or_unknown_account_updates(self):
        for message in (
            {"id": 77, "method": "account/updated", "params": {"reason": "workspaceRoutingReady"}},
            {"method": "account/updated", "params": {"reason": "unknown"}},
        ):
            with self.subTest(message=message):
                client = UsageClient(Mock(), timeout=1)
                client.initialized = True
                client.begin_bracket()
                client._send_frame = Mock()
                client._message = Mock(return_value=message)

                with self.assertRaisesRegex(TransportError, "^auth_changed$"):
                    client.account_read()

    def test_usage_unsupported_method_error_is_finite(self):
        client = UsageClient(Mock(), timeout=1)
        client.initialized = True
        client._send_frame = Mock()
        client._message = Mock(
            return_value={
                "id": 1,
                "error": {"code": -32601, "message": "private native error"},
            }
        )
        with self.assertRaisesRegex(TransportError, "^unsupported_method$") as caught:
            client.rate_limits_read()
        self.assertNotIn("private native error", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
