import copy
import json
import time
import unittest
from unittest.mock import patch

import management
import test_management as fixtures
from management_sub import available_for_swap
from verified_swap import pair_time, usable_report


class Replacement(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ManagementTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.m = self.f.manager
        self.clock = int(time.time())
        clock = patch("time.time", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.links = self.m.root / "links"
        self.rule = dict(binding=1, sub_account=42, links=str(self.links), subscription="max", tier="ultra")
        self.m.recovery.policy.write_text(json.dumps(self.rule))
        self.f.s.update(id=42, swap_eligible=True, status="active")
        self.r = self.f.r
        self.r.update(account=dict(org="a" * 16, subscription="max", tier="ultra"),
                      daemon_pid=42, daemon_started_at_ms=1000, management_paused=False, active_requests=0,
                      daemon_observation=dict(version="v1", alive_ms=self.clock*1000,
                                              gateway_ms=self.clock*1000, upgrade_required=False),
                      launch_backoff=dict(failures=0, retry_in_seconds=0, probing=False),
                      pool=dict(busy=0, pending_tools_sessions=0))
        self.f.config["guard_source"] = "direct"

        def call(argv, action):
            if action == "resume_verified":
                self.f.s["schedulable"] = True
            return self.f.call(argv, action)
        self.m.call = call

    def refuse(self):
        self.r.update(http_ready=False, http_active=False, failed_checks=["native_account_unavailable"])
        self.m.refresh()
        self.assertFalse(self.f.s["schedulable"])

    def observe(self):
        self.clock += 21
        self.link()
        return self.m.refresh()

    def link(self, **overrides):
        row = dict(at=self.clock, a=200, b=200, a_ms=700, b_ms=500, idle=True,
                   armed=True, verified=True, secondary=False)
        row.update(overrides)
        self.links.write_text(json.dumps({"seats": {"42": row}}))

    def launch(self):
        self.refuse()
        self.r.update(failed_checks=[])
        self.r["account"]["org"] = "b" * 16
        self.observe()
        self.assertTrue(self.r["http_active"])
        self.assertFalse(self.f.s["schedulable"])
        self.observe()
        start = self.clock * 1000 + 1
        self.plan = dict(stale=False, sync=dict(last_attempt_at_ms=start, last_success_at_ms=start+1,
                                                in_progress=False, last_error=None), windows=[
            dict(key=k, source="cli_usage", used_percent=12, resets_at_ms=start+1000000, observed_at_ms=start)
            for k in ("seven_day", "seven_day_fable")])
        self.r["plan_usage"] = self.plan

    def test_stopped_worker_then_two_fresh_pairs_weekly_only(self):
        self.launch()
        self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertTrue(self.observe()["sub"]["schedulable"])
        self.observe()
        self.assertEqual([a for _, a in self.f.calls if a != "status"],
                         ["pause", "verify_exit", "start", "verify_exit", "resume_verified"])
        self.assertFalse(self.m.recovery.pending.exists())

    def test_preexisting_and_manual_pause_never_armed(self):
        self.f.s["schedulable"] = False
        self.refuse()
        self.assertFalse(self.m.recovery.pending.exists())
        self.f.s["schedulable"] = True
        self.refuse()
        self.f.action("pause_schedule")
        self.r.update(failed_checks=[])
        self.r["account"]["org"] = "b" * 16
        self.observe()
        self.assertNotIn(("runtime", "start"), self.f.calls)

    def test_same_identity_and_missing_daemon_or_tier_cannot_start(self):
        self.refuse()
        self.r.update(failed_checks=[])
        self.observe()
        self.r["account"].update(org="b"*16, tier="other")
        self.observe()
        self.r["account"]["tier"] = "ultra"
        self.r["daemon_observation"]["alive_ms"] = 1
        self.observe()
        self.assertNotIn(("runtime", "start"), self.f.calls)

    def test_a_worker_whose_state_is_not_known_is_neither_started_nor_used(self):
        self.refuse()
        self.r.update(failed_checks=[], http_active=None)
        self.r["account"]["org"] = "b" * 16
        for ready in (False, True):
            self.r["http_ready"] = ready
            for _ in range(4):
                self.observe()
        self.assertEqual([a for _, a in self.f.calls if a != "status"], ["pause"])
        self.assertTrue(self.m.recovery.pending.exists())

    def test_restart_forgets_first_sample_but_keeps_pause(self):
        self.launch()
        self.observe()
        self.m = management.Manager(self.f.config, self.m.call)
        self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertTrue(self.observe()["sub"]["schedulable"])

    def test_pair_cannot_be_reused_and_bad_links_reset_streak(self):
        self.launch()
        self.observe()
        self.m.refresh()
        self.assertFalse(self.f.s["schedulable"])
        for bad in (dict(a=0), dict(b=503), dict(armed=False), dict(verified=False), dict(idle=False),
                    dict(at=self.clock-18), dict(b_ms=2800), dict(secondary=True)):
            self.link(**bad)
            self.assertIsNone(pair_time(self.links, 42, self.clock*1000))
        self.m.refresh()
        self.assertFalse(self.observe()["sub"]["schedulable"])

    def test_quota_report_must_be_new_complete_and_unexhausted(self):
        self.launch()
        after = self.clock * 1000
        for change in (dict(stale=True), dict(sync=dict(self.plan["sync"], last_error="429")),
                       dict(sync=dict(self.plan["sync"], last_attempt_at_ms=after)), dict(windows=[])):
            self.assertFalse(usable_report(dict(self.plan, **change), after, after+1000))
        for change in (dict(source="turn"), dict(used_percent=100), dict(used_percent=float("nan")),
                       dict(resets_at_ms=after), dict(observed_at_ms=after-20)):
            plan = copy.deepcopy(self.plan)
            plan["windows"][1].update(change)
            self.assertFalse(usable_report(plan, after, after+1000))

    def test_recheck_catches_changed_account_after_exit(self):
        self.launch()
        self.observe()
        original = self.m.call

        def mutate(argv, action):
            if action == "verify_exit":
                self.r["account"]["org"] = "c"*16
            return original(argv, action)
        self.m.call = mutate
        self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertNotIn(("sub", "resume_verified"), self.f.calls)

    def test_seat_reset_and_legacy_resume_cannot_skip_pair(self):
        self.f.config["auto_resume_after_swap"] = True
        self.launch()
        self.m.seat_pause.write_text("{}")
        with patch("management.seat_quota", return_value=dict(remaining=1, source="official")):
            self.assertFalse(self.observe()["sub"]["schedulable"])
            self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertNotIn(("sub", "resume"), self.f.calls)

    def test_failure_blocks_and_preserves_ticket(self):
        self.launch()
        self.observe()
        self.f.fail = ("runtime", "verify_exit")
        self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertTrue(self.m.recovery.pending.exists())

    def test_pending_tools_and_backoff_block(self):
        self.launch()
        self.r["pool"]["pending_tools_sessions"] = 1
        self.observe()
        self.observe()
        self.r["pool"]["pending_tools_sessions"] = 0
        self.r["launch_backoff"]["failures"] = 1
        self.observe()
        self.assertFalse(self.f.s["schedulable"])

    def test_broker_blocks_live_and_malformed_cooldowns(self):
        cfg = dict(models=["m"], concurrency=10, group_ids=[9], base_url="example")
        row = dict(status="active", schedulable=False, concurrency=10, current_concurrency=0,
                   group_ids=[9], credentials=dict(base_url="example", model_mapping={"m": "m"}),
                   overload_until=None, rate_limit_reset_at=None, temp_unschedulable_until=None,
                   expires_at=None, extra={})
        self.assertTrue(available_for_swap(row, cfg))
        future = "2099-01-01T00:00:00Z"
        for change in (dict(rate_limit_reset_at=future), dict(temp_unschedulable_until="invalid"),
                       dict(overload_until=future), dict(current_concurrency=1), dict(extra=None),
                       dict(extra={"model_rate_limits": {"m": {"rate_limit_reset_at": future}}})):
            self.assertFalse(available_for_swap(dict(row, **change), cfg))

    def test_policy_off_during_validation_does_not_consume_pause(self):
        self.launch()
        self.observe()
        self.m.recovery.policy.unlink()
        self.assertFalse(self.observe()["sub"]["schedulable"])
        self.assertTrue(self.m.recovery.pending.exists())

    def test_upgrade_errors_and_revocation_are_not_recoverable(self):
        self.refuse()
        self.r.update(failed_checks=[])
        self.r["account"]["org"] = "b" * 16
        self.r["daemon_observation"]["upgrade_required"] = True
        self.observe()
        self.observe()
        self.assertEqual((self.m.root / "audit.jsonl").read_text().count("upgrade_required"), 1)
        self.r["daemon_observation"]["upgrade_required"] = False
        self.r["revoked"] = True
        self.observe()
        self.r["revoked"] = False
        self.observe()
        self.assertNotIn(("runtime", "start"), self.f.calls)

    def test_second_change_invalidates_the_first_report(self):
        self.launch()
        self.observe()
        self.r["account"]["org"] = "c" * 16
        self.observe()
        self.observe()
        self.assertNotIn(("sub", "resume_verified"), self.f.calls)

    def test_only_current_official_quota_can_release_a_compound_hold(self):
        self.launch()
        self.f.config["official_quota"] = {"path": "missing"}
        self.m.seat_pause.write_text("{}")
        with patch("management.seat_quota", return_value=dict(remaining=1, source="official")):
            self.assertFalse(self.observe()["sub"]["schedulable"])
            with patch("management.official_quota", return_value={"stale": False}):
                self.assertFalse(self.observe()["sub"]["schedulable"])
                self.assertTrue(self.observe()["sub"]["schedulable"])
        self.assertFalse(self.m.seat_pause.exists())

    def test_failed_read_must_not_reuse_a_good_sample(self):
        self.launch()
        self.observe()
        self.f.fail = ("runtime", "status")
        with self.assertRaises(management.ManagementError):
            self.observe()
        self.f.fail = None
        self.assertFalse(self.observe()["sub"]["schedulable"])
