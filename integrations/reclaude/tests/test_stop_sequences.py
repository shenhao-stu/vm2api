"""Stop sequences end an answer where it leaves the relay; `fallbacks` is accepted.

Production 2026-12-13 20:13-20:46 (claude-cli 2.1.345, four seats): the client's
permission classifier sends one large user message with `stop_sequences`, and
its main loop sometimes adds `fallbacks`. Both were refused before anything ran
with unsupported_request_parameter, 21 times in half an hour.
"""
import unittest
import uuid

import test_native_configuration_channels as fixtures
from native_bridge_session import (ContractError, StopSequences, configuration, native_options,
                                   signature, stop_sequences)
from native_channel_store import read_json, write_json
from test_no_visible_output import StoppedProxy


def start(message_id='msg_fixture'):
    return {'type': 'message_start', 'message': {
        'id': message_id, 'type': 'message', 'role': 'assistant', 'model': 'opus', 'content': [],
        'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 7, 'output_tokens': 0}}}


def text_block(index, *pieces):
    return ([{'type': 'content_block_start', 'index': index, 'content_block': {'type': 'text', 'text': ''}}]
            + [{'type': 'content_block_delta', 'index': index, 'delta': {'type': 'text_delta', 'text': piece}}
               for piece in pieces]
            + [{'type': 'content_block_stop', 'index': index}])


def thinking_block(index, thought):
    return [{'type': 'content_block_start', 'index': index,
             'content_block': {'type': 'thinking', 'thinking': '', 'signature': ''}},
            {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'thinking_delta', 'thinking': thought}},
            {'type': 'content_block_stop', 'index': index}]


def tool_block(index, tool_id='toolu_1'):
    return [{'type': 'content_block_start', 'index': index, 'content_block': {
                'type': 'tool_use', 'id': tool_id, 'name': 'mcp__caller__Bash', 'input': {}}},
            {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'input_json_delta', 'partial_json': '{}'}},
            {'type': 'content_block_stop', 'index': index}]


def end(stop_reason='end_turn'):
    return [{'type': 'message_delta', 'delta': {'stop_reason': stop_reason, 'stop_sequence': None},
             'usage': {'output_tokens': 9}}, {'type': 'message_stop'}]


def passed(sequences, events):
    stops = StopSequences(tuple(sequences))
    return stops, [out for event in events for out in stops.events(event)]


def delivered_text(events):
    return ''.join(e['delta']['text'] for e in events
                   if e['type'] == 'content_block_delta' and e['delta']['type'] == 'text_delta')


