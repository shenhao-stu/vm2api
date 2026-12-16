"""A conversation the provider refuses outright is closed, and says so.

The provider answered one turn with a 403 ("your account can't receive replies
right now"). Nothing ran. The relay reported it as a request that might have
run ("do not resend"), and the conversation's next request, refused here with
a 503 because the seat was no longer ready, was run by a pool on another
account. A refused conversation now gets a 400 that names the refusal, on this
request and on every later one, before readiness is even looked at.
"""
import http.client
import io
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

import test_native_configuration_channels as channels
import test_native_http as fixtures
from adapter import GUIDANCE, Limits
from native_bridge_session import ContractError, NativeProviderError, NativeRateLimit, ProviderRefusal
from native_channel_store import read_json, write_json
from native_closed_sessions import CODE, ClosedSessions, details, refusal_confirmed, refusal_reason
from native_http import NativeServer, failure_status, provider_refusal
from native_web_search import SearchSession
from test_no_visible_output import StoppedProxy

USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
TEXT = "API Error: Your account can't receive replies from Claude right now."


def refused_turn(native_id, status=403, reason="verification_required"):
    """The CLI's output for a turn the provider refused, as recorded (identifiers removed)."""
    return [
        {"type": "system", "subtype": "status", "status": "requesting", "session_id": native_id},
        {"type": "assistant", "session_id": native_id, "uuid": str(uuid.uuid4()), "error": reason,
         "is_api_error_message": True, "api_error_status": status, "api_error_code": reason,
         "message": {"id": str(uuid.uuid4()), "model": "<synthetic>", "role": "assistant", "type": "message",
                     "stop_reason": "stop_sequence", "stop_sequence": "", "usage": dict(USAGE),
                     "content": [{"type": "text", "text": TEXT}]}},
        {"type": "result", "session_id": native_id, "subtype": "success", "is_error": True,
         "terminal_reason": "api_error", "api_error_status": status, "api_error_code": reason,
         "num_turns": 1, "total_cost_usd": 0, "usage": dict(USAGE), "result": TEXT},
    ]


class Recognition(unittest.TestCase):
    def test_the_recorded_refusal_is_recognised_by_its_own_reason(self):
        _, assistant, result = refused_turn("n")
        self.assertEqual(refusal_reason(assistant), "verification_required")
        self.assertTrue(refusal_confirmed(result))

    def test_a_reason_that_is_not_a_plain_code_is_not_repeated(self):
        _, assistant, _ = refused_turn("n")
        for value in ("Not A Code", "", 7, None, "x" * 80, "https://example.invalid/?org=secret"):
            event = {**assistant, "api_error_code": value, "error": value}
            self.assertEqual(refusal_reason(event), "forbidden", value)
        self.assertEqual(refusal_reason({**assistant, "api_error_code": None}), "verification_required")

    def test_only_a_403_with_nothing_counted_is_a_refusal(self):
        _, assistant, result = refused_turn("n")
        for status in (400, 401, 402, 404, 429, 500, 529, None, "403"):
            self.assertIsNone(refusal_reason({**assistant, "api_error_status": status}), status)
            self.assertFalse(refusal_confirmed({**result, "api_error_status": status}), status)
        counted = {**USAGE, "output_tokens": 3}
        self.assertIsNone(refusal_reason({**assistant, "message": {**assistant["message"], "usage": counted}}))
        self.assertIsNone(refusal_reason({**assistant, "message": {**assistant["message"], "model": "claude-opus-5-5"}}))
        self.assertIsNone(refusal_reason({**assistant, "is_api_error_message": False}))
        self.assertIsNone(refusal_reason({**assistant, "type": "user"}))
        self.assertIsNone(refusal_reason(None))
        self.assertFalse(refusal_confirmed({**result, "usage": counted}))
        self.assertFalse(refusal_confirmed({**result, "is_error": False}))
        self.assertFalse(refusal_confirmed({**result, "terminal_reason": "completed"}))
        self.assertFalse(refusal_confirmed(None))

    def test_details_never_carry_more_than_the_marker_the_status_and_a_code(self):
        self.assertEqual(details("verification_required"),
                         {"session_closed": True, "upstream_status": 403, "upstream_type": "verification_required"})
        for value in ("Bad Reason", None, 3, "https://x"):
            self.assertEqual(details(value)["upstream_type"], "forbidden")

    def test_a_refusal_is_a_400_whatever_else_is_true(self):
        self.assertEqual(failure_status(ProviderRefusal("verification_required"), CODE), 400)
        self.assertEqual(failure_status(ProviderRefusal("verification_required"), CODE, expired=True), 400)
        self.assertEqual(provider_refusal(ProviderRefusal("verification_required")), "verification_required")
        self.assertEqual(provider_refusal(NativeProviderError(403)), "forbidden")
        for other in (NativeProviderError(400), NativeProviderError(429), NativeProviderError(502),
                      NativeRateLimit("claude-opus-5-5"), ContractError("native_api_error"), ValueError()):
            self.assertIsNone(provider_refusal(other), other)

    def test_the_caller_is_told_what_happened_in_a_message_the_gateway_lets_through(self):
        message = CODE + "：" + GUIDANCE[CODE]
        self.assertLessEqual(len(message), 240)
        self.assertNotRegex(message, r"[\x00-\x1f\x7f]")
        self.assertIn("/new", message)


