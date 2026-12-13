"""An answer that shows nothing but thinking must not break the next turn.

The native CLI treats a completed answer without visible output as its own
problem: it adds "[Your previous response had no visible output ...]" and sends
a second request. The relay's one-dispatch guard refuses that request, and the
refusal used to sit in the resident CLI's event queue until the caller's next
turn read it and failed with native_dispatch_retry_denied_no_replay (observed
2026-12-13 on 34059; the CLI's own retry appears in 14 retained production
sessions). The CLI is now retired at such an answer, like after max_tokens,
and the conversation resumes from its verified checkpoint.
"""
import io
import threading
import time
import unittest
import uuid
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, visible_output
from native_channel_store import read_json, write_json


def answer(message_id, blocks, stop_reason='end_turn'):
    events = [{'type': 'message_start', 'message': {
        'id': message_id, 'type': 'message', 'role': 'assistant', 'model': 'opus', 'content': [],
        'stop_reason': None, 'usage': {'input_tokens': 7, 'output_tokens': 0}}}]
    for index, block in enumerate(blocks):
        kind = block['type']
        start = {'thinking': {'type': 'thinking', 'thinking': '', 'signature': ''},
                 'text': {'type': 'text', 'text': ''}}[kind]
        events.append({'type': 'content_block_start', 'index': index, 'content_block': start})
        events.append({'type': 'content_block_delta', 'index': index,
                       'delta': {'type': kind + '_delta', kind: block[kind]}})
        events.append({'type': 'content_block_stop', 'index': index})
    events += [{'type': 'message_delta', 'delta': {'stop_reason': stop_reason}, 'usage': {'output_tokens': 3}},
               {'type': 'message_stop'}]
    return events


class NoVisibleOutput(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def turn(self, blocks, stop_reason='end_turn'):
        closed = []
        with self.pool.lease('tenant-a', self.body) as session:
            session.prepare = lambda: None
            message_id = 'msg_' + uuid.uuid4().hex
            # The CLI names an answer in its transcript only once a block of it is complete.
            if blocks:
                session.assistants[message_id] = str(uuid.uuid4())
            session.dispatch_process = Mock(poll=lambda: None)
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)

            session.dispatch_user_input = dispatch
            session.close = lambda graceful=False: closed.append(graceful)
            for event in answer(message_id, blocks, stop_reason):
                session.events.put(event)
            delivered = list(session.request(self.body))
            session.dispatch_process = None
            state = read_json(session.directory / 'continuation.json')
            claim = read_json(next((session.directory / 'caller-grants').glob('*.json')))
            suspended = session.suspended
            # The pool retires a suspended session when its lease ends.
            session.close = lambda graceful=False: None
        return delivered, closed, suspended, state, claim

    def test_thinking_only_answer_is_delivered_and_its_cli_retired(self):
        for blocks in ([{'type': 'thinking', 'thinking': 'only this'}],
                       [{'type': 'thinking', 'thinking': 'then blank'}, {'type': 'text', 'text': '  \n'}]):
            self.body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
            delivered, closed, suspended, state, claim = self.turn(blocks)
            with self.subTest(blocks=[b['type'] for b in blocks]):
                self.assertEqual(delivered[-1]['type'], 'message_stop')
                self.assertEqual((closed, suspended), ([True], True))
                # The turn itself completed: its checkpoint and claim are those of any answer.
                self.assertEqual((state['status'], claim['state']), ('idle', 'complete'))

    def next_turn_import(self, blocks):
        """What the following turn would import, for a relay that may import history."""
        self.body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
        delivered, *_ = self.turn(blocks)
        content = []
        for event in delivered:
            if event['type'] == 'content_block_start':
                content.append(dict(event['content_block']))
            elif event['type'] == 'content_block_delta':
                kind = event['delta']['type'].removesuffix('_delta')
                content[event['index']][kind] += event['delta'][kind]
        follow = {**self.body, 'messages': self.body['messages'] + [
            {'role': 'assistant', 'content': content}, {'role': 'user', 'content': 'and then?'}]}
        with self.pool.lease('tenant-a', follow) as session:
            session.close = lambda graceful=False: None
            profile, session.history_profile = session.history_profile, None
            without = session.continuation_import(follow)
            session.history_profile = profile or self.root / 'profile'
            return without, session.continuation_import(follow)

    def test_the_turn_after_a_thinking_only_answer_continues_from_the_callers_history(self):
        # The CLI has no resume point at such an answer, so a native resume cannot work.
        without, imported = self.next_turn_import([{'type': 'thinking', 'thinking': 'only this'}])
        self.assertIsNone(without)  # a relay that may not import keeps its old path
        prefix, tail = imported
        # The only answer so far showed nothing: both user turns are the conversation's first turn.
        self.assertEqual(prefix, [])
        self.assertEqual(tail, [{'type': 'text', 'text': 'auxiliary query'}, {'type': 'text', 'text': 'and then?'}])

    def test_the_turn_after_a_visible_answer_resumes_its_own_transcript(self):
        self.assertEqual(self.next_turn_import([{'type': 'thinking', 'thinking': 'first'},
                                                {'type': 'text', 'text': 'the answer'}]), (None, None))

    def test_a_visible_answer_keeps_its_cli(self):
        delivered, closed, suspended, state, claim = self.turn(
            [{'type': 'thinking', 'thinking': 'first'}, {'type': 'text', 'text': 'the answer'}])
        self.assertEqual((closed, suspended), ([], False))
        self.assertEqual((state['status'], claim['state']), ('idle', 'complete'))

    def test_max_tokens_still_retires_the_cli(self):
        _, closed, suspended, _, _ = self.turn([{'type': 'text', 'text': 'cut off'}], 'max_tokens')
        self.assertEqual((closed, suspended), ([True], True))

    def test_what_counts_as_visible(self):
        self.assertFalse(visible_output([]))
        self.assertFalse(visible_output([{'type': 'thinking', 'thinking': 'x'},
                                         {'type': 'redacted_thinking', 'data': 'y'},
                                         {'type': 'text', 'text': ' \n\t'}]))
        self.assertTrue(visible_output([{'type': 'text', 'text': 'x'}]))
        self.assertTrue(visible_output([{'type': 'tool_use', 'id': 't', 'name': 'n', 'input': {}}]))



