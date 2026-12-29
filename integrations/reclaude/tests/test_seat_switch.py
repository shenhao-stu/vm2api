"""Offline: a conversation that is under way on one seat, and goes on at another.

A pool moves a caller when a seat stops serving. The caller notices nothing if
the next request, exactly as the client would have sent it to the old seat, is
taken by a seat that has never seen the conversation: no 400, one dispatch, and
all the caller's context in what the CLI there is given.

Both seats are real workers up to the CLI's own input: HTTP, request checks,
channel choice, the transcript a conversation is imported into, the grant for
one dispatch. The CLI and the provider behind it are stand-ins.
"""
import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
import uuid

from adapter import Limits
from native_bridge_session import ContractError, Session
from native_history import transcript_path
from native_http import NativeServer
from test_native_http import Health
from test_native_unbilled_refusal import refusal

MODEL = 'claude-sonnet-5-5'
PIXEL = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'iVBORw0KGgo='}}
PAGES = {'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': 'JVBERi0='}}


def tool(name):
    return {'name': name, 'description': name, 'input_schema': {'type': 'object'}}


def text(value):
    return {'type': 'text', 'text': value}


def call(identifier, name='Read', **given):
    return {'type': 'tool_use', 'id': identifier, 'name': name, 'input': given or {'path': identifier}}


def result(identifier, content='done', **more):
    return {'type': 'tool_result', 'tool_use_id': identifier, 'content': content, **more}


def thinking(signature='signed-by-a'):
    return {'type': 'thinking', 'thinking': 'private plan', 'signature': signature}


def user(*blocks):
    return {'role': 'user', 'content': blocks[0] if len(blocks) == 1 and isinstance(blocks[0], str) else list(blocks)}


class Process:
    """A CLI, or the proxy beside it: it takes input until it is stopped."""
    stdout = None

    def __init__(self):
        self.code, self.closed, self.lines, self.stdin = None, False, [], self

    def write(self, line):
        self.lines.append(json.loads(line))

    def flush(self):
        pass

    def close(self):
        self.closed, self.code = True, 0

    terminate = close

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.code = 0


