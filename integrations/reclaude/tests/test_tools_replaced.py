"""A conversation whose caller changes its tool list goes on without the thinking produced before.

The provider ties each thinking block to what was sent before it: the system
text, the tool list and every earlier message. A caller's Claude Code loads
tools as it needs them (WebSearch, WebFetch, Monitor, TaskStop, the tools of an
MCP server), so the list it sends grows in the middle of a conversation. The
relay used to resume its transcript with the new list. The provider then
dropped every thinking block that transcript held, on that request and on each
later one, and said so in the answer (`input_transformations`:
`thinking_dropped`, `prefix_binding_mismatch`). Seat 33871, 2026-12-16 to
12-21: 5,216 blocks in 374 answers, 13 of the 14 conversations concerned after
such a change.

Such a turn now starts from the caller's history without that thinking, the
way a turn does after the account behind the seat is replaced. The prompt is
written to the cache once either way: the tools are its first part.
"""
import copy
import json
import unittest
from unittest.mock import patch

import native_bridge_session as native
from native_bridge_session import ContractError, RequestRejected, tool_schema
from native_http import dropped_thinking
from test_native_branch import BranchFixture
from test_tool_call_branches import assistant, result, user

LATE = {'name': 'WebFetch', 'input_schema': {'type': 'object'}}


class ToolsReplaced(BranchFixture):
    def answered(self):
        """A paid turn of this relay that thought and answered, and the caller's next request."""
        with self.pool.lease('tenant-a', self.body) as session:
            history = self.dispatched(session, self.body, [self.thinking, {'type': 'text', 'text': 'answer'}])
        return session, {**self.body, 'messages': history + [user('next')]}

    def kinds(self, lines):
        return [b['type'] for line in lines for e in [json.loads(line)] if e.get('type') == 'assistant'
                for b in e['message']['content']]

    def test_the_same_tools_resume_the_transcript_and_keep_its_thinking(self):
        _, follow = self.answered()
        for restarted in (False, True):
            if restarted:
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restarted=restarted), self.pool.lease('tenant-a', follow) as session:
                self.assertFalse(session.tools_replaced(follow))
                self.assertIsNone(session.continuation_import(follow))
                self.assertFalse(session.stale_tools)

    def test_other_controls_are_still_applied_where_the_conversation_stands(self):
        _, follow = self.answered()
        for control in ({'max_tokens': 4096}, {'output_config': {'effort': 'high'}},
                        {'thinking': {'type': 'adaptive', 'display': 'omitted'}}):
            changed = {**follow, **control}
            with self.subTest(control=control), self.pool.lease('tenant-a', changed) as session:
                self.assertTrue(session.validate_configuration(changed))
                self.assertFalse(session.tools_replaced(changed))
                self.assertIsNone(session.continuation_import(changed))

    def test_new_tools_continue_from_the_callers_history_without_the_old_thinking(self):
        _, follow = self.answered()
        follow = {**follow, 'tools': self.body['tools'] + [LATE]}
        for restarted in (False, True):
            if restarted:  # the checkpoint on disk is what tells a new worker
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restarted=restarted), self.pool.lease('tenant-a', follow) as session:
                self.assertTrue(session.tools_replaced(follow))
                imported, tail = session.continuation_import(follow)
                self.assertTrue(session.stale_tools)
                self.assertEqual(tail, [{'type': 'text', 'text': 'next'}])
                self.assertEqual(imported[-1]['content'][0], self.thinking)  # the plan is the caller's history

    def test_the_turn_is_sent_once_with_the_new_tools_and_a_transcript_without_thinking(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.tearDown(); self.setUp()
                parent, history, answer, before = self.parent(['a1'], before=[self.thinking])
                self.assertIn('thinking', self.kinds(before + self.transcript(parent)))
                if restarted:
                    self.pool.close()
                    self.pool = self.new_pool()
                body = {**self.body, 'tools': self.body['tools'] + [LATE],
                        'messages': history + [user([result('a1')])]}
                with self.pool.lease('tenant-a', body) as session:
                    self.assertEqual(session.directory, parent.directory)
                    was = session.native_id
                    history = self.bill_one_turn(session, body)
                    self.assertEqual(session.cold_reason, 'tools_change')
                    self.assertNotEqual(session.native_id, was)
                    self.assertFalse(session.stale_tools)
                    self.assertEqual(session.tools, tool_schema(body['tools']))
                    self.assertEqual(json.loads((session.directory / 'tools.json').read_text()), session.tools)
                    lines = self.transcript(session)
                # The call and its place in the conversation are kept; only the thinking is gone.
                self.assertEqual(self.kinds(lines), ['text', 'tool_use'])
                self.assertNotIn('sig-own', '\n'.join(lines))
                # The next turn with the same list is this channel's own again.
                following = {**body, 'messages': history + [user('and then')]}
                with self.pool.lease('tenant-a', following) as session:
                    self.assertEqual(session.directory, parent.directory)
                    self.assertFalse(session.tools_replaced(following))
                    self.assertIsNone(session.continuation_import(following))

    def test_a_history_the_import_cannot_carry_is_resumed_where_it_stands(self):
        _, follow = self.answered()
        follow = {**follow, 'tools': self.body['tools'] + [LATE]}
        with self.pool.lease('tenant-a', follow) as session, patch.object(
                native, 'initial_request', side_effect=ContractError('unsupported_imported_history_content')):
            self.assertIsNone(session.continuation_import(follow))
            self.assertFalse(session.stale_tools)
            self.assertEqual(session.branch_note, 'tools_replaced_unsupported_imported_history_content')
            # The old way, unchanged: the new list is applied at the verified boundary.
            self.assertTrue(session.validate_configuration(follow))
            session.restart_for_request(follow)
            self.assertEqual(session.tools, tool_schema(follow['tools']))

    def test_a_relay_that_cannot_import_keeps_the_old_way(self):
        _, follow = self.answered()
        follow = {**follow, 'tools': self.body['tools'] + [LATE]}
        with self.pool.lease('tenant-a', follow) as session:
            session.history_profile = None
            self.assertIsNone(session.continuation_import(follow))
            self.assertFalse(session.stale_tools)

    def test_no_cli_is_started_ahead_of_the_turn_for_a_transcript_that_will_not_be_resumed(self):
        _, follow = self.answered()
        follow = {**follow, 'tools': self.body['tools'] + [LATE]}
        for restarted in (False, True):
            if restarted:
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restarted=restarted), self.pool.lease('tenant-a', follow) as session:
                session.prepare = lambda: self.fail('launched on the old transcript')
                with self.assertRaisesRegex(RequestRejected, '^prepare_configuration_change_requires_turn$'):
                    session.prepare_request(follow)
                self.assertFalse(session.failed)
                self.assertIsNotNone(session.continuation_import(follow))

    def test_a_replaced_account_and_replaced_tools_are_one_import(self):
        _, follow = self.answered()
        follow = {**follow, 'tools': self.body['tools'] + [LATE]}
        self.account('org-two')
        with self.pool.lease('tenant-a', follow) as session:
            self.assertTrue(session.organization_changed())
            self.assertIsNotNone(session.continuation_import(follow))
            self.assertTrue(session.stale_tools)


