"""The same tool results with something else said is a turn the caller composed.

A turn ran to its end, and the caller then sent the same history and the same
results once more, with something added: it had not kept the answer (an answer
interrupted while it was awaited), and went on in its own words, or under new
context in the system text that follows the turn. Results alone decided, so
every such request was refused as `request_already_consumed`
(`tool_result_without_pending_owner`): seven in 70 seconds for one conversation,
which only went on once the caller rewound it (2026-12-15).
"""
import unittest

import test_tool_call_branches as branches
from test_tool_call_branches import assistant, call, result, text, user
from native_bridge_session import history_shape, message_shape, signature
from native_channel_policy import consistent_snapshot
from native_channel_store import read_json
from native_tool_handoff import accompanying_words, given_results
import native_bridge_session as native


def system(value):
    return {'role': 'system', 'content': [text(value)]}


class SameResultsNewWords(branches.Branches):
    # Only this module's cases run here; the inherited ones run in their own module.
    for name in [n for n in dir(branches.Branches) if n.startswith('test_')]:
        locals()[name] = None
    del name

    def answered(self, tail=(), calls=('a1',)):
        """A call, its result, and the answer to it: a turn that ran to its end."""
        parent, history, _ = self.parent_turn(list(calls))
        first = {**self.body, 'messages': history + [user([result(c) for c in calls]), *tail]}
        with self.pool.lease('tenant-a', first) as session:
            self.assertIs(session, parent)
            self.dispatched(session, first, 'the answer the caller did not keep')
        return parent, history, first

    def test_text_added_to_the_results_runs_as_the_callers_own_turn(self):
        # Text after the exact claimed input already ran before words were recorded.
        parent, history, first = self.answered()
        again = {**self.body, 'messages': history + [
            user([result('a1'), text('[Request interrupted by user]'), text('do it another way')])]}
        with self.pool.lease('tenant-a', again) as session:
            self.assertIsNot(session, parent)
            self.dispatched(session, again, 'the other way')
        self.refused(again, 'request_already_consumed')
        self.refused(first, 'request_already_consumed')

    def test_so_does_new_system_text_after_the_turn(self):
        parent, history, first = self.answered(tail=[system('reminder one')])
        for tail in ([system('reminder two')], []):
            with self.subTest(tail=tail):
                again = {**self.body, 'messages': history + [user([result('a1')]), *tail]}
                with self.pool.lease('tenant-a', again) as session:
                    self.assertIsNot(session, parent)
                    self.dispatched(session, again, 'under other context')
                self.refused(again, 'request_already_consumed')

    def test_text_and_system_text_may_both_differ(self):
        parent, history, first = self.answered(tail=[system('reminder one')])
        again = {**self.body, 'messages': history + [
            user([result('a1'), text('[Request interrupted by user]')]), system('reminder two')]}
        with self.pool.lease('tenant-a', again) as session:
            self.assertIsNot(session, parent)

    def test_the_same_words_in_another_shape_are_the_turn_that_ran(self):
        parent, history, first = self.answered(tail=[system('reminder one')])
        # The caller's copy of the answer lost the call's input, results are spelled as blocks,
        # and a blank text block came along: nothing the caller composed.
        reshaped = {**self.body, 'messages': self.body['messages'] + [
            assistant([{**call('a1'), 'input': {}}]),
            user([{**result('a1'), 'content': [text('real result')]}, text('  ')]),
            system('reminder one')]}
        self.assertNotEqual(signature(history_shape(reshaped['messages'])),
                            signature(history_shape(first['messages'])))
        self.refused(reshaped, 'request_already_consumed')

    def test_a_turn_from_before_words_were_recorded_keeps_the_old_refusal(self):
        parent, history, first = self.answered(tail=[system('reminder one')])
        claim = parent.directory / 'caller-grants' / (signature(history_shape(first['messages'])) + '.json')
        value = read_json(claim)
        self.assertEqual(len(value.pop('tool_turn_words')), 64)
        branches.write_json(claim, value)
        self.restart()
        self.refused({**self.body, 'messages': history + [user([result('a1')]), system('reminder two')]},
                     'request_already_consumed')

    def test_recorded_words_must_be_a_digest(self):
        parent, history, first = self.answered()
        claim = parent.directory / 'caller-grants' / (signature(history_shape(first['messages'])) + '.json')
        branches.write_json(claim, {**read_json(claim), 'tool_turn_words': 'not a digest'})
        self.restart()
        self.refused({**self.body, 'messages': history + [user([result('a1')]), system('other context')]},
                     'native_channel_evidence_unknown')


