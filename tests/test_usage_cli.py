"""Integration checks for the opt-in usage commands."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_observer import cli
from agent_observer.usage_cli import _quota_text
from agent_observer.usage_contract import dump_view, empty_view, make_view, parse_view
from agent_observer.usage_runtime import host_quota, source_ref

HOST = "fixture-host"
NS = "sha256:" + "a" * 64
SOURCE = source_ref(HOST, NS)
CLOCK = {"bootId": "12345678-1234-5678-1234-567812345678", "timeNamespace": "time:[4026531834]"}
WALL = 1_800_000_000_000
BOOT = 50_000


def run_cli(*arguments, tty=False):
    out = io.StringIO()
    err = io.StringIO()
    with patch.object(out, "isatty", return_value=tty), redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(arguments))
        except SystemExit as exit:
            code = exit.code
    return code, out.getvalue(), err.getvalue()


def sample(*, product="quota", binding="workspace_matched"):
    rows = (
        [{"date": "2026-11-28", "tokens": 0}, {"date": "2026-11-30", "tokens": 4}]
        if product == "daily"
        else [
            {
                "bucket": "codex",
                "slot": "secondary",
                "usedPercent": 37,
                "durationMinutes": 10080,
                "resetsAtMs": WALL + 120_000,
            }
        ]
    )
    return SimpleNamespace(
        namespace=NS,
        owner_uid=os.geteuid(),
        observed_at_ms=WALL,
        observed_boot_ms=BOOT,
        binding=binding,
        rows=rows,
        reason=None,
    )


def quota_bars(rendered):
    return [
        match.group(1)
        for line in rendered.splitlines()
        if (match := re.fullmatch(r"  \[([#=*\-]+)\]", line))
    ]


class UsageCliTests(unittest.TestCase):
    def test_version_and_schema_do_not_access_provider(self):
        with patch("agent_observer.codex_usage.read_native") as native:
            self.assertEqual(run_cli("--version")[0], 0)
            self.assertIn("quota and daily tokens", run_cli("--help")[1])
            code, stdout, stderr = run_cli("usage", "schema")
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual(
                json.loads(stdout)["$schema"], "https://json-schema.org/draft/2020-12/schema"
            )
        native.assert_not_called()

    def test_direct_quota_and_daily_use_separate_products(self):
        with (
            patch("agent_observer.usage_runtime._clock", return_value=CLOCK),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={
                    "now_boot_ms": BOOT + 1000,
                    "now_wall_ms": WALL + 1000,
                },
            ),
            patch(
                "agent_observer.codex_usage.read_native",
                side_effect=[sample(), sample(product="daily")],
            ) as native,
        ):
            code, stdout, stderr = run_cli(
                "usage",
                "--host-scope",
                HOST,
                "--codex-home",
                "/fixture",
                "--format",
                "json",
            )
            self.assertEqual((code, stderr), (0, ""))
            quota = parse_view(stdout.encode())
            self.assertEqual(quota["delivery"], "direct")
            self.assertEqual(quota["source"], SOURCE)
            self.assertEqual(quota["windows"][0]["usedPercent"], 37)
            code, stdout, stderr = run_cli(
                "usage",
                "history",
                "--host-scope",
                HOST,
                "--codex-home",
                "/fixture",
            )
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("2026-11-28  0 tokens", stdout)
            self.assertIn("Unreturned dates are unknown.", stdout)
            self.assertNotIn("2026-11-29", stdout)
            self.assertEqual(
                [call.args for call in native.call_args_list],
                [
                    (Path("/fixture"), "quota"),
                    (Path("/fixture"), "daily"),
                ],
            )

    def test_cache_rejects_source_mismatch_or_expiry_and_never_contacts_codex(self):
        quota = make_view("quota", SOURCE, sample(), clock=CLOCK)
        quota["delivery"] = "cached"
        with (
            patch("agent_observer.usage_cache.read_cached", return_value=dump_view(quota)),
            patch("agent_observer.codex_usage.read_native") as native,
            patch("agent_observer.usage_runtime._clock", return_value=CLOCK),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={
                    "now_boot_ms": BOOT + 120_000,
                    "now_wall_ms": WALL + 120_000,
                },
            ),
        ):
            args = ("usage", "--socket", "/fixture/sock", "--namespace", NS, "--format", "json")
            code, stdout, _ = run_cli(*args, "--host-scope", "sibling")
            self.assertEqual(code, 3)
            self.assertEqual(parse_view(stdout.encode())["reason"], "source_mismatch")
            code, stdout, _ = run_cli(*args, "--host-scope", HOST)
            result = parse_view(stdout.encode())
            self.assertEqual((code, result["status"], result["reason"]), (3, "stale", "expired"))
            self.assertEqual(result["windows"], [])
            native.assert_not_called()

    def test_explicit_serve_opt_in(self):
        with patch("agent_observer.usage_runtime.host_quota") as host:
            args = (
                "usage",
                "serve",
                "--host-scope",
                HOST,
                "--codex-home",
                "/fixture",
                "--namespace",
                NS,
                "--socket",
                "/fixture/socket",
            )
            self.assertEqual(run_cli(*args)[0], 2)
            host.assert_not_called()
            self.assertEqual(run_cli(*args, "--allow-provider-auth-refresh")[0], 0)
            host.assert_called_once_with(
                Path("/fixture/socket"), home=Path("/fixture"), source=SOURCE
            )

    def test_missing_cache_is_ordinary_unavailability(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / "missing.sock")
            code, stdout, stderr = run_cli(
                "usage",
                "--host-scope",
                HOST,
                "--namespace",
                NS,
                "--socket",
                target,
                "--format",
                "json",
            )
        self.assertEqual((code, stderr), (3, ""))
        result = parse_view(stdout.encode())
        self.assertEqual((result["status"], result["reason"]), ("unavailable", "cache_unavailable"))

    def test_host_suppresses_unverified_values_and_latches_clock_withdrawal(self):
        now = {"now_boot_ms": BOOT + 1000, "now_wall_ms": WALL + 1000}

        def exercise(path, *, refresh, snapshot):
            self.assertEqual(parse_view(snapshot())["reason"], "warming")
            refresh()
            self.assertEqual(parse_view(snapshot())["reason"], "identity_unverified")
            refresh()
            self.assertEqual(parse_view(snapshot())["status"], "current")
            now["now_wall_ms"] += 20000
            self.assertEqual(parse_view(snapshot())["reason"], "clock_changed")
            now["now_wall_ms"] -= 20000
            self.assertEqual(parse_view(snapshot())["reason"], "clock_changed")

        with (
            patch("agent_observer.usage_runtime._clock", return_value=CLOCK),
            patch("agent_observer.usage_runtime._now", return_value=now),
            patch(
                "agent_observer.codex_usage.read_native",
                side_effect=[
                    sample(binding="unverified"),
                    sample(),
                ],
            ),
            patch("agent_observer.usage_cache.serve_cache", side_effect=exercise),
        ):
            host_quota(Path("/fixture/socket"), home=Path("/fixture"), source=SOURCE)

    def test_quota_text_shows_shared_elapsed_and_used_bar(self):
        quota = sample()
        quota.rows[0].update(usedPercent=70, resetsAtMs=WALL + (5 * 24 + 19) * 3_600_000 + 50_000)
        view = make_view("quota", SOURCE, quota, clock=CLOCK)
        with (
            patch("agent_observer.usage_runtime._clock", return_value=CLOCK),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={"now_boot_ms": BOOT, "now_wall_ms": WALL},
            ),
            patch("agent_observer.codex_usage.read_native", return_value=quota),
        ):
            code, stdout, stderr = run_cli(
                "usage", "--host-scope", HOST, "--codex-home", "/fixture"
            )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(
            stdout,
            f"Codex quota on {HOST}\n\n"
            "Weekly · 30% left · resets in 5d 19h\n"
            "  [#####****************---------]\n"
            "  70% used · 17% expected · 53 points over pace\n",
        )
        self.assertEqual(
            _quota_text(view, now_ms=WALL, width=80),
            stdout.rstrip("\n"),
        )

    def test_quota_bar_rounds_shared_boundaries_and_keeps_numeric_pace(self):
        cases = (
            (30, "#########======---------------", "20 points under pace"),
            (50, "###############---------------", None),
            (70, "###############******---------", "20 points over pace"),
            (0, "===============---------------", "50 points under pace"),
            (100, "###############***************", "50 points over pace"),
            # One-point differences round to the same cell boundary; the text stays exact.
            (49, "###############---------------", "1 point under pace"),
            (51, "###############---------------", "1 point over pace"),
        )
        for used, expected_bar, comparison in cases:
            with self.subTest(used=used):
                quota = sample()
                quota.rows[0].update(
                    usedPercent=used,
                    durationMinutes=300,
                    resetsAtMs=WALL + 150 * 60_000,
                )
                view = make_view("quota", SOURCE, quota, clock=CLOCK)
                text = _quota_text(view, now_ms=WALL + 10 * 60_000)
                self.assertIn("resets in 2h 20m", text)
                self.assertEqual(quota_bars(text), [expected_bar])
                self.assertEqual(len(expected_bar), 30)
                self.assertIn(f"{used}% used · 50% expected", text)
                if comparison is None:
                    self.assertNotIn("under pace", text)
                    self.assertNotIn("over pace", text)
                else:
                    self.assertIn(comparison, text)

    def test_cached_quota_labels_sample_age_and_uses_sample_time_for_pace(self):
        quota = sample()
        quota.rows[0].update(
            usedPercent=50,
            durationMinutes=300,
            resetsAtMs=WALL + 165 * 60_000,
        )
        view = make_view("quota", SOURCE, quota, clock=CLOCK)
        view["delivery"] = "cached"
        elapsed = 20 * 60_000
        with (
            patch("agent_observer.usage_runtime.read_local_quota", return_value=view),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={"now_boot_ms": BOOT + elapsed, "now_wall_ms": WALL + elapsed},
            ),
        ):
            code, stdout, stderr = run_cli(
                "usage", "--host-scope", HOST, "--socket", "/fixture/socket", "--namespace", NS
            )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"Codex quota on {HOST} · sampled 20m ago", stdout)
        self.assertIn("resets in 2h 25m", stdout)
        self.assertIn("50% used · 45% expected · 5 points over pace", stdout)

    def test_quota_text_uses_ascii_separators_on_an_ascii_pipe(self):
        view = make_view("quota", SOURCE, sample(), clock=CLOCK)
        args = ["usage", "--host-scope", HOST, "--codex-home", "/fixture"]
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="ascii") as output,
            redirect_stdout(output),
            patch("agent_observer.usage_runtime.read_direct", return_value=view),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={"now_boot_ms": BOOT, "now_wall_ms": WALL},
            ),
        ):
            self.assertEqual(cli.main(args), 0)
            output.flush()
            text = output.buffer.getvalue().decode("ascii")
        self.assertEqual(text, _quota_text(view, now_ms=WALL).replace("·", "|") + "\n")
        self.assertIn("Weekly | 63% left | resets in 2m", text)

    def test_quota_without_valid_timing_uses_only_the_quota_axis(self):
        for duration, reset in (
            (None, WALL + 60_000),
            (300, None),
            (300, WALL + 301 * 60_000),
            (300, WALL),
        ):
            with self.subTest(duration=duration, reset=reset):
                quota = sample()
                quota.rows[0].update(
                    usedPercent=37,
                    durationMinutes=duration,
                    resetsAtMs=reset,
                )
                view = make_view("quota", SOURCE, quota, clock=CLOCK)
                text = _quota_text(view, now_ms=WALL)
                self.assertNotIn("expected", text)
                self.assertNotIn("pace", text)
                self.assertIn("Usage only · 37% used", text)
                self.assertEqual(quota_bars(text), ["#" * 11 + "-" * 19])
                self.assertNotIn("=", text)
                self.assertNotIn("*", text)

    def test_quota_text_preserves_unverified_and_partial_readings(self):
        quota = sample(binding="unverified")
        quota.rows[0].update(durationMinutes=300, usedPercent=100, resetsAtMs=None)
        quota.reason = "invalid_fields"
        with (
            patch("agent_observer.usage_runtime._clock", return_value=CLOCK),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={"now_boot_ms": BOOT, "now_wall_ms": WALL},
            ),
            patch("agent_observer.codex_usage.read_native", return_value=quota),
        ):
            code, stdout, stderr = run_cli(
                "usage", "--host-scope", HOST, "--codex-home", "/fixture"
            )
        self.assertEqual((code, stderr), (3, ""))
        self.assertIn("5h window", stdout)
        self.assertIn("0% left", stdout)
        self.assertIn("Usage only · 100% used", stdout)
        self.assertIn("reset time unavailable", stdout)
        self.assertIn("Some quota windows could not be shown.", stdout)
        self.assertIn("The Codex account could not be verified.", stdout)

    def test_narrow_layout_wraps_comparison_and_shrinks_the_bar(self):
        quota = sample()
        quota.rows[0].update(usedPercent=70, resetsAtMs=WALL + (5 * 24 + 19) * 3_600_000)
        view = make_view("quota", SOURCE, quota, clock=CLOCK)
        text = _quota_text(view, now_ms=WALL, width=40)
        lines = text.splitlines()
        self.assertIn("  70% used · 17% expected", lines)
        self.assertIn("  53 points over pace", lines)
        self.assertEqual(quota_bars(text), ["#####****************---------"])
        self.assertTrue(all(len(line) <= 40 for line in text.splitlines()))

        narrow = _quota_text(view, now_ms=WALL, width=33)
        self.assertEqual(len(quota_bars(narrow)[0]), 29)
        self.assertTrue(all(len(line) <= 33 for line in narrow.splitlines()))

    def test_quota_bar_preserves_endpoints_and_slot_identity(self):
        quota = sample()
        quota.rows = [
            {
                **quota.rows[0],
                "bucket": "other",
                "slot": slot,
                "usedPercent": used,
                "durationMinutes": None,
                "resetsAtMs": None,
            }
            for slot, used in (("primary", 0), ("secondary", 100))
        ]
        view = make_view("quota", SOURCE, quota, clock=CLOCK)
        text = _quota_text(view, now_ms=WALL, width=40)
        self.assertIn("other / Quota window (primary)", text)
        self.assertIn("other / Quota window (secondary)", text)
        self.assertEqual(quota_bars(text), ["-" * 30, "#" * 30])
        self.assertEqual(text.count("reset time unavailable"), 2)
        for used, meter in ((1, "#" + "-" * 29), (99, "#" * 29 + "-")):
            view["windows"][0]["usedPercent"] = used
            self.assertEqual(quota_bars(_quota_text(view, now_ms=WALL)), [meter, "#" * 30])

    def test_failed_quota_reads_identify_status_without_a_meter(self):
        for status, reason, message in (
            ("stale", "expired", "Waiting for a fresh quota reading."),
            ("unavailable", "cache_unavailable", "The quota cache is unavailable."),
        ):
            with self.subTest(status=status):
                view = empty_view("quota", SOURCE, reason, status=status)
                with patch("agent_observer.usage_runtime.read_direct", return_value=view):
                    code, stdout, stderr = run_cli(
                        "usage", "--codex-home", "/fixture", "--host-scope", HOST
                    )
                self.assertEqual((code, stderr), (3, ""))
                self.assertEqual(
                    stdout, f"Codex quota on {HOST}\n{status.capitalize()}  {message}\n"
                )

    def test_quota_terminal_color_policy_width_and_json(self):
        quota = sample()
        quota.rows[0].update(usedPercent=70, resetsAtMs=WALL + (5 * 24 + 19) * 3_600_000)
        view = make_view("quota", SOURCE, quota, clock=CLOCK)
        args = ("usage", "quota", "--codex-home", "/fixture", "--host-scope", HOST)
        with (
            patch("agent_observer.usage_runtime.read_direct", return_value=view),
            patch(
                "agent_observer.usage_runtime._now",
                return_value={"now_boot_ms": BOOT, "now_wall_ms": WALL},
            ),
        ):
            for tty, mode, term, no_color, enabled in (
                (True, "auto", "xterm", "", True),
                (True, "auto", "dumb", "", False),
                (True, "auto", "xterm", "1", False),
                (True, "never", "xterm", "", False),
                (True, "always", "dumb", "", True),
                (True, "always", "xterm", "1", False),
                (False, "auto", "xterm", "", False),
                (False, "always", "xterm", "", False),
            ):
                with (
                    self.subTest(tty=tty, mode=mode, term=term, no_color=no_color),
                    patch.dict(os.environ, {"TERM": term, "NO_COLOR": no_color, "COLUMNS": "40"}),
                ):
                    code, stdout, stderr = run_cli(*args, "--color", mode, tty=tty)
                    self.assertEqual((code, stderr), (0, ""))
                    self.assertEqual("\x1b[" in stdout, enabled)
                    plain = re.sub(r"\x1b\[[0-9;]+m", "", stdout)
                    self.assertEqual(
                        plain, _quota_text(view, now_ms=WALL, width=40 if tty else None) + "\n"
                    )
            with patch.dict(os.environ, {"NO_COLOR": "", "COLUMNS": "80"}):
                with patch.dict(os.environ, {"COLORFGBG": "15;0"}):
                    dark = run_cli(*args, "--color", "always", tty=True)[1]
                with patch.dict(os.environ, {"COLORFGBG": "0;15"}):
                    light = run_cli(*args, "--color", "always", tty=True)[1]
                self.assertNotEqual(dark, light)
                for output in (dark, light):
                    self.assertRegex(output, r"\x1b\[[0-9;]+m30% left\x1b\[0m")
                    self.assertRegex(output, r"\x1b\[[0-9;]+m53 points over pace\x1b\[0m")
                    self.assertEqual(
                        re.sub(r"\x1b\[[0-9;]+m", "", output),
                        _quota_text(view, now_ms=WALL, width=80) + "\n",
                    )
                self.assertRegex(dark, r"\x1b\[38;5;114m#+\x1b\[0m")
                self.assertRegex(dark, r"\x1b\[38;5;210m\*+\x1b\[0m")
                self.assertRegex(dark, r"\x1b\[38;5;244m-+\x1b\[0m")
                self.assertRegex(light, r"\x1b\[38;5;22m#+\x1b\[0m")
                self.assertRegex(light, r"\x1b\[38;5;124m\*+\x1b\[0m")
                self.assertRegex(light, r"\x1b\[38;5;242m-+\x1b\[0m")
                under_quota = sample()
                under_quota.rows[0].update(
                    usedPercent=30,
                    durationMinutes=300,
                    resetsAtMs=WALL + 150 * 60_000,
                )
                under_view = make_view("quota", SOURCE, under_quota, clock=CLOCK)
                under_dark = _quota_text(under_view, now_ms=WALL, color=True)
                under_light = _quota_text(under_view, now_ms=WALL, color=True, light=True)
                self.assertRegex(under_dark, r"\x1b\[38;5;151m=+\x1b\[0m")
                self.assertRegex(under_dark, r"\x1b\[38;5;114m20 points under pace\x1b\[0m")
                self.assertRegex(under_light, r"\x1b\[38;5;28m=+\x1b\[0m")
                self.assertRegex(under_light, r"\x1b\[38;5;22m20 points under pace\x1b\[0m")
                code, stdout, stderr = run_cli(
                    *args, "--color", "always", "--format", "json", tty=True
                )
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(stdout, dump_view(view).decode())
