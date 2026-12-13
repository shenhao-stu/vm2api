"""History completed on another account, or by another client, imports without refusal.

Production 2026-12-01 (34053): 35 requests of conversations arriving from other
accounts were refused with unsupported_imported_history_content, and a user
turn whose note preceded its tool results with tool_results_must_precede_text.
The history a caller sends is the caller's own; blocks the native transcript
cannot carry are kept as text, and a user turn's results are put first. The
tool graph and the new turn stay exact.
"""
import copy
import unittest

import native_history as history
import test_native_configuration_channels as fixtures
from native_bridge_session import (ContractError, history_shape, initial_request, message_shape,
                                   signature, text_blocks)
from test_native_paid_sibling import result, tool, user


def assistant(content):
    return {'role': 'assistant', 'content': content}


def text(value):
    return {'type': 'text', 'text': value}


class ImportPlan(unittest.TestCase):
    def test_server_tool_and_other_account_owned_blocks_become_text(self):
        messages = [
            user([text('search news')]),
            assistant([
                {'type': 'server_tool_use', 'id': 'srv_1', 'name': 'web_search', 'input': {'q': 'news'}},
                {'type': 'web_search_tool_result', 'tool_use_id': 'srv_1', 'content': [
                    {'type': 'web_search_result', 'title': 'Hit', 'url': 'https://example.com'}]},
                {'type': 'compaction', 'content': 'earlier work, summarized'},
                text('Here is the summary.')]),
            user([text('continue')])]
        imported, tail = history.import_plan(copy.deepcopy(messages))
        self.assertEqual([b['type'] for b in imported[1]['content']], ['text'] * 4)
        self.assertIn('[server_tool_use: web_search]', imported[1]['content'][0]['text'])
        self.assertIn('{"q":"news"}', imported[1]['content'][0]['text'])
        self.assertIn('Hit', imported[1]['content'][1]['text'])
        self.assertIn('earlier work, summarized', imported[1]['content'][2]['text'])
        self.assertEqual(imported[1]['content'][3], text('Here is the summary.'))
        self.assertEqual(tail, [text('continue')])

    def test_a_downgraded_block_is_bounded(self):
        messages = [user([text('q')]),
                    assistant([{'type': 'mcp_tool_result', 'content': 'x' * 50000}, text('a')]),
                    user([text('next')])]
        imported, _ = history.import_plan(messages)
        self.assertLessEqual(len(imported[1]['content'][0]['text']), 4001)

    def test_the_new_turn_is_never_rewritten(self):
        messages = [user([text('hi')]), assistant([text('hello')]), user([{'type': 'unknown_new_block'}])]
        with self.assertRaisesRegex(history.HistoryError, '^unsupported_imported_history_content$'):
            history.import_plan(messages)

    def test_the_tool_graph_stays_exact(self):
        missing = [user([text('hi')]), assistant([tool('t1')]), user([text('no result')])]
        with self.assertRaisesRegex(history.HistoryError, '^imported_tool_result_set_mismatch$'):
            history.import_plan(missing)
        unanswered = [user([text('hi')]), assistant([tool('t1')]), assistant([text('moved on')]),
                      user([text('next')])]
        with self.assertRaisesRegex(history.HistoryError, '^imported_tool_result_missing$'):
            history.import_plan(unanswered)

    def test_results_lead_a_user_turn_in_history_and_in_the_new_turn(self):
        noted = user([text('note'), result('t1'), {'type': 'image', 'source': {
            'type': 'base64', 'media_type': 'image/png', 'data': 'AA=='}}])
        past = [user([text('run')]), assistant([tool('t1')]), copy.deepcopy(noted),
                assistant([text('done')]), user([text('next')])]
        imported, tail = history.import_plan(past)
        self.assertEqual([b['type'] for b in imported[2]['content']], ['tool_result', 'text', 'image'])
        self.assertEqual(tail, [text('next')])
        imported, tail = history.import_plan([user([text('run')]), assistant([tool('t1')]), copy.deepcopy(noted)])
        self.assertEqual(len(imported), 2)
        self.assertEqual([b['type'] for b in tail], ['tool_result', 'text', 'image'])

    def test_results_first_keeps_each_groups_order_and_leaves_ordered_turns_alone(self):
        ordered = [result('a'), result('b'), text('x')]
        self.assertIs(history.results_first(ordered), ordered)
        plain = [text('x'), text('y')]
        self.assertIs(history.results_first(plain), plain)
        mixed = [text('1'), result('a'), text('2'), result('b')]
        self.assertEqual(history.results_first(mixed), [result('a'), result('b'), text('1'), text('2')])
        self.assertEqual(history.results_first(['not a block', result('a')]), [result('a'), 'not a block'])