class Words(unittest.TestCase):
    def words(self, *messages):
        return accompanying_words([message_shape(m) for m in messages], signature)

    def test_what_is_said_with_the_results_and_after_the_turn_decides(self):
        base = self.words(user([result('a1')]))
        same = [
            (user([{**result('a1'), 'content': [text('real result')], 'cache_control': {'type': 'ephemeral'}}]),),
            (user([result('a1', 'another result')]),),
            (user([result('a1'), text('  \n')]),),
            (user([result('a1')]), system('')),
            (assistant('earlier'), user([result('a1')])),
        ]
        for messages in same:
            with self.subTest(messages=messages):
                self.assertEqual(self.words(*messages), base)
        different = [
            (user([result('a1'), text('more')]),),
            (user([result('a1')]), system('context')),
            (user([result('a1'), {'type': 'image', 'source': {'type': 'url', 'url': 'https://example.com/a.png'}}]),),
        ]
        digests = {self.words(*messages) for messages in different}
        self.assertEqual(len(digests | {base}), len(different) + 1)
        self.assertNotEqual(self.words(user([result('a1'), text('a'), text('b')])),
                            self.words(user([result('a1'), text('b'), text('a')])))

    def test_a_refused_repeat_is_recorded_by_kinds_and_sizes_only(self):
        from native_http import final_turn_shape
        body = {'messages': [user('PRIVATE'), assistant([call('a1')]),
                             user([result('a1', 'PRIVATE'), text('PRIVATE WORDS'), {'type': 'PRIVATE KIND'}]),
                             system('PRIVATE CONTEXT'), {'role': 'system', 'content': 'PRIVATE'}]}
        shape = final_turn_shape(body)
        self.assertEqual(shape, {'role': 'user', 'blocks': ['tool_result', 'text:13', 'other'],
                                 'system_after': [['text:15'], ['text:7']]})
        self.assertNotIn('PRIVATE', str(shape))
        self.assertIsNone(final_turn_shape({'messages': [system('only')]}))
        self.assertIsNone(final_turn_shape({'messages': 'x'}))

    def test_recorded_turns_must_be_well_formed(self):
        key = 'a' * 64
        identity = branches.Identity(key, 'opus', 'b' * 64, 'c' * 64)
        channel = branches.Channel(key, identity, 'idle', 4, 'd' * 64)
        given = frozenset({('a1', 'e' * 64)})

        def snapshot(**fields):
            return branches.Snapshot(key, (channel,), frozenset(), True, 1, issued_tool_ids=frozenset({'a1'}),
                                     taken_results=frozenset({given}), **fields)

        for good in ({}, {'taken_turns': frozenset({(given, 'f' * 64)})}, {'taken_unworded': frozenset({given})}):
            self.assertTrue(consistent_snapshot(snapshot(**good), native), good)
        other = frozenset({('a2', 'e' * 64)})
        for bad in ({'taken_turns': {(given, 'f' * 64)}}, {'taken_turns': frozenset({(given, 'short')})},
                    {'taken_turns': frozenset({(other, 'f' * 64)})}, {'taken_turns': frozenset({(given,)})},
                    {'taken_unworded': frozenset({other})}, {'taken_unworded': {given}}):
            self.assertFalse(consistent_snapshot(snapshot(**bad), native), bad)


if __name__ == '__main__':
    unittest.main()
