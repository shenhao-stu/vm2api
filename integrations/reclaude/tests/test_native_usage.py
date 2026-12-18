import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from native_performance import PerformanceWindow
from native_usage import (UsageProbeError, UsageStore, UsageSync, _cli_exit_code, windows_from_report,
                          windows_from_turn)

NOW = 1_797_150_000.0
ALLOWED = {"status": "allowed", "resetsAt": 1797160000, "rateLimitType": "five_hour",
           "overageStatus": "rejected", "isUsingOverage": False,
           "unifiedWindows": {"five_hour": {"utilization": 0.16, "resetsAt": 1797160000},
                              "seven_day": {"utilization": 0.36, "resetsAt": 1797500000}}}
REJECTED = {"status": "rejected", "resetsAt": 1797160000, "rateLimitType": "five_hour",
            "overageStatus": "rejected", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": 1.03, "resetsAt": 1797160000},
                               "seven_day": {"utilization": 0.41, "resetsAt": 1797500000},
                               "seven_day_overage_included": {"utilization": 0.32, "resetsAt": 1797500000}}}


def report(session=12, weekly=40, fable=7, extra=False):
    return {"session": {"total_cost_usd": 0}, "rate_limits": {"limits": [
        {"kind": "session", "group": "session", "percent": session,
         "resets_at": "2026-12-13T11:40:00.459775+00:00", "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": weekly,
         "resets_at": "2026-12-17T13:00:00+00:00", "scope": None},
        {"kind": "weekly_scoped", "group": "weekly", "percent": fable, "resets_at": "2026-12-17T13:00:00+00:00",
         "scope": {"model": {"display_name": "Fable"}, "surface": None}}],
        "extra_usage": {"is_enabled": extra}}}


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class TurnWindows(unittest.TestCase):
    def test_a_turn_states_both_account_windows_as_percentages(self):
        rows, overage = windows_from_turn("claude-opus-5-5", ALLOWED, 5)
        self.assertEqual([(r["key"], r["used_percent"], r["resets_at_ms"]) for r in rows],
                         [("five_hour", 16.0, 1797160000000), ("seven_day", 36.0, 1797500000000)])
        self.assertIs(overage, False)

    def test_the_fable_window_is_read_only_from_a_fable_turn(self):
        self.assertNotIn("seven_day_fable", [r["key"] for r in windows_from_turn("claude-opus-5-5", REJECTED, 5)[0]])
        fable = {r["key"]: r for r in windows_from_turn("claude-fable-5-2", REJECTED, 5)[0]}
        self.assertEqual((fable["seven_day_fable"]["used_percent"], fable["seven_day_fable"]["scope"]), (32.0, "Fable"))
        self.assertEqual(fable["five_hour"]["used_percent"], 103.0)

    def test_an_event_without_windows_or_with_bad_numbers_gives_nothing(self):
        self.assertEqual(windows_from_turn("m", {"status": "rejected", "isUsingOverage": False}, 5), ([], None))
        self.assertEqual(windows_from_turn("m", None, 5), ([], None))
        bad = {"unifiedWindows": {"five_hour": {"utilization": "0.5", "resetsAt": 1}, "seven_day": {"utilization": -1}}}
        self.assertEqual(windows_from_turn("m", bad, 5)[0], [])


class ReportWindows(unittest.TestCase):
    def test_a_usage_report_gives_session_weekly_and_scoped_windows(self):
        rows, overage = windows_from_report(report(), 9)
        self.assertEqual([(r["key"], r["scope"], r["used_percent"], r["source"]) for r in rows],
                         [("five_hour", None, 12.0, "cli_usage"), ("seven_day", None, 40.0, "cli_usage"),
                          ("seven_day_fable", "Fable", 7.0, "cli_usage")])
        self.assertEqual(rows[0]["resets_at_ms"], 1797162000459)
        self.assertIs(overage, False)

    def test_no_active_window_keeps_a_null_reset(self):
        data = report()
        data["rate_limits"]["limits"][0]["resets_at"] = None
        self.assertIsNone(windows_from_report(data, 9)[0][0]["resets_at_ms"])

    def test_an_incomplete_or_malformed_report_is_refused_whole(self):
        for mutate in (lambda d: d["rate_limits"]["limits"].pop(1),
                       lambda d: d["rate_limits"]["limits"][0].update(percent="12"),
                       lambda d: d["rate_limits"]["limits"][0].update(resets_at="2026-12-13T11:40:00"),
                       lambda d: d["rate_limits"].update(limits=[])):
            data = report()
            mutate(data)
            with self.assertRaises((ValueError, KeyError, TypeError)):
                windows_from_report(data, 9)


