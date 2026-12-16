"""A conversation longer than the model takes is told so in the provider's words.

The provider refused one turn with "prompt is too long: N tokens > M maximum".
The relay reported it as a request that might have run ("do not resend"), so
Claude Code did not compact the conversation: it was sent again 28 times in 14
minutes and never went on. The caller now gets the provider's sentence, and so
does a repeat of the same request, without another dispatch.
"""
import tempfile
import unittest
import uuid
from pathlib import Path

import test_native_configuration_channels as channels
import test_provider_refusal_closes_session as refusals
from native_bridge_session import ContractError, PromptTooLong
from native_prompt_limit import CODE, LOG_BYTES, WORDS, LongPrompts, prompt_refused, provider_words
from native_web_search import SearchSession

SAID = "prompt is too long: 1154536 tokens > 1000000 maximum"
LOGGED = ('2026-12-16T05:23:40.101Z [ERROR] API error (attempt 1/11): 400 {"type":"error","error":'
          '{"type":"invalid_request_error","message":"%s"},"request_id":"req_x"}\n')
TEXT = "Prompt is too long · automatic compaction failed: try /compact"


def too_long_turn(native_id):
    """The CLI's output for a turn refused for its length, as recorded (identifiers removed)."""
    events = refusals.refused_turn(native_id, 400, "invalid_request")
    events[1].pop("api_error_code")
    events[1]["message"]["content"] = [{"type": "text", "text": TEXT}]
    events[2].pop("api_error_code")
    events[2].update(terminal_reason="prompt_too_long", result=TEXT)
    return events


class Recognition(unittest.TestCase):
    def test_the_recorded_turn_is_recognised(self):
        self.assertTrue(prompt_refused(too_long_turn("n")[1]))

    def test_nothing_else_is(self):
        event = too_long_turn("n")[1]
        message = event["message"]
        counted = {**message["usage"], "output_tokens": 3}
        for other in (
            None, [], {}, {**event, "type": "user"}, {**event, "error": "server_error"},
            {**event, "is_api_error_message": False}, {**event, "message": None},
            {**event, "message": {**message, "model": "claude-opus-5-5"}},
            {**event, "message": {**message, "usage": counted}},
            {**event, "message": {**message, "usage": {**message["usage"], "input_tokens": 9}}},
            {**event, "message": {**message, "usage": None}},
            {**event, "message": {**message, "content": []}},
            {**event, "message": {**message, "content": "Prompt is too long"}},
            {**event, "message": {**message, "content": [{"type": "text", "text": "API Error: Prompt is too long"}]}},
        ):
            self.assertFalse(prompt_refused(other), other)
        self.assertFalse(prompt_refused(refusals.refused_turn("n")[1]))


