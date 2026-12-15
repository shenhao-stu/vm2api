"""A call to a tool the caller did not register is the caller's to answer.

The API does not hold a model to a request's tools. A Claude Code caller names
tools it has not loaded yet in its prompt, and the model sometimes calls one
directly. The caller answers that call itself. This relay used to end such a
turn in an error after the provider had answered it: the caller could neither
repeat the request nor continue the conversation without typing something new
(2026-12-15: `TaskStop`, `SendMessage`, and a garbled `mcp__caller:Bash`).
"""
import copy
import json
import unittest
import uuid

import test_native_configuration_channels as fixtures
from native_bridge_session import (ContractError, Turn, history_shape, initial_request, message_shape,
                                   signature, unregistered_tool_name)
from native_channel_store import read_json, write_json

TOOLS = [{'name': name, 'description': '', 'input_schema': {'type': 'object'}} for name in ('Read', 'Bash')]


class Proxy:
    """A dispatch proxy that runs until it is told to stop."""
    stdout = None

    def __init__(self):
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = 0

    kill = terminate

    def wait(self, timeout=None):
        return self.code


def answer(message_id, calls, text='I will stop the task.'):
    """One answer as the CLI streams it: some text, then the calls, each with its input."""
    events = [{'type': 'message_start', 'message': {
        'id': message_id, 'type': 'message', 'role': 'assistant', 'model': 'opus', 'content': [],
        'stop_reason': None, 'usage': {'input_tokens': 7, 'output_tokens': 0}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': text}},
        {'type': 'content_block_stop', 'index': 0}]
    for index, (tool_id, name) in enumerate(calls, 1):
        events += [
            {'type': 'content_block_start', 'index': index,
             'content_block': {'type': 'tool_use', 'id': tool_id, 'name': name, 'input': {}}},
            {'type': 'content_block_delta', 'index': index,
             'delta': {'type': 'input_json_delta', 'partial_json': '{"task_id": "t1"}'}},
            {'type': 'content_block_stop', 'index': index}]
    return events + [{'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 9}},
                     {'type': 'message_stop'}]


def received(events):
    """The assistant message a caller assembles from the stream it was sent."""
    content, inputs = [], {}
    for event in events:
        if event['type'] == 'content_block_start':
            content.append(copy.deepcopy(event['content_block']))
        elif event['type'] == 'content_block_delta':
            delta = event['delta']
            if delta['type'] == 'input_json_delta':
                inputs[event['index']] = inputs.get(event['index'], '') + delta['partial_json']
            else:
                content[event['index']]['text'] += delta['text']
    for index, raw in inputs.items():
        content[index]['input'] = json.loads(raw)
    return content


class Names(unittest.TestCase):
    def test_the_relays_namespace_is_taken_off_and_nothing_else_is_changed(self):
        registered = {'Read', 'Bash'}
        for written, shown in (
                ('mcp__caller__TaskStop', 'TaskStop'),               # a tool the caller has not loaded
                ('mcp__caller__mcp__files__read', 'mcp__files__read'),  # one of the caller's own MCP tools
                ('mcp__caller:Bash', 'Bash'),                        # the namespace itself garbled
                ('mcp__caller_Read', 'Read'),
                ('TaskStop', 'TaskStop'),                            # no namespace at all
                ('Bash', 'Bash')):
            with self.subTest(written=written):
                self.assertEqual(unregistered_tool_name(written, registered), shown)

    def test_a_name_with_no_faithful_form_is_not_delivered(self):
        registered = {'Read', 'Bash'}
        for written in ('mcp__caller:TaskStop',      # garbled, and not a tool of the caller's
                        'mcp__caller::::Bash',
                        'mcp__caller__', 'mcp__caller', '',
                        'mcp__caller__has space', 'mcp__caller__a:b', 'a.b',
                        'mcp__caller__' + 'x' * 65):
            with self.subTest(written=written):
                self.assertIsNone(unregistered_tool_name(written, registered))


class TurnNames(unittest.TestCase):
    def start(self, turn, name):
        turn.event({'type': 'message_start', 'message': {'id': 'm', 'content': [], 'usage': {}}})
        return turn.event({'type': 'content_block_start', 'index': 0,
                           'content_block': {'type': 'tool_use', 'id': 'toolu_1', 'name': name, 'input': {}}})

    def test_a_registered_tool_is_the_callers_tool_as_before(self):
        turn = Turn(['Read'], deliver_unregistered=True)
        self.assertEqual(self.start(turn, 'mcp__caller__Read')['content_block']['name'], 'Read')
        self.assertFalse(turn.unregistered)

    def test_an_unregistered_tool_is_shown_under_the_callers_name(self):
        turn = Turn(['Read'], deliver_unregistered=True)
        self.assertEqual(self.start(turn, 'mcp__caller__TaskStop')['content_block']['name'], 'TaskStop')
        self.assertTrue(turn.unregistered)
        self.assertEqual(turn.message['content'][0]['name'], 'TaskStop')

    def test_where_the_next_turn_could_not_continue_the_call_still_ends_the_turn(self):
        for turn in (Turn(['Read']), Turn(['Read'], structured=True, deliver_unregistered=True)):
            with self.assertRaisesRegex(ContractError, '^native_requested_an_unregistered_tool$'):
                self.start(turn, 'mcp__caller__TaskStop')
        with self.assertRaisesRegex(ContractError, '^native_requested_an_unregistered_tool$'):
            self.start(Turn(['Read'], deliver_unregistered=True), 'mcp__caller__a:b')


class Delivered(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def turn(self, body, calls):
        """Run one turn whose answer is `calls`; the CLI and its proxy stop for real."""
        with self.pool.lease('tenant-a', body) as session:
            session.prepare = lambda: None
            message_id = 'msg_' + uuid.uuid4().hex
            session.assistants[message_id] = str(uuid.uuid4())
            session.dispatch_process = Proxy()
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)

            session.dispatch_user_input = dispatch
            for event in answer(message_id, calls):
                session.events.put(event)
            delivered = list(session.request(body))
            return delivered, session

    def test_the_answer_is_delivered_whole_and_its_channel_waits_for_nothing(self):
        body = {**self.body, 'tools': TOOLS}
        delivered, session = self.turn(body, [('toolu_read', 'mcp__caller__Read'),
                                              ('toolu_stop', 'mcp__caller__TaskStop')])
        self.assertEqual(delivered[-1]['type'], 'message_stop')
        content = received(delivered)
        self.assertEqual([(b['type'], b.get('name')) for b in content],
                         [('text', None), ('tool_use', 'Read'), ('tool_use', 'TaskStop')])
        self.assertEqual(content[2]['input'], {'task_id': 't1'})
        self.assertEqual(next(e for e in delivered if e['type'] == 'message_delta')['delta']['stop_reason'], 'tool_use')
        # The CLI answers the unknown call itself, so this process is stopped and waits for no result.
        self.assertTrue(session.failed)
        self.assertEqual(session.pending_ids, set())
        self.assertEqual(session.dispatch_process.poll(), 0)
        claim = read_json(next((session.directory / 'caller-grants').glob('*.json')))
        self.assertEqual((claim['state'], claim['pending_ids']), ('complete', []))
        self.assertEqual(claim['terminal_usage']['output_tokens'], 9)
        self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'failed')
        self.assertTrue((session.directory / 'local-closure.json').is_file())
        # Nothing marks the turn as an aborted one.
        self.assertEqual(list((session.directory / 'dispatch').glob('*.aborted-terminal.json')), [])

    def test_the_callers_results_continue_in_a_channel_of_their_own_and_the_request_is_never_run_twice(self):
        body = {**self.body, 'tools': TOOLS}
        delivered, first = self.turn(body, [('toolu_read', 'mcp__caller__Read'),
                                            ('toolu_stop', 'mcp__caller__TaskStop')])
        # The same request again is the turn that already ran. (The HTTP layer answers
        # it with the stored answer; see test_native_reply_cache.)
        with self.assertRaisesRegex(ContractError, '^native_request_consumed_no_replay$'):
            with self.pool.lease('tenant-a', body):
                self.fail('a delivered turn ran twice')
        # What a caller sends next: the answer as it received it, and a result for every call,
        # an error for the tool it does not have.
        follow = {**body, 'messages': body['messages'] + [
            {'role': 'assistant', 'content': received(delivered)},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'toolu_read', 'content': 'fixture result'},
                {'type': 'tool_result', 'tool_use_id': 'toolu_stop', 'is_error': True,
                 'content': 'No such tool available: TaskStop'}]}]}
        with self.pool.lease('tenant-a', follow) as second:
            self.assertNotEqual(second.directory, first.directory)
            second.close = lambda graceful=False: None
            # The new channel starts from the caller's history: the answer with both of
            # its calls, and then the caller's results as the turn to run.
            shaped = {**follow, 'messages': [message_shape(m) for m in follow['messages']]}
            imported, tail = initial_request(shaped, allow_history_import=True)
            calls = [b for m in imported if m['role'] == 'assistant' for b in m['content'] if b['type'] == 'tool_use']
            self.assertEqual([c['name'] for c in calls], ['Read', 'TaskStop'])
            self.assertEqual([b['tool_use_id'] for b in tail], ['toolu_read', 'toolu_stop'])
            fixtures.ChannelTests.completed(self, second, follow)
        # And the conversation goes on from there.
        after = {**follow, 'messages': follow['messages'] + [
            {'role': 'assistant', 'content': 'synthetic answer'}, {'role': 'user', 'content': 'thanks'}]}
        with self.pool.lease('tenant-a', after) as third:
            self.assertEqual(third.directory, second.directory)

    def test_a_garbled_namespace_reaches_the_caller_as_the_tool_it_registered(self):
        body = {**self.body, 'tools': TOOLS}
        delivered, _ = self.turn(body, [('toolu_bash', 'mcp__caller:Bash')])
        self.assertEqual([b.get('name') for b in received(delivered)], [None, 'Bash'])
        follow = {**body, 'messages': body['messages'] + [
            {'role': 'assistant', 'content': received(delivered)},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'toolu_bash', 'content': 'fixture result'}]}]}
        with self.pool.lease('tenant-a', follow) as second:
            second.close = lambda graceful=False: None
            fixtures.ChannelTests.completed(self, second, follow)

    def test_an_answer_of_registered_tools_keeps_its_cli_and_waits_for_their_results(self):
        body = {**self.body, 'tools': TOOLS}
        delivered, session = self.turn(body, [('toolu_read', 'mcp__caller__Read')])
        try:
            self.assertFalse(session.failed)
            self.assertEqual(session.pending_ids, {'toolu_read'})
            self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'awaiting_tools')
        finally:
            session.close()

    def test_another_session_of_the_tenant_is_untouched(self):
        body = {**self.body, 'tools': TOOLS}
        self.turn(body, [('toolu_stop', 'mcp__caller__TaskStop')])
        other = {**body, 'metadata': {'user_id': str(uuid.uuid4())}}
        with self.pool.lease('tenant-a', other) as session:
            session.close = lambda graceful=False: None
            fixtures.ChannelTests.completed(self, session, other)
            self.assertEqual(signature(history_shape(other['messages'])), session.caller_request_sha)


if __name__ == '__main__':
    unittest.main()
