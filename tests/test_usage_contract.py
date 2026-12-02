"""Usage-v1 structural, freshness and consumer projection checks."""

import copy
import importlib.util
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent_observer import usage_contract as usage

ROOT = Path(__file__).resolve().parent.parent
SOURCE = {
    "host": "snap",
    "namespace": "sha256:" + "a" * 64,
    "ownerUid": 1000,
}
CLOCK = {
    "bootId": "00000000-0000-0000-0000-000000000001",
    "timeNamespace": "time:[4026531837]",
}
WALL_MS = 1_800_000_000_000
BOOT_MS = 120_000


def raw_window(*, used=25, duration=300, reset_seconds=None):
    return {
        "usedPercent": used,
        "windowDurationMins": duration,
        "resetsAt": None if reset_seconds is None else WALL_MS // 1000 + reset_seconds,
    }


def quota_view(*, binding="bracketed", delivery="direct", reset_seconds=600, windows=None):
    if windows is None:
        payload = {
            "rateLimitsByLimitId": {
                "codex": {"primary": raw_window(reset_seconds=reset_seconds)},
                "codex_weekly": {
                    "primary": raw_window(used=40, duration=10080, reset_seconds=1200)
                },
            }
        }
        rows, reason = usage.normalize_quota(payload)
    else:
        rows, reason = windows, None
    sample = SimpleNamespace(
        rows=rows,
        reason=reason,
        binding=binding,
        observed_at_ms=WALL_MS,
        observed_boot_ms=BOOT_MS,
    )
    value = usage.make_view("quota", SOURCE, sample, clock=CLOCK)
    value["delivery"] = delivery
    return value


def daily_view(*, status="current", reason=None, days=None, delivery="direct"):
    value = usage.empty_view("daily", SOURCE, reason, status=status)
    value.update(
        delivery=delivery,
        binding="bracketed" if status in ("current", "partial") else None,
        observedAtMs=WALL_MS if status in ("current", "partial") else None,
        observedBoottimeMs=BOOT_MS if status in ("current", "partial") else None,
        clock=CLOCK if status in ("current", "partial") else None,
        days=[] if days is None else days,
    )
    return value


def mock_rlcd_projection(value, *, bucket, slot, now_boot_ms, now_wall_ms):
    if value["delivery"] != "cached":
        return None
    return usage.project_window(
        value,
        source=SOURCE,
        bucket=bucket,
        slot=slot,
        clock=CLOCK,
        now_boot_ms=now_boot_ms,
        now_wall_ms=now_wall_ms,
    )


