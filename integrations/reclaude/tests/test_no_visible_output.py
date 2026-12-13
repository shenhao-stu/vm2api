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
import unittest
import uuid
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from native_bridge_session import visible_output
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
                       [{'type': 'thinking', 'thinking': 'then blank'}, {'type': 'text', 'text': '  \n'}],
                       []):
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


if __name__ == '__main__':
    unittest.main()
