"""Offline: an identical caller request is answered again without a second dispatch.

Production 2026-11-20 (two shared relays): one automated caller repeated byte-identical
streaming requests while the original was still running or had just completed, and
also sent non-streaming twins. Each repeat got 400 request_already_consumed or
native_request_in_flight_no_replay although the answer already existed.
"""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from adapter import Limits
from native_bridge_session import ContractError, RequestRejected, history_shape, signature
from native_http import NativeServer, reply_signature
from native_reply_cache import ReplyCache, ZERO_USAGE

try:
    from test_native_http import FixtureSession, Health
except ImportError:  # run as tests.test_native_reply_cache
    from tests.test_native_http import FixtureSession, Health


class ConsumingSession(FixtureSession):
    """Like the genuine session: a history it already ran is never run again."""

    def __init__(self, path, body):
        super().__init__(path, body)
        self.seen = set()
        self.started = threading.Event()
        self.repeat_code = "request_already_consumed"

    def request(self, body):
        request = signature(history_shape(body["messages"]))
        if request in self.seen:
            raise RequestRejected(self.repeat_code)
        self.seen.add(request)
        self.started.set()
        yield from super().request(body)


class ReplyCacheHTTP(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.created = []
        self.release = None
        self.refusal = False
        self.incomplete = False

        def factory(path, body):
            session = ConsumingSession(path, body)
            session.wait, session.refusal, session.incomplete = self.release, self.refusal, self.incomplete
            self.created.append(session)
            return session

        self.server = NativeServer(
            ("127.0.0.1", 0), Health(), "k" * 40, self.root, factory,
            limits=Limits(models=("claude-sonnet-5-5", "claude-fable-5-1"), concurrency=2))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.identity = str(uuid.uuid4())

    def tearDown(self):
        if self.release:
            self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def body(self, **changes):
        return {"model": "claude-sonnet-5-5", "max_tokens": 1024, "stream": False,
                "metadata": {"user_id": self.identity},
                "messages": [{"role": "user", "content": "fixture"}], **changes}

    def request(self, body):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=8)
        connection.request("POST", "/v1/messages", json.dumps(body),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def audit(self, count):
        path = self.root / "audit.jsonl"
        for _ in range(100):
            rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
            if len(rows) >= count:
                return rows
            time.sleep(.02)
        self.fail("audit rows missing")

    def dispatches(self):
        return len(list(self.root.rglob("*.consumed.json")))

    def events(self, raw):
        return [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: ")]

    def test_identical_repeat_gets_the_same_answer_with_no_second_dispatch(self):
        status, first = self.request(self.body())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(first)["usage"]["output_tokens"], 5)
        status, again = self.request(self.body())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(again)["content"], json.loads(first)["content"])
        self.assertEqual(json.loads(again)["id"], json.loads(first)["id"])
        self.assertEqual(json.loads(again)["stop_reason"], "end_turn")
        self.assertEqual(json.loads(again)["usage"], ZERO_USAGE)
        self.assertEqual(self.dispatches(), 1)
        row = self.audit(2)[1]
        self.assertEqual((row["status"], row["attempts"], row["complete"]), (200, 0, True))
        self.assertTrue(row["replayed"])
        self.assertEqual(row["replay_of"], "request_already_consumed")
        self.assertNotIn("error", row)

    def test_repeat_after_an_answer_without_a_resume_point_gets_that_answer(self):
        """Its channel is retired, so the repeat is refused as consumed rather than as already answered."""
        self.assertEqual(self.request(self.body())[0], 200)
        self.created[0].repeat_code = "native_request_consumed_no_replay"
        status, again = self.request(self.body())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(again)["usage"], ZERO_USAGE)
        self.assertEqual(self.dispatches(), 1)
        row = self.audit(2)[1]
        self.assertEqual((row["status"], row["attempts"], row["replay_of"]),
                         (200, 0, "native_request_consumed_no_replay"))
        # Without a stored answer the refusal stands, as for a turn that never completed.
        self.server.replies.clock = lambda: time.time() + self.server.replies.ttl_seconds + 1
        status, raw = self.request(self.body())
        self.assertEqual(status, 400)
        self.assertIn(b"native_request_consumed_no_replay", raw)
        self.assertEqual(self.dispatches(), 1)

    def test_streaming_and_non_streaming_twins_share_one_dispatch(self):
        for first, second in ((False, True), (True, False)):
            self.identity = str(uuid.uuid4())
            before = self.dispatches()
            self.assertEqual(self.request(self.body(stream=first))[0], 200)
            status, raw = self.request(self.body(stream=second))
            self.assertEqual(status, 200)
            if second:
                events = self.events(raw)
                self.assertEqual([e["type"] for e in events][0], "message_start")
                self.assertEqual([e["type"] for e in events][-1], "message_stop")
                self.assertEqual(events[0]["message"]["usage"], ZERO_USAGE)
                delta = next(e for e in events if e["type"] == "message_delta")
                self.assertEqual((delta["delta"]["stop_reason"], delta["usage"]), ("end_turn", ZERO_USAGE))
                text = "".join(e["delta"]["text"] for e in events if e["type"] == "content_block_delta")
                self.assertEqual(text, "fixture")
            else:
                self.assertEqual(json.loads(raw)["content"][0]["text"], "fixture")
            self.assertEqual(self.dispatches(), before + 1)

    def test_another_session_model_or_history_is_never_served_this_answer(self):
        self.assertEqual(self.request(self.body())[0], 200)
        original = self.identity
        self.identity = str(uuid.uuid4())
        self.assertEqual(self.request(self.body())[0], 200)  # a different caller session runs its own turn
        self.assertEqual(self.dispatches(), 2)
        self.identity = original
        changed = self.body(messages=[{"role": "user", "content": "other"}])
        self.assertEqual(self.request(changed)[0], 200)  # a different history is a new turn
        self.assertEqual(self.dispatches(), 3)
        # Same history recorded under another model: the session refuses it and nothing is replayed.
        scope = self.audit(1)[0]["session_pool_key"]
        request = reply_signature(self.body(), self.server.reply_account())
        self.assertIsNone(self.server.replies.load(scope, request, "claude-fable-5-1"))
        self.assertIsNotNone(self.server.replies.load(scope, request, "claude-sonnet-5-5"))

    def test_first_refusal_closes_before_cache_replay_or_an_edited_turn(self):
        self.refusal = True
        status, first = self.request(self.body())
        self.assertEqual((status, json.loads(first)["stop_reason"]), (200, "refusal"))
        for body in (self.body(stream=True),
                     self.body(messages=[{"role":"user", "content":"another turn"}])):
            status, raw = self.request(body)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(raw)["error"]["code"], "upstream_refused_session_closed")
        self.assertEqual(self.dispatches(), 1)
        self.assertTrue(all(row["attempts"] == 0 for row in self.audit(3)[1:]))
        self.identity, self.refusal, self.incomplete = str(uuid.uuid4()), False, True
        self.request(self.body())
        scope = self.audit(4)[3]["session_pool_key"]
        self.assertIsNone(self.server.replies.load(
            scope, reply_signature(self.body(), self.server.reply_account()), "claude-sonnet-5-5"))

    def test_expired_answer_keeps_the_original_rejection(self):
        self.assertEqual(self.request(self.body())[0], 200)
        self.server.replies.clock = lambda: time.time() + self.server.replies.ttl_seconds + 1
        status, raw = self.request(self.body())
        self.assertEqual(status, 400)
        self.assertIn(b"request_already_consumed", raw)
        self.assertEqual(self.dispatches(), 1)

    def test_completed_answer_is_replayed_only_on_quota_close_never_on_review_proof_or_refusal_hold(self):
        status, first = self.request(self.body())
        self.assertEqual(status, 200)
        # Account under review or banned must return 503, never a cached 200.
        with patch.object(self.server.relay, "failed_health_checks", return_value=["native_account_needs_review"]):
            self.assertEqual(self.request(self.body())[0], 503)
        # Unavailable official proof must return 503, never a cached 200.
        with patch.object(self.server, "proof", return_value=False):
            self.assertEqual(self.request(self.body())[0], 503)
        # Active refusal/401 hold must return 503, never a cached 200.
        self.server.refusals.refused()
        self.assertEqual(self.request(self.body())[0], 503)
        self.server.refusals.until = 0.0
        # Healthy, proven, unheld seat with closed quota window replays exact-matching request only.
        with patch.object(self.server.usage, "closed_window", return_value=("five_hour", 3600, None)):
            status, again = self.request(self.body())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(again)["content"], json.loads(first)["content"])
            self.assertEqual(json.loads(again)["usage"], ZERO_USAGE)
            # Brand-new messages or altered system/tools/max_tokens must NOT reuse the cached answer.
            for altered in (
                self.body(messages=[{"role": "user", "content": "brand-new"}]),
                self.body(system="different system prompt"),
                self.body(max_tokens=2048),
                self.body(tools=[{"name": "Read", "description": "read", "input_schema": {"type": "object"}}]),
            ):
                self.assertEqual(self.request(altered)[0], 429)
        self.assertEqual(self.dispatches(), 1)

    def test_changed_system_tools_or_max_tokens_never_replays_prior_answer_under_replayable(self):
        self.assertEqual(self.request(self.body())[0], 200)
        for altered in (
            self.body(system="different system prompt"),
            self.body(max_tokens=2048),
            self.body(tools=[{"name": "Read", "description": "read", "input_schema": {"type": "object"}}]),
        ):
            status, raw = self.request(altered)
            self.assertEqual(status, 400)
            self.assertIn(b"request_already_consumed", raw)
        self.assertEqual(self.dispatches(), 1)

    def test_proof_review_binding_and_login_failures_never_replay(self):
        self.assertEqual(self.request(self.body())[0], 200)
        with patch.object(self.server.replies, "load", side_effect=AssertionError):
            for reason in ("native_account_needs_review", "native_account_unavailable",
                           "native_binding_mismatch", "native_control_authorization_revoked"):
                with patch.object(self.server.relay, "failed_health_checks", return_value=[reason]):
                    self.assertEqual(self.request(self.body())[0], 503)
            with patch.object(self.server, "proof", return_value=False):
                self.assertEqual(self.request(self.body())[0], 503)
            self.server.latch()
            self.assertEqual(self.request(self.body())[0], 503)
        self.assertEqual(self.dispatches(), 1)

    def test_failure_in_an_admitted_turn_does_not_open_the_quota_replay_path(self):
        from native_bridge_session import NativeRateLimit, ProviderUnauthorized
        self.assertEqual(self.request(self.body())[0], 200)
        with patch.object(self.server.pool, "lease", side_effect=NativeRateLimit("test")):
            self.assertEqual(self.request(self.body())[0], 429)
        with patch.object(self.server.pool, "lease", side_effect=ProviderUnauthorized()):
            self.assertNotEqual(self.request(self.body())[0], 200)
        self.assertEqual(self.request(self.body())[0], 503)
        self.assertEqual(self.dispatches(), 1)

    def test_only_transport_can_change_for_a_repeat(self):
        tool = {"name": "lookup", "input_schema": {"type": "object", "properties": {}}}
        fields = (dict(system="another policy"), dict(tools=[tool]), dict(max_tokens=123),
                  dict(tool_choice={"type": "none"}), dict(temperature=0.3))
        self.assertEqual(self.request(self.body())[0], 200)
        for change in fields:
            with self.subTest(change=change):
                self.assertEqual(self.request(self.body(**change))[0], 400)
        with patch.object(self.server.usage, "closed_window", return_value=("five_hour", 3600, None)):
            for change in fields:
                self.assertNotEqual(self.request(self.body(**change))[0], 200)
        self.assertEqual(self.dispatches(), 1)
        other = {**tool, "name": "other"}
        self.assertNotEqual(reply_signature(self.body(tools=[tool, other]), ()),
                            reply_signature(self.body(tools=[other, tool]), ()))
        self.assertNotEqual(reply_signature(self.body(), ()), signature(history_shape(self.body()["messages"])))

    def test_missing_or_replaced_profile_cannot_claim_an_answer(self):
        self.server.profile = self.root
        profile = self.root / ".claude.json"
        def bind(user):
            profile.write_text(json.dumps({"oauthAccount": {"organizationUuid": "org", "accountUuid": user}}))
        bind("first")
        self.assertEqual(self.request(self.body())[0], 200)
        with patch.object(self.server.usage, "closed_window", return_value=("five_hour", 3600, None)):
            profile.unlink()
            self.assertEqual(self.request(self.body())[0], 503)
            bind(None)
            self.assertEqual(self.request(self.body())[0], 503)
            bind("second")
            self.assertEqual(self.request(self.body())[0], 429)
            bind("first")
            self.assertEqual(self.request(self.body())[0], 200)
        self.assertEqual(self.dispatches(), 1)

    def test_recheck_authorization_after_wait_without_touching_the_owner(self):
        self.revoked_while_a_repeat_waits(lambda: setattr(self.server, "proof", lambda: False))

    def test_an_account_refused_while_a_repeat_waits_gives_it_no_answer(self):
        self.revoked_while_a_repeat_waits(self.server.refusals.refused)

    def test_an_account_under_review_while_a_repeat_waits_gives_it_no_answer(self):
        self.revoked_while_a_repeat_waits(lambda: setattr(
            self.server.relay, "failed_health_checks", lambda: ["native_daemon_stale", "native_account_needs_review"]))

    def revoked_while_a_repeat_waits(self, change):
        worker, owner = self.in_flight()
        join = self.server.replies.join
        def revoke(*args, **kwargs):
            self.release.set()
            reply = join(*args, **kwargs)
            self.assertIsNotNone(reply)
            change()
            return reply
        with patch.object(self.server.replies, "join", side_effect=revoke) as waiting:
            status, raw = self.request(self.body(stream=True))
            waiting.assert_called_once()
        worker.join(8)
        self.assertEqual(owner["result"][0], 200)
        self.assertEqual(status, 400)
        self.assertIn(b"native_request_in_flight_no_replay", raw)
        self.assertEqual(self.dispatches(), 1)
        self.assertFalse(self.server.replies.waiting)
        self.assertFalse(self.server.replies.running)

    def in_flight(self, fail=False):
        """Start one blocked original; identical repeats are refused as in flight by the channel."""
        self.release = threading.Event()
        self.incomplete = fail
        original = {}
        worker = threading.Thread(target=lambda: original.update(result=self.request(self.body())))
        worker.start()
        for _ in range(200):
            if self.created and self.created[0].started.is_set():
                break
            time.sleep(.01)
        genuine = self.server.pool.lease

        def lease(tenant, body, **options):
            if self.created[0].started.is_set() and not self.release.is_set():
                raise ContractError("native_request_in_flight_no_replay")
            return genuine(tenant, body, **options)

        self.server.pool.lease = lease
        return worker, original

    def test_repeat_of_a_running_request_waits_and_gets_its_answer(self):
        worker, original = self.in_flight()
        joined = {}
        waiter = threading.Thread(target=lambda: joined.update(result=self.request(self.body(stream=True))))
        waiter.start()
        for _ in range(200):
            if self.server.replies.waiting:
                break
            time.sleep(.01)
        self.assertEqual(len(self.server.replies.waiting), 1)
        # A second identical repeat does not pile up behind the first.
        status, raw = self.request(self.body())
        self.assertEqual(status, 400)
        self.assertIn(b"native_request_in_flight_no_replay", raw)
        self.release.set()
        worker.join(8)
        waiter.join(8)
        self.assertEqual(original["result"][0], 200)
        status, raw = joined["result"]
        self.assertEqual(status, 200)
        events = self.events(raw)
        self.assertEqual(events[-1]["type"], "message_stop")
        self.assertEqual(events[0]["message"]["usage"], ZERO_USAGE)
        self.assertEqual(self.dispatches(), 1)
        self.assertEqual(self.server.replies.waiting, set())
        self.assertEqual(self.server.replies.running, {})
        # Every execution slot was returned exactly once.
        permits = [self.server.inference.acquire(False) for _ in range(3)]
        self.assertEqual(permits, [True, True, False])
        for _ in range(2):
            self.server.inference.release()

    BUSY = {"type": "error", "error": {"type": "api_error", "code": "session_busy", "message": "session_busy"}}

    def not_serving(self):
        """Every state in which this seat tells a pool to run a request elsewhere."""
        relay, launches = self.server.relay, self.server.launches
        yield 503, patch.object(relay, "failed_health_checks", return_value=["native_daemon_stale"])
        yield 503, patch.object(relay, "failed_health_checks", return_value=["native_account_needs_review"])
        yield 503, patch.object(self.server, "proof", return_value=False)
        # Whose seat this is cannot be read, or it is another account's by now.
        yield 503, patch.object(self.server, "reply_account", return_value=None)
        yield 503, patch.multiple(self.server, proof=lambda: False, reply_account=lambda: ("another", "account"))
        yield 503, patch.object(self.server.refusals, "admit", return_value=None)
        yield 429, patch.object(self.server.usage, "closed_window", return_value=("five_hour", 3600, None))
        yield 503, patch.object(launches, "admit", return_value=(None, 30))

    def test_a_repeat_of_a_running_request_is_not_offered_to_another_account(self):
        # It is running here, paid for, while the seat stops serving. The caller hears that its
        # conversation is busy, in the envelope the gateways know, and tries again.
        worker, original = self.in_flight()
        for number, (elsewhere, state) in enumerate(self.not_serving()):
            with state:
                status, raw = self.request(self.body(stream=bool(number % 2)))
                self.assertEqual((status, json.loads(raw)), (429, self.BUSY), number)
                for other in (self.body(max_tokens=2048), self.body(metadata={"user_id": str(uuid.uuid4())})):
                    status, raw = self.request(other)  # not running: free to go elsewhere
                    self.assertEqual(status, elsewhere, number)
                    self.assertNotEqual(json.loads(raw), self.BUSY)
        rows = self.audit(24)
        self.assertEqual(rows[0]["readiness_failures"], ["native_daemon_stale"])
        self.assertEqual([row["attempts"] for row in rows], [0] * 24)
        self.assertEqual(self.dispatches(), 1)
        self.release.set()
        worker.join(8)
        self.assertEqual(original["result"][0], 200)
        self.assertEqual(self.dispatches(), 1)

    def test_a_dead_daemon_leaves_what_the_seat_has_run_as_it_was(self):
        status, first = self.request(self.body())
        self.assertEqual(status, 200)
        dead = patch.object(self.server.relay, "failed_health_checks", return_value=["native_daemon_stale"])
        with dead, patch.object(self.server.pool, "claim", return_value="request_already_consumed"):
            # Finished, and its answer is kept: the caller gets it.
            status, again = self.request(self.body())
            self.assertEqual((status, json.loads(again)["id"]), (200, json.loads(first)["id"]))
            self.assertEqual(json.loads(again)["usage"], ZERO_USAGE)
            # Consumed, and there is no answer: refused, here and everywhere.
            status, raw = self.request(self.body(max_tokens=2048))
            self.assertEqual((status, json.loads(raw)["error"]["code"]), (400, "request_already_consumed"))
        with dead, patch.object(self.server.pool, "claim", return_value="native_request_consumed_no_replay"):
            status, raw = self.request(self.body(system="other"))
            self.assertEqual((status, json.loads(raw)["error"]["code"]), (400, "native_request_consumed_no_replay"))
        for claim in (None, "session_busy", "native_session_evidence_unknown"):
            with dead, patch.object(self.server.pool, "claim", return_value=claim):
                self.assertEqual(self.request(self.body(system="new"))[0], 503, claim)
        # A provider's refusal of the account is another matter: nothing kept is served.
        with patch.object(self.server.pool, "claim", return_value="request_already_consumed"):
            for checks in (["native_account_needs_review"], ["native_daemon_stale", "native_account_unavailable"]):
                with patch.object(self.server.relay, "failed_health_checks", return_value=checks):
                    self.assertEqual(self.request(self.body())[0], 503, checks)
        self.assertEqual(self.dispatches(), 1)

    @patch("native_http.REPEAT_HEADER_BUDGET", .12)
    def test_join_timeout_keeps_owner_running_and_answer_replayable(self):
        worker, original = self.in_flight()
        try:
            started = time.monotonic()
            status, raw = self.request(self.body(stream=True))
            elapsed = time.monotonic() - started
            self.assertEqual(status, 400)
            self.assertIn(b"native_request_in_flight_no_replay", raw)
            self.assertGreater(elapsed, .05)
            self.assertLess(elapsed, 2)
            self.assertTrue(worker.is_alive())
            self.assertFalse(self.server.replies.waiting)
            self.assertTrue(self.server.replies.running)
        finally:
            self.release.set()
            worker.join(8)
        self.assertEqual(original["result"][0], 200)
        status, raw = self.request(self.body(stream=True))
        self.assertEqual(status, 200)
        events = self.events(raw)
        self.assertEqual(events[0]["message"]["usage"], ZERO_USAGE)
        self.assertEqual(events[-1]["type"], "message_stop")
        self.assertEqual(self.dispatches(), 1)
        self.assertFalse(self.server.replies.running)

    def test_repeat_of_a_running_request_that_fails_keeps_its_rejection(self):
        worker, original = self.in_flight(fail=True)
        joined = {}
        waiter = threading.Thread(target=lambda: joined.update(result=self.request(self.body())))
        waiter.start()
        for _ in range(200):
            if self.server.replies.waiting:
                break
            time.sleep(.01)
        self.release.set()
        worker.join(8)
        waiter.join(8)
        status, raw = joined["result"]
        self.assertEqual(status, 400)
        self.assertIn(b"native_request_in_flight_no_replay", raw)
        self.assertEqual(self.dispatches(), 1)
        permits = [self.server.inference.acquire(False) for _ in range(3)]
        self.assertEqual(permits, [True, True, False])
        for _ in range(2):
            self.server.inference.release()


class ReplyCacheStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.cache = ReplyCache(Path(self.temp.name), ttl_seconds=60, per_scope=2, max_bytes=2000,
                                clock=lambda: self.now[0])
        self.scope = "a" * 64
        self.message = {"id": "msg_1", "content": [], "stop_reason": "end_turn"}

    def tearDown(self):
        self.temp.cleanup()

    def test_what_runs_is_told_only_to_its_own_session_and_only_while_it_runs(self):
        key = self.cache.begin("a" * 64, "1" * 64, ("binding", "org"))
        self.cache.begin("b" * 64, "2" * 64)
        self.assertEqual(self.cache.running_in("a" * 64), [("1" * 64, ("binding", "org"))])
        self.assertEqual(self.cache.running_in("c" * 64), [])
        self.cache.finish(key)
        self.assertEqual(self.cache.running_in("a" * 64), [])

    def test_rejects_unsafe_keys_and_oversized_or_unfinished_answers(self):
        for scope, request in (("../x", "b" * 64), (self.scope, "B" * 64), (self.scope, "b" * 63), (None, "b" * 64)):
            self.assertFalse(self.cache.store(scope, request, "m", self.message, []))
            self.assertIsNone(self.cache.load(scope, request, "m"))
        self.assertFalse(self.cache.store(self.scope, "b" * 64, "m", {**self.message, "stop_reason": None}, []))
        self.assertFalse(self.cache.store(self.scope, "b" * 64, "m", self.message, ["x" * 3000]))
        self.assertEqual(list(Path(self.temp.name).rglob("*.json")), [])
        # A refusal is a completed answer and is kept like one.
        self.assertTrue(self.cache.store(self.scope, "b" * 64, "m", {**self.message, "stop_reason": "refusal"}, []))
        self.assertEqual(self.cache.load(self.scope, "b" * 64, "m")["message"]["stop_reason"], "refusal")

    def test_pruning_never_discards_the_answer_just_completed(self):
        import os
        # Older files may have newer mtimes after a wall clock correction.
        for key in ("2" * 64, "3" * 64):
            self.assertTrue(self.cache.store(self.scope, key, "m", self.message, []))
            later = time.time() + 1
            os.utime(self.cache.path(self.scope, key), (later, later))
        fresh = "1" * 64
        self.assertTrue(self.cache.store(self.scope, fresh, "m", self.message, []))
        self.assertIsNotNone(self.cache.load(self.scope, fresh, "m"))
        self.assertEqual(len(list((self.cache.root / self.scope).glob("*.json"))), 2)

    def test_an_answer_outlives_the_many_that_a_busy_session_completes_after_it(self):
        import os
        base = time.time()
        cache = ReplyCache(Path(self.temp.name), clock=lambda: base)
        requests = ["%064x" % n for n in range(40)]
        for index, request in enumerate(requests):
            self.assertTrue(cache.store(self.scope, request, "m", self.message, []))
            os.utime(cache.path(self.scope, request), (base + index, base + index))
        cache.clock = lambda: base + 40
        self.assertEqual(cache.sweep(), 0)
        for request in requests:
            self.assertIsNotNone(cache.load(self.scope, request, "m"), request)

    def test_bytes_bound_a_session_and_the_cache_oldest_first(self):
        import os
        base = time.time()
        # Every answer here is stored at one instant, so each takes exactly this many bytes.
        size = len(json.dumps({"at": base, "model": "m", "message": self.message, "events": []}))
        cache = ReplyCache(Path(self.temp.name), clock=lambda: base,
                           scope_bytes=3 * size, total_bytes=4 * size)
        first, second = "a" * 64, "b" * 64
        for index in range(5):
            self.assertTrue(cache.store(first, "%064x" % index, "m", self.message, []))
            os.utime(cache.path(first, "%064x" % index), (base + index, base + index))
            cache.prune(cache.root / first)
        kept = sorted(path.stem for path in (cache.root / first).glob("*.json"))
        self.assertEqual(kept, ["%064x" % index for index in (2, 3, 4)])
        for index in range(2):
            self.assertTrue(cache.store(second, "%064x" % index, "m", self.message, []))
            os.utime(cache.path(second, "%064x" % index), (base + 10 + index, base + 10 + index))
        cache.clock = lambda: base + 12
        cache.sweep()
        # Five answers are within their sessions' bounds; the cache holds four: the oldest goes.
        self.assertEqual(sorted(path.stem for path in (cache.root / first).glob("*.json")),
                         ["%064x" % index for index in (3, 4)])
        self.assertEqual(len(list((cache.root / second).glob("*.json"))), 2)
        # An answer larger than what a session may hold is still kept while it is the newest.
        tight = ReplyCache(Path(self.temp.name) / "tight", clock=lambda: self.now[0], scope_bytes=1)
        self.assertTrue(tight.store(first, "c" * 64, "m", self.message, []))
        self.assertIsNotNone(tight.load(first, "c" * 64, "m"))

    def test_keeps_only_recent_answers_and_sweeps_expired_sessions(self):
        for index, request in enumerate(("1" * 64, "2" * 64, "3" * 64)):
            self.assertTrue(self.cache.store(self.scope, request, "m", self.message, []))
            path = self.cache.path(self.scope, request)
            # Distinct modification times make the retention order deterministic.
            import os
            os.utime(path, (time.time() + index, time.time() + index))
            self.cache.prune(path.parent)
        self.assertIsNone(self.cache.load(self.scope, "1" * 64, "m"))
        self.assertIsNotNone(self.cache.load(self.scope, "3" * 64, "m"))
        self.assertEqual(oct(self.cache.path(self.scope, "3" * 64).stat().st_mode & 0o777), "0o600")
        self.now[0] += 61
        self.assertIsNone(self.cache.load(self.scope, "3" * 64, "m"))
        self.cache.clock = lambda: time.time() + 3600
        self.assertEqual(self.cache.sweep(), 1)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
