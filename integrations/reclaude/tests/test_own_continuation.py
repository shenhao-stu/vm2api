"""A turn whose caller returned our call in its own words keeps the channel's cached prefix.

The caller runs the tools. Claude Code returns some calls as it ran them: a Bash
command without the directory change it already stands in, an Edit with the
option it assumed. The CLI waits for the call it issued, so such a turn starts
from a new transcript. Built from the caller's history alone, that transcript
differs from the first turn on from what the provider last saw, and the whole
conversation is paid for again: 230 such turns in 48 hours, 54 of them without
any cache, up to 612k tokens each (2026-12-16).
"""
import copy
import json
import unittest
from unittest.mock import patch

import native_bridge_session as native
from native_bridge_session import ContractError
from native_channel_store import BRANCH_FAILURES, read_json
from native_history import transcript_path
from test_native_branch import BranchFixture
from test_tool_call_branches import assistant, call, result, text, user


class OwnContinuation(BranchFixture):
    def issued(self, before=None, messages=None):
        """A paid turn that waits for one call, with the transcript its CLI wrote."""
        if messages is not None:
            self.body['messages'] = messages
        return self.parent(['a1'], before=[self.thinking] if before is None else before)

    def returned(self, history, *after):
        """The caller's next request: the call as it ran it, then the result and what follows."""
        messages = copy.deepcopy(history)
        issued = next(b for b in messages[-1]['content'] if b['type'] == 'tool_use')
        issued['input'] = {**issued['input'], 'replace_all': False}
        return {**self.body, 'messages': messages + [user([result('a1')]), *after]}

    def turn(self, body, parent=None):
        with self.pool.lease('tenant-a', body) as session:
            if parent is not None:
                self.assertEqual(session.directory, parent.directory)
            was = session.native_id
            # bill_one_turn runs the real request(); the transcript it starts from is the one it names.
            history = self.bill_one_turn(session, body)
            self.assertNotEqual(session.native_id, was)
            return session, history, [json.loads(line) for line in self.transcript(session)]

    def assert_copied(self, lines, before, native_id):
        self.assertEqual([{**json.loads(line), 'sessionId': native_id} for line in before], lines[:len(before)])

    def test_a_call_returned_in_the_callers_words_keeps_everything_before_it(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.tearDown(); self.setUp()
                parent, history, answer, before = self.issued()
                if restarted:
                    self.pool.close()
                    self.pool = self.new_pool()
                body = self.returned(history)
                session, _, lines = self.turn(body, parent)
                self.assertEqual((session.cold_reason, session.branch_note), ('continued', None))
                self.assert_copied(lines, before, session.native_id)
                self.assertEqual(len(lines), len(before) + 1)
                # The answer as its caller returned it, with the thinking this account signed for it.
                self.assertEqual(lines[-1]['message']['content'], [
                    self.thinking, {**call('a1'), 'name': 'mcp__caller__Agent',
                                    'input': {**call('a1')['input'], 'replace_all': False}}])
                chain = [line for line in lines[:-1] if 'uuid' in line]
                self.assertEqual(lines[-1]['parentUuid'], chain[-1]['uuid'])
                counts = session.channel_store.branch_state()
                self.assertEqual((counts['started'], counts['completed'], counts['failed']), (1, 1, 0))

    def test_the_old_transcript_is_left_as_it_was(self):
        parent, history, _, _ = self.issued()
        old = transcript_path(self.profile, parent.directory, parent.native_id)
        content = old.read_bytes()
        self.turn(self.returned(history), parent)
        self.assertEqual(old.read_bytes(), content)

    def test_turns_completed_elsewhere_follow_the_channels_own_lines(self):
        parent, history, _, before = self.issued()
        foreign = {'type': 'thinking', 'thinking': 'elsewhere', 'signature': 'sig-other'}
        body = self.returned(history, assistant([foreign, text('done elsewhere')]), user('and now?'))
        session, _, lines = self.turn(body, parent)
        self.assertEqual(session.cold_reason, 'continued')
        self.assert_copied(lines, before, session.native_id)
        rest = [(line['type'], [b['type'] for b in line['message']['content']]) for line in lines[len(before):]]
        # The other account's thinking is left out; this channel's own is kept.
        self.assertEqual(rest, [('assistant', ['thinking', 'tool_use']), ('user', ['tool_result']),
                                ('assistant', ['text'])])

    def test_an_empty_answer_earlier_does_not_shift_what_is_copied(self):
        empty = assistant([{'type': 'thinking', 'thinking': 'nothing to say', 'signature': 'sig-empty'}])
        parent, history, _, before = self.issued(messages=[
            user('shared anchor'), assistant('shared answer'), user('go on'), empty, user('do it')])
        session, _, lines = self.turn(self.returned(history), parent)
        self.assertEqual(session.cold_reason, 'continued')
        self.assert_copied(lines, before, session.native_id)
        self.assertEqual([line['type'] for line in lines[len(before):]], ['assistant'])

    def test_a_system_note_before_the_first_turn_does_not_shift_it_either(self):
        parent, history, _, before = self.issued(messages=[
            {'role': 'system', 'content': 'a note'}, user('shared anchor'), assistant('shared answer'), user('do it')])
        session, _, lines = self.turn(self.returned(history), parent)
        self.assertEqual(session.cold_reason, 'continued')
        self.assertEqual([line['type'] for line in lines[len(before):]], ['assistant'])

    def test_an_answer_not_yet_in_the_transcript_is_continued_from_the_request_that_asked_for_it(self):
        parent, history, _, before = self.issued()
        path = transcript_path(self.profile, parent.directory, parent.native_id)
        path.write_text('\n'.join(before) + '\n', encoding='utf-8')
        session, _, lines = self.turn(self.returned(history), parent)
        self.assertEqual(session.cold_reason, 'continued')
        self.assert_copied(lines, before, session.native_id)
        self.assertEqual(len(lines), len(before) + 1)

    def imported(self, body, parent, note):
        session, _, lines = self.turn(body, parent)
        self.assertEqual((session.cold_reason, session.branch_note), ('continuation', note))
        self.assertNotIn('attachment', [line['type'] for line in lines])
        self.assertEqual(session.channel_store.branch_state()['started'], 0)
        return lines

    def test_without_a_usable_transcript_the_callers_history_is_imported_as_before(self):
        parent, history, _, _ = self.issued()
        transcript_path(self.profile, parent.directory, parent.native_id).unlink()
        lines = self.imported(self.returned(history), parent, 'native_prefix_unavailable')
        self.assertEqual([line['type'] for line in lines], ['user', 'assistant', 'user', 'assistant'])

    def test_a_replaced_account_never_gets_the_old_accounts_lines(self):
        parent, history, _, _ = self.issued()
        with self.pool.lease('tenant-a', self.returned(history)) as session:
            session.organization = 'org-one'
        self.account('org-two')
        lines = self.imported(self.returned(history), parent, None)
        self.assertNotIn('thinking', json.dumps([line['message']['content'] for line in lines]))

    def test_switched_off_or_stopped_after_failures_the_history_is_imported(self):
        for stopped in ('off', 'failures', 'conversation'):
            with self.subTest(stopped=stopped):
                self.tearDown(); self.setUp()
                parent, history, _, _ = self.issued()
                store = parent.channel_store
                if stopped == 'off':
                    store.native_branches = False
                elif stopped == 'failures':
                    store.branch_counts['failures_in_a_row'] = BRANCH_FAILURES
                else:
                    logical = read_json(parent.directory / '.configuration-channel.json')['logical']
                    (store.directory / (logical + '.no-branch')).touch()
                self.imported(self.returned(history), parent, None)

    def test_an_answer_the_import_rewrote_is_imported_as_before(self):
        parent, history, _, _ = self.issued()
        plan = native.import_plan

        def moved(messages):
            kept, tail = plan(messages)
            return kept[1:], tail
        with patch.object(native, 'import_plan', moved):
            self.imported(self.returned(history), parent, 'own_answer_not_imported')

    def test_a_failed_start_is_counted_and_not_repeated_in_this_conversation(self):
        parent, history, _, _ = self.issued()
        body = self.returned(history)
        with self.assertRaises(ContractError):
            with self.pool.lease('tenant-a', body) as session:
                def broken():
                    raise ContractError('native_stream_incomplete')
                session.prepare = broken
                list(session.request(body))
        store = parent.channel_store
        counts = store.branch_state()
        self.assertEqual((counts['started'], counts['completed'], counts['failed']), (1, 0, 1))
        self.assertFalse(store.own_start(parent))

    def test_an_unchanged_call_is_still_answered_by_the_running_cli(self):
        parent, history, _, _ = self.issued()
        body = {**self.body, 'messages': history + [user([result('a1')])]}
        with self.pool.lease('tenant-a', body) as session:
            self.assertIs(session, parent)
            self.assertIsNone(session.continuation_import(body))


if __name__ == '__main__':
    unittest.main()
