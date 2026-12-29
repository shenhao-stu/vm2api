"""A sync the provider did not answer is waited for; an answer of any kind is not."""

import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import native_http
from native_health import NativeHealth, UNANSWERED_SYNC_GRACE_SECONDS, unanswered_sync

URL = '"https://gateway.example/client/account"'
UNANSWERED = [
    f'Get {URL}: context deadline exceeded (Client.Timeout exceeded while awaiting headers)',
    f'Get {URL}: dial tcp: lookup gateway.example on 192.0.2.1:53: read udp 192.0.2.2:1->192.0.2.1:53: i/o timeout',
    f'Get {URL}: EOF',
    f'Get {URL}: net/http: TLS handshake timeout',
    f'Get {URL}: read tcp 192.0.2.2:1->192.0.2.3:443: read: connection reset by peer',
    f'sync current account: Get {URL}: unexpected EOF',
]
ANSWERED = [
    'sync current account: unexpected status 500: {"error":{"code":"internal"}}',
    'sync current account: unexpected status 502: <html>bad gateway</html>',
    'sync current account: unexpected status 403: {"error":{"code":"account_needs_review"}}',
    'sync current account: unexpected status 401: {"error":{"code":"device_revoked"}}',
    f'sync current account: unexpected status 400: {{"error":{{"message":"Get {URL}: EOF"}}}}',
    'sync current account: decode response: invalid character',
    'Get: EOF',
    '',
]


def failed_sync(detail, at_ms=1793400060000):
    return {"kind": "account_sync_failed", "at_ms": at_ms, "detail": detail}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class UnansweredSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        rec = self.home / ".rec"
        account = rec / "claude/accounts/123/config"
        account.mkdir(parents=True)
        (account / ".credentials.json").write_text("{}")
        (rec / "claude/current").write_text("123")
        (rec / "logs").mkdir()
        (rec / "logs/daemon.log").write_text("")
        self.clock = Clock()
        self.beat = int(time.time() * 1000)
        self.health = NativeHealth(self.home, 123, 180, self.clock)

    def daemon(self, error, healthy=None, running=True):
        self.beat += 60000  # every sync, answered or not, comes with a heartbeat
        (self.home / ".rec/state.json").write_text(json.dumps({
            "daemon": {"running": running, "pid": 42, "leak_report": True, "started_at_ms": 1793400000000,
                       "last_alive_at_ms": self.beat},
            "identities": {"claude": {"gateway": {"healthy": error is None if healthy is None else healthy,
                                                  "last_check_at_ms": self.beat},
                                      "last_error": error, "bindings": {"123": {"device_id": 123}}}}}))

    def checks(self, health=None):
        return (health or self.health).failed_health_checks()

    def test_only_a_request_the_provider_never_answered_is_unanswered(self):
        for detail in UNANSWERED:
            with self.subTest(detail=detail):
                self.assertTrue(unanswered_sync(failed_sync(detail)))
        for detail in ANSWERED:
            with self.subTest(detail=detail):
                self.assertFalse(unanswered_sync(failed_sync(detail)))
        for error in [None, UNANSWERED[0], {"kind": "other", "detail": UNANSWERED[0]},
                      {"kind": "account_sync_failed"}, {"kind": "account_sync_failed", "detail": 7}]:
            with self.subTest(error=error):
                self.assertFalse(unanswered_sync(error))

    def test_the_seat_stays_ready_until_syncs_have_gone_unanswered_for_the_whole_grace(self):
        self.daemon(failed_sync(UNANSWERED[0]))
        self.assertEqual(self.checks(), [])
        self.clock.now += 60
        self.daemon(failed_sync(UNANSWERED[2], 1793400120000))
        self.assertEqual(self.checks(), [])
        self.clock.now += 119.9
        self.assertEqual(self.checks(), [])
        self.clock.now += 0.1
        self.assertEqual(self.checks(), ["native_unavailable", "native_identity_error"])
        self.clock.now += 600
        self.daemon(failed_sync(UNANSWERED[2], 1793400780000))  # it goes on trying, once a minute
        self.assertEqual(self.checks(), ["native_unavailable", "native_identity_error"])

    def test_an_answered_sync_starts_the_grace_again(self):
        self.daemon(failed_sync(UNANSWERED[0]))
        self.assertEqual(self.checks(), [])
        self.clock.now += 170
        self.daemon(None)
        self.assertEqual(self.checks(), [])
        self.clock.now += 20
        self.daemon(failed_sync(UNANSWERED[1]))
        self.assertEqual(self.checks(), [])
        self.clock.now += 179
        self.assertEqual(self.checks(), [])
        self.clock.now += 1
        self.assertEqual(self.checks(), ["native_unavailable", "native_identity_error"])

    def test_an_answer_that_is_an_error_is_never_waited_for(self):
        self.daemon(failed_sync(ANSWERED[0]))
        self.assertEqual(self.checks(), ["native_unavailable", "native_identity_error"])
        self.daemon(failed_sync(ANSWERED[0]), healthy=True)
        self.assertEqual(self.checks(), ["native_identity_error"])

    def test_a_refusal_or_revocation_that_follows_unanswered_syncs_takes_effect_at_once(self):
        self.daemon(failed_sync(UNANSWERED[0]))
        self.assertEqual(self.checks(), [])
        self.clock.now += 30
        self.daemon(failed_sync(ANSWERED[2]))
        self.assertEqual(self.checks(), ["native_unavailable", "native_account_needs_review"])
        self.daemon(failed_sync(ANSWERED[3]))
        self.assertEqual(self.checks(), ["native_unavailable", "native_device_revoked"])
        # The unanswered syncs before the answer no longer count towards a later wait.
        self.daemon(failed_sync(UNANSWERED[0]))
        self.clock.now += 179
        self.assertEqual(self.checks(), [])

    def test_a_stopped_daemon_and_a_gateway_unhealthy_for_no_stated_reason_are_not_waited_for(self):
        self.daemon(failed_sync(UNANSWERED[0]), running=False)
        self.assertEqual(self.checks(), ["native_unavailable"])
        self.daemon(None, healthy=False)
        self.assertEqual(self.checks(), ["native_unavailable"])

    def test_one_reading_alone_allows_no_grace(self):
        self.daemon(failed_sync(UNANSWERED[0]))
        self.assertEqual(self.checks(NativeHealth(self.home, 123)), ["native_unavailable", "native_identity_error"])

    def test_the_worker_reads_health_with_the_grace(self):
        root = self.home
        argv = ['native_http', '--home', str(root), '--root', str(root), '--key-file', str(root / 'unused.key'),
                '--dispatch-proxy', 'unused', '--binding', '1', '--org', '1', '--model', 'fixture']
        server = SimpleNamespace(server_address=('127.0.0.1', 0), accepted=0,
                                 pool=SimpleNamespace(prepared_idle_seconds=120),
                                 usage=SimpleNamespace(observe_turn=lambda *a: None),
                                 serve_forever=lambda: None, server_close=lambda: None)
        with (patch('sys.argv', argv), patch.object(native_http, 'NativeHealth') as health,
              patch.object(native_http, 'load_relay_key', return_value='fixture-only'),
              patch.object(native_http.signal, 'signal'),
              patch.object(native_http, 'NativeServer', return_value=server)):
            native_http.main()
        self.assertEqual(health.call_args.args[1:], (1, UNANSWERED_SYNC_GRACE_SECONDS))
        self.assertEqual(UNANSWERED_SYNC_GRACE_SECONDS, 180)


if __name__ == "__main__":
    unittest.main()
