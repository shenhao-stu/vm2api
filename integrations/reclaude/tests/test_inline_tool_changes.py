"""Tools a caller offers or withdraws inside the conversation.

A Claude Code caller that loads a tool through its tool search no longer
resends `tools`: it puts `tool_addition` blocks in a system message after the
search's result. This relay accepted only text there and answered 400
`unsupported_system_message_content`; the message stays in the caller's
history, so every later request of that conversation was refused as well
(2026-12-15).
"""
import copy
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

import test_native_http as http_fixtures
from adapter import Limits
from native_bridge_session import (ContractError, configuration, history_shape, native_cache_ttl,
                                   native_options, signature, with_inline_tools)
from native_http import NativeServer


def tool(name, **more):
    return {'name': name, 'description': 'about ' + name, 'input_schema': {'type': 'object'}, **more}


def addition(definition, **more):
    return {'type': 'tool_addition', 'tool': {'type': 'tool_definition', 'definition': definition}, **more}


def reference(kind, name):
    return {'type': kind, 'tool': {'type': 'tool_reference', 'name': name}}


def conversation(*added, note='Loaded.', tools=('Read', 'ToolSearch')):
    """What the caller sends after its tool search answered: the result, then the changes."""
    return {
        'model': 'claude-sonnet-5-5', 'max_tokens': 1024,
        'tools': [tool(name) for name in tools],
        'messages': [
            {'role': 'user', 'content': 'find a tool'},
            {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'toolu_1', 'name': 'ToolSearch', 'input': {'query': 'x'}}]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': 'found'}]},
            {'role': 'system', 'content': [*([{'type': 'text', 'text': note}] if note else []), *added]},
        ],
    }


class InlineToolChanges(unittest.TestCase):
    def names(self, body):
        return [t['name'] for t in with_inline_tools(body)['tools']]

    def test_an_added_tool_is_offered_and_its_block_leaves_the_system_message(self):
        body = conversation(addition(tool('Deploy')), addition(tool('Rollback')))
        sent = copy.deepcopy(body)
        result = with_inline_tools(body)
        self.assertEqual([t['name'] for t in result['tools']], ['Read', 'ToolSearch', 'Deploy', 'Rollback'])
        self.assertEqual(result['messages'][-1], {'role': 'system', 'content': [{'type': 'text', 'text': 'Loaded.'}]})
        self.assertEqual(result['messages'][:-1], body['messages'][:-1])
        self.assertEqual(body, sent, 'the caller\'s body is not altered')

    def test_the_request_is_then_one_this_relay_carries(self):
        body = with_inline_tools(conversation(addition(tool('Deploy')), addition(tool('Rollback'))))
        native_options(body)
        self.assertEqual([t['name'] for t in configuration(body)['tools']],
                         ['Read', 'ToolSearch', 'Deploy', 'Rollback'])

    def test_without_the_step_it_is_refused_as_it_was(self):
        with self.assertRaisesRegex(ContractError, 'unsupported_system_message_content'):
            native_options(conversation(addition(tool('Deploy'))))

    def test_a_message_holding_only_changes_stays_as_an_empty_one(self):
        result = with_inline_tools(conversation(addition(tool('Deploy')), note=None))
        self.assertEqual(result['messages'][-1], {'role': 'system', 'content': []})
        native_options(result)

    def test_a_later_request_reads_the_same_history(self):
        first = conversation(addition(tool('Deploy')))
        later = copy.deepcopy(first)
        later['messages'] += [
            {'role': 'assistant', 'content': [{'type': 'text', 'text': 'done'}]},
            {'role': 'user', 'content': 'again'}]
        shaped = history_shape(with_inline_tools(first)['messages'])
        self.assertEqual(history_shape(with_inline_tools(later)['messages'])[:len(shaped)], shaped)
        self.assertEqual(signature(configuration(with_inline_tools(first))['tools']),
                         signature(configuration(with_inline_tools(later))['tools']))

    def test_changes_apply_in_the_order_of_the_conversation(self):
        body = conversation(addition(tool('Deploy')))
        body['messages'] += [
            {'role': 'assistant', 'content': [{'type': 'text', 'text': 'ok'}]},
            {'role': 'user', 'content': 'next'},
            {'role': 'system', 'content': [reference('tool_removal', 'Deploy'), addition(tool('Audit'))]}]
        self.assertEqual(self.names(body), ['Read', 'ToolSearch', 'Audit'])

    def test_a_tool_defined_again_replaces_the_one_before_in_its_place(self):
        body = conversation(addition(tool('Read', description='the new one')))
        result = with_inline_tools(body)
        self.assertEqual([t['name'] for t in result['tools']], ['Read', 'ToolSearch'])
        self.assertEqual(result['tools'][0]['description'], 'the new one')

    def test_a_reference_offers_a_tool_the_request_already_declares(self):
        self.assertEqual(self.names(conversation(reference('tool_addition', 'Read'))), ['Read', 'ToolSearch'])
        with self.assertRaisesRegex(ContractError, 'unknown_tool_reference'):
            with_inline_tools(conversation(reference('tool_addition', 'Missing')))

    def test_a_withdrawn_tool_is_no_longer_offered(self):
        self.assertEqual(self.names(conversation(reference('tool_removal', 'Read'))), ['ToolSearch'])
        self.assertEqual(self.names(conversation(reference('tool_removal', 'Missing'))), ['Read', 'ToolSearch'])

    def test_changes_in_the_top_level_system_count_too(self):
        body = {'model': 'claude-sonnet-5-5', 'max_tokens': 8,
                'system': [{'type': 'text', 'text': 'be brief'}, addition(tool('Deploy'))],
                'messages': [{'role': 'user', 'content': 'hi'}]}
        result = with_inline_tools(body)
        self.assertEqual(result['system'], [{'type': 'text', 'text': 'be brief'}])
        self.assertEqual([t['name'] for t in result['tools']], ['Deploy'])
        native_options(result)

    def test_a_breakpoint_on_the_change_is_one_on_its_tool(self):
        hour = {'type': 'ephemeral', 'ttl': '1h'}
        result = with_inline_tools(conversation(addition(tool('Deploy')), addition(tool('Rollback'), cache_control=hour)))
        self.assertEqual([t.get('cache_control') for t in result['tools']], [None, None, None, hour])
        self.assertEqual(native_cache_ttl(result), '1h')
        mixed = conversation(addition(tool('Deploy'), cache_control={'type': 'ephemeral', 'ttl': '5m'}))
        mixed['messages'][0] = {'role': 'user', 'content': [
            {'type': 'text', 'text': 'find a tool', 'cache_control': hour}]}
        with self.assertRaisesRegex(ContractError, 'cache_ttl_mixed_unsupported'):
            native_cache_ttl(with_inline_tools(mixed))

    def test_a_change_this_relay_cannot_represent_is_refused(self):
        for block in ({'type': 'tool_addition', 'tool': {'type': 'mcp_toolset_reference', 'server_name': 's'}},
                      {'type': 'tool_removal', 'tool': {'type': 'mcp_tool_reference', 'server_name': 's', 'name': 'n'}},
                      {'type': 'tool_removal', 'tool': {'type': 'tool_definition', 'definition': tool('Read')}},
                      {'type': 'tool_addition', 'tool': {'type': 'tool_definition', 'definition': {'description': ''}}},
                      {'type': 'tool_addition', 'tool': {'type': 'tool_reference'}},
                      {'type': 'tool_addition'}):
            with self.subTest(block=block), self.assertRaisesRegex(ContractError, 'unsupported_system_message_content'):
                with_inline_tools(conversation(block))

    def test_an_added_tool_meets_the_rules_of_any_tool(self):
        for definition, code in ((tool('bad name'), 'invalid_or_duplicate_tool_name'),
                                 ({'name': 'NoSchema', 'description': ''}, 'missing_tool_schema')):
            with self.subTest(code=code), self.assertRaisesRegex(ContractError, code):
                native_options(with_inline_tools(conversation(addition(definition))))

    def test_a_request_without_changes_is_returned_as_it_is(self):
        body = conversation()
        self.assertIs(with_inline_tools(body), body)
        for other in ({'messages': 'x'}, [], {'model': 'm'}):
            self.assertIs(with_inline_tools(other), other)

    def test_other_blocks_and_other_roles_are_left_for_the_existing_checks(self):
        body = conversation({'type': 'image', 'source': {}})
        self.assertIs(with_inline_tools(body), body)
        in_user = conversation()
        in_user['messages'][0] = {'role': 'user', 'content': [addition(tool('Deploy'))]}
        self.assertIs(with_inline_tools(in_user), in_user)


