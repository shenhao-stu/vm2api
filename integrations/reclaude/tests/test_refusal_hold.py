"""The first outright refusal stops the seat at once.

A conversation the provider refuses outright is closed for good. The refusal is
nearly always about the account, and the seat's health learns of it only tens
of seconds later; until then every conversation sent here was refused and
closed as well. Now the seat sends nothing new from the first refusal on:
callers get the 503 of an unready seat, and a pool runs them elsewhere.
"""
import http.client
import json
import time
import unittest
from unittest.mock import patch
import uuid

from native_bridge_session import ContractError, NativeProviderError, NativeRateLimit, ProviderRefusal
from native_bridge_session import ProviderUnauthorized
from native_http import NativeServer
from native_refusal_hold import FAILED_CHECK, FIRST_SECONDS, LONGEST_SECONDS, RefusalHold
from native_usage import UsageProbeError, UsageStore, UsageSync
from test_provider_refusal_closes_session import OverHttp


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Hold(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.hold = RefusalHold(clock=self.clock)

    def test_a_seat_that_was_never_refused_admits(self):
        self.assertEqual(self.hold.admit(), 0)
        self.assertEqual(self.hold.snapshot(), {"holding": False, "seconds_left": 0, "streak": 0, "holds": 0})

    def test_a_refusal_holds_for_three_minutes_and_then_ends_by_itself(self):
        self.assertEqual(self.hold.refused(), 180)
        self.assertEqual((FIRST_SECONDS, LONGEST_SECONDS), (180.0, 1800.0))
        self.assertIsNone(self.hold.admit())
        self.clock.now += 179.9
        self.assertIsNone(self.hold.admit())
        self.assertEqual(self.hold.snapshot(), {"holding": True, "seconds_left": 0, "streak": 1, "holds": 1})
        self.clock.now += 0.1
        self.assertEqual(self.hold.admit(), 1)
        self.assertFalse(self.hold.snapshot()["holding"])

    def test_turns_already_on_their_way_are_the_same_event(self):
        self.hold.refused()
        self.clock.now += 20
        self.assertEqual(self.hold.refused(), 160)
        self.assertEqual(self.hold.refused(), 160)
        self.assertEqual(self.hold.snapshot(), {"holding": True, "seconds_left": 160, "streak": 1, "holds": 1})

    def test_a_refusal_straight_after_a_hold_doubles_the_next_up_to_half_an_hour(self):
        lengths = []
        for _ in range(7):
            lengths.append(self.hold.refused())
            self.clock.now += lengths[-1]
        self.assertEqual(lengths, [180, 360, 720, 1440, 1800, 1800, 1800])
        for _ in range(60):  # no overflow however long it goes on
            self.clock.now += self.hold.refused()
        self.assertEqual(self.hold.refused(), 1800)

    def test_an_answered_turn_returns_the_hold_to_its_first_length(self):
        self.clock.now += self.hold.refused()
        self.clock.now += self.hold.refused()
        token = self.hold.admit()
        self.hold.answered(token)
        self.assertEqual(self.hold.snapshot()["streak"], 0)
        self.assertEqual(self.hold.refused(), 180)

    def test_an_answer_to_a_turn_sent_before_the_refusal_proves_nothing(self):
        before = self.hold.admit()
        self.clock.now += self.hold.refused()
        self.hold.answered(before)   # it was on its way when the provider refused
        self.hold.answered(None)     # a turn that was never admitted
        self.assertEqual(self.hold.snapshot()["streak"], 1)
        self.assertEqual(self.hold.refused(), 360)

    def test_lengths_that_make_no_sense_are_refused(self):
        for first, longest in ((0, 10), (-1, 10), (20, 10)):
            with self.assertRaises(ValueError):
                RefusalHold(first, longest)


class HoldUntilProved(unittest.TestCase):
    """A seat with an account of its own: the time is the least, not the end."""

    def setUp(self):
        self.clock = Clock()
        self.hold = RefusalHold(clock=self.clock, evidence_required=True)

    def test_time_alone_does_not_end_it(self):
        self.assertEqual(self.hold.refused(), 180)
        self.clock.now += 7 * 86400
        self.assertIsNone(self.hold.admit())
        self.assertEqual(self.hold.snapshot(),
                         {"holding": True, "seconds_left": 0, "streak": 1, "holds": 1, "awaits_reading": True})

    def test_a_report_asked_for_after_the_refusal_ends_it_but_not_before_its_time(self):
        self.hold.refused()
        self.clock.now += 60
        self.hold.proved(self.clock.now)
        self.assertIsNone(self.hold.admit())
        self.assertEqual(self.hold.snapshot(), {"holding": True, "seconds_left": 120, "streak": 1, "holds": 1})
        self.clock.now += 120
        self.assertEqual(self.hold.admit(), 1)

    def test_a_report_asked_for_before_the_last_refusal_proves_nothing(self):
        asked = self.clock.now
        self.hold.refused()
        self.hold.proved(asked)  # asked at the very moment, too
        self.assertTrue(self.hold.snapshot()["awaits_reading"])
        self.clock.now += 30
        asked = self.clock.now
        self.clock.now += 5
        self.hold.refused()      # a turn that was on its way: the same hold, but the account is still refused
        self.hold.proved(asked)
        self.clock.now += 1000
        self.assertIsNone(self.hold.admit())
        self.assertEqual(self.hold.snapshot()["holds"], 1)

    def test_a_late_refusal_after_the_time_does_not_count_as_a_new_hold(self):
        self.hold.refused()
        self.clock.now += 500
        self.assertEqual(self.hold.refused(), 0)
        self.clock.now += 1
        self.hold.proved(self.clock.now)
        self.assertEqual(self.hold.admit(), 1)
        self.assertEqual(self.hold.refused(), 360)  # refused straight after the hold

    def test_a_report_without_a_refusal_changes_nothing(self):
        self.hold.proved(self.clock.now)
        self.assertEqual(self.hold.admit(), 0)


class OverHttpHold(OverHttp):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.server.refusals = RefusalHold(clock=self.clock)

    def health_answer(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def refuse_one(self, error=None):
        session = str(uuid.uuid4())
        self.refuse = error or ProviderRefusal("verification_required")
        answer = self.post(self.body(session))
        self.refuse = None
        return session, answer

    def test_after_a_refusal_other_conversations_get_the_503_of_an_unready_seat(self):
        refused, answer = self.refuse_one()
        self.assert_closed(answer)
        launched = len(self.created)
        for _ in range(3):
            status, document = self.post(self.body())
            self.assertEqual((status, document["error"]["code"]), (503, "native_not_ready"))
        # Nothing was sent for them, and none of them was closed.
        self.assertEqual(len(self.created), launched)
        rows = self.audit()
        self.assertEqual(rows[0]["refusal_hold_seconds"], 180)
        self.assertEqual([row.get("readiness_failures") for row in rows[1:]], [[FAILED_CHECK]] * 3)
        self.assertTrue(all("session_closed" not in row for row in rows[1:]))
        self.assertEqual(len(json.loads((self.root / "closed-sessions.json").read_text())["sessions"]), 1)
        # The refused conversation still hears what happened to it, not a 503.
        self.assert_closed(self.post(self.body(refused, "again")))

    def test_the_seat_serves_again_when_the_hold_ends(self):
        self.refuse_one()
        self.clock.now += 179
        self.assertEqual(self.post(self.body())[0], 503)
        self.clock.now += 1
        self.assertEqual(self.post(self.body())[0], 200)
        self.assertEqual(self.server.refusals.snapshot(), {"holding": False, "seconds_left": 0, "streak": 0, "holds": 1})

    def test_a_refusal_right_after_the_hold_holds_twice_as_long(self):
        self.refuse_one()
        self.clock.now += 180
        self.refuse_one()
        self.assertEqual(self.audit()[-1]["refusal_hold_seconds"], 360)
        self.clock.now += 359
        self.assertEqual(self.post(self.body())[0], 503)
        self.clock.now += 1
        self.assertEqual(self.post(self.body())[0], 200)
        # Answered: the next refusal starts from three minutes again.
        self.refuse_one()
        self.assertEqual(self.audit()[-1]["refusal_hold_seconds"], 180)

    def test_health_says_so_while_it_holds_and_only_then(self):
        status, health = self.health_answer()
        self.assertEqual((status, health["ok"], health["failed"]), (200, True, []))
        self.assertEqual(health["provider_refusal"], {"holding": False, "seconds_left": 0, "streak": 0, "holds": 0})
        self.refuse_one()
        self.clock.now += 30
        status, health = self.health_answer()
        self.assertEqual((status, health["ok"], health["failed"]), (503, False, [FAILED_CHECK]))
        self.assertEqual(health["provider_refusal"], {"holding": True, "seconds_left": 150, "streak": 1, "holds": 1})
        self.clock.now += 150
        status, health = self.health_answer()
        self.assertEqual((status, health["ok"], health["failed"]), (200, True, []))

    def test_a_403_seen_by_the_dispatch_receipt_holds_too(self):
        _, answer = self.refuse_one(NativeProviderError(403))
        self.assert_closed(answer, "forbidden")
        self.assertEqual(self.post(self.body())[0], 503)

    def test_nothing_else_holds_the_seat(self):
        for error in (NativeProviderError(500), NativeProviderError(401), NativeRateLimit("claude-sonnet-5-5"),
                      ContractError("native_upstream_error_no_replay"), ContractError("native_stream_incomplete")):
            _, (status, document) = self.refuse_one(error)
            self.assertNotEqual(document["error"]["code"], "upstream_refused_session_closed", error)
            self.assertNotIn("refusal_hold_seconds", self.audit()[-1])
            self.assertEqual(self.server.refusals.snapshot()["holds"], 0, error)
            self.assertEqual(self.post(self.body())[0], 200, error)

    REPORT = {"rate_limits": {"limits": [{"kind": "weekly_all", "percent": 12, "resets_at": None}]}}

    def own_account(self):
        """The hold of a seat with a profile, and the reading it takes when one falls due."""
        self.server.refusals = RefusalHold(clock=self.clock, evidence_required=True)
        self.server.usage = UsageStore(self.root / "usage-windows.safe.json", 1800,
                                       clock=lambda: 1797000000.0 + self.clock.now)
        self.answers, self.taken = self.REPORT, 0

        def read():
            self.taken += 1
            self.clock.now += 5
            if isinstance(self.answers, Exception):
                raise self.answers
            return self.answers

        return UsageSync(self.server.usage, lambda: self.server.take_reading(read), self.server.usage_ready,
                         self.root / "usage-sync.request", 1800, clock=self.clock,
                         awaited=self.server.refusals.reading_due)

    def test_a_refused_login_is_used_again_only_after_it_has_answered(self):
        # 34065, 2026-12-23: the hold ran out, and two more turns went to the same refused login.
        for error, status in ((ProviderUnauthorized(), 503), (ProviderRefusal("verification_required"), 400)):
            sync = self.own_account()
            _, answer = self.refuse_one(error)
            self.assertEqual(answer[0], status)
            launched = len(self.created)
            self.clock.now += 3600
            for failure in (UsageProbeError("usage_probe_no_report"), {}, {"rate_limits": {"limits": []}}):
                self.answers = failure
                self.assertIsNotNone(sync.run_once())
                self.assertEqual(self.post(self.body())[0], 503)
            self.assertEqual((self.health_answer()[1]["failed"], len(self.created)), ([FAILED_CHECK], launched))
            self.answers = self.REPORT
            self.assertIsNone(sync.run_once())
            self.assertEqual(self.taken, 4)
            self.assertEqual(self.post(self.body())[0], 200)
            self.assertEqual(self.health_answer()[1]["failed"], [])

    def test_a_reading_under_way_when_the_refusal_comes_is_not_its_evidence(self):
        self.own_account()

        def read():
            self.clock.now += 5
            self.server.refusals.refused()
            self.clock.now += 5
            return self.REPORT

        self.server.take_reading(read)
        self.clock.now += 3600
        self.assertEqual(self.post(self.body())[0], 503)

    def until_due(self, sync):
        """Seconds until the loop takes the next reading; it looks every two."""
        start = self.clock.now
        while not sync.due():
            self.clock.now += 2
            self.assertLess(self.clock.now, start + 7200)
        return self.clock.now - start

    def test_the_next_reading_is_taken_when_the_time_is_over_and_not_one_more(self):
        sync = self.own_account()
        self.until_due(sync)
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.until_due(sync), 1800)
        self.assertIsNone(sync.run_once())
        self.clock.now += 100
        self.refuse_one()
        self.assertEqual(self.until_due(sync), 180)
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.post(self.body())[0], 200)  # back after its three minutes
        # The interval runs from there: one reading in it, as without the refusal.
        self.assertEqual(self.until_due(sync), 1800)

    def test_an_account_that_stays_refused_is_read_ever_less_often(self):
        sync = self.own_account()
        self.refuse_one()
        self.answers = UsageProbeError("usage_probe_no_report")
        waits = []
        for _ in range(6):
            waits.append(self.until_due(sync))
            self.assertIsNotNone(sync.run_once())
        self.assertEqual(waits, [180, 450, 900, 1800, 1800, 1800])
        self.assertEqual(self.post(self.body())[0], 503)
        self.answers = self.REPORT
        self.until_due(sync)
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.post(self.body())[0], 200)
        self.refuse_one()  # it had answered since: from the start again
        self.assertEqual(self.until_due(sync), 180)
        self.answers = UsageProbeError("usage_probe_no_report")
        self.assertIsNotNone(sync.run_once())
        self.assertEqual(self.until_due(sync), 450)

    def test_a_reading_that_cannot_be_taken_yet_is_tried_again_in_a_minute(self):
        sync = self.own_account()
        self.refuse_one()
        self.until_due(sync)
        with patch.object(self.server.relay, "failed_health_checks", return_value=["native_account_needs_review"]):
            self.assertEqual(sync.run_once(), "usage_probe_relay_not_ready")
        self.assertEqual((self.taken, self.until_due(sync)), (0, 60))

    def test_a_relay_that_reads_only_on_request_still_does(self):
        sync = self.own_account()
        sync.interval = 0
        self.refuse_one()
        self.clock.now += 7200
        self.assertFalse(sync.due())
        (self.root / "usage-sync.request").touch()
        self.assertTrue(sync.due())
        self.assertIsNone(sync.run_once())
        self.assertEqual(self.post(self.body())[0], 200)

    def test_the_worker_reads_for_its_own_hold(self):
        with patch("native_http.UsageSync") as reader:
            server = NativeServer(("127.0.0.1", 0), self.health, "k" * 40, self.root / "own", lambda *_: None,
                                  limits=self.server.limits, profile=self.root, read_usage=lambda: self.REPORT)
            self.addCleanup(server.server_close)
        awaited = reader.call_args.kwargs["awaited"]
        self.assertIsNone(awaited())
        server.refusals.refused()
        self.assertEqual(awaited(), server.refusals.until)
        server.refusals.proved(time.monotonic() + 1)
        self.assertIsNone(awaited())

    def test_only_a_seat_with_an_account_of_its_own_needs_a_report(self):
        for profile in (None, self.root):
            server = NativeServer(("127.0.0.1", 0), self.health, "k" * 40, self.root / ("p" if profile else "n"),
                                  lambda *_: None, limits=self.server.limits, profile=profile)
            self.addCleanup(server.server_close)
            self.assertIs(server.refusals.evidence_required, profile is not None)

    def test_a_restart_does_not_carry_the_hold_over(self):
        # The health checks decide for a fresh process; the closed conversation stays closed.
        refused, _ = self.refuse_one()
        self.stop()
        self.start()
        self.assertEqual(self.post(self.body())[0], 200)
        self.assert_closed(self.post(self.body(refused)))


if __name__ == "__main__":
    unittest.main()
