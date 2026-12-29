"""A one-shot manager cannot start another grace period for a running worker."""
from unittest.mock import patch
import tempfile
import unittest

import management_agent as agent

FAILURES = ["native_unavailable", "native_identity_error"]


class AccountSyncStatus(unittest.TestCase):
    def read(self, ready, error=None, checks=None, **worker):
        if error is None:
            error = {"kind": "account_sync_failed", "at_ms": 1001,
                     "detail": 'Get "https://gateway.example/private": context deadline exceeded'}
        state = {"daemon": {"running": True, "started_at_ms": 1000},
                 "identities": {"claude": {"last_error": error}}}
        live = {"ok": ready, "failed": [] if ready else FAILURES, **worker}
        inspection = '[{"State":{"Running":true,"StartedAt":"t"},"HostConfig":{"Memory":1}}]'
        with tempfile.TemporaryDirectory() as home, patch.object(agent, "run", return_value=inspection), \
                patch.object(agent, "health", return_value=live), patch.object(agent, "NativeHealth") as native, \
                patch.object(agent.subprocess, "run") as active:
            active.return_value.stdout = "active\n"
            native.return_value.state.return_value = state
            native.return_value.failed_health_checks.return_value = checks or FAILURES
            native.return_value.authorization_revoked.return_value = False
            out = agent.status(dict(home=home, state_dir=home, auth_latches=[], binding=1, container="c", unit="u"))
        self.assertNotIn("gateway.example", str(out))
        self.assertEqual(out["failed_checks"], checks or FAILURES)
        return out.get("account_sync")

    def test_only_worker_can_confirm_grace(self):
        self.assertEqual(self.read(True), "retrying")
        self.assertEqual(self.read(False), "unanswered")
        self.assertNotEqual(self.read(True, failed=FAILURES), "retrying")

        self.assertIsNone(self.read(False, failed=["native_device_revoked"]))
        self.assertIsNone(self.read(True, checks=["native_unavailable"]))

    def test_never_downgrade_a_refusal_or_another_failure(self):
        for detail in ('sync current account: unexpected status 403: {}', 'device_revoked', 'invalid_sk'):
            self.assertIsNone(self.read(True, {"kind": "account_sync_failed", "detail": detail, "at_ms": 1002}))
        for cause in ("native_binding_mismatch", "native_account_needs_review", "native_device_revoked"):
            self.assertIsNone(self.read(True, checks=FAILURES + [cause]))
        self.assertIsNone(self.read(True, {"kind": "account_sync_failed", "at_ms": 500,
                                           "detail": 'Get "https://gateway.example/private": EOF'}))