def stream(content, usage=None):
    """An answer as the CLI reports it: the caller's tools under the relay's own namespace."""
    yield {'type': 'message_start', 'message': {
        'id': 'msg_' + uuid.uuid4().hex, 'type': 'message', 'role': 'assistant', 'model': MODEL, 'content': [],
        'stop_reason': None, 'usage': {'input_tokens': 7, 'output_tokens': 0}}}
    for index, block in enumerate(content):
        kind, start, deltas = block['type'], copy.deepcopy(block), []
        if kind == 'text':
            start['text'], deltas = '', [{'type': 'text_delta', 'text': block['text']}]
        elif kind == 'thinking':
            start.update(thinking='', signature='')
            deltas = [{'type': 'thinking_delta', 'thinking': block['thinking']},
                      {'type': 'signature_delta', 'signature': block['signature']}]
        elif kind == 'tool_use':
            start['input'], deltas = {}, [{'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}]
            if block['name'] != 'StructuredOutput':
                start['name'] = 'mcp__caller__' + block['name']
        yield {'type': 'content_block_start', 'index': index, 'content_block': start}
        yield from ({'type': 'content_block_delta', 'index': index, 'delta': delta} for delta in deltas)
        yield {'type': 'content_block_stop', 'index': index}
    calls = any(block['type'] == 'tool_use' for block in content)
    yield {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use' if calls else 'end_turn'},
           'usage': {'output_tokens': 3}}
    yield {'type': 'message_stop'}


def received(events):
    """The assistant message a client keeps of a streamed answer."""
    blocks, partial = [], {}
    for event in events:
        if event['type'] == 'content_block_start':
            blocks.append(copy.deepcopy(event['content_block']))
        elif event['type'] == 'content_block_delta':
            delta, block = event['delta'], blocks[event['index']]
            if delta['type'] == 'input_json_delta':
                partial[event['index']] = partial.get(event['index'], '') + delta['partial_json']
                block['input'] = json.loads(partial[event['index']])
            else:
                field = {'text_delta': 'text', 'thinking_delta': 'thinking', 'signature_delta': 'signature'}[delta['type']]
                block[field] += delta[field]
    return {'role': 'assistant', 'content': blocks}


class GatewayRefusal:
    """The provider's gateway answers 502 before any stream, `turns` turns into this CLI's life."""
    def __init__(self, turns=1):
        self.turns = turns

    def leave_evidence(self, session, grant):
        def write(name, value):
            (session.directory / 'dispatch' / name).write_text(json.dumps(value))

        write(grant['id'] + '.gateway-error.json', {'id': grant['id'], 'status': 502})
        write('final.safe.json', {'upstream_attempts': self.turns, 'denied': 0})
        before = self.turns - 1
        events = refusal(session.native_id, num_turns=self.turns, total_cost_usd=.01 * before, modelUsage={
            MODEL: {'inputTokens': 7 * before, 'outputTokens': 3 * before,
                    'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}} if before else {})
        with (session.directory / 'stdout.private.jsonl').open('a') as log:
            log.writelines(json.dumps(event) + '\n' for event in events)
        session.events.put(ContractError('native_api_error'))


class Seat:
    def __init__(self, root, **options):
        self.root, self.profile = root, root / 'profile'
        root.mkdir(exist_ok=True)
        self.answers, self.session = [], None

        def factory(path, body):
            return self.stand_in(Session(path, ['synthetic-cli'], {}, body, timeout=5, restore=True,
                                         dispatch_proxy='synthetic-proxy', history_profile=self.profile))

        self.server = NativeServer(('127.0.0.1', 0), Health(), 'k' * 40, root / 'state', factory, recover=factory,
                                   limits=Limits(models=(MODEL,), concurrency=4), allow_history_import=True,
                                   configuration_channels=True, search_factory=lambda *_: None, **options)
        self.server.admission_wait_seconds = .1
        self.thread = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def dispatches(self):
        return len(list(self.root.rglob('*.consumed.json')))

    def stand_in(self, session):
        """Everything from the CLI on: one request leaves for each grant, and the next answer comes back."""
        def prepare():
            if session.process is None or session.process.poll() is not None:
                session.process, session.dispatch_process = Process(), Process()
                (session.directory / 'dispatch').mkdir(exist_ok=True)

        def authorize():
            Session.authorize_dispatch(session)
            self.session, answer = session, self.answers.pop(0)
            grant = json.loads((session.directory / 'dispatch/grant.json').read_text())
            with (session.directory / 'dispatch' / (grant['id'] + '.consumed.json')).open('x') as receipt:
                json.dump(grant, receipt)
            if isinstance(answer, GatewayRefusal):
                return answer.leave_evidence(session, grant)
            events = list(stream(answer))
            identifier = events[0]['message']['id']
            session.assistants[identifier] = str(uuid.uuid4())
            # The CLI's closing report: the turn is over, and what a structured one came to.
            session.result_message_id, session.result = identifier, {'is_error': False, **{
                'structured_output': b['input'] for b in answer if b.get('name') == 'StructuredOutput'}}
            for event in events:
                session.events.put(event)

        session.prepare, session.authorize_dispatch = prepare, authorize
        return session

    def post(self, body, answer=None):
        """The status, and the message a client keeps of a streamed answer or the error it is given."""
        if answer is not None:
            self.answers.append(answer)
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            connection.request('POST', '/v1/messages', json.dumps(body), {
                'Content-Type': 'application/json', 'Authorization': 'Bearer ' + 'k' * 40})
            response = connection.getresponse()
            raw = response.read().decode()
        finally:
            connection.close()
        if response.status != 200:
            return response.status, json.loads(raw)['error']
        return 200, received(json.loads(line[6:]) for line in raw.splitlines() if line.startswith('data: '))

    def turn(self, body, answer):
        status, said = self.post(body, answer)
        if status != 200:
            raise AssertionError((status, said))
        return said

    def imported(self):
        """What the CLI was given as history: (role, content) of each transcript line."""
        path = transcript_path(self.profile, self.session.directory, self.session.native_id)
        if not path.exists():
            return []
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        return [(e['message']['role'], e['message']['content']) for e in entries if 'message' in e]

    def sent(self):
        """The user message the CLI was last given as input."""
        return self.session.process.lines[-1]['message']['content']


class SeatSwitch(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.a, self.b = self.seat('a', gateway_failover=True), self.seat('b')
        self.body = {'model': MODEL, 'max_tokens': 512, 'stream': True, 'system': 'the caller\'s own prompt',
                     'tools': [tool('Read'), tool('Bash'), tool('Task')],
                     'metadata': {'user_id': str(uuid.uuid4())}, 'messages': []}

    def seat(self, name, **options):
        seat = Seat(Path(self.temp.name) / name, **options)
        self.addCleanup(seat.stop)
        return seat

    def ask(self, *messages, **changes):
        return {**self.body, **changes, 'messages': list(messages)}

    def moved(self, first, answer, *following, reply=(text('from b'),), **changes):
        """`first` is answered on A; the client's next request goes to B. Returns the whole history."""
        kept = self.a.turn(self.ask(*first), answer)
        history = [*first, kept, *following]
        kept = self.b.turn(self.ask(*history, **changes), list(reply))
        self.assertEqual((self.a.dispatches(), self.b.dispatches()), (1, 1))
        return [*history, kept]

    def goes_on(self, history, *following, **changes):
        """The turn after the move stays in the channel B made, and is one dispatch more."""
        channel, native = self.b.session.directory, self.b.session.native_id
        before = self.b.dispatches()
        self.b.turn(self.ask(*history, *following, **changes), [text('and on')])
        self.assertEqual((self.b.session.directory, self.b.session.native_id), (channel, native))
        self.assertEqual(self.b.dispatches(), before + 1)

    def test_thinking_is_left_behind_and_what_was_said_is_not(self):
        history = self.moved([user('question')], [thinking(), text('answer of a')], user('and then?'))
        self.assertEqual(self.b.imported(), [('user', [text('question')]), ('assistant', [text('answer of a')])])
        self.assertEqual(self.b.sent(), [text('and then?')])
        self.goes_on(history, user('go on'))

    def test_an_answer_of_nothing_but_thinking_joins_the_turns_around_it(self):
        self.moved([user('question')], [thinking()], user('hello?'))
        self.assertEqual((self.b.imported(), self.b.sent()), ([], [text('question'), text('hello?')]))

    def test_results_of_tools_that_a_called_are_taken_by_b(self):
        history = self.moved([user('look')], [thinking(), text('reading'), call('toolu_a')],
                             user(result('toolu_a', [text('contents'), PIXEL]), text('mind the date')))
        self.assertEqual(self.b.imported()[-1], ('assistant', [
            text('reading'), {**call('toolu_a'), 'name': 'mcp__caller__Read'}]))
        self.assertEqual(self.b.sent(), [result('toolu_a', [text('contents'), PIXEL]), text('mind the date')])
        self.goes_on(history, user('thanks'))

    def test_a_tool_loop_goes_on_at_b(self):
        history = self.moved([user('look')], [call('toolu_a')], user(result('toolu_a')),
                             reply=[thinking('signed-by-b'), call('toolu_b', 'Bash')])
        self.assertEqual(self.b.session.pending_ids, {'toolu_b'})
        self.goes_on(history, user(result('toolu_b')))

    def test_parallel_calls_are_answered_together_in_any_order(self):
        calls = [call('toolu_1'), call('toolu_2', 'Bash'), call('toolu_3')]
        answers = [result('toolu_3', [text('c')]), result('toolu_1', [text('a')], is_error=True),
                   result('toolu_2', [text('b')])]
        self.moved([user('all at once')], [text('three'), *calls], user(*answers))
        self.assertEqual([b.get('id') for b in self.b.imported()[-1][1]], [None, 'toolu_1', 'toolu_2', 'toolu_3'])
        self.assertEqual(self.b.sent(), answers)

    def test_images_and_documents_arrive_as_they_were(self):
        self.moved([user(PIXEL, PAGES, text('compare'))], [text('they differ')], user(text('and this?'), PIXEL))
        self.assertEqual(self.b.imported()[0], ('user', [PIXEL, PAGES, text('compare')]))
        self.assertEqual(self.b.sent(), [text('and this?'), PIXEL])

    def test_an_image_or_document_beside_a_result_is_taken_where_the_call_was_made_and_elsewhere(self):
        for beside in ([PIXEL], [PAGES], [PIXEL, text('what is this?'), PAGES]):
            self.body['metadata'] = {'user_id': str(uuid.uuid4())}
            kept = self.a.turn(self.ask(user('look')), [call('toolu_a'), call('toolu_b')])
            channel = self.a.session
            asked = user(result('toolu_a', [text('1')]), result('toolu_b', [text('2')]), *beside)
            for seat in (self.a, self.b):
                with self.subTest(beside=[b['type'] for b in beside], seat=seat.root.name):
                    before = seat.dispatches()
                    again = seat.turn(self.ask(user('look'), kept, asked), [text('seen')])
                    self.assertEqual(seat.sent(), asked['content'])
                    self.assertEqual(seat.dispatches(), before + 1)
                    # The same request once more gets the answer it had. It does not run again.
                    self.assertEqual(seat.post(self.ask(user('look'), kept, asked)), (200, again))
                    self.assertEqual(seat.dispatches(), before + 1)
                if seat is self.a:  # its own conversation went on, started again at the call
                    self.assertIs(seat.session, channel)
                    self.assertEqual((channel.cold_reason, channel.pending_ids), ('tool_restart', set()))
                    self.assertEqual(list(channel.directory.glob('*.result.json')), [])
            self.a.turn(self.ask(user('look'), kept, asked, again, user('and now?')), [text('done')])
            self.assertIs(self.a.session, channel)

    def test_what_is_beside_a_result_does_not_excuse_a_missing_one(self):
        kept = self.a.turn(self.ask(user('look')), [call('toolu_a'), call('toolu_b')])
        status, said = self.a.post(self.ask(user('look'), kept, user(result('toolu_a'), PIXEL)))
        self.assertEqual((status, said['code']), (400, 'imported_tool_result_set_mismatch'))
        self.a.turn(self.ask(user('look'), kept, user(result('toolu_a'), result('toolu_b'), PIXEL)), [text('seen')])
        self.assertEqual(self.a.dispatches(), 2)

    def test_web_search_blocks_of_an_earlier_turn_become_text(self):
        # Written by an account that runs the provider's search itself; a seat never answers with them.
        found = [{'type': 'web_search_result', 'title': 'Release notes', 'url': 'https://example.com/n',
                  'encrypted_content': 'only-for-that-account', 'page_age': None}]
        searched = {'role': 'assistant', 'content': [
            {'type': 'server_tool_use', 'id': 'srvtoolu_1', 'name': 'web_search', 'input': {'query': 'release'}},
            {'type': 'web_search_tool_result', 'tool_use_id': 'srvtoolu_1', 'content': found},
            {**text('It is out.'), 'citations': [{'type': 'web_search_result_location', 'url': 'https://example.com/n',
             'title': 'Release notes', 'encrypted_index': 'x', 'cited_text': 'out'}]}]}
        self.b.turn(self.ask(user('is it out?'), searched, user('since when?')), [text('yesterday')])
        given = self.b.imported()[1][1]
        self.assertEqual({block['type'] for block in given}, {'text'})
        self.assertIn('Release notes', json.dumps(given))
        self.assertNotIn('only-for-that-account', json.dumps(given))
        self.assertEqual(self.b.dispatches(), 1)

    def test_a_structured_answer_and_a_structured_next_one(self):
        wanted = {'output_config': {'format': {'type': 'json_schema', 'schema': {
            'type': 'object', 'properties': {'n': {'type': 'integer'}}}}}}
        value = {'type': 'tool_use', 'id': 'toolu_s', 'name': 'StructuredOutput', 'input': {'n': 1}}
        self.body.update(wanted)
        kept = self.a.turn(self.ask(user('count')), [value])
        self.assertEqual(kept['content'], [text('{"n":1}')])
        again = self.b.turn(self.ask(user('count'), kept, user('next')), [{**value, 'input': {'n': 2}}])
        self.assertEqual(again['content'], [text('{"n":2}')])
        self.assertEqual(self.b.imported()[-1], ('assistant', [text('{"n":1}')]))
        self.assertEqual(self.b.dispatches(), 1)

    def test_a_compacted_history_is_a_first_turn_or_an_import(self):
        self.a.turn(self.ask(user('long ago')), [text('long answer')])
        # Claude Code sends the summary as the user's words; the API's own compaction is a block.
        self.b.turn(self.ask(user('This session is being continued. Summary: ...', ), ), [text('ready')])
        self.assertEqual(self.b.imported(), [])
        self.body['metadata'] = {'user_id': str(uuid.uuid4())}
        compacted = {'role': 'assistant', 'content': [{'type': 'compaction', 'content': 'what was agreed'}, text('ok')]}
        self.b.turn(self.ask(user('start'), compacted, user('go on')), [text('ready')])
        self.assertIn('what was agreed', json.dumps(self.b.imported()[1]))
        self.assertEqual(self.b.dispatches(), 2)

    def test_a_subagent_and_its_parent_both_arrive_even_side_by_side(self):
        # The parent waits at its calls; its subagents ask in the same session, with their own prompts.
        parent = self.a.turn(self.ask(user('delegate')), [call('toolu_t1', 'Task'), call('toolu_t2', 'Task')])
        own = {'system': 'you are a subagent', 'tools': [tool('Read')]}
        going = []
        for name in ('one', 'two'):
            asked = self.a.turn(self.ask(user('part ' + name), **own), [call('toolu_' + name)])
            going.append(self.ask(user('part ' + name), asked, user(result('toolu_' + name)), **own))
        with self.b.server.pool.lease(self.b.server.tenant, going[0]):  # still running
            self.b.turn(going[1], [text('part two is done')])
            # Forked at the parent's call: its history, placeholders for the calls, a task of its own.
            self.b.turn(self.ask(user('delegate'), parent, user(
                result('toolu_t1', 'forked'), result('toolu_t2', 'forked'), text('part three'))), [text('done')])
            # The very request that is running, and the same results in another shape, wait for it.
            for repeat in (going[0], self.ask(*going[0]['messages'][:2], user(result('toolu_one'), text('well?')), **own)):
                status, said = self.b.post(repeat)
                self.assertEqual((status, said['code']), (429, 'session_busy'))
        self.assertEqual(self.b.dispatches(), 2)
        self.b.turn(self.ask(user('delegate'), parent, user(result('toolu_t1', 'one'), result('toolu_t2', 'two'))),
                    [text('all done')])
        self.assertEqual([b['content'] for b in self.b.sent()], [[text('one')], [text('two')]])
        self.assertEqual(self.b.dispatches(), 3)

    def test_the_tools_may_change_with_the_move(self):
        # Gone although it was called, new, and called without ever having been offered.
        self.moved([user('look')], [call('toolu_a', 'Bash')], user(result('toolu_a')),
                   tools=[tool('Read'), tool('Write')])
        self.assertEqual(self.b.imported()[-1][1][0]['name'], 'mcp__caller__Bash')
        self.body['metadata'] = {'user_id': str(uuid.uuid4())}
        never = {'role': 'assistant', 'content': [call('toolu_x', 'TaskStop')]}
        self.b.turn(self.ask(user('stop'), never, user(result('toolu_x', 'no such tool', is_error=True))), [text('ok')])
        self.assertEqual(self.b.dispatches(), 2)

    def test_tools_offered_inside_the_conversation_come_along(self):
        added = {'role': 'system', 'content': [{'type': 'tool_addition', 'tool': {
            'type': 'tool_definition', 'definition': tool('Write')}}]}
        kept = self.a.turn(self.ask(user('write it'), added), [call('toolu_w', 'Write')])
        self.b.turn(self.ask(user('write it'), added, kept, user(result('toolu_w'))), [text('written')])
        self.assertIn('Write', [t['name'] for t in self.b.session.tools])
        self.assertEqual(self.b.dispatches(), 1)

    def test_there_and_back_runs_every_turn_once(self):
        history = self.moved([user('one')], [thinking(), call('toolu_a')], user(result('toolu_a')),
                             reply=[thinking('signed-by-b'), text('two')])
        self.a.turn(self.ask(*history, user('three')), [text('back at a')])
        self.assertEqual((self.a.dispatches(), self.b.dispatches()), (2, 1))
        self.assertNotIn('signed-by-b', json.dumps(self.a.imported()))
        self.assertEqual(self.a.sent(), [text('three')])

    def test_what_b_has_answered_does_not_run_there_again(self):
        history = self.moved([user('one')], [call('toolu_a')], user(result('toolu_a')))
        self.assertEqual(self.b.post(self.ask(*history[:-1])), (200, history[-1]))
        self.assertEqual(self.b.dispatches(), 1)

    def test_a_turn_refused_by_the_gateway_goes_to_b_and_a_takes_the_next(self):
        kept = self.a.turn(self.ask(user('one')), [thinking(), text('first')])
        history = [user('one'), kept, user('two')]
        status, said = self.a.post(self.ask(*history), GatewayRefusal(turns=2))
        self.assertEqual((status, said['code'], said['details']['retry'], said['details']['unbilled']),
                         (503, 'native_upstream_gateway_error', 'same_request', True))
        for seat, switched_on in ((self.a, True), (self.b, False)):
            connection = http.client.HTTPConnection(*seat.server.server_address, timeout=10)
            self.addCleanup(connection.close)
            connection.request('GET', '/healthz')
            self.assertIs(json.loads(connection.getresponse().read())['gateway_failover'], switched_on)
        kept = self.b.turn(self.ask(*history), [thinking('signed-by-b'), text('second')])
        # The next request, back at the seat that has no answer to the last one.
        self.a.turn(self.ask(*history, kept, user('three')), [text('third')])
        self.assertEqual(self.a.sent(), [text('three')])
        self.assertIn(('assistant', [text('second')]), self.a.imported())
        self.assertEqual((self.a.dispatches(), self.b.dispatches()), (3, 1))

    def test_a_refused_first_turn_or_tool_turn_leaves_a_open_too(self):
        for before, asked in (([], user('one')),
                              ([user('one'), call('toolu_a')], user(result('toolu_a')))):
            self.body['metadata'] = {'user_id': str(uuid.uuid4())}
            history = [*before[:1], self.a.turn(self.ask(*before[:1]), before[1:])] if before else []
            self.assertEqual(self.a.post(self.ask(*history, asked), GatewayRefusal(turns=2 if before else 1))[0], 503)
            # Whether another seat answered it, or none did and the caller asks in other words.
            kept = self.b.turn(self.ask(*history, asked), [text('from b')])
            self.a.turn(self.ask(*history, asked, kept, user('and then?')), [text('from a')])
            if not before:
                self.a.turn(self.ask(user('one, please')), [text('from a')])

    def test_what_b_refuses_a_refuses_in_the_same_words(self):
        # None of these is lost by moving: the caller gets the same 400 wherever it asks, and nothing is sent.
        lookup, search = [call('toolu_a'), call('toolu_b')], {'type': 'web_search_20250305', 'name': 'web_search'}
        gone = result('toolu_b', [{'type': 'tool_reference', 'tool_name': 'Gone'}])
        file = {'type': 'image', 'source': {'type': 'file', 'file_id': 'file_of_one_account'}}
        cited = {'type': 'search_result', 'source': 's', 'title': 't', 'content': [text('x')]}
        lasting = {'type': 'ephemeral', 'ttl': '1h'}
        for code, answer, asked, changes in (
                ('imported_tool_result_set_mismatch', lookup, user('never mind'), {}),
                ('imported_tool_result_set_mismatch', lookup, user(result('toolu_a')), {}),
                ('unknown_tool_reference', lookup, user(result('toolu_a'), gone), {}),
                ('unsupported_or_invalid_tool_content', [text('ok')], user(file), {}),
                ('unsupported_imported_history_content', [text('ok')], user(cited, text('so?')), {}),
                ('invalid_imported_history_roles', [text('ok')], {'role': 'assistant', 'content': [text('{')]}, {}),
                ('unsupported_search_with_other_tools', [text('ok')], user('find'), {'tools': [tool('Read'), search]}),
                ('invalid_or_duplicate_tool_name', [text('ok')], user('go'), {'tools': [tool('x' * 65)]}),
                ('cache_ttl_mixed_unsupported', [text('ok')], user({**text('go'), 'cache_control': {
                    'type': 'ephemeral', 'ttl': '5m'}}), {'system': [{**text('p'), 'cache_control': lasting}]})):
            self.body['metadata'] = {'user_id': str(uuid.uuid4())}
            kept = self.a.turn(self.ask(user('start')), answer)
            for seat in (self.a, self.b):
                before = seat.dispatches()
                with self.subTest(code=code, seat=seat.root.name):
                    status, said = seat.post(self.ask(user('start'), kept, asked, **changes))
                    self.assertEqual((status, said['code']), (400, code))
                    self.assertEqual(seat.dispatches(), before)


if __name__ == '__main__':
    unittest.main()