class Reader(unittest.TestCase):
    """What the session's reader makes of the CLI's output for the turn."""
    setUp = channels.ChannelTests.setUp
    tearDown = channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool

    def read(self, make):
        with self.pool.lease("tenant-a", self.body) as active:
            active.process = SimpleNamespace(stdout=io.StringIO(
                "".join(json.dumps(event) + "\n" for event in make(active.native_id))))
            active.read_output()
            active.process = None
            queued = []
            while not active.events.empty():
                queued.append(active.events.get_nowait())
        return [item for item in queued if isinstance(item, Exception)]

    def test_a_confirmed_403_is_the_providers_refusal(self):
        errors = self.read(refused_turn)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ProviderRefusal)
        self.assertEqual(str(errors[0]), CODE)
        self.assertEqual(errors[0].details,
                         {"session_closed": True, "upstream_status": 403, "upstream_type": "verification_required"})

    def test_a_403_the_result_does_not_repeat_stays_an_ordinary_api_error(self):
        def unconfirmed(native_id):
            events = refused_turn(native_id)
            events[2] = {**events[2], "api_error_status": 500}
            return events
        errors = self.read(unconfirmed)
        self.assertEqual([(type(e), str(e)) for e in errors], [(ContractError, "native_api_error")])

    def test_a_403_without_any_result_stays_an_ordinary_api_error(self):
        errors = self.read(lambda native_id: refused_turn(native_id)[:2])
        self.assertEqual([(type(e), str(e)) for e in errors], [(ContractError, "native_api_error")])

    def test_other_statuses_are_reported_as_before(self):
        for status, reason in ((400, "invalid_request_error"), (500, "server_error"), (529, "overloaded_error")):
            errors = self.read(lambda native_id: refused_turn(native_id, status, reason))
            self.assertEqual([(type(e), str(e)) for e in errors], [(ContractError, "native_api_error")], status)

    def test_a_refusal_does_not_leak_into_the_next_turn(self):
        def two_turns(native_id):
            first, second = refused_turn(native_id), refused_turn(native_id, 500, "server_error")
            return first + second
        errors = self.read(two_turns)
        self.assertEqual([type(e) for e in errors], [ProviderRefusal, ContractError])
        self.assertEqual(str(errors[1]), "native_api_error")


class TurnLoop(unittest.TestCase):
    """What the turn's caller is raised when the reader queued a failure."""
    setUp = channels.ChannelTests.setUp
    tearDown = channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool

    def turn(self, failure):
        with self.pool.lease("tenant-a", self.body) as session:
            session.prepare = lambda: None
            session.dispatch_process = StoppedProxy()
            (session.directory / "dispatch").mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / "dispatch/grant.json")
                write_json(session.directory / "dispatch" / (grant["id"] + ".consumed.json"), grant)

            session.dispatch_user_input = dispatch
            session.events.put(failure)
            try:
                list(session.request(self.body))
            except ContractError as error:
                return session, error
        self.fail("the turn did not fail")

    def test_the_refusal_reaches_the_caller_as_itself(self):
        refusal = ProviderRefusal("verification_required")
        session, error = self.turn(refusal)
        self.assertIs(error, refusal)
        self.assertTrue(session.failed)

    def test_any_other_api_error_is_reported_as_before(self):
        _, error = self.turn(ContractError("native_api_error"))
        self.assertEqual((type(error), str(error)), (ContractError, "native_upstream_error_no_replay"))


class SearchFailure(unittest.TestCase):
    def test_a_search_turn_hands_the_refusal_on_unchanged(self):
        session = SearchSession.__new__(SearchSession)
        session.failed, session.close = False, lambda: None
        refusal = ProviderRefusal("verification_required")
        self.assertIs(session.failure(refusal), refusal)
        self.assertTrue(session.failed)


