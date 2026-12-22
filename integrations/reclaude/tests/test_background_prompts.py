"""What Claude Code asks on its own after an answer must not cost the conversation its cache.

Production 2026-12-21 13:47 to 12-22 21:11 (33871): 74 such questions ran in the
conversation's own channel. The caller never sends the exchange again, so 58 of
the 61 large turns that followed matched no channel and were rebuilt from the
caller's history: 58% of their input was read from the cache instead of 96%,
4.5M tokens were written again, and the first event came after 7.9 s instead of
3.4 s (medians).
"""
import copy
import json
import unittest
import uuid
from unittest.mock import Mock, patch

import native_bridge_session as native
from native_channel_policy import BACKGROUND_PROMPTS, background_prompt
from native_channel_store import read_json
from native_bridge_session import ContractError
from test_native_branch import BranchFixture
from test_tool_call_branches import assistant, call, result, text, user

SUGGEST = '[SUGGESTION MODE: Suggest what the user might naturally type next.]'
RECAP = 'The user stepped away and is coming back. Recap in under 40 words.'


class Wording(unittest.TestCase):
    def test_only_the_clients_own_words_at_the_end_of_the_conversation_count(self):
        def told(content, after=()):
            return background_prompt(native.history_shape(
                [user('a'), assistant('b'), user(content), *after]))
        for words in (SUGGEST, RECAP):
            self.assertTrue(told(words))
            self.assertTrue(told([text('<system-reminder>note</system-reminder>'), text(words)]))
        self.assertFalse(told('what is [SUGGESTION MODE: in my log?'))
        self.assertFalse(told([text(SUGGEST), text('and now my question')]))
        self.assertFalse(told(SUGGEST, [assistant('c'), user('next')]))
        shape = native.history_shape([user('a'), assistant([call('t')]), user([result('t'), text(SUGGEST)])])
        self.assertFalse(background_prompt(shape))
        self.assertEqual(len(BACKGROUND_PROMPTS), 2)


class Answered(BranchFixture):
    answer = [{'type': 'thinking', 'thinking': 'plan', 'signature': 'sig-own'}, text('done')]

    def turn(self, body=None):
        """A finished text answer on the conversation's channel, with its CLI's transcript."""
        body = body or self.body
        with self.pool.lease('tenant-a', body) as main:
            history = self.dispatched(main, body, copy.deepcopy(self.answer))
        return main, history, self.transcribed(main, history, self.answer)

    def saying(self, history, words, **changed):
        return {**self.body, **changed, 'messages': history + [user(words)]}