class UsageContractTest(unittest.TestCase):
    def test_weekly_multi_bucket_mirror_does_not_duplicate_windows(self):
        groups = {
            "codex": {
                "limitId": "codex",
                "primary": raw_window(used=10, reset_seconds=600),
            },
            "codex_weekly": {
                "limitId": "codex_weekly",
                "primary": raw_window(used=35, duration=10080, reset_seconds=1200),
                "secondary": raw_window(used=55, duration=10080, reset_seconds=1800),
            },
        }
        rows, reason = usage.normalize_quota(
            {"rateLimitsByLimitId": groups, "rateLimits": copy.deepcopy(groups["codex"])}
        )

        self.assertIsNone(reason)
        self.assertEqual(
            [(row["bucket"], row["slot"]) for row in rows],
            [
                ("codex", "primary"),
                ("codex_weekly", "primary"),
                ("codex_weekly", "secondary"),
            ],
        )

    def test_provider_quota_values_are_bounded_and_mirror_must_match(self):
        invalid_values = [
            {"codex": {"primary": raw_window(used=101, reset_seconds=600)}},
            {"codex": {"primary": raw_window(used=True, reset_seconds=600)}},
            {"codex": {"primary": raw_window(duration=0, reset_seconds=600)}},
            {"../codex": {"primary": raw_window(reset_seconds=600)}},
        ]
        for groups in invalid_values:
            with self.subTest(groups=groups):
                rows, reason = usage.normalize_quota({"rateLimitsByLimitId": groups})
                self.assertEqual(rows, [])
                self.assertEqual(reason, "invalid_response")

        native = {"limitId": "codex", "primary": raw_window(used=10, reset_seconds=600)}
        mirror = {"limitId": "codex", "primary": raw_window(used=11, reset_seconds=600)}
        rows, reason = usage.normalize_quota(
            {"rateLimitsByLimitId": {"codex": native}, "rateLimits": mirror}
        )
        self.assertEqual(rows, [])
        self.assertEqual(reason, "invalid_response")

    def test_daily_zero_is_present_and_missing_or_duplicate_days_are_explicit(self):
        rows, reason = usage.normalize_daily(
            {"dailyUsageBuckets": [{"startDate": "2026-11-30", "tokens": 0}]}
        )
        self.assertIsNone(reason)
        self.assertEqual(rows, [{"date": "2026-11-30", "tokens": 0}])

        rows, reason = usage.normalize_daily({})
        self.assertEqual((rows, reason), ([], "missing_product"))

        rows, reason = usage.normalize_daily(
            {
                "dailyUsageBuckets": [
                    {"startDate": "2026-11-29", "tokens": 5},
                    {"startDate": "2026-11-29", "tokens": 8},
                    {"startDate": "2026-11-30", "tokens": 0},
                ]
            }
        )
        self.assertEqual(reason, "invalid_fields")
        self.assertEqual(rows, [{"date": "2026-11-30", "tokens": 0}])

    def test_public_json_round_trip_and_bundled_schema_are_strict(self):
        value = quota_view()
        wire = usage.dump_view(value)
        self.assertEqual(usage.parse_view(wire), value)

        bundled_path = ROOT / "agent_observer/contracts/usage-v1.schema.json"
        bundled = json.loads(bundled_path.read_text())
        self.assertEqual(json.loads(usage.schema_document()), bundled)
        self.assertEqual(set(bundled["properties"]), usage._FIELDS)
        self.assertEqual(set(bundled["required"]), usage._FIELDS)
        reasons = next(
            branch["enum"]
            for branch in bundled["properties"]["reason"]["anyOf"]
            if "enum" in branch
        )
        self.assertEqual(set(reasons), usage.REASONS)
        self.assertEqual(bundled["properties"]["delivery"]["enum"], ["direct", "cached"])
        self.assertEqual(bundled["properties"]["windows"]["maxItems"], usage.MAX_WINDOWS)
        self.assertEqual(bundled["properties"]["days"]["maxItems"], usage.MAX_DAYS)

    def test_receipts_reject_cached_unverified_binding_and_malformed_clock(self):
        direct = quota_view(binding="unverified")
        self.assertIs(usage.validate_view(direct), direct)

        cached = quota_view(binding="unverified", delivery="cached")
        with self.assertRaises(usage.UsageError):
            usage.validate_view(cached)

        malformed_clock = quota_view()
        malformed_clock["clock"]["timeNamespace"] = "time:[]"
        with self.assertRaises(usage.UsageError):
            usage.validate_view(malformed_clock)

    @unittest.skipUnless(
        importlib.util.find_spec("jsonschema"), "independent schema validator unavailable"
    )
    def test_json_schema_covers_public_fields_enums_bounds_and_status_rules(self):
        import jsonschema

        schema = json.loads(usage.schema_document())
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)

        quota = quota_view()
        validator.validate(quota)
        validator.validate(
            daily_view(
                status="partial",
                reason="missing_product",
                days=[{"date": "2026-11-30", "tokens": 0}],
            )
        )
        validator.validate(daily_view(status="unavailable", reason="warming"))

        invalid = []
        candidate = copy.deepcopy(quota)
        candidate["extra"] = True
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["product"] = "codex"
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["status"] = "idle"
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["source"]["host"] = "bad host"
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["source"]["private"] = "extra"
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["binding"] = "guessed"
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["delivery"] = "replayed"
        invalid.append(candidate)
        invalid.append(quota_view(binding="unverified", delivery="cached"))
        candidate = copy.deepcopy(quota)
        candidate.pop("delivery")
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["windows"][0]["usedPercent"] = 101
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["windows"] = [
            copy.deepcopy(quota["windows"][0]) for _ in range(usage.MAX_WINDOWS + 1)
        ]
        invalid.append(candidate)
        candidate = copy.deepcopy(quota)
        candidate["source"]["namespace"] = None
        invalid.append(candidate)
        candidate = daily_view(status="partial", reason="missing_product")
        invalid.append(candidate)
        candidate = daily_view(status="unavailable", reason="warming")
        candidate["observedBoottimeMs"] = BOOT_MS
        invalid.append(candidate)
        candidate = daily_view(days=[{"date": "2026-11-30", "tokens": 0}])
        candidate["delivery"] = "cached"
        invalid.append(candidate)
        candidate = daily_view(
            days=[{"date": "2026-11-30", "tokens": 0} for _ in range(usage.MAX_DAYS + 1)]
        )
        invalid.append(candidate)

        for candidate in invalid:
            with self.subTest(candidate=candidate):
                self.assertFalse(validator.is_valid(candidate))

    def test_runtime_keeps_calendar_and_unique_key_invariants(self):
        invalid_calendar = daily_view(days=[{"date": "2026-02-30", "tokens": 3}])
        with self.assertRaises(usage.UsageError):
            usage.validate_view(invalid_calendar)

        duplicate_days = daily_view(
            days=[
                {"date": "2026-11-30", "tokens": 3},
                {"date": "2026-11-30", "tokens": 4},
            ]
        )
        with self.assertRaises(usage.UsageError):
            usage.validate_view(duplicate_days)

        duplicate_windows = quota_view()
        duplicate_windows["windows"].append(copy.deepcopy(duplicate_windows["windows"][0]))
        with self.assertRaises(usage.UsageError):
            usage.validate_view(duplicate_windows)

    @unittest.skipUnless(
        importlib.util.find_spec("jsonschema"), "independent schema validator unavailable"
    )
    def test_schema_leaves_calendar_unique_key_and_expiry_relations_to_runtime(self):
        import jsonschema

        validator = jsonschema.Draft202012Validator(json.loads(usage.schema_document()))
        invalid_calendar = daily_view(days=[{"date": "2026-02-30", "tokens": 3}])
        self.assertTrue(validator.is_valid(invalid_calendar))
        with self.assertRaises(usage.UsageError):
            usage.validate_view(invalid_calendar)

        duplicate_days = daily_view(
            days=[
                {"date": "2026-11-30", "tokens": 3},
                {"date": "2026-11-30", "tokens": 4},
            ]
        )
        self.assertTrue(validator.is_valid(duplicate_days))
        with self.assertRaises(usage.UsageError):
            usage.validate_view(duplicate_days)

        duplicate_windows = quota_view()
        duplicate_windows["windows"].append(copy.deepcopy(duplicate_windows["windows"][0]))
        self.assertTrue(validator.is_valid(duplicate_windows))
        with self.assertRaises(usage.UsageError):
            usage.validate_view(duplicate_windows)

        expired_relation = quota_view(reset_seconds=10)
        expired_relation["windows"][0]["validUntilBoottimeMs"] += 1
        self.assertTrue(validator.is_valid(expired_relation))
        with self.assertRaises(usage.UsageError):
            usage.validate_view(expired_relation)

    def test_quiet_expiry_and_replayed_copies_keep_the_original_receipt_age(self):
        value = quota_view(reset_seconds=None)
        copied = usage.parse_view(usage.dump_view(value))
        original_receipt = (value["observedAtMs"], value["observedBoottimeMs"])

        still_current = usage.current_quota(
            copied,
            clock=CLOCK,
            now_boot_ms=BOOT_MS + 1000,
            now_wall_ms=WALL_MS + 1000,
        )
        self.assertEqual(still_current["status"], "current")
        self.assertEqual((copied["observedAtMs"], copied["observedBoottimeMs"]), original_receipt)

        expired = usage.current_quota(
            copied,
            clock=CLOCK,
            now_boot_ms=BOOT_MS + usage.MAX_VALIDITY_MS,
            now_wall_ms=WALL_MS + usage.MAX_VALIDITY_MS,
        )
        self.assertEqual((expired["status"], expired["reason"]), ("stale", "expired"))
        self.assertEqual((copied["observedAtMs"], copied["observedBoottimeMs"]), original_receipt)

    def test_quiet_window_reset_expires_without_a_new_native_sample(self):
        value = quota_view(reset_seconds=10)
        value["windows"] = value["windows"][:1]
        window = value["windows"][0]
        cutoff = window["validUntilBoottimeMs"]
        late = copy.deepcopy(value)
        late["windows"][0]["validUntilBoottimeMs"] = cutoff + 1
        with self.assertRaises(usage.UsageError):
            usage.validate_view(late)

        before_reset = usage.current_quota(
            value,
            clock=CLOCK,
            now_boot_ms=cutoff - 1,
            now_wall_ms=WALL_MS + (cutoff - BOOT_MS - 1),
        )
        self.assertEqual(before_reset["status"], "current")

        at_reset = usage.current_quota(
            value,
            clock=CLOCK,
            now_boot_ms=cutoff,
            now_wall_ms=WALL_MS + (cutoff - BOOT_MS),
        )
        self.assertEqual((at_reset["status"], at_reset["reason"]), ("stale", "expired"))

    def test_changed_clock_or_time_namespace_revokes_the_old_domain(self):
        value = quota_view()
        for changed_clock in (
            {**CLOCK, "bootId": "00000000-0000-0000-0000-000000000002"},
            {**CLOCK, "timeNamespace": "time:[4026531838]"},
        ):
            with self.subTest(changed_clock=changed_clock):
                stale = usage.current_quota(
                    value,
                    clock=changed_clock,
                    now_boot_ms=BOOT_MS + 1000,
                    now_wall_ms=WALL_MS + 1000,
                )
                self.assertEqual((stale["status"], stale["reason"]), ("stale", "clock_changed"))
                self.assertEqual(stale["windows"], [])

        backwards = usage.current_quota(
            value,
            clock=CLOCK,
            now_boot_ms=BOOT_MS - 1,
            now_wall_ms=WALL_MS,
        )
        self.assertEqual((backwards["status"], backwards["reason"]), ("stale", "clock_changed"))

        wall_step = usage.current_quota(
            value,
            clock=CLOCK,
            now_boot_ms=BOOT_MS + 1000,
            now_wall_ms=WALL_MS + 5000,
        )
        self.assertEqual((wall_step["status"], wall_step["reason"]), ("stale", "clock_changed"))

    def test_mock_agent_plus_projection_requires_exact_verified_target(self):
        value = quota_view()
        target = copy.deepcopy(SOURCE)
        args = {
            "source": target,
            "bucket": "codex",
            "slot": "primary",
            "clock": CLOCK,
            "now_boot_ms": BOOT_MS + 5000,
            "now_wall_ms": WALL_MS + 5000,
        }
        self.assertIsNotNone(usage.project_window(value, **args))

        for field, replacement in (
            ("host", "starship"),
            ("namespace", "sha256:" + "b" * 64),
            ("ownerUid", SOURCE["ownerUid"] + 1),
        ):
            with self.subTest(field=field):
                wrong_source = copy.deepcopy(args)
                wrong_source["source"][field] = replacement
                self.assertIsNone(usage.project_window(value, **wrong_source))

        unverified = quota_view(binding="unverified")
        self.assertIsNone(usage.project_window(unverified, **args))

    def test_mock_rlcd_projection_returns_remaining_milliseconds_without_refresh(self):
        value = quota_view(delivery="cached", reset_seconds=600)
        copied = usage.parse_view(usage.dump_view(value))
        original_receipt = (copied["observedAtMs"], copied["observedBoottimeMs"])

        first = mock_rlcd_projection(
            copied,
            bucket="codex",
            slot="primary",
            now_boot_ms=BOOT_MS + 1000,
            now_wall_ms=WALL_MS + 1000,
        )
        later = mock_rlcd_projection(
            copied,
            bucket="codex",
            slot="primary",
            now_boot_ms=BOOT_MS + 5000,
            now_wall_ms=WALL_MS + 5000,
        )
        self.assertEqual(first["remainingPercent"], 75)
        self.assertEqual(first["resetInMs"], 599_000)
        self.assertEqual(
            first["validForMs"], value["windows"][0]["validUntilBoottimeMs"] - BOOT_MS - 1000
        )
        self.assertEqual(later["validForMs"], first["validForMs"] - 4000)
        self.assertEqual((copied["observedAtMs"], copied["observedBoottimeMs"]), original_receipt)

        direct = copy.deepcopy(copied)
        direct["delivery"] = "direct"
        self.assertIsNone(
            mock_rlcd_projection(
                direct,
                bucket="codex",
                slot="primary",
                now_boot_ms=BOOT_MS + 1000,
                now_wall_ms=WALL_MS + 1000,
            )
        )

    def test_expired_window_is_removed_while_its_sibling_stays_projectable(self):
        value = quota_view(delivery="cached", reset_seconds=None)
        first, second = value["windows"]
        first["validUntilBoottimeMs"] = BOOT_MS + 5000
        second["validUntilBoottimeMs"] = BOOT_MS + 12_000
        now_boot = BOOT_MS + 6000
        now_wall = WALL_MS + 6000

        retained = usage.current_quota(
            value, clock=CLOCK, now_boot_ms=now_boot, now_wall_ms=now_wall
        )
        self.assertEqual((retained["status"], retained["reason"]), ("partial", "expired"))
        self.assertEqual([row["bucket"] for row in retained["windows"]], [second["bucket"]])
        self.assertIsNone(
            mock_rlcd_projection(
                value,
                bucket=first["bucket"],
                slot=first["slot"],
                now_boot_ms=now_boot,
                now_wall_ms=now_wall,
            )
        )
        self.assertIsNotNone(
            mock_rlcd_projection(
                value,
                bucket=second["bucket"],
                slot=second["slot"],
                now_boot_ms=now_boot,
                now_wall_ms=now_wall,
            )
        )


if __name__ == "__main__":
    unittest.main()