class Filter(unittest.TestCase):
    def test_an_answer_without_the_sequence_is_delivered_whole(self):
        events = [start()] + text_block(0, 'no ', 'stop <', 'here') + end()
        stops, out = passed(['</block>'], events)
        self.assertIsNone(stops.matched)
        self.assertEqual(delivered_text(out), 'no stop <here')
        self.assertEqual(out[-2:], end())
        # Every block is opened and closed exactly once.
        self.assertEqual([e['type'] for e in out if e['type'] != 'content_block_delta'],
                         ['message_start', 'content_block_start', 'content_block_stop',
                          'message_delta', 'message_stop'])

    def test_the_answer_ends_before_the_sequence_and_says_which(self):
        events = [start()] + text_block(0, '<block>yes</block> and more', ' text') + end()
        stops, out = passed(['</block>'], events)
        self.assertEqual(delivered_text(out), '<block>yes')
        self.assertEqual([e['type'] for e in out],
                         ['message_start', 'content_block_start', 'content_block_delta',
                          'content_block_stop', 'message_delta', 'message_stop'])
        self.assertEqual(out[-2]['delta'], {'stop_reason': 'stop_sequence', 'stop_sequence': '</block>'})
        # The provider counted everything the model wrote.
        self.assertEqual(out[-2]['usage'], {'output_tokens': 9})

    def test_a_sequence_split_across_deltas_never_leaks_its_beginning(self):
        for pieces in (['yes</bl', 'ock>tail'], ['yes<', '/', 'block', '>'], ['yes', '</block', '>']):
            with self.subTest(pieces=pieces):
                _, out = passed(['</block>'], [start()] + text_block(0, *pieces) + end())
                self.assertEqual(delivered_text(out), 'yes')
                self.assertEqual(out[-2]['delta']['stop_reason'], 'stop_sequence')

    def test_text_that_only_began_like_the_sequence_is_delivered_in_order(self):
        _, out = passed(['</block>'], [start()] + text_block(0, 'a</bl', 'a</b', 'x') + end())
        self.assertEqual(delivered_text(out), 'a</bla</bx')
        self.assertEqual(out[-2]['delta']['stop_reason'], 'end_turn')

    def test_the_earliest_sequence_wins(self):
        stops, out = passed(['STOP', 'END'], [start()] + text_block(0, 'one END two STOP') + end())
        self.assertEqual((delivered_text(out), stops.matched), ('one ', 'END'))
        # At the same place, the caller's order decides.
        stops, _ = passed(['ab', 'abc'], [start()] + text_block(0, 'xabc') + end())
        self.assertEqual(stops.matched, 'ab')

    def test_only_text_is_matched_and_nothing_follows_the_cut(self):
        events = ([start()] + thinking_block(0, 'thinking about STOP') + text_block(1, 'STOP right away')
                  + tool_block(2) + text_block(3, 'later') + end('tool_use'))
        stops, out = passed(['STOP'], events)
        self.assertEqual(stops.matched, 'STOP')
        self.assertEqual([(e['type'], e.get('index')) for e in out],
                         [('message_start', None), ('content_block_start', 0), ('content_block_delta', 0),
                          ('content_block_stop', 0), ('content_block_start', 1), ('content_block_stop', 1),
                          ('message_delta', None), ('message_stop', None)])
        self.assertEqual(out[2]['delta']['thinking'], 'thinking about STOP')
        self.assertEqual(out[-2]['delta']['stop_reason'], 'stop_sequence')


class Contract(unittest.TestCase):
    body = {'model': 'opus', 'max_tokens': 64, 'messages': [{'role': 'user', 'content': 'classify'}],
            'metadata': {'user_id': str(uuid.uuid4())}}

    def test_accepted_shapes(self):
        self.assertEqual(stop_sequences(self.body), ())
        self.assertEqual(stop_sequences({**self.body, 'stop_sequences': []}), ())
        self.assertEqual(stop_sequences({**self.body, 'stop_sequences': ['</block>', '\n\nHuman:']}),
                         ('</block>', '\n\nHuman:'))
        native_options({**self.body, 'stop_sequences': ['</block>']})

    def test_rejected_shapes(self):
        for value in ('</block>', [''], ['  \n'], [1], ['x' * 257], ['s'] * 17, {'a': 1}):
            with self.subTest(value=value), self.assertRaisesRegex(ContractError, '^unsupported_stop_sequences$'):
                native_options({**self.body, 'stop_sequences': value})
        structured = {**self.body, 'stop_sequences': ['x'], 'output_config': {'format': {
            'type': 'json_schema', 'schema': {'type': 'object'}}}}
        with self.assertRaisesRegex(ContractError, '^unsupported_stop_sequences$'):
            native_options(structured)

    def test_fallbacks_are_accepted_and_change_nothing_the_cli_is_given(self):
        plain = native_options(self.body)
        for value in ('default', [{'model': 'claude-sonnet-5-5'}],
                      [{'model': 'a', 'output_config': {'effort': 'low'}}, {'model': 'b'}]):
            with self.subTest(value=value):
                body = {**self.body, 'fallbacks': value}
                self.assertEqual(native_options(body), plain)
                self.assertEqual(signature(configuration(body)), signature(configuration(self.body)))
        body = {**self.body, 'stop_sequences': ['x']}
        self.assertEqual(native_options(body), plain)
        self.assertEqual(signature(configuration(body)), signature(configuration(self.body)))

    def test_fallbacks_of_another_shape_are_refused(self):
        for value in ('other', [], [{}], [{'model': ''}], [{'model': 1}], ['sonnet'], {'model': 'x'},
                      [{'model': 'm'}] * 9, True):
            with self.subTest(value=value), self.assertRaisesRegex(ContractError, '^unsupported_fallbacks$'):
                native_options({**self.body, 'fallbacks': value})

    def test_other_unknown_parameters_are_still_refused(self):
        with self.assertRaisesRegex(ContractError, '^unsupported_request_parameter$'):
            native_options({**self.body, 'service_tier': 'auto'})