class ForeignThinking(unittest.TestCase):
    thinking = {'type': 'thinking', 'thinking': 'from another account', 'signature': 'foreign'}
    redacted = {'type': 'redacted_thinking', 'data': 'opaque'}

    def test_a_tool_loop_changing_account_keeps_its_tool_use_and_drops_the_thinking(self):
        loop = assistant([self.thinking, self.redacted, tool('t1')])
        cleaned = history.without_foreign_thinking([user([text('hi')]), loop], set(), signature)
        self.assertEqual(cleaned[1]['content'], [tool('t1')])
        self.assertEqual(loop['content'][0], self.thinking)  # the caller's message is not touched

    def test_own_thinking_is_kept(self):
        own = assistant([self.thinking, tool('t1')])
        cleaned = history.without_foreign_thinking([user([text('hi')]), own], {signature(own)}, signature)
        self.assertIs(cleaned[1], own)

    def test_no_assistant_message_is_left_empty_or_ending_in_thinking(self):
        only = assistant([self.thinking])
        empty = assistant([])
        cleaned = history.without_foreign_thinking([only, empty], set(), signature)
        self.assertEqual([m['content'] for m in cleaned], [[text('(no content)')]] * 2)
        kept = history.without_foreign_thinking([only], {signature(only)}, signature)
        self.assertEqual(kept[0]['content'], [self.thinking, text('(no content)')])


class EmptyAnswerPlaceholder(unittest.TestCase):
    """A Claude Code caller sends an answer that came back empty as the text "(no content)"."""

    def test_it_is_left_out_like_any_answer_that_shows_nothing(self):
        for content in ([text('(no content)')], [text(' (no content)\n')],
                        [{'type': 'thinking', 'thinking': 't', 'signature': 's'}, text('(no content)')]):
            with self.subTest(content=content):
                self.assertTrue(history.shows_nothing(content))
                # The only answer so far: both user turns are still the first turn.
                self.assertEqual(history.import_plan([user([text('quota')]), assistant(content),
                                                      user([text('and then?')])]),
                                 ([], [text('quota'), text('and then?')]))

    def test_the_turn_before_and_after_it_reach_the_provider_as_one(self):
        messages = [user([text('start')]), assistant([text('calling'), tool('t1')]), user([result('t1')]),
                    assistant([text('(no content)')]), user([text('continue')])]
        prefix, tail = history.import_plan(messages)
        self.assertEqual(prefix, messages[:2])
        self.assertEqual(tail, [result('t1'), text('continue')])

    def test_an_answer_that_says_more_is_kept(self):
        for content in ([text('(no content) but more')], [text('(no content)'), tool('t1')]):
            with self.subTest(content=content):
                self.assertFalse(history.shows_nothing(content))