class StoppedProxy:
    """A dispatch proxy that is gone once the session has terminated it."""
    stdout = None

    def __init__(self):
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def wait(self, timeout=None):
        return 0


class NoBlockAtAll(unittest.TestCase):
    """An answer without a single block is complete, although nothing can resume at it.

    Production 2026-12-13 20:42-20:43: one max_tokens=1 request streamed
    message_start, message_delta(max_tokens) and message_stop, and no assistant
    line, on 34059, 34060, 34053 and 33871 in turn. Each relay waited five
    seconds for a UUID its stopped CLI could no longer report, then failed the
    paid turn with native_channel_evidence_unknown, and the pool gave the same
    request to the next account.
    """
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def empty_turn(self, body, stop_reason, blocks=()):
        with self.pool.lease('tenant-a', body) as session:
            session.prepare = lambda: None
            session.dispatch_process = proxy = StoppedProxy()
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)

            session.dispatch_user_input = dispatch
            for event in answer('msg_' + uuid.uuid4().hex, list(blocks), stop_reason):
                session.events.put(event)
            started = time.monotonic()
            delivered = list(session.request(body))
            elapsed = time.monotonic() - started
            self.assertFalse(proxy.running)
        return session, delivered, elapsed

    def test_it_is_delivered_at_once_and_its_request_stays_consumed(self):
        for stop_reason in ('max_tokens', 'end_turn'):
            body = {**self.body, 'max_tokens': 1, 'metadata': {'user_id': str(uuid.uuid4())}}
            with self.subTest(stop_reason=stop_reason):
                session, delivered, elapsed = self.empty_turn(body, stop_reason)
                self.assertEqual([e['type'] for e in delivered],
                                 ['message_start', 'message_delta', 'message_stop'])
                self.assertEqual(delivered[1]['delta']['stop_reason'], stop_reason)
                # No waiting for a line the CLI never writes.
                self.assertLess(elapsed, 2)
                claim = read_json(next((session.directory / 'caller-grants').glob('*.json')))
                self.assertEqual(claim['state'], 'complete')
                self.assertEqual(claim['terminal_usage'], {'input_tokens': 7, 'output_tokens': 3})
                # A paid terminal, but no history boundary anything could resume or branch from.
                self.assertEqual(claim['pending_ids'], [])
                self.assertNotIn('history_length', claim)
                self.assertNotIn('completed_checkpoint', claim)
                self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'failed')
                self.assertTrue((session.directory / 'local-closure.json').exists())
                # The pool retired it when the lease ended.
                self.assertNotIn(session.directory.name, self.pool.entries)
                with self.assertRaisesRegex(ContractError, '^native_request_consumed_no_replay$'):
                    with self.pool.lease('tenant-a', body):
                        self.fail('the same request was leased again')

    def test_the_next_turn_continues_in_a_new_channel_from_the_callers_history(self):
        body = {**self.body, 'max_tokens': 1}
        session, delivered, _ = self.empty_turn(body, 'max_tokens')
        follow = {**body, 'max_tokens': 64, 'messages': body['messages'] + [
            {'role': 'assistant', 'content': '(no content)'}, {'role': 'user', 'content': 'and then?'}]}
        for pool in ('same worker', 'after a restart'):
            with self.subTest(pool=pool):
                with self.pool.lease('tenant-a', follow) as continued:
                    self.assertNotEqual(continued.directory, session.directory)
                    self.assertFalse(continued.failed)
                    self.assertEqual(read_json(continued.directory / 'continuation.json')['status'], 'prepared')
                self.pool.close()
                self.pool = self.new_pool()

    def test_the_conversation_beside_it_is_not_disturbed(self):
        """The probe shared its caller session with a conversation on another model."""
        main = {**self.body, 'model': 'sonnet', 'messages': [{'role': 'user', 'content': 'main query'}]}
        with self.pool.lease('tenant-a', main) as active:
            history = self.completed(active, main)
        self.empty_turn({**self.body, 'max_tokens': 1}, 'max_tokens')
        following = {**main, 'messages': history + [{'role': 'user', 'content': 'continue'}]}
        with self.pool.lease('tenant-a', following) as resumed:
            self.assertIs(resumed, active)
            self.assertIsNone(resumed.continuation_import(following))

    def test_an_answer_the_cli_did_not_name_is_delivered_the_same_way(self):
        """Blocks without the CLI's line for them: the wait ends with the reader, not after five seconds."""
        body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
        session, delivered, elapsed = self.empty_turn(
            body, 'end_turn', [{'type': 'text', 'text': 'an answer'}])
        self.assertEqual(delivered[-1]['type'], 'message_stop')
        self.assertLess(elapsed, 2)
        self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'failed')
        self.assertEqual(read_json(next((session.directory / 'caller-grants').glob('*.json')))['state'],
                         'complete')

    def test_pending_tools_are_never_completed_without_their_resume_point(self):
        body = {**self.body, 'tools': [{'name': 'Bash', 'input_schema': {'type': 'object'}}],
                'metadata': {'user_id': str(uuid.uuid4())}}
        with self.pool.lease('tenant-a', body) as session:
            session.prepare = lambda: None
            session.dispatch_process = StoppedProxy()
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)

            session.dispatch_user_input = dispatch
            for event in [
                    {'type': 'message_start', 'message': {
                        'id': 'msg_tool', 'type': 'message', 'role': 'assistant', 'model': 'opus',
                        'content': [], 'stop_reason': None, 'usage': {'input_tokens': 7, 'output_tokens': 0}}},
                    {'type': 'content_block_start', 'index': 0, 'content_block': {
                        'type': 'tool_use', 'id': 'toolu_1', 'name': 'mcp__caller__Bash', 'input': {}}},
                    {'type': 'content_block_delta', 'index': 0,
                     'delta': {'type': 'input_json_delta', 'partial_json': '{}'}},
                    {'type': 'content_block_stop', 'index': 0},
                    {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 3}},
                    {'type': 'message_stop'}]:
                session.events.put(event)
            with self.assertRaisesRegex(ContractError, '^native_channel_evidence_unknown$'):
                list(session.request(body))
            if session.tool_timer:
                session.tool_timer.cancel()