class Store(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "usage-windows.safe.json"
        self.clock = Clock()

    def store(self):
        return UsageStore(self.path, 600, clock=self.clock)

    def test_a_reading_survives_a_restart_and_reports_its_source(self):
        store = self.store()
        self.assertEqual(store.snapshot()["windows"], [])
        store.observe_report(report())
        again = self.store().snapshot()
        self.assertEqual([w["key"] for w in again["windows"]], ["five_hour", "seven_day", "seven_day_fable"])
        self.assertEqual((again["source"], again["stale"], again["extra_usage"]), ("cli_usage", False, {"is_enabled": False}))

    def test_a_report_replaces_every_window_and_a_turn_updates_only_its_own(self):
        store = self.store()
        store.observe_report(report())
        self.clock.now += 60
        store.observe_turn("claude-opus-5-5", ALLOWED)
        rows = {w["key"]: w for w in store.snapshot()["windows"]}
        self.assertEqual((rows["five_hour"]["used_percent"], rows["five_hour"]["source"]), (16.0, "turn"))
        self.assertEqual((rows["seven_day_fable"]["used_percent"], rows["seven_day_fable"]["source"]), (7.0, "cli_usage"))
        data = report()
        data["rate_limits"]["limits"].pop()
        store.observe_report(data)
        self.assertEqual([w["key"] for w in store.snapshot()["windows"]], ["five_hour", "seven_day"])

    def test_a_reading_is_stale_once_old_or_past_its_reset(self):
        store = self.store()
        store.observe_report(report())
        self.clock.now += 19 * 60
        self.assertFalse(store.snapshot()["stale"])
        self.clock.now += 2 * 60
        self.assertTrue(store.snapshot()["stale"])
        fresh = self.store()
        fresh.observe_report(report())
        self.clock.now = 1797162001  # past the session reset
        self.assertTrue(fresh.snapshot()["stale"])

    def test_a_closed_window_needs_a_recent_reading_a_future_reset_and_no_extra_usage(self):
        store = self.store()
        self.assertIsNone(store.closed_window("claude-opus-5-5"))
        store.observe_turn("claude-opus-5-5", REJECTED)
        self.assertEqual(store.closed_window("claude-opus-5-5"), ("five_hour", 1797160000))
        self.clock.now += 21 * 60  # the reading is too old to act on
        self.assertIsNone(store.closed_window("claude-opus-5-5"))
        store.observe_turn("claude-opus-5-5", REJECTED)
        self.clock.now = 1797160001  # the window has reset
        self.assertIsNone(store.closed_window("claude-opus-5-5"))

    def test_a_full_window_stays_closed_while_a_slower_sync_waits_for_its_next_reading(self):
        store = UsageStore(self.path, 1800, clock=self.clock)
        store.observe_turn("claude-opus-5-5", REJECTED)
        self.clock.now += 25 * 60  # the next reading is not due for another five minutes
        self.assertEqual(store.closed_window("claude-opus-5-5"), ("five_hour", 1797160000))
        self.assertFalse(store.snapshot()["stale"])
        self.clock.now += 36 * 60  # two intervals without a reading: no longer acted on
        self.assertIsNone(store.closed_window("claude-opus-5-5"))
        self.assertTrue(store.snapshot()["stale"])

    def test_near_the_limit_means_ninety_percent_of_a_window_that_has_not_reset(self):
        store = self.store()
        self.assertFalse(store.near_limit())
        store.observe_report(report(session=89, weekly=40))
        self.assertFalse(store.near_limit())
        store.observe_report(report(session=12, weekly=40, fable=93))
        self.assertTrue(store.near_limit())
        store.observe_report(report(session=100, extra=True))  # extra usage carries the account past it
        self.assertFalse(store.near_limit())
        store.observe_report(report(session=93))
        self.assertTrue(store.near_limit())
        self.assertFalse(store.reset_passed())
        self.clock.now = 1797162001  # past the session reset: the 93% describes the old window
        self.assertFalse(store.near_limit())
        self.assertTrue(store.reset_passed())

    def test_extra_usage_or_an_unknown_overage_state_never_closes_admission(self):
        store = self.store()
        store.observe_report(report(session=100, extra=True))
        self.assertIsNone(store.closed_window("claude-opus-5-5"))
        unknown = self.store()
        info = json.loads(json.dumps(REJECTED))
        del info["overageStatus"]
        unknown = UsageStore(Path(self.directory.name) / "other.json", 600, clock=self.clock)
        unknown.observe_turn("claude-opus-5-5", info)
        self.assertIsNone(unknown.closed_window("claude-opus-5-5"))

    def test_a_model_scoped_window_closes_only_its_own_models(self):
        store = self.store()
        self.clock.now = 1797100000
        store.observe_report(report(fable=100))
        self.assertIsNone(store.closed_window("claude-opus-5-5"))
        self.assertEqual(store.closed_window("claude-fable-5-2")[0], "seven_day_fable")

    def test_the_longest_closed_window_decides_the_reset(self):
        store = self.store()
        self.clock.now = 1797100000
        store.observe_report(report(session=100, weekly=101))
        self.assertEqual(store.closed_window("claude-opus-5-5"), ("seven_day", 1797512400))

    def test_a_turn_observer_never_raises(self):
        store = self.store()
        store.observe_turn(object(), {"unifiedWindows": {"five_hour": object()}})
        store.observe_turn("m", "nonsense")
        self.assertEqual(store.snapshot()["windows"], [])


class Sync(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.wall, self.mono = Clock(), Clock(100.0)
        self.store = UsageStore(self.root / "usage.json", 600, clock=self.wall)
        self.calls = []
        self.result = report()
        self.ready = True

    def sync(self):
        def run():
            self.calls.append(1)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        return UsageSync(self.store, run, lambda: self.ready, self.root / "usage-sync.request", 600, clock=self.mono)

    def advance(self, seconds):
        self.mono.now += seconds
        self.wall.now += seconds

    def test_reads_when_due_and_then_waits_for_the_interval(self):
        sync = self.sync()
        self.assertFalse(sync.due())
        self.advance(21)
        self.assertTrue(sync.due())
        self.assertIsNone(sync.run_once())
        self.assertFalse(sync.due())
        state = self.store.snapshot()["sync"]
        self.assertEqual((state["last_error"], state["in_progress"]), (None, False))
        self.assertIsNotNone(state["last_success_at_ms"])
        self.advance(601)
        self.assertTrue(sync.due())

    def test_turns_keep_the_windows_current_so_a_busy_relay_starts_no_reading(self):
        sync = self.sync()
        self.advance(21)
        sync.run_once()
        for _ in range(3):  # traffic every five minutes for a quarter of an hour
            self.advance(300)
            self.store.observe_turn("claude-opus-5-5", ALLOWED)
            self.assertFalse(sync.due())
        self.advance(300)  # the Fable window, which no turn reported, is now two intervals old
        self.store.observe_turn("claude-opus-5-5", ALLOWED)
        self.assertTrue(sync.due())
        self.assertEqual(len(self.calls), 1)

    def test_a_nearly_used_window_is_read_three_times_as_often(self):
        self.store = UsageStore(self.root / "usage.json", 1800, clock=self.wall)
        self.result = report(session=93)
        sync = UsageSync(self.store, lambda: self.calls.append(1) or self.result, lambda: self.ready,
                         self.root / "usage-sync.request", 1800, clock=self.mono)
        self.advance(21)
        self.assertIsNone(sync.run_once())
        self.advance(599)
        self.assertFalse(sync.due())
        self.advance(2)
        self.assertTrue(sync.due())
        self.result = report(session=40)  # back under the mark: the plain interval again
        self.assertIsNone(sync.run_once())
        self.advance(601)
        self.assertFalse(sync.due())
        self.advance(1200)
        self.assertTrue(sync.due())

    def test_a_window_past_its_reset_is_read_again_without_waiting_out_the_interval(self):
        self.store = UsageStore(self.root / "usage.json", 21600, clock=self.wall)
        sync = UsageSync(self.store, lambda: self.calls.append(1) or self.result, lambda: self.ready,
                         self.root / "usage-sync.request", 21600, clock=self.mono)
        self.advance(21)
        self.wall.now = 1797161000.0  # a thousand seconds before the session window resets
        self.assertIsNone(sync.run_once())
        self.assertAlmostEqual(self.store.seconds_to_reset(), 1000, delta=1)
        self.advance(999)
        self.assertFalse(sync.due())  # nothing new to read before the reset
        self.advance(32)  # the reset has passed; the six-hour interval has not
        self.assertTrue(self.store.reset_passed())
        self.assertTrue(sync.due())
        self.result = report(session=0)
        self.result["rate_limits"]["limits"][0]["resets_at"] = None  # the new window has not started
        self.assertIsNone(sync.run_once())
        self.assertFalse(self.store.reset_passed())
        self.advance(3600)
        self.assertFalse(sync.due())

    def test_a_reset_seconds_away_never_makes_readings_chase_each_other(self):
        sync = self.sync()
        self.advance(21)
        self.wall.now = 1797161995.0  # five seconds before the session window resets
        self.assertIsNone(sync.run_once())
        self.advance(59)
        self.assertFalse(sync.due())
        self.advance(2)
        self.assertTrue(sync.due())

    def test_an_operator_request_reads_at_once_and_is_consumed(self):
        sync = self.sync()
        (self.root / "usage-sync.request").touch()
        self.assertTrue(sync.due())
        self.assertIsNone(sync.run_once())
        self.assertFalse((self.root / "usage-sync.request").exists())
        self.assertEqual(len(self.calls), 1)

    def test_weekly_only_plan_is_a_successful_sync_with_normal_cadence(self):
        sync = self.sync()
        del self.result['rate_limits']['limits'][0]
        self.assertIsNone(sync.run_once())
        snap = self.store.snapshot()
        self.assertEqual([w['key'] for w in snap['windows']], ['seven_day', 'seven_day_fable'])
        self.assertIsNotNone(snap['sync']['last_success_at_ms'])
        self.assertFalse(snap['stale'])
        self.assertIsNone(snap['sync']['last_error'])
        self.assertIsNone(self.store.closed_window('claude-opus-5-5'))
        self.advance(151)
        self.assertFalse(sync.due())
        self.advance(450)
        self.assertTrue(sync.due())
        self.result = report()
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.store.snapshot()['windows'][0]['key'], 'five_hour')

    def test_weekly_only_plan_replaces_old_session_and_keeps_scoped_cooldown(self):
        sync = self.sync()
        self.result = report(session=100)
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.store.closed_window('claude-opus-5-5')[0], 'five_hour')
        self.advance(65)
        self.result = report(weekly=55, fable=100)
        del self.result['rate_limits']['limits'][0]
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.store.snapshot()['windows'][0]['used_percent'], 55)
        self.assertIsNone(self.store.closed_window('claude-opus-5-5'))
        self.assertEqual(self.store.closed_window('claude-fable-5-5')[0], 'seven_day_fable')
        restored = UsageStore(self.root / 'usage.json', 600, clock=self.wall)
        self.assertEqual(restored.snapshot()['windows'], self.store.snapshot()['windows'])
        self.assertIsNone(restored.closed_window('claude-sonnet-5-5'))

    def test_weekly_only_plan_still_honors_an_exhausted_week(self):
        self.result = report(weekly=100)
        self.result['rate_limits']['limits'] = self.result['rate_limits']['limits'][1:2]
        self.assertIsNone(self.sync().run_once())
        self.assertEqual(self.store.closed_window('claude-opus-5-5')[0], 'seven_day')

    def test_invalid_weekly_only_report_changes_nothing(self):
        sync = self.sync()
        self.assertIsNone(sync.run_once())
        before = self.store.snapshot()['windows']
        self.result = report(weekly=90, fable='bad')
        del self.result['rate_limits']['limits'][0]
        self.assertEqual(sync.run_once(), 'usage_probe_invalid_report')
        self.assertEqual(self.store.snapshot()['windows'], before)

    def test_a_failed_reading_keeps_the_last_windows_and_retries_sooner(self):
        sync = self.sync()
        self.advance(21)
        sync.run_once()
        self.result = UsageProbeError("usage_probe_timeout")
        self.advance(601)
        self.assertEqual(sync.run_once(), "usage_probe_timeout")
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["sync"]["last_error"], "usage_probe_timeout")
        self.assertEqual(len(snapshot["windows"]), 3)
        self.advance(151)
        self.assertTrue(sync.due())

    def test_only_explicit_organization_throttles_delay_the_probe(self):
        path = self.root / "stderr.private.log"
        self.assertEqual(_cli_exit_code(self.root), "usage_probe_cli_exited")
        for message in (b"organization 429", b"organization error: HTTP 4291", b"HTTP 429",
                        b"organization\nHTTP 429", b"organization: HTTP 503",
                        b"organization: HTTP 429\n" + b"x" * 9000):
            with self.subTest(message=message[:25]):
                path.write_bytes(message)
                self.assertEqual(_cli_exit_code(self.root), "usage_probe_cli_exited")
        for message in (b"organization: HTTP 429", b"organization: status code: 429"):
            path.write_bytes(b"unrelated\n" + message + b" private-value\xff")
            self.assertEqual(_cli_exit_code(self.root), "usage_probe_rate_limited")

    def test_throttled_probe_keeps_the_closed_window_and_the_normal_interval(self):
        self.result = report(weekly=100)
        sync = self.sync()
        self.assertIsNone(sync.run_once())
        self.result = UsageProbeError("usage_probe_rate_limited")
        self.assertEqual(sync.run_once(), "usage_probe_rate_limited")
        self.assertEqual(self.store.closed_window("claude-opus-5-5")[0], "seven_day")
        self.advance(599)
        self.assertFalse(sync.due())
        self.advance(1)
        self.assertTrue(sync.due())

    def test_cli_throttle_waits_a_full_interval_without_refreshing_windows(self):
        sync = self.sync()
        self.assertIsNone(sync.run_once())
        before = self.store.snapshot()
        self.result = UsageProbeError("usage_probe_rate_limited")
        self.advance(601)
        self.assertEqual(sync.run_once(), "usage_probe_rate_limited")
        after = self.store.snapshot()
        self.assertEqual(after["windows"], before["windows"])
        self.assertEqual(after["sync"]["last_success_at_ms"], before["sync"]["last_success_at_ms"])
        self.advance(599)
        self.assertFalse(sync.due())
        self.advance(1)
        self.assertTrue(sync.due())
        self.result = report(weekly=55)
        self.assertIsNone(sync.run_once())
        self.assertIsNone(self.store.snapshot()["sync"]["last_error"])

    def test_throttle_observes_reset_with_a_minimum_delay(self):
        sync = self.sync()
        self.wall.now = 1797161995.0
        self.assertIsNone(sync.run_once())
        self.assertAlmostEqual(self.store.seconds_to_reset(), 5, delta=1)
        self.result = UsageProbeError("usage_probe_rate_limited")
        self.assertEqual(sync.run_once(), "usage_probe_rate_limited")
        self.advance(119)
        self.assertFalse(sync.due())
        self.advance(1)
        self.assertTrue(sync.due())

    def test_throttle_does_not_mask_an_explicit_operator_reading(self):
        sync = self.sync()
        self.result = UsageProbeError("usage_probe_rate_limited")
        self.assertEqual(sync.run_once(), "usage_probe_rate_limited")
        self.assertFalse(sync.due())
        sync.request_file.touch()
        self.assertTrue(sync.due())
        self.result = report()
        self.assertIsNone(sync.run_once())
        self.assertFalse(sync.request_file.exists())

    def test_a_malformed_report_is_an_error_not_a_reading(self):
        sync = self.sync()
        self.result = {"rate_limits": {"limits": []}}
        self.assertEqual(sync.run_once(), "usage_probe_invalid_report")
        self.assertEqual(self.store.snapshot()["windows"], [])

    def test_nothing_is_started_while_the_relay_is_not_ready(self):
        sync = self.sync()
        self.ready = False
        (self.root / "usage-sync.request").touch()
        self.assertEqual(sync.run_once(), "usage_probe_relay_not_ready")
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / "usage-sync.request").exists())

    def test_two_readings_never_run_together(self):
        sync = self.sync()
        entered, release = threading.Event(), threading.Event()

        def slow():
            entered.set()
            release.wait(5)
            return report()
        sync.run_probe = slow
        worker = threading.Thread(target=sync.run_once)
        worker.start()
        entered.wait(5)
        self.assertEqual(sync.run_once(), "usage_probe_busy")
        release.set()
        worker.join(5)