class Recorded(http_fixtures.FixtureSession):
    def request(self, body):
        self.received = body
        return super().request(body)


class InlineToolChangesOverHTTP(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.created = []

        def factory(path, body):
            self.created.append(Recorded(path, body))
            return self.created[-1]

        self.server = NativeServer(("127.0.0.1", 0), http_fixtures.Health(), "k" * 40, self.root, factory,
                                   limits=Limits(models=("claude-sonnet-5-5",), concurrency=2))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, body):
        import http.client
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        connection.request("POST", "/v1/messages", json.dumps(body),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def audit(self):
        return [json.loads(line) for line in (self.root / "audit.jsonl").read_text().splitlines()]

    def first_turn(self, *added):
        """A conversation's first request: this fixture server imports no history."""
        body = conversation(*added)
        return {**body, 'messages': [body['messages'][0], body['messages'][-1]], 'stream': False,
                'metadata': {'user_id': str(uuid.uuid4())}}

    def test_the_session_is_given_the_tools_the_conversation_offers(self):
        status, _ = self.post(self.first_turn(addition(tool('Deploy'))))
        self.assertEqual(status, 200)
        received = self.created[0].received
        self.assertEqual([t['name'] for t in received['tools']], ['Read', 'ToolSearch', 'Deploy'])
        self.assertEqual(received['messages'][-1]['content'], [{'type': 'text', 'text': 'Loaded.'}])
        row = self.audit()[0]
        self.assertEqual((row['tools'], row['tools_offered']), (2, 3))
        self.assertNotIn('Deploy', json.dumps(row))

    def test_a_request_without_changes_is_recorded_as_before(self):
        body = self.first_turn()
        self.assertEqual(self.post(body)[0], 200)
        self.assertNotIn('tools_offered', self.audit()[0])
        self.assertEqual(self.created[0].received['tools'], body['tools'])

    def test_a_malformed_change_is_refused_before_any_session_and_recorded(self):
        status, raw = self.post(self.first_turn({'type': 'tool_addition', 'tool': {'type': 'mcp_toolset_reference'}}))
        self.assertEqual(status, 400)
        self.assertIn(b'unsupported_system_message_content', raw)
        self.assertEqual(self.created, [])
        row = self.audit()[0]
        self.assertEqual((row['error'], row['model'], len(row['request_sha256'])),
                         ('unsupported_system_message_content', 'claude-sonnet-5-5', 64))


if __name__ == '__main__':
    unittest.main()