class Turns(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def turn(self, body, events, named=True):
        with self.pool.lease('tenant-a', body) as session:
            session.prepare = lambda: None
            session.dispatch_process = StoppedProxy()
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)

            session.dispatch_user_input = dispatch
            if named:
                session.assistants[events[0]['message']['id']] = str(uuid.uuid4())
            for event in events:
                session.events.put(event)
            delivered = list(session.request(body))
            if not session.failed:
                # A resident CLI would still be running; this fixture has none to stop.
                session.dispatch_process = None
        return session, delivered

    def test_a_cut_answer_is_complete_and_its_channel_is_retired(self):
        body = {**self.body, 'stop_sequences': ['</block>'],
                'tools': [{'name': 'Bash', 'input_schema': {'type': 'object'}}]}
        events = [start()] + text_block(0, '<block>no</bl', 'ock>\nBecause') + tool_block(1) + end('tool_use')
        session, delivered = self.turn(body, events)
        self.assertEqual(delivered_text(delivered), '<block>no')
        self.assertEqual(delivered[-2]['delta'], {'stop_reason': 'stop_sequence', 'stop_sequence': '</block>'})
        self.assertEqual(delivered[-1]['type'], 'message_stop')
        self.assertFalse(any(e.get('content_block', {}).get('type') == 'tool_use' for e in delivered))
        # The tool call after the cut was never delivered, so nothing waits for its result.
        self.assertEqual(session.pending_ids, set())
        self.assertIsNone(session.tool_timer)
        self.assertTrue(session.stop_sequence)
        claim = read_json(next((session.directory / 'caller-grants').glob('*.json')))
        self.assertEqual((claim['state'], claim['pending_ids']), ('complete', []))
        self.assertEqual(claim['terminal_usage'], {'input_tokens': 7, 'output_tokens': 9})
        self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'failed')
        self.assertTrue((session.directory / 'local-closure.json').exists())
        self.assertNotIn(session.directory.name, self.pool.entries)
        # The caller continues from the text it received, in a new channel.
        follow = {**body, 'messages': body['messages'] + [
            {'role': 'assistant', 'content': '<block>no'}, {'role': 'user', 'content': 'why?'}]}
        with self.pool.lease('tenant-a', follow) as continued:
            self.assertNotEqual(continued.directory, session.directory)
            self.assertEqual(read_json(continued.directory / 'continuation.json')['status'], 'prepared')
        with self.assertRaisesRegex(ContractError, '^native_request_consumed_no_replay$'):
            with self.pool.lease('tenant-a', body):
                self.fail('the same request was leased again')

    def test_an_answer_that_never_wrote_the_sequence_keeps_its_cli(self):
        body = {**self.body, 'stop_sequences': ['</block>']}
        session, delivered = self.turn(body, [start()] + text_block(0, 'plain ', 'answer') + end())
        self.assertEqual(delivered_text(delivered), 'plain answer')
        self.assertEqual(delivered[-2]['delta']['stop_reason'], 'end_turn')
        self.assertFalse(session.failed)
        self.assertIsNone(session.stop_sequence)
        self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'idle')
        follow = {**body, 'messages': body['messages'] + [
            {'role': 'assistant', 'content': 'plain answer'}, {'role': 'user', 'content': 'more'}]}
        with self.pool.lease('tenant-a', follow) as resumed:
            self.assertIs(resumed, session)


if __name__ == '__main__':
    unittest.main()