class Store(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "closed-sessions.json"
        self.now = 1_000_000.0
        self.key = "a" * 64

    def store(self, **options):
        return ClosedSessions(self.path, clock=lambda: self.now, **options)

    def test_a_closed_session_stays_closed_across_a_restart(self):
        self.assertIsNone(self.store().get(self.key))
        told = self.store().close(self.key, "verification_required")
        self.assertEqual(told, {"session_closed": True, "upstream_status": 403,
                                "upstream_type": "verification_required"})
        self.assertEqual(self.store().get(self.key), told)
        self.assertIsNone(self.store().get("b" * 64))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_it_opens_again_after_thirty_days(self):
        store = self.store()
        store.close(self.key, "verification_required")
        self.now += 30 * 86400 - 1
        self.assertIsNotNone(store.get(self.key))
        self.now += 1
        self.assertIsNone(store.get(self.key))
        self.assertIsNone(self.store().get(self.key))

    def test_closing_again_keeps_the_first_time(self):
        store = self.store()
        store.close(self.key, "verification_required")
        self.now += 29 * 86400
        store.close(self.key, "forbidden")
        self.now += 2 * 86400
        self.assertIsNone(store.get(self.key))

    def test_the_oldest_give_way_at_the_limit(self):
        store = self.store(limit=3)
        for n in range(5):
            self.now += 1
            store.close(("%x" % n) * 64, "forbidden")
        kept = [n for n in range(5) if self.store(limit=3).get(("%x" % n) * 64)]
        self.assertEqual(kept, [2, 3, 4])

    def test_an_unreadable_or_foreign_file_counts_as_empty_and_is_replaced(self):
        for content in ("", "not json", "[]", '{"sessions": 3}', '{"sessions": {"short": {"at": 1, "reason": "x"}}}',
                        json.dumps({"sessions": {self.key: {"reason": "x"}}})):
            self.path.write_text(content)
            store = self.store()
            self.assertIsNone(store.get(self.key), content)
            store.close("c" * 64, "forbidden")
            self.assertIsNotNone(self.store().get("c" * 64))

    def test_a_key_that_is_not_a_digest_is_not_stored(self):
        store = self.store()
        self.assertEqual(store.close("../../etc/passwd", "forbidden")["session_closed"], True)
        self.assertFalse(self.path.exists())
        self.assertIsNone(store.get("../../etc/passwd"))

    def test_a_directory_that_cannot_be_written_still_closes_for_this_process(self):
        store = ClosedSessions(Path(self.temp.name) / "file-not-dir" / "closed.json", clock=lambda: self.now)
        (Path(self.temp.name) / "file-not-dir").write_text("x")
        store.close(self.key, "forbidden")
        self.assertIsNotNone(store.get(self.key))


class RefusingSession(fixtures.FixtureSession):
    """A turn the provider refuses after the dispatch, like the recorded one."""
    error = None

    def request(self, body):
        (self.directory / "dispatch" / (str(uuid.uuid4()) + ".consumed.json")).write_text("{}")
        raise type(self).error
        yield


class OverHttp(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.created = []
        self.refuse = None
        self.health = fixtures.Health()
        self.start()
        self.addCleanup(self.temp.cleanup)

    def start(self):
        def factory(path, body):
            kind = fixtures.FixtureSession
            if self.refuse is not None:
                kind = type("Refusing", (RefusingSession,), {"error": self.refuse})
            session = kind(path, body)
            self.created.append(session)
            return session

        self.server = NativeServer(("127.0.0.1", 0), self.health, "k" * 40, self.root, factory,
                                   limits=Limits(models=("claude-sonnet-5-5",), concurrency=2), recover=factory)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def tearDown(self):
        self.stop()

    def body(self, session=None, text="fixture", **changes):
        return {"model": "claude-sonnet-5-5", "max_tokens": 64, "stream": True,
                "metadata": {"user_id": session or str(uuid.uuid4())},
                "messages": [{"role": "user", "content": text}], **changes}

    def post(self, body):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/messages", json.dumps(body),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40})
        response = connection.getresponse()
        raw = response.read()
        return response.status, (json.loads(raw) if response.status != 200 else raw)

    def audit(self):
        return [json.loads(line) for line in (self.root / "audit.jsonl").read_text().splitlines()
                if json.loads(line).get("operation") == "messages"]

    CLOSED = {"session_closed": True, "upstream_status": 403, "upstream_type": "verification_required"}

    def assert_closed(self, answer, reason="verification_required"):
        status, document = answer
        self.assertEqual(status, 400)
        self.assertEqual(document["type"], "error")
        self.assertEqual(document["error"]["code"], CODE)
        self.assertEqual(document["error"]["message"], CODE + "：" + GUIDANCE[CODE])
        self.assertEqual(document["error"]["details"], {**self.CLOSED, "upstream_type": reason})

    def test_the_refused_request_says_so_and_closes_the_conversation(self):
        session = str(uuid.uuid4())
        self.refuse = ProviderRefusal("verification_required")
        self.assert_closed(self.post(self.body(session)))
        self.refuse = None
        launched = len(self.created)
        # The same request again, another request of the conversation, another shape of it.
        self.assert_closed(self.post(self.body(session)))
        self.assert_closed(self.post(self.body(session, "something else entirely")))
        self.assert_closed(self.post(self.body(session, stream=False)))
        self.assertEqual(len(self.created), launched)
        rows = self.audit()
        self.assertEqual([(r["status"], r["error"], r.get("session_closed")) for r in rows],
                         [(400, CODE, True)] * 4)
        self.assertEqual(rows[0]["upstream_error"], self.CLOSED)
        self.assertNotIn("no_replay", rows[0])
        self.assertNotIn("native_error", rows[0])
        self.assertEqual([r.get("attempts") for r in rows[1:]], [0, 0, 0])

    def test_other_conversations_are_served_again_once_the_seat_takes_turns(self):
        session = str(uuid.uuid4())
        self.refuse = ProviderRefusal("verification_required")
        self.assert_closed(self.post(self.body(session)))
        self.refuse = None
        self.server.refusals.until = None  # the hold is test_refusal_hold's subject
        self.assertEqual(self.post(self.body())[0], 200)
        self.assertEqual(self.post(self.body())[0], 200)
        self.assert_closed(self.post(self.body(session, "the refused one stays closed")))

    def test_a_closed_conversation_is_answered_400_even_when_the_seat_is_not_ready(self):
        session = str(uuid.uuid4())
        self.refuse = ProviderRefusal("verification_required")
        self.assert_closed(self.post(self.body(session)))
        self.refuse = None
        self.server.refusals.until = None
        self.health.failed_health_checks = lambda: ["native_unavailable", "native_account_needs_review"]
        # Any other conversation gets the 503 that lets a pool use another account.
        status, document = self.post(self.body())
        self.assertEqual((status, document["error"]["code"]), (503, "native_not_ready"))
        # The refused one does not.
        self.assert_closed(self.post(self.body(session, "next request of the same conversation")))

    def test_it_stays_closed_after_the_worker_restarts(self):
        session = str(uuid.uuid4())
        self.refuse = ProviderRefusal("verification_required")
        self.assert_closed(self.post(self.body(session)))
        self.refuse = None
        self.stop()
        self.start()
        launched = len(self.created)
        self.assert_closed(self.post(self.body(session)))
        self.assertEqual(len(self.created), launched)
        self.assertEqual(self.post(self.body())[0], 200)

    def test_a_403_seen_by_the_dispatch_receipt_closes_it_too(self):
        session = str(uuid.uuid4())
        self.refuse = NativeProviderError(403)
        self.assert_closed(self.post(self.body(session)), "forbidden")
        self.refuse = None
        self.assert_closed(self.post(self.body(session)), "forbidden")

    def test_other_upstream_failures_keep_their_codes_and_close_nothing(self):
        for error, code in ((NativeProviderError(500), "native_request_consumed_no_replay"),
                            (ContractError("native_upstream_error_no_replay"), "native_request_consumed_no_replay"),
                            (ContractError("native_stream_incomplete"), "native_request_consumed_no_replay")):
            session = str(uuid.uuid4())
            self.refuse = error
            status, document = self.post(self.body(session))
            self.assertEqual((status, document["error"]["code"]), (400, code), error)
            self.assertNotIn("session_closed", document["error"].get("details", {}))
            self.refuse = None
            self.assertIsNone(self.server.closed.get(self.audit()[-1]["session_pool_key"]))
        self.assertFalse((self.root / "closed-sessions.json").exists())

    def test_the_health_answer_does_not_change(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/healthz")
        health = json.loads(connection.getresponse().read())
        self.assertNotIn("closed", json.dumps(health))


if __name__ == "__main__":
    unittest.main()