class Words(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / "debug.log"

    def test_the_sentence_is_taken_from_the_cli_log_and_nothing_else(self):
        self.log.write_text("private line\n" + LOGGED % SAID + "another private line\n")
        self.assertEqual(provider_words(self.log), SAID)

    def test_the_last_one_counts(self):
        self.log.write_text(LOGGED % "prompt is too long: 7 tokens > 5 maximum" + LOGGED % SAID)
        self.assertEqual(provider_words(self.log), SAID)

    def test_a_sentence_outside_the_provider_error_is_not_taken(self):
        for text in (SAID, '"message":"%s"' % SAID, LOGGED % (SAID + " private"), LOGGED % "prompt is too long: x tokens"):
            self.log.write_text(text)
            self.assertEqual(provider_words(self.log), WORDS, text)

    def test_only_the_end_of_a_long_log_is_read(self):
        self.log.write_text(LOGGED % SAID + "x" * LOG_BYTES)
        self.assertEqual(provider_words(self.log), WORDS)
        self.log.write_text("x" * LOG_BYTES + LOGGED % SAID)
        self.assertEqual(provider_words(self.log), SAID)

    def test_without_a_readable_log_the_known_part_is_said(self):
        self.assertEqual(provider_words(None), WORDS)
        self.assertEqual(provider_words(self.log), WORDS)
        self.assertEqual(provider_words(self.temp.name), WORDS)


class Memory(unittest.TestCase):
    def test_it_is_bound_to_the_session_the_model_and_the_request(self):
        said = LongPrompts()
        said.remember("a", "opus", "r", SAID)
        self.assertEqual(said.get("a", "opus", "r"), SAID)
        for other in (("b", "opus", "r"), ("a", "sonnet", "r"), ("a", "opus", "s")):
            self.assertIsNone(said.get(*other), other)

    def test_the_oldest_give_way(self):
        said = LongPrompts(limit=2)
        for request in "123":
            said.remember("a", "opus", request, request)
        self.assertEqual([said.get("a", "opus", request) for request in "123"], [None, "2", "3"])


class Reader(unittest.TestCase):
    setUp = channels.ChannelTests.setUp
    tearDown = channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool
    read = refusals.Reader.read

    def test_the_turn_is_reported_as_too_long(self):
        error, = self.read(too_long_turn)
        self.assertEqual((type(error), str(error), error.words), (PromptTooLong, CODE, WORDS))

    def test_a_result_that_does_not_confirm_it_leaves_an_ordinary_api_error(self):
        def unconfirmed(native_id):
            events = too_long_turn(native_id)
            events[2] = {**events[2], "is_error": False}
            return events
        for make in (unconfirmed, lambda native_id: too_long_turn(native_id)[:2]):
            self.assertEqual([(type(e), str(e)) for e in self.read(make)], [(ContractError, "native_api_error")])

    def test_it_does_not_leak_into_the_next_turn(self):
        errors = self.read(lambda native_id: too_long_turn(native_id)
                           + refusals.refused_turn(native_id, 500, "server_error"))
        self.assertEqual([(type(e), str(e)) for e in errors],
                         [(PromptTooLong, CODE), (ContractError, "native_api_error")])


class TurnLoop(unittest.TestCase):
    setUp = channels.ChannelTests.setUp
    tearDown = channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool
    turn = refusals.TurnLoop.turn

    def test_it_reaches_the_caller_as_itself(self):
        refusal = PromptTooLong(SAID)
        session, error = self.turn(refusal)
        self.assertIs(error, refusal)
        self.assertTrue(session.failed)

    def test_the_compacted_conversation_goes_on_and_the_long_one_is_not_dispatched_again(self):
        session, _ = self.turn(PromptTooLong(SAID))
        session.dispatch_process = None
        with self.assertRaisesRegex(ContractError, "^native_request_consumed_no_replay$"):
            with self.pool.lease("tenant-a", self.body):
                self.fail("the refused request ran again")
        compacted = {**self.body, "messages": [{"role": "user", "content": "summary of the conversation so far"}]}
        with self.pool.lease("tenant-a", compacted) as fresh:
            self.assertNotEqual(fresh.directory, session.directory)
            self.assertFalse(fresh.failed)

    def test_a_search_turn_hands_it_on_unchanged(self):
        session = SearchSession.__new__(SearchSession)
        session.failed, session.close = False, lambda: None
        refusal = PromptTooLong(SAID)
        self.assertIs(session.failure(refusal), refusal)


class OverHttp(unittest.TestCase):
    setUp = refusals.OverHttp.setUp
    tearDown = refusals.OverHttp.tearDown
    stop = refusals.OverHttp.stop
    body = refusals.OverHttp.body
    post = refusals.OverHttp.post
    audit = refusals.OverHttp.audit
    start = refusals.OverHttp.start

    def refused(self, body, words=SAID):
        self.refuse = PromptTooLong(words)
        answer = self.post(body)
        self.refuse = None
        return answer

    def spent(self, body, code="native_request_consumed_no_replay"):
        """The same request once its turn is spent, as the pool refuses it."""
        lease, self.server.pool.lease = self.server.pool.lease, lambda *a, **k: (_ for _ in ()).throw(ContractError(code))
        try:
            return self.post(body)
        finally:
            self.server.pool.lease = lease

    def assert_told(self, answer, words=SAID):
        status, document = answer
        self.assertEqual((status, document["type"], document["error"]["code"]), (400, "error", CODE))
        self.assertEqual(document["error"]["message"], words)
        self.assertNotIn("no_replay", str(document))

    def test_the_caller_reads_the_providers_sentence(self):
        self.assert_told(self.refused(self.body()))
        row, = self.audit()
        self.assertEqual((row["status"], row["error"], row["prompt_limit"], row["attempts"]), (400, CODE, SAID, 1))
        self.assertNotIn("no_replay", row)
        self.assertNotIn("session_closed", row)

    def test_a_request_without_streaming_reads_it_too(self):
        self.assert_told(self.refused(self.body(stream=False)))

    def test_a_repeat_is_told_the_same_without_a_dispatch(self):
        body = self.body()
        self.refused(body)
        launched = len(self.created)
        self.assert_told(self.spent(body))
        self.assert_told(self.spent({**body, "stream": False}))
        self.assertEqual(len(self.created), launched)
        self.assertEqual([row["attempts"] for row in self.audit()], [1, 0, 0])
        self.assertFalse([row for row in self.audit() if "no_replay" in row or row["prompt_limit"] != SAID])

    def test_any_other_spent_request_is_reported_as_before(self):
        session = str(uuid.uuid4())
        body = self.body(session)
        self.assertEqual(self.spent(body)[1]["error"]["code"], "native_request_consumed_no_replay")
        self.refused(body)
        for other in (self.body(session, "another request"), self.body()):
            status, document = self.spent(other)
            self.assertEqual((status, document["error"]["code"]), (400, "native_request_consumed_no_replay"))
            self.assertIn("native_request_consumed_no_replay", document["error"]["message"])

    def test_only_a_spent_request_is_answered_from_memory(self):
        body = self.body()
        self.refused(body)
        self.assertNotEqual(self.spent(body, "native_session_evidence_unknown")[1]["error"]["code"], CODE)

    def test_the_conversation_stays_open(self):
        session = str(uuid.uuid4())
        self.refused(self.body(session))
        key = self.audit()[-1]["session_pool_key"]
        self.assertIsNone(self.server.closed.get(key))
        self.assertIsNone(self.server.refusals.until)
        self.assertFalse((self.root / "closed-sessions.json").exists())


if __name__ == "__main__":
    unittest.main()
