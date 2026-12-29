from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import management_agent as agent


class UnitState(unittest.TestCase):
    """Only a state systemd names counts as stopped. A broken D-Bus answers with a non-zero exit too."""

    def read(self, stdout="", code=0, error=None):
        with patch.object(agent.subprocess, "run", side_effect=error,
                          return_value=SimpleNamespace(stdout=stdout, returncode=code)) as run:
            answer = agent.unit_active("fixture.service")
        self.assertNotIn("--quiet", run.call_args.args[0])
        self.assertTrue(run.call_args.kwargs["timeout"])
        return answer

    def test_what_systemd_names(self):
        self.assertIs(self.read("active\n"), True)
        self.assertIs(self.read("reloading\n"), True)
        self.assertIs(self.read("inactive\n", 3), False)
        self.assertIs(self.read("failed\n", 3), False)

    def test_everything_else_is_not_known(self):
        for state in ("activating\n", "deactivating\n", "maintenance\n", "unknown\n", ""):
            for code in (0, 1, 3, 4):
                self.assertIsNone(self.read(state, code), (state, code))
        self.assertIsNone(self.read(error=subprocess.TimeoutExpired("systemctl", 15)))
        self.assertIsNone(self.read(error=FileNotFoundError()))

    def status(self, active, worker):
        inspection = '[{"State": {"Running": true, "StartedAt": "t"}, "HostConfig": {"Memory": 1}}]'
        with tempfile.TemporaryDirectory() as home, patch.object(agent, "run", return_value=inspection), \
                patch.object(agent, "health", return_value=worker) as health, \
                patch.object(agent, "unit_active", return_value=active), \
                patch.object(agent, "NativeHealth") as native:
            native.return_value.state.return_value = {"daemon": {}}
            native.return_value.failed_health_checks.return_value = []
            native.return_value.authorization_revoked.return_value = False
            out = agent.status(dict(home=home, state_dir=home, auth_latches=[], binding=1, container="c", unit="u"))
        return out, health.called

    def test_status_passes_the_unknown_on_and_still_asks_the_worker(self):
        out, asked = self.status(None, {"ok": True, "active_requests": 2, "pool": {}, "launch_backoff": {}})
        self.assertIsNone(out["http_active"])
        self.assertEqual((out["http_ready"], out["active_requests"], asked), (True, 2, True))
        out, asked = self.status(False, {"ok": True})
        self.assertEqual((out["http_active"], out["http_ready"], asked), (False, False, False))

    def test_status_tells_that_the_worker_holds_after_a_refusal(self):
        holding = {"holding": True, "seconds_left": 0, "streak": 1, "holds": 1, "awaits_reading": True}
        out, _ = self.status(True, {"ok": False, "failed": ["native_provider_refusal_hold"], "provider_refusal": holding})
        self.assertEqual((out["http_ready"], out["provider_refusal"]), (False, holding))


class PendingToolDrainTests(unittest.TestCase):
    def stop(self, state, *answers):
        state = {"container_started_at": "same", "daemon_pid": 1, "daemon_started_at_ms": 1, **state}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(agent, "status", return_value=state), \
                patch.object(agent, "health", side_effect=answers) as health, \
                patch.object(agent.time, "sleep"), patch.object(agent, "run") as run:
            agent.execute({"state_dir": directory, "unit": "fixture.service"}, "stop")
            run.assert_called_once_with(["sudo", "-n", "systemctl", "stop", "fixture.service"], 20)
            return health.call_count

    def test_a_worker_that_answers_is_drained_although_its_unit_state_is_not_known(self):
        running = {"active_requests": 1, "pool": {"pending_tools_sessions": 0}}
        self.assertEqual(self.stop({"http_active": None, "pool": {}}, running, {**running, "active_requests": 0}), 2)
        with self.assertRaisesRegex(ValueError, "pending_tool_sessions"):
            self.stop({"http_active": None, "pool": {}}, {"active_requests": 0, "pool": {"pending_tools_sessions": 1}})

    def test_a_unit_that_keeps_starting_can_still_be_stopped(self):
        self.assertEqual(self.stop({"http_active": None}), 0)

    def test_stop_does_not_kill_pending_tool_session(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory, "unit": "fixture.service"}
            state = {"http_active": True, "container_started_at": "same",
                     "daemon_pid": 1, "daemon_started_at_ms": 1}
            with patch.object(agent, "status", return_value=state), \
                    patch.object(agent, "health", return_value={
                        "active_requests": 0, "pool": {"pending_tools_sessions": 1}}), \
                    patch.object(agent, "run") as run:
                with self.assertRaisesRegex(ValueError, "pending_tool_sessions"):
                    agent.execute(config, "stop")
                run.assert_not_called()
                self.assertFalse((Path(directory) / "management-paused").exists())

    def test_stop_fails_closed_without_pending_session_visibility(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory, "unit": "fixture.service"}
            with patch.object(agent, "status", return_value={"http_active": True,
                    "container_started_at": "same", "daemon_pid": 1,
                    "daemon_started_at_ms": 1}), \
                    patch.object(agent, "health", return_value={"active_requests": 0}), \
                    patch.object(agent, "run") as run:
                with self.assertRaisesRegex(ValueError, "pending_tool_sessions_unknown"):
                    agent.execute(config, "stop")
                run.assert_not_called()

    def test_stop_after_final_accounting_and_no_pending_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory, "unit": "fixture.service"}
            state = {"http_active": True, "container_started_at": "same",
                     "daemon_pid": 1, "daemon_started_at_ms": 1}
            with patch.object(agent, "status", return_value=state), \
                    patch.object(agent, "health", side_effect=[
                        {"active_requests": 1, "pool": {"pending_tools_sessions": 0}},
                        {"active_requests": 0, "pool": {"pending_tools_sessions": 0}}]), \
                    patch.object(agent.time, "sleep"), patch.object(agent, "run") as run:
                agent.execute(config, "stop")
                run.assert_called_once_with(["sudo", "-n", "systemctl", "stop", "fixture.service"], 20)
