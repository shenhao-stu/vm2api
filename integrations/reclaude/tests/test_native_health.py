import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from copy import deepcopy

from native_http import NativeHealth


def daemon_proc(home, pid=42, argv=("/opt/native/reclaude-v2.1.3", "_daemon")):
    """A /proc in which `pid` runs `argv`. A zombie's command line is empty."""
    entry = home / "proc" / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
    return home / "proc"


class NativeHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.rec = self.home / ".rec"
        account = self.rec / "claude/accounts/123/config"
        account.mkdir(parents=True)
        (account / ".credentials.json").write_text("{}")
        (self.rec / "claude/current").write_text("123")
        (self.rec / "logs").mkdir()
        self.log = self.rec / "logs/daemon.log"
        self.log.write_text("")
        self.state = {
            "daemon": {
                "running": True,
                "pid": 42,
                "leak_report": True,
                "started_at_ms": 1793400000000,
                "last_alive_at_ms": int(time.time() * 1000),
            },
            "identities": {
                "claude": {
                    "gateway": {"healthy": True, "last_check_at_ms": int(time.time() * 1000)},
                    "last_error": None,
                    "bindings": {"123": {"device_id": 123}},
                }
            },
        }
        self.write_state()
        self.proc = daemon_proc(self.home)
        self.health = NativeHealth(self.home, 123)

    def test_retired_login_replacement_and_rollback_across_restarts(self):
        from native_bridge_session import _account_ids
        from native_service_control import prepare
        state = self.home / "seat"
        state.mkdir()
        config = self.rec / "claude/accounts/123/config"
        def switch(org, user):
            (config / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"organizationUuid": org, "accountUuid": user}}))
            return _account_ids(config)

        issuer = switch("A", "Alice")
        health = NativeHealth(self.home, 123, account_state=state)
        self.assertFalse(health.dispatch_blocked())
        health.retire_issuer(issuer)
        health.retire_issuer(issuer)
        restarted = NativeHealth(self.home, 123, account_state=state)
        self.assertEqual(restarted.failed_health_checks(), ["native_account_unavailable"])
        self.assertFalse(restarted.authorization_revoked())
        self.assertTrue(restarted.dispatch_blocked())
        with self.assertRaisesRegex(RuntimeError, "native_not_ready"):
            prepare(state, self.home, 123, "127.0.0.1", 0, self.proc)
        switch("B", "Bob")
        with self.assertRaisesRegex(ValueError, "grant_issuer_changed"):
            restarted.retire_issuer(issuer)
        self.assertEqual(restarted.failed_health_checks(), [])
        self.assertFalse(restarted.dispatch_blocked())
        prepare(state, self.home, 123, "127.0.0.1", 0, self.proc)
        (state / "auth-latch.json").touch()
        with self.assertRaisesRegex(RuntimeError, "native_not_ready"):
            prepare(state, self.home, 123, "127.0.0.1", 0, self.proc)
        switch("B", "ALICE")
        self.assertTrue(restarted.dispatch_blocked())
        self.assertFalse(NativeHealth(self.home, 123, account_state=self.home / "other").dispatch_blocked())
        (config / ".claude.json").unlink()
        self.assertTrue(restarted.dispatch_blocked())
        self.assertIn("native_state_unavailable", restarted.failed_health_checks())
        self.state["identities"]["claude"]["last_error"] = {"code": "device_revoked"}
        self.write_state()
        self.assertIn("native_device_revoked", restarted.failed_health_checks())

    def tearDown(self):
        self.temp.cleanup()

    def write_state(self):
        (self.rec / "state.json").write_text(json.dumps(self.state))

    def test_one_health_decision_uses_one_state_snapshot(self):
        revoked = deepcopy(self.state)
        revoked["identities"]["claude"]["last_error"] = "device_revoked"
        with patch.object(self.health, "state", side_effect=[self.state, revoked]) as read:
            self.assertEqual(self.health.failed_health_checks(), [])
        self.assertEqual(read.call_count, 1)

    def test_revocation_in_snapshot_cannot_be_lost_to_a_later_healthy_read(self):
        revoked = deepcopy(self.state)
        revoked["identities"]["claude"]["last_error"] = "device_revoked"
        with patch.object(self.health, "state", side_effect=[revoked, self.state]) as read:
            self.assertIn("native_device_revoked", self.health.failed_health_checks())
        self.assertEqual(read.call_count, 1)

    def test_global_revocation_blocks_even_when_account_is_healthy(self):
        self.log.write_text(
            "2026-10-30 22:41:21.123 reclaude intercept sync: "
            'unexpected status 401: {"error":{"code":"device_revoked"}}\n'
        )
        self.assertTrue(self.health.authorization_revoked())
        self.assertIn(
            "native_control_authorization_revoked", self.health.failed_health_checks()
        )

    def test_restart_does_not_reuse_historic_revocation(self):
        self.log.write_text(
            "2026-10-30 20:15:21.123 reclaude intercept sync: "
            'unexpected status 401: {"error":{"code":"device_revoked"}}\n'
        )
        self.assertFalse(self.health.authorization_revoked())
        self.assertEqual(self.health.failed_health_checks(), [])

    def test_daemon_must_match_current_binding(self):
        self.state["identities"]["claude"]["bindings"] = {"122": {"device_id": 122}}
        self.write_state()
        self.assertIn("native_binding_mismatch", self.health.failed_health_checks())

    def test_native_default_binding_must_match(self):
        (self.rec / "claude/current").write_text("122")
        self.assertIn("native_binding_mismatch", self.health.failed_health_checks())

    def test_current_account_review_is_separate_from_device_revocation(self):
        self.state["identities"]["claude"]["last_error"] = {
            "kind": "account_sync_failed",
            "detail": 'sync current account: unexpected status 403: {"error":{"code":"account_needs_review","status":403}}',
            "at_ms": self.state["daemon"]["started_at_ms"] + 1000,
        }
        self.write_state()
        self.assertIn("native_account_needs_review", self.health.failed_health_checks())
        self.assertFalse(self.health.authorization_revoked())
        (self.rec / "claude/current").write_text("122")
        self.assertNotIn("native_account_needs_review", self.health.failed_health_checks())

    def test_other_errors_and_previous_daemon_reviews_do_not_signal_current_review(self):
        started = self.state["daemon"]["started_at_ms"]
        identity = self.state["identities"]["claude"]
        for status, code, at_ms in ((403, "permission_denied", started),
                                    (429, "account_needs_review", started),
                                    (403, "account_needs_review", started - 1000)):
            identity["last_error"] = {
                "kind": "account_sync_failed",
                "detail": f"sync current account: unexpected status {status}: " + json.dumps({"error": {"code": code}}),
                "at_ms": at_ms,
            }
            self.write_state()
            self.assertNotIn("native_account_needs_review", self.health.failed_health_checks())

    def test_rfc3339_z_microsecond_and_offset_daemon_log_timestamps_parse_accurately(self):
        for ts, event, expected in (
            ("2026-10-30T22:41:21.123Z", "account-review-required", "native_account_needs_review"),
            ("2026-10-30T22:41:21.123456Z", "account-banned", "native_account_unavailable"),
            ("2026-10-30T22:41:21.123456+00:00", "account-review-required", "native_account_needs_review"),
        ):
            self.log.write_text(f"{ts} reclaude event: {event}\n")
            self.assertIn(expected, self.health.failed_health_checks())
            self.assertTrue(self.health.dispatch_blocked())
        self.log.write_text(
            '2026-10-30T22:41:21.123456Z reclaude intercept sync: unexpected status 401: {"error":{"code":"device_revoked"}}\n'
        )
        self.assertTrue(self.health.authorization_revoked())


if __name__ == "__main__":
    unittest.main()
