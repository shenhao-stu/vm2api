"""A seat that cannot serve is taken out of scheduling, and comes back only on evidence.

2026-12-29: with its HTTP worker stopped, its daemon dead, its version refused (426) or nine
launches refused in a row, a seat stayed schedulable however often it was read. Only a
provider refusal or a used-up quota paused one.
"""
import copy
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import management
import management_server
import test_management as fixtures
from management import FAULT_READS, Manager

FAULTS = {
    "http_stopped": dict(http_active=False, http_ready=False),
    "daemon_stale": dict(failed_checks=["native_daemon_stale"], http_ready=False),
    "upgrade_required": dict(failed_checks=["native_identity_error"], http_ready=False),
    "launch_failures": dict(launch_backoff=dict(failures=3, retry_in_seconds=60, probing=False)),
}


class Seat(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ManagementTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.config["guard_source"] = "direct"
        self.wall, self.monotonic = 1793480000.0, 5000.0
        for name in ("time", "monotonic"):
            clock = patch("time." + name, side_effect=lambda name=name: self.wall if name == "time" else self.monotonic)
            clock.start()
            self.addCleanup(clock.stop)
        self.m = self.f.manager
        self.opt_in()
        self.healthy()

    def opt_in(self):
        self.m.recovery.policy.write_text(json.dumps(dict(binding=1, sub_account=42)))

    def healthy(self):
        stamp = int(self.wall * 1000)
        self.f.r.update(http_active=True, http_ready=True, failed_checks=[], container_running=True,
                        launch_backoff=dict(failures=0, retry_in_seconds=0, probing=False),
                        plan_usage=dict(sync=dict(last_attempt_at_ms=stamp - 600_000, last_error=None,
                                                  last_success_at_ms=stamp - 592_000)),
                        daemon_observation=dict(version="v2.1.3", alive_ms=stamp, gateway_ms=stamp,
                                                upgrade_required=False))

    def break_(self, name):
        self.f.r.update(copy.deepcopy(FAULTS[name]))
        if name == "daemon_stale":
            self.f.r["daemon_observation"].update(alive_ms=int(self.wall * 1000) - 300_000,
                                                  gateway_ms=int(self.wall * 1000) - 300_000)
        if name == "upgrade_required":
            self.f.r["daemon_observation"]["upgrade_required"] = True

    def beat(self):
        self.f.r["daemon_observation"].update(alive_ms=int(self.wall * 1000), gateway_ms=int(self.wall * 1000))

    def usage_read(self):
        self.f.r["plan_usage"]["sync"].update(last_attempt_at_ms=int(self.wall * 1000) - 8000, last_error=None,
                                              last_success_at_ms=int(self.wall * 1000))

    def read(self, times=1, every=30):
        for _ in range(times):
            self.wall += every
            self.monotonic += every
            state = self.m.refresh()
        return state

    def paused(self, name):
        self.break_(name)
        self.read(FAULT_READS)
        self.assertFalse(self.f.s["schedulable"])
        self.assertTrue(self.m.fault_pause.exists())
        self.f.calls.clear()

    def events(self, name):
        return [row for row in management.read_tail(self.m.root / "audit.jsonl") if row["event"] == name]

    def asked(self, action):
        return ("sub", action) in self.f.calls


class Pausing(Seat):
    def test_each_fault_pauses_only_when_it_is_read_four_times_in_a_row(self):
        for name in FAULTS:
            with self.subTest(name):
                self.break_(name)
                self.assertTrue(self.read(FAULT_READS - 1)["sub"]["schedulable"])
                state = self.read()
                self.assertFalse(state["sub"]["schedulable"])
                self.assertEqual(state["seat_fault_pause"]["faults"], [name])
                saved = json.loads(self.m.fault_pause.read_text())
                self.assertEqual((saved["faults"], saved["sub_account"]), ([name], 42))
                self.assertEqual(self.events("seat_fault_paused")[-1]["faults"], [name])
                self.assertEqual(self.f.calls.count(("sub", "pause")), 1)
                self.assertNotIn(("runtime", "stop"), self.f.calls)
            self.doCleanups()
            self.setUp()

    def test_two_failed_launches_are_left_to_the_worker(self):
        self.f.r["launch_backoff"] = dict(failures=2, retry_in_seconds=60, probing=False)
        self.assertTrue(self.read(20)["sub"]["schedulable"])

    def test_one_good_reading_starts_the_count_again(self):
        for _ in range(3):
            self.break_("http_stopped")
            self.read(FAULT_READS - 1)
            self.healthy()
            self.read()
        self.assertTrue(self.f.s["schedulable"])

    def test_readings_close_together_are_one(self):
        # The console and an action read in between the half-minute readings.
        self.break_("http_stopped")
        self.assertTrue(self.read(12, every=5)["sub"]["schedulable"])

    def test_a_pause_that_is_not_confirmed_is_not_recorded(self):
        self.break_("http_stopped")
        self.read(FAULT_READS - 1)
        self.f.fail = ("sub", "pause")
        with self.assertRaises(management.ManagementError):
            self.read()
        self.assertFalse(self.m.fault_pause.exists())
        self.f.fail = None
        self.m.call = lambda argv, action: (dict(self.f.s, schedulable=True) if action == "pause"
                                            else self.f.call(argv, action))
        with self.assertRaises(management.ManagementError):
            self.read()
        self.assertFalse(self.m.fault_pause.exists())
        self.m.call = self.f.call
        self.assertFalse(self.read()["sub"]["schedulable"])


class Unknown(Seat):
    """What cannot be read is neither a fault nor health. It is reported."""

    def test_a_seat_that_cannot_be_read_is_reported_and_stays_as_it_is(self):
        self.read()
        self.f.fail = ("runtime", "status")
        self.f.call = lambda *_: (_ for _ in ()).throw(management.ManagementError("management_command_failed", 503))
        self.m.call = self.f.call
        failures = 0
        for _ in range(40):
            self.monotonic += 15
            failures, _ = management_server.read_relay(self.m, failures)
        self.assertTrue(self.f.s["schedulable"])
        self.assertEqual(len(self.events("seat_state_unknown")), 1)

    def test_a_worker_that_does_not_answer_or_a_state_that_cannot_be_read(self):
        silent = dict(http_ready=False, launch_backoff=None, plan_usage=None)
        for name, change in {"worker": silent, "state": dict(failed_checks=["native_state_unavailable"], http_ready=False),
                             "checks": dict(failed_checks=None, http_ready=False),
                             "unit": dict(http_active=None),
                             "unit starting": dict(http_active=None, http_ready=False)}.items():
            with self.subTest(name):
                self.f.r.update(change)
                self.assertTrue(self.read(20)["sub"]["schedulable"])
                self.assertEqual(len(self.events("seat_state_unknown")), 1)
                self.healthy()
                self.read()
                self.f.r.update(change)
                self.read(FAULT_READS)
                self.assertEqual(len(self.events("seat_state_unknown")), 2)
            self.doCleanups()
            self.setUp()

    def test_faults_before_and_after_a_long_gap_are_not_one_run(self):
        self.break_("http_stopped")
        self.read(FAULT_READS - 1)
        self.wall += 1800
        self.monotonic += 1800
        self.assertTrue(self.read()["sub"]["schedulable"])
        self.assertFalse(self.read(FAULT_READS - 1)["sub"]["schedulable"])

    def test_not_knowing_does_not_bring_a_seat_back(self):
        self.paused("daemon_stale")
        self.healthy()
        self.f.r.update(http_ready=False, launch_backoff=None)
        for _ in range(20):
            self.beat()
            self.read()
        self.assertFalse(self.asked("resume"))

    def test_a_reading_without_the_checks_is_not_the_one_that_resumes(self):
        self.paused("launch_failures")
        self.healthy()
        self.f.r["plan_usage"]["sync"] = json.loads(self.m.fault_pause.read_text())["usage"]
        self.read(FAULT_READS + 1)
        self.usage_read()
        self.f.r["failed_checks"] = None
        self.read(3)
        self.assertFalse(self.asked("resume"))
        self.f.r["failed_checks"] = []
        self.assertTrue(self.read()["sub"]["schedulable"])


class Resuming(Seat):
    def recover(self, times=20):
        for _ in range(times):
            self.beat()
            self.read()

    def test_a_new_heartbeat_brings_back_a_seat_paused_for_a_dead_daemon(self):
        self.paused("daemon_stale")
        self.read(200)  # an hour and more: time brings nothing back
        self.assertFalse(self.asked("resume"))
        self.healthy()
        self.recover(FAULT_READS - 1)
        self.assertFalse(self.asked("resume"))
        self.recover(1)
        self.assertTrue(self.f.s["schedulable"])
        self.assertFalse(self.m.fault_pause.exists())
        self.assertEqual(self.f.calls[-2:], [("runtime", "verify_exit"), ("sub", "resume")])
        self.assertEqual(self.events("seat_fault_resumed")[-1]["faults"], ["daemon_stale"])

    def test_the_stamps_themselves_must_have_moved(self):
        for name in ("daemon_stale", "upgrade_required"):
            with self.subTest(name):
                self.paused(name)
                before = dict(self.f.r["daemon_observation"])
                self.healthy()
                self.f.r["daemon_observation"].update(alive_ms=before["alive_ms"], gateway_ms=before["gateway_ms"])
                self.read(20)
                self.assertFalse(self.asked("resume"))
                self.recover()
                self.assertTrue(self.f.s["schedulable"])
            self.doCleanups()
            self.setUp()

    def test_refused_launches_need_a_reading_the_seats_own_cli_took_afterwards(self):
        self.paused("launch_failures")
        self.healthy()  # a restarted worker counts from zero again: no evidence
        self.f.r["plan_usage"]["sync"] = json.loads(self.m.fault_pause.read_text())["usage"]
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.usage_read()
        self.f.r["plan_usage"]["sync"]["last_error"] = "usage_probe_timeout"
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.usage_read()
        self.f.r["launch_backoff"]["failures"] = 1
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.f.r["launch_backoff"]["failures"] = 0
        self.recover(1)
        self.assertTrue(self.f.s["schedulable"])

    def test_a_stopped_worker_was_started_by_someone_and_is_left_to_them(self):
        self.paused("http_stopped")
        self.healthy()
        self.usage_read()
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.assertTrue(self.f.action("resume_schedule")["sub"]["schedulable"])
        self.assertFalse(self.m.fault_pause.exists())

    def test_every_fault_behind_a_pause_needs_its_own_evidence(self):
        self.f.r.update(failed_checks=["native_daemon_stale"], http_ready=False,
                        launch_backoff=dict(failures=5, retry_in_seconds=60, probing=False))
        self.read(FAULT_READS)
        self.assertEqual(json.loads(self.m.fault_pause.read_text())["faults"], ["daemon_stale", "launch_failures"])
        self.healthy()
        self.f.r["plan_usage"]["sync"] = json.loads(self.m.fault_pause.read_text())["usage"]
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.usage_read()
        self.recover(1)
        self.assertTrue(self.f.s["schedulable"])

    def test_a_restarted_manager_keeps_the_pause_and_counts_anew(self):
        self.paused("daemon_stale")
        self.m = Manager(self.f.config, self.f.call)
        self.read(20)
        self.assertFalse(self.asked("resume"))
        self.healthy()
        self.m = Manager(self.f.config, self.f.call)
        self.recover(FAULT_READS - 1)
        self.assertFalse(self.asked("resume"))
        self.recover(1)
        self.assertTrue(self.f.s["schedulable"])

    def test_an_exit_that_does_not_check_out_is_not_asked_every_half_minute(self):
        self.paused("daemon_stale")
        self.healthy()
        self.f.fail = ("runtime", "verify_exit")
        self.recover(FAULT_READS + 8)
        self.assertFalse(self.asked("resume"))
        self.assertEqual(self.f.calls.count(("runtime", "verify_exit")), 1)
        self.f.fail = None
        self.recover(10)
        self.assertTrue(self.f.s["schedulable"])

    def test_other_holds_still_hold(self):
        self.paused("daemon_stale")
        self.healthy()
        for change in (dict(management_paused=True), dict(failed_checks=["native_identity_error"]),
                       dict(http_ready=False)):
            self.f.r.update(change)
            self.recover()
            self.assertFalse(self.asked("resume"), change)
            self.healthy()
            self.f.r["management_paused"] = False
        with patch("management.seat_quota", return_value=dict(remaining=0, source="official")):
            self.recover()
        self.assertFalse(self.asked("resume"))

    def test_an_unreadable_record_brings_nothing_back_and_breaks_nothing(self):
        marks = dict(at=1, alive_ms=1, gateway_ms=1, usage={})
        for content in ("", "[]", '{"faults": []}', json.dumps(dict(marks, faults=[])),
                        json.dumps(dict(marks, faults=["unheard_of"]))):
            self.paused("daemon_stale")
            self.m.fault_pause.write_text(content)
            self.healthy()
            self.recover()
            self.assertFalse(self.asked("resume"), content)
            self.assertTrue(self.f.action("resume_schedule")["sub"]["schedulable"])
            self.read()


class NotOurs(Seat):
    """Only the manager's own pause is undone, and what a person did stands."""

    def recover(self):
        self.healthy()
        self.usage_read()
        for _ in range(20):
            self.beat()
            self.read()

    def test_a_seat_that_was_not_scheduled_is_never_recorded_and_never_started(self):
        # A seat kept for its owner, or one an operator paused.
        self.f.s["schedulable"] = False
        for name in FAULTS:
            self.break_(name)
            self.read(FAULT_READS + 2)
            self.assertFalse(self.m.fault_pause.exists(), name)
            self.recover()
        self.assertFalse(self.asked("resume") or self.asked("pause"))

    def test_a_seat_without_the_opt_in_stays_paused(self):
        self.m.recovery.policy.unlink()
        self.paused("daemon_stale")
        self.recover()
        self.assertFalse(self.asked("resume"))
        self.opt_in()
        self.recover()
        self.assertTrue(self.f.s["schedulable"])

    def test_an_operators_pause_or_stop_during_ours_stays(self):
        for action in ("pause_schedule", "stop"):
            with self.subTest(action):
                self.paused("daemon_stale")
                self.f.action(action)
                self.assertFalse(self.m.fault_pause.exists())
                self.recover()
                self.assertFalse(self.asked("resume"))
                self.assertEqual(self.events("seat_fault_pause_superseded")[-1]["reason"], action)
            self.doCleanups()
            self.setUp()

    def test_someone_who_resumed_and_paused_it_again_has_the_last_word(self):
        self.paused("daemon_stale")
        self.f.s["schedulable"] = True
        self.assertIsNone(self.read()["seat_fault_pause"])
        self.assertFalse(self.m.fault_pause.exists())
        self.f.s["schedulable"] = False
        self.recover()
        self.assertFalse(self.asked("resume"))

    def test_an_account_the_provider_refuses_during_ours_is_not_brought_back(self):
        for change in (dict(failed_checks=["native_account_unavailable"]),
                       dict(failed_checks=["native_account_needs_review"]),
                       dict(revoked=True), dict(auth_latched=True)):
            with self.subTest(change):
                self.paused("daemon_stale")
                self.healthy()
                self.f.r.update(change, http_ready=False)
                self.read()
                self.assertFalse(self.m.fault_pause.exists())
                self.assertFalse(self.m.recovery.pending.exists())
                self.f.r.update(revoked=False, auth_latched=False)
                self.recover()
                self.assertFalse(self.asked("resume"))
                self.assertEqual(self.events("seat_fault_pause_superseded")[-1]["reason"], "account_refused")
            self.doCleanups()
            self.setUp()


if __name__ == "__main__":
    unittest.main()
