"""Plan usage reaches the console from the relay's own CLI, and an operator can ask for a reading."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import management_agent as agent
from management import ManagementError, guard_status
import test_management as fixtures

PLAN = {"observed_at_ms": 5, "stale": False, "source": "cli_usage", "windows": [],
        "sync": {"interval_seconds": 600, "last_attempt_at_ms": 5, "in_progress": False}}


def plan(attempt, in_progress=False):
    return {**PLAN, "sync": {**PLAN["sync"], "last_attempt_at_ms": attempt, "in_progress": in_progress}}


class AgentUsage(unittest.TestCase):
    def test_a_reading_is_requested_and_awaited_then_status_is_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory}
            answers = [{"plan_usage": plan(5)}, {"plan_usage": plan(9, True)}, {"plan_usage": plan(9)}]
            with patch.object(agent, "health", side_effect=answers), patch.object(agent.time, "sleep"), \
                    patch.object(agent, "status", return_value={"ok": True, "marker": 1}):
                self.assertEqual(agent.execute(config, "sync_usage"), {"ok": True, "marker": 1})
            self.assertTrue((Path(directory) / "usage-sync.request").exists())  # the worker removes it

    def test_a_worker_without_usage_sync_is_refused_and_nothing_is_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(agent, "health", return_value={"ok": True}):
                with self.assertRaisesRegex(ValueError, "usage_sync_unsupported"):
                    agent.execute({"state_dir": directory}, "sync_usage")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_a_reading_that_never_finishes_is_reported_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = iter(range(0, 1000, 10))
            with patch.object(agent, "health", return_value={"plan_usage": plan(5)}), \
                    patch.object(agent.time, "sleep"), \
                    patch.object(agent.time, "monotonic", side_effect=lambda: next(clock)):
                with self.assertRaisesRegex(ValueError, "usage_sync_pending"):
                    agent.execute({"state_dir": directory}, "sync_usage")

    def test_status_passes_on_only_the_workers_bounded_reports(self):
        inspection = '[{"State": {"Running": true, "StartedAt": "t"}, "HostConfig": {"Memory": 1}}]'
        health = {"ok": True, "active_requests": 2, "plan_usage": PLAN, "performance": {"requests": 3},
                  "pool": {"capacity": 10}, "launch_backoff": {"failures": 0}, "execution_slots": 10,
                  "lost_conversations": 35,
                  "models": ["m"], "unexpected": {"x": 1}, "performance_text": "not a report"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(agent, "run", return_value=inspection), patch.object(agent, "health", return_value=health), \
                patch.object(agent.subprocess, "run") as active, patch.object(agent, "NativeHealth") as native:
            active.return_value.stdout = "active\n"
            native.return_value.state.return_value = {"daemon": {"pid": 7, "started_at_ms": 8}}
            native.return_value.failed_health_checks.return_value = []
            native.return_value.authorization_revoked.return_value = False
            result = agent.status({"home": directory, "binding": 1, "container": "c", "unit": "u",
                                   "state_dir": directory, "auth_latches": []})
        self.assertEqual((result["plan_usage"], result["performance"], result["pool"], result["execution_slots"],
                          result["lost_conversations"]), (PLAN, {"requests": 3}, {"capacity": 10}, 10, 35))
        self.assertNotIn("unexpected", result)
        self.assertNotIn("models", result)
        self.assertEqual((result["http_ready"], result["active_requests"]), (True, 2))


class DirectExit(unittest.TestCase):
    def execute(self, addresses, **config):
        with patch.object(agent, "run", side_effect=addresses):
            return agent.execute({"container": "c", **config}, "verify_exit")

    def test_a_home_line_needs_two_services_to_agree_not_a_pinned_address(self):
        trace = "fl=1\nip=198.51.100.7\nts=1\n"
        self.assertEqual(self.execute(["198.51.100.7\n", trace], guard_mode="direct")["ips"],
                         ["198.51.100.7", "198.51.100.7"])
        with self.assertRaisesRegex(ValueError, "exit_mismatch"):
            self.execute(["198.51.100.8", trace], guard_mode="direct")

    def test_a_pinned_exit_still_requires_its_own_address_from_both(self):
        trace = "ip=198.51.100.7\n"
        self.assertTrue(self.execute(["198.51.100.7", trace], expected_ip="198.51.100.7")["ok"])
        with self.assertRaisesRegex(ValueError, "exit_mismatch"):
            self.execute(["198.51.100.7", trace], expected_ip="203.0.113.1")
        with self.assertRaises(ValueError):
            self.execute(["not an address", trace], expected_ip="203.0.113.1")

    def test_a_direct_guard_is_ready_without_a_guard_file(self):
        status = guard_status({"guard_source": "direct"})
        self.assertEqual((status["ready"], status["latched"], status["revision"]), (True, False, "direct"))
        self.assertEqual(guard_status({"guard_source": "direct", "expected_ip": "198.51.100.7"},
                                      {"observed_ip": "198.51.100.9"})["observed_ip"], "198.51.100.9")


class ManagerUsage(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ManagementTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)

    def test_sync_usage_asks_the_runtime_once_and_changes_no_scheduling(self):
        self.f.r["plan_usage"] = PLAN
        result = self.f.action("sync_usage")
        self.assertEqual(result["runtime"]["plan_usage"], PLAN)
        self.assertEqual([c for c in self.f.calls if c[1] == "sync_usage"], [("runtime", "sync_usage")])
        self.assertFalse([c for c in self.f.calls if c[1] in ("pause", "resume", "start", "stop", "verify_exit")])
        self.assertTrue(self.f.s["schedulable"])

    def test_sync_usage_needs_a_running_relay_and_keeps_a_paused_schedule_paused(self):
        self.f.r["http_ready"] = False
        with self.assertRaises(ManagementError) as raised:
            self.f.action("sync_usage")
        self.assertEqual(raised.exception.code, "usage_sync_requires_running_relay")
        self.assertFalse([c for c in self.f.calls if c[1] == "sync_usage"])
        self.f.r["http_ready"] = True
        self.f.s["schedulable"] = False
        self.assertIs(self.f.action("sync_usage")["sub"]["schedulable"], False)

    def test_a_seat_that_waits_for_a_reading_may_be_asked_for_one(self):
        # It holds after a refusal, so it is not ready, and nothing but this reading ends that.
        self.f.r.update(http_ready=False, provider_refusal={"holding": False})
        with self.assertRaises(ManagementError):
            self.f.action("sync_usage")
        self.f.r["provider_refusal"] = {"holding": True, "awaits_reading": True}
        self.f.action("sync_usage")
        self.assertEqual([c for c in self.f.calls if c[1] == "sync_usage"], [("runtime", "sync_usage")])


if __name__ == "__main__":
    unittest.main()