class Aside(Answered):
    def test_the_users_next_message_finds_the_channel_as_it_was_left(self):
        for words in (SUGGEST, RECAP):
            with self.subTest(words):
                conversation = {'user_id': str(uuid.uuid4())}
                main, history, before = self.turn({**self.body, 'metadata': conversation})
                ask = self.saying(history, words, metadata=conversation)
                with self.pool.lease('tenant-a', ask) as aside:
                    self.assertIsNot(aside, main)
                    self.assertIs(aside.background, True)
                    started = aside.native_id
                    self.bill_one_turn(aside, ask)
                    self.assertEqual((aside.cold_reason, aside.branch_note), ('branch', None))
                    lines = self.transcript(aside, started)
                    self.assertEqual(len(lines), len(before) + 1)
                    shown = [b for line in lines[len(before):] for b in json.loads(line)['message']['content']]
                    # The whole answer as this account issued it: its thinking is its own.
                    self.assertEqual(shown, self.answer)
                self.assertNotIn(aside.directory.name, self.pool.entries)
                following = self.saying(history, 'next', metadata=conversation)
                with self.pool.lease('tenant-a', following) as again:
                    self.assertIs(again, main)
                    self.assertIs(again.background, False)

    def test_the_users_message_does_not_wait_for_a_question_still_being_answered(self):
        main, history, _ = self.turn()
        with self.pool.lease('tenant-a', self.saying(history, SUGGEST)) as aside:
            with self.pool.lease('tenant-a', self.saying(history, 'next')) as again:
                self.assertIs(again, main)
                # The conversation's own running turn still holds its next one back.
                with self.assertRaisesRegex(ContractError, '^session_busy$'):
                    with self.pool.lease('tenant-a', self.saying(history, 'and another')):
                        self.fail('two turns of one conversation at once')
            with self.assertRaisesRegex(ContractError, '^native_request_in_flight_no_replay$|^session_busy$'):
                with self.pool.lease('tenant-a', self.saying(history, SUGGEST)):
                    self.fail('the same question twice')
            self.assertIsNot(aside, main)

    def test_a_question_the_client_gave_up_leaves_the_conversation_alone(self):
        main, history, _ = self.turn()
        ask = self.saying(history, SUGGEST)
        with self.pool.lease('tenant-a', ask) as aside:
            aside.caller_request_sha = native.signature(native.history_shape(ask['messages']))
            aside.dispatch_process = Mock(poll=lambda: None)
            (aside.directory / 'dispatch').mkdir(exist_ok=True)
            aside.authorize_dispatch()
            aside.dispatch_process = None
            aside.failed = True
            aside.checkpoint('failed')
        with self.pool.lease('tenant-a', self.saying(history, 'next')) as again:
            self.assertIs(again, main)
        with self.assertRaisesRegex(ContractError, 'consumed'):
            with self.pool.lease('tenant-a', ask):
                self.fail('a claimed question ran again')

    def test_a_user_who_types_the_words_continues_from_that_answer(self):
        main, history, _ = self.turn()
        with self.pool.lease('tenant-a', self.saying(history, RECAP)) as aside:
            answered = self.dispatched(aside, self.saying(history, RECAP), 'a recap')
        with self.pool.lease('tenant-a', self.saying(answered, 'go on')) as again:
            self.assertEqual(again.directory.name, aside.directory.name)
            self.assertIs(again.background, False)

    def test_an_answer_that_calls_tools_keeps_its_cli_for_the_results(self):
        main, history, _ = self.turn()
        with self.pool.lease('tenant-a', self.saying(history, RECAP)) as aside:
            asked = self.dispatched(aside, self.saying(history, RECAP), [call('t1')], ['t1'])
        self.assertIs(self.pool.entries[aside.directory.name].session, aside)
        with self.pool.lease('tenant-a', {**self.body, 'messages': asked + [user([result('t1')])]}) as again:
            self.assertIs(again, aside)

    def test_a_full_pool_gives_it_the_longest_idle_cli_but_never_the_conversations_own(self):
        """33871 keeps 20 of 20 CLIs: without this every question would run in the conversation."""
        main, history, _ = self.turn()
        others = [self.turn({**self.body, 'metadata': {'user_id': str(uuid.uuid4())}})[0] for _ in range(2)]
        for age, session in enumerate((main, *others)):
            # The conversation itself has been idle the longest: its user stepped away.
            self.pool.entries[session.directory.name].touched = age - 100
        ask = self.saying(history, RECAP)
        with patch.object(self.pool, 'capacity', 3):
            with self.pool.lease('tenant-a', ask) as aside:
                self.assertIs(aside.background, True)
                self.assertEqual(set(self.pool.entries),
                                 {s.directory.name for s in (main, others[1], aside)})
            with self.pool.lease('tenant-a', self.saying(history, 'next')) as again:
                self.assertIs(again, main)
            self.assertEqual(len(self.pool.entries), 2)

    def test_without_room_or_a_cached_prefix_it_runs_in_the_conversations_channel(self):
        main, history, _ = self.turn()
        ask = self.saying(history, SUGGEST)
        with patch.object(self.pool, 'host_low', lambda: True):
            with self.pool.lease('tenant-a', ask) as session:
                self.assertIs(session, main)
        with patch.object(self.pool, 'capacity', 1), self.pool.lease('tenant-a', ask) as session:
            self.assertIs(session, main)
        with self.pool.lease('tenant-a', ask, aside=False) as session:
            self.assertIs(session, main)
        with patch.object(self.pool.channel_store, 'native_branches', False):
            with self.pool.lease('tenant-a', ask) as session:
                self.assertIs(session, main)
        # An answer from before this version recorded nothing a branch could start from.
        path = next((main.directory / 'caller-grants').glob('*.json'))
        claim = read_json(path)
        claim.pop('completed_checkpoint')
        path.write_text(json.dumps(claim))
        with self.pool.lease('tenant-a', ask) as session:
            self.assertIs(session, main)
        self.assertEqual(set(self.pool.entries), {main.directory.name})


class EditedMessage(Answered):
    """A user who rewinds and says something else after the same answer keeps the cached prefix too."""

    def test_an_edited_message_starts_from_the_answer_it_follows(self):
        main, history, before = self.turn()
        with self.pool.lease('tenant-a', self.saying(history, 'first wording')) as session:
            self.dispatched(session, self.saying(history, 'first wording'), 'an answer')
        edited = self.saying(history, 'second wording')
        with self.pool.lease('tenant-a', edited) as session:
            self.assertIsNot(session, main)
            started = session.native_id
            self.bill_one_turn(session, edited)
            self.assertEqual((session.cold_reason, session.branch_note), ('branch', None))
            lines = self.transcript(session, started)
            shown = [b for line in lines[len(before):] for b in json.loads(line)['message']['content']]
            self.assertEqual(shown, self.answer)

    def test_an_answer_the_caller_changed_brings_no_thinking(self):
        main, history, before = self.turn()
        with self.pool.lease('tenant-a', self.saying(history, 'first wording')) as session:
            self.dispatched(session, self.saying(history, 'first wording'), 'an answer')
        changed = history[:-1] + [assistant([self.answer[0], text('done, but not in these words')])]
        with self.pool.lease('tenant-a', self.saying(changed, 'next')) as session:
            started = session.native_id
            self.bill_one_turn(session, self.saying(changed, 'next'))
            shown = [b for line in self.transcript(session, started)[len(before):]
                     for b in json.loads(line)['message']['content']]
            self.assertEqual([b['type'] for b in shown], ['text'])


class Witness(unittest.TestCase):
    def test_a_reply_without_calls_must_be_the_whole_answer(self):
        same = native._branch_thinking_matches
        thought = {'type': 'thinking', 'thinking': 'p', 'signature': 's'}
        self.assertTrue(same(assistant([thought, text('x')]), assistant([thought, text('x')])))
        self.assertFalse(same(assistant([thought, text('x')]), assistant([thought, text('y')])))
        self.assertFalse(same(assistant([thought, call('t')]), assistant([thought])))


if __name__ == '__main__':
    unittest.main()