class ResumePointWait(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def test_it_ends_when_the_reader_does(self):
        with self.pool.lease('tenant-a', self.body) as session:
            release = threading.Event()

            def reader():
                release.wait(5)
                # What read_output() does on its way out.
                with session.assistant_ready:
                    session.ended_reader = threading.current_thread()
                    session.assistant_ready.notify_all()
                release.clear()
                release.wait(5)  # still alive, like a thread inside its finally block

            session.reader = threading.Thread(target=reader, daemon=True)
            session.reader.start()
            threading.Timer(.2, release.set).start()
            started = time.monotonic()
            self.assertIsNone(session.resume_point('msg_never'))
            self.assertLess(time.monotonic() - started, 2)
            release.set()
            session.reader.join(2)
            session.reader = None

    def test_it_takes_a_uuid_that_arrives_while_the_reader_runs(self):
        with self.pool.lease('tenant-a', self.body) as session:
            stop = threading.Event()
            session.reader = threading.Thread(target=stop.wait, args=(5,), daemon=True)
            session.reader.start()

            def report():
                with session.assistant_ready:
                    session.assistants['msg_late'] = 'uuid-late'
                    session.assistant_ready.notify_all()

            threading.Timer(.2, report).start()
            self.assertEqual(session.resume_point('msg_late'), 'uuid-late')
            stop.set()
            session.reader.join(2)
            session.reader = None

    def test_the_real_reader_announces_its_end(self):
        with self.pool.lease('tenant-a', self.body) as session:
            session.process = Mock(stdout=io.StringIO(''))
            session.reader = threading.Thread(target=session.read_output, daemon=True)
            session.reader.start()
            session.reader.join(2)
            self.assertIs(session.ended_reader, session.reader)
            self.assertIsNone(session.events.get(timeout=1))
            session.process = session.reader = None


if __name__ == '__main__':
    unittest.main()