class WorkerAdmission(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def test_a_note_before_tool_results_is_the_same_request_as_results_first(self):
        noted = user([text('note'), result('t1')])
        ordered = user([result('t1'), text('note')])
        self.assertEqual(text_blocks(noted['content']), ordered['content'])
        self.assertEqual(signature(message_shape(noted)), signature(message_shape(ordered)))
        self.assertEqual(noted['content'][0], text('note'))  # the caller's body is not rewritten

    def test_history_from_another_account_is_admitted_and_imported(self):
        self.body = {**self.body, 'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
        arriving = {**self.body, 'messages': [
            user('start'),
            assistant([{'type': 'thinking', 'thinking': 'elsewhere', 'signature': 'foreign'},
                       {'type': 'server_tool_use', 'id': 'srv_1', 'name': 'web_search', 'input': {}},
                       tool('call_elsewhere')]),
            user([text('note'), result('call_elsewhere')])]}
        with self.pool.lease('tenant-a', arriving) as session:
            self.assertFalse(session.history)
            imported, tail = initial_request(arriving, allow_history_import=True)
            self.assertEqual([b['type'] for b in imported[1]['content']], ['thinking', 'text', 'tool_use'])
            self.assertEqual([b['type'] for b in tail], ['tool_result', 'text'])
            cleaned = history.without_foreign_thinking(imported, set(), signature)
            self.assertEqual([b['type'] for b in cleaned[1]['content']], ['text', 'tool_use'])
            history_after = self.completed(session, arriving, 'answer on this account')
        following = {**arriving, 'messages': history_after + [user('next')]}
        with self.pool.lease('tenant-a', following) as again:
            self.assertEqual(again.directory, session.directory)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', arriving):
                self.fail('the imported turn ran twice')


if __name__ == '__main__':
    unittest.main()


class EmptyAnswers(unittest.TestCase):
    """The native CLI drops an answer that shows nothing; it cannot be resumed at."""

    THINKING = {'type': 'thinking', 'thinking': 'x', 'signature': 's'}

    def plan(self, messages):
        from native_history import import_plan
        return import_plan(messages)

    def user(self, *blocks):
        return {'role': 'user', 'content': list(blocks)}

    def text(self, value):
        return {'type': 'text', 'text': value}

    def test_an_empty_answer_after_tool_results_resumes_at_the_tool_call_with_one_user_turn(self):
        call = {'type': 'tool_use', 'id': 'toolu_1', 'name': 'Read', 'input': {}}
        result = {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': 'done'}
        for empty in ([self.THINKING], [self.THINKING, self.text(' \n')], []):
            prefix, tail = self.plan([
                self.user(self.text('go')), {'role': 'assistant', 'content': [call]}, self.user(result),
                {'role': 'assistant', 'content': empty}, self.user(self.text('and now?'))])
            self.assertEqual([m['role'] for m in prefix], ['user', 'assistant'])
            self.assertEqual(prefix[-1]['content'], [call])
            self.assertEqual(tail, [result, self.text('and now?')])

    def test_an_empty_answer_in_the_middle_merges_the_turns_around_it(self):
        prefix, tail = self.plan([
            self.user(self.text('one')), {'role': 'assistant', 'content': [self.THINKING]},
            self.user(self.text('two')), {'role': 'assistant', 'content': [self.text('answer')]},
            self.user(self.text('three'))])
        self.assertEqual([m['role'] for m in prefix], ['user', 'assistant'])
        self.assertEqual(prefix[0]['content'], [self.text('one'), self.text('two')])
        self.assertEqual(tail, [self.text('three')])

    def test_only_empty_answers_so_far_is_still_the_first_turn(self):
        prefix, tail = self.plan([self.user(self.text('one')), {'role': 'assistant', 'content': [self.THINKING]},
                                  self.user(self.text('two'))])
        self.assertEqual((prefix, tail), ([], [self.text('one'), self.text('two')]))

    def test_an_answer_with_anything_to_show_is_kept(self):
        prefix, _ = self.plan([self.user(self.text('one')),
                               {'role': 'assistant', 'content': [self.THINKING, self.text('answer')]},
                               self.user(self.text('two'))])
        self.assertEqual([b['type'] for b in prefix[-1]['content']], ['thinking', 'text'])