class Performance(unittest.TestCase):
    def row(self, at, status=200, reused=True, first=900, read=900, creation=100, error=None, **extra):
        return {"at": at, "operation": "messages", "status": status, "native_cli_reused": reused,
                "first_event_ms": first, "first_content_ms": first + 4000, "error": error,
                "usage": {"input_tokens": 0, "cache_read_input_tokens": read,
                          "cache_creation_input_tokens": creation, "output_tokens": 50}, **extra}

    def test_figures_of_the_last_hour_when_it_holds_enough_requests(self):
        clock = Clock()
        window = PerformanceWindow(clock=clock)
        for index in range(24):
            window.add(self.row(NOW - 60 - index, reused=index % 4 != 0, first=1000 + index * 100))
        window.add(self.row(NOW - 30, status=400, error="request_already_consumed"))
        window.add(self.row(NOW - 20, status=499))
        window.add(self.row(NOW - 7200))  # outside the hour
        window.add({"at": NOW, "operation": "pool_maintenance", "status": 200})
        window.add(self.row(NOW - 5, replayed=True))
        snapshot = window.snapshot()
        self.assertEqual((snapshot["window_seconds"], snapshot["requests"], snapshot["succeeded"], snapshot["failed"]),
                         (3600, 26, 24, 1))
        self.assertEqual(snapshot["errors"], [{"code": "request_already_consumed", "count": 1}])
        self.assertEqual((snapshot["cache_read_ratio"], snapshot["cold_starts"], snapshot["warm_reuse_ratio"]),
                         (0.9, 6, 0.75))
        self.assertEqual((snapshot["first_event_ms_p50"], snapshot["first_event_ms_p90"]), (2200, 3100))
        self.assertEqual(snapshot["first_text_ms_p50"], 6200)

    def test_a_quiet_hour_widens_to_the_day_and_no_data_is_not_zero(self):
        clock = Clock()
        window = PerformanceWindow(clock=clock)
        empty = window.snapshot()
        self.assertEqual((empty["window_seconds"], empty["requests"], empty["cache_read_ratio"],
                          empty["first_event_ms_p50"], empty["warm_reuse_ratio"]), (86400, 0, None, None, None))
        window.add(self.row(NOW - 7200))
        self.assertEqual((window.snapshot()["window_seconds"], window.snapshot()["requests"]), (86400, 1))

    def test_a_restart_starts_from_the_audit_tail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            path.write_text("garbage-first-line\n" + "".join(
                json.dumps(self.row(NOW - 10 * i)) + "\n" for i in range(1, 6)) + "not json\n"
                + json.dumps(self.row(NOW - 2 * 86400)) + "\n")
            window = PerformanceWindow(clock=Clock())
            window.seed(path)
            self.assertEqual(window.snapshot()["requests"], 5)
            window.seed(Path(directory) / "missing.jsonl")


if __name__ == "__main__":
    unittest.main()