class DroppedThinking(unittest.TestCase):
    def test_only_counts_by_the_providers_reason_are_kept(self):
        message = {'id': 'msg_1', 'input_transformations': [
            {'type': 'thinking_dropped', 'reason': 'prefix_binding_mismatch', 'path': 'messages.2.content.0'},
            {'type': 'thinking_dropped', 'reason': 'prefix_binding_mismatch', 'path': 'messages.4.content.0'},
            {'type': 'thinking_dropped', 'reason': 'account_binding_mismatch', 'path': 'messages.6.content.0'},
            {'type': 'thinking_dropped', 'reason': 'Not A Code', 'path': 'messages.8.content.0'},
            {'type': 'thinking_passed', 'reason': 'prefix_binding_mismatch', 'path': 'messages.9.content.0'},
            'unexpected']}
        counts = dropped_thinking(message)
        self.assertEqual(counts, {'prefix_binding_mismatch': 2, 'account_binding_mismatch': 1, 'other': 1})
        self.assertNotIn('messages.', json.dumps(counts))

    def test_an_answer_that_lost_nothing_adds_nothing_to_the_record(self):
        for message in ({'id': 'msg_1'}, {'id': 'msg_1', 'input_transformations': []},
                        {'id': 'msg_1', 'input_transformations': None}, None, 'text',
                        {'input_transformations': [{'type': 'thinking_passed'}]}):
            self.assertIsNone(dropped_thinking(copy.deepcopy(message)))


if __name__ == '__main__':
    unittest.main()
