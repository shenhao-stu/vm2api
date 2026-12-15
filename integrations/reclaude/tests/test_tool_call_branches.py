"""A tool call may be answered by more than one turn, once per different answer.

Production 2026-12-13 20:46 (34060, claude-cli 2.1.345): one answer issued five
Agent calls. Each subagent forked at its call: it continued from the parent's
history, its own call and a placeholder result, with its task as new text. All
of them were refused with history_prefix_mismatch (16 requests) because the
calls belonged to the parent's channel, and the five calls returned errors.
With a single call the fork is indistinguishable from the parent's own
continuation; it took the parent's channel, and the real result that followed
would have been refused as already consumed.
"""
import copy
import itertools
import json
import unittest
import uuid
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, history_shape, message_shape, signature
from native_channel_policy import Channel, Identity, Snapshot, consistent_snapshot
from native_channel_store import read_json, write_json
from native_tool_handoff import given_results
import test_native_paid_sibling as sibling
import native_bridge_session as native

CLOCK = itertools.count(1_797_000_000_000, 1000)


def user(content):
    return {'role': 'user', 'content': content}


def assistant(content):
    return {'role': 'assistant', 'content': content}


def call(tool_id, name='Agent'):
    return {'type': 'tool_use', 'id': tool_id, 'name': name, 'input': {'prompt': 'task for ' + tool_id}}


def result(tool_id, content='real result'):
    return {'type': 'tool_result', 'tool_use_id': tool_id, 'content': content}


def text(value):
    return {'type': 'text', 'text': value}


PLACEHOLDER = 'Fork started — that fork is you.'
OTHERS = "This is the parent's call, not yours."


class Branches(unittest.TestCase):
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def setUp(self):
        fixtures.ChannelTests.setUp(self)
        self.body.update(tools=[{'name': 'Agent', 'input_schema': {'type': 'object'}}],
                         messages=[user('shared anchor'), assistant('shared answer'), user('do five things')])

    def dispatched(self, session, body, content, pending=(), recorded=True):
        """One completed turn, written the way request() and the dispatch proxy write it."""
        session.caller_request_sha = signature(history_shape(body['messages']))
        session.history = copy.deepcopy(body['messages'])
        session.dispatch_process = Mock(poll=lambda: None)
        (session.directory / 'dispatch').mkdir(exist_ok=True)
        session.authorize_dispatch()
        grant = read_json(session.directory / 'dispatch/grant.json')
        write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'),
                   {**grant, 'at_ms': next(CLOCK)}, exclusive=True)
        claim = session.directory / 'caller-grants' / (session.caller_request_sha + '.json')
        if not recorded:
            # A claim written by a worker from before results were recorded.
            write_json(claim, {k: v for k, v in read_json(claim).items() if k != 'tool_results'})
        session.history = copy.deepcopy(body['messages']) + [assistant(content)]
        session.pending_ids = set(pending)
        message = str(uuid.uuid4())
        session.assistants[message] = str(uuid.uuid4())
        session.checkpoint('awaiting_tools' if pending else 'idle', session.caller_request_sha, message)
        session.channel_store.complete(session, session.caller_request_sha, {'input_tokens': 3, 'output_tokens': 2})
        session.dispatch_process = None
        return copy.deepcopy(session.history)

    def parent_turn(self, calls, before=(), recorded=True):
        answer = list(before) + [call(c) for c in calls]
        with self.pool.lease('tenant-a', self.body) as parent:
            history = self.dispatched(parent, self.body, answer, calls, recorded)
        return parent, history, answer

    def fork(self, answer, own, wording='your task: '):
        """What a subagent forked at one call sends: the calls it was shown, placeholders, its task."""
        calls = [b['id'] for b in answer if b['type'] == 'tool_use']
        return {**self.body, 'messages': self.body['messages'] + [
            assistant(answer),
            user([result(c, PLACEHOLDER if c == own else OTHERS) for c in calls] + [text(wording + own)])]}

    def refused(self, body, code):
        with self.assertRaisesRegex(ContractError, '^' + code + '$'):
            with self.pool.lease('tenant-a', body):
                self.fail('leased a turn that must be refused')

    def restart(self):
        self.pool.close()
        self.pool = self.new_pool()

    def test_subagents_forked_at_one_answer_each_run_and_the_parent_continues(self):
        parent, history, answer = self.parent_turn(['a1', 'a2', 'a3'])
        channels = {}
        for own in ('a1', 'a2'):
            # Each fork was shown only its own call (the client starts it while the answer still streams).
            body = self.fork([call(own)], own)
            with self.pool.lease('tenant-a', body) as child:
                self.assertIsNot(child, parent)
                self.assertEqual(read_json(child.directory / 'continuation.json')['status'], 'prepared')
                channels[own] = child.directory
                self.dispatched(child, body, 'fork ' + own + ' done')
            # The very same request is the turn that already ran.
            self.refused(body, 'request_already_consumed')
            # The same placeholder with another task is another turn the caller composed.
            reworded = self.fork([call(own)], own, 'another wording: ')
            with self.pool.lease('tenant-a', reworded) as other:
                self.assertNotIn(other.directory, {parent.directory, channels[own]})
                self.dispatched(other, reworded, 'reworded fork ' + own + ' done')
            self.refused(reworded, 'request_already_consumed')
        self.assertEqual(len(set(channels.values()) | {parent.directory}), 3)
        # The parent's calls were never taken from it.
        real = {**self.body, 'messages': history + [user([result(c) for c in ('a1', 'a2', 'a3')])]}
        for pool in ('same worker', 'after a restart'):
            with self.subTest(pool=pool):
                with self.pool.lease('tenant-a', real) as continued:
                    self.assertEqual(continued.directory, parent.directory)
                self.restart()
        with self.pool.lease('tenant-a', real) as continued:
            self.dispatched(continued, real, 'all five done')
        # A fork that arrives after the parent went on is still its own turn.
        late = self.fork([call('a3')], 'a3')
        with self.pool.lease('tenant-a', late) as child:
            self.assertNotIn(child.directory, set(channels.values()) | {parent.directory})

    def test_forks_shown_every_call_differ_by_which_one_is_theirs(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        first, second = self.fork(answer, 'a1'), self.fork(answer, 'a2')
        # The first one continues the parent's channel: it is exactly what that channel waits for.
        with self.pool.lease('tenant-a', first) as taken:
            self.assertIs(taken, parent)
            self.dispatched(taken, first, 'fork a1 done')
        with self.pool.lease('tenant-a', second) as child:
            self.assertIsNot(child, parent)
            self.dispatched(child, second, 'fork a2 done')
        real = {**self.body, 'messages': history + [user([result('a1'), result('a2')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIsNot(continued, parent)
            self.dispatched(continued, real, 'parent done')
        # The real results once more, spelled differently, are the turn that already ran.
        again = {**self.body, 'messages': history + [user([
            {**result('a1'), 'content': [text('real result')], 'cache_control': {'type': 'ephemeral'}},
            {**result('a2'), 'is_error': False}])]}
        self.assertNotEqual(signature(history_shape(again['messages'])), signature(history_shape(real['messages'])))
        self.refused(again, 'request_already_consumed')

    def test_a_single_fork_takes_the_channel_and_the_real_result_still_runs(self):
        parent, history, answer = self.parent_turn(['a1'], before=[text('starting one subagent')])
        fork = self.fork(answer, 'a1')
        with self.pool.lease('tenant-a', fork) as taken:
            self.assertIs(taken, parent)
            fork_history = self.dispatched(taken, fork, 'fork done')
        real = {**self.body, 'messages': history + [user([result('a1')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIsNot(continued, parent)
            self.assertEqual(read_json(continued.directory / 'continuation.json')['status'], 'prepared')
            real_history = self.dispatched(continued, real, 'parent done')
            branch = continued.directory
        self.refused(real, 'request_already_consumed')
        # Both conversations go on in their own channels.
        with self.pool.lease('tenant-a', {**self.body, 'messages': real_history + [user('next')]}) as session:
            self.assertEqual(session.directory, branch)
        with self.pool.lease('tenant-a', {**self.body, 'messages': fork_history + [user('next')]}) as session:
            self.assertEqual(session.directory, parent.directory)

    def test_a_fork_that_dropped_the_answers_thinking_hands_the_call_over_and_the_real_result_still_runs(self):
        thinking = {'type': 'thinking', 'thinking': 'plan', 'signature': 'sig'}
        parent, history, answer = self.parent_turn(['a1'], before=[thinking])
        fork = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', fork) as child:
            self.assertIsNot(child, parent)
            self.dispatched(child, fork, 'fork done')
        real = {**self.body, 'messages': history + [user([result('a1')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertNotIn(continued.directory, {parent.directory, child.directory})
            self.dispatched(continued, real, 'parent done')
        self.refused(real, 'request_already_consumed')

    def test_results_that_ran_as_a_branch_do_not_run_again_in_the_calls_own_channel(self):
        """A client that reshapes its history: the branch ran the real results once."""
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        # The caller's copy of the answer lost a call's input detail, so it is not the channel's boundary.
        reshaped = {**self.body, 'messages': self.body['messages'] + [
            assistant([call('a1')]), user([result('a1')]),
            ]}
        with self.pool.lease('tenant-a', reshaped) as branch:
            self.assertIsNot(branch, parent)
            self.dispatched(branch, reshaped, 'ran once')
        # The same single result for a1 again, in yet another shape: refused.
        self.refused({**self.body, 'messages': self.body['messages'] + [
            assistant([call('a1')]), user([{**result('a1'), 'content': [text('real result')]}])]},
            'request_already_consumed')
        # The channel's own continuation gives both calls a result: another turn, and it runs.
        real = {**self.body, 'messages': history + [user([result('a1'), result('a2')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIs(continued, parent)
            self.dispatched(continued, real, 'parent done')
        # Had a branch already run exactly this result with these words, the channel would refuse them.
        again, plain = self.parent_turn_in_new_session(['b1'])
        self.refused(again, 'request_already_consumed')
        # The result alone says something else than the branch did: the channel's own turn.
        with self.pool.lease('tenant-a', plain) as continued:
            self.dispatched(continued, plain, 'parent done')
        self.refused(plain, 'request_already_consumed')

    def parent_turn_in_new_session(self, calls):
        """One call; a branch runs its real result with a note first.

        Returns the channel's own continuation with the same note, and without it.
        """
        body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
        answer = [text('one call'), call(calls[0])]
        with self.pool.lease('tenant-a', body) as parent:
            history = self.dispatched(parent, body, answer, calls)
        # The caller sends the answer without its text, so only the call matches (a handoff shape
        # would need the result set alone; the added words make it a branch instead).
        branch = {**body, 'messages': body['messages'] + [
            assistant([call(calls[0])]), user([result(calls[0]), text('and a note')])]}
        with self.pool.lease('tenant-a', branch) as session:
            self.dispatched(session, branch, 'ran once')
        return ({**body, 'messages': history + [user([result(calls[0]), text('and a note')])]},
                {**body, 'messages': history + [user([result(calls[0])])]})

    def test_results_given_before_they_were_recorded_keep_the_old_refusal(self):
        parent, history, answer = self.parent_turn(['a1'], before=[text('one subagent')])
        fork = self.fork(answer, 'a1')
        with self.pool.lease('tenant-a', fork) as taken:
            # This worker's claim says nothing about the results it was given.
            self.dispatched(taken, fork, 'fork done', recorded=False)
        real = {**self.body, 'messages': history + [user([result('a1')])]}
        self.refused(real, 'request_already_consumed')

    def test_an_older_claim_without_results_does_not_hide_calls_issued_after_it(self):
        with self.pool.lease('tenant-a', self.body) as parent:
            first = self.dispatched(parent, self.body, 'plain answer', recorded=False)
        later = {**self.body, 'messages': first + [user('now use subagents')]}
        with self.pool.lease('tenant-a', later) as parent:
            history = self.dispatched(parent, later, [call('b1'), call('b2')], ['b1', 'b2'])
        fork = {**later, 'messages': later['messages'] + [
            assistant([call('b1')]), user([result('b1', PLACEHOLDER), text('your task')])]}
        with self.pool.lease('tenant-a', fork) as child:
            self.assertIsNot(child, parent)

    def test_results_without_new_calls_of_this_session_are_not_a_branch(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        # A call this relay never issued cannot be answered here.
        foreign = {**self.body, 'messages': self.body['messages'] + [
            assistant([call('zz')]), user([result('zz', PLACEHOLDER), text('task')])]}
        with self.pool.lease('tenant-a', foreign) as session:
            # No issued call is involved: this is ordinary caller history, as before.
            self.assertIsNot(session, parent)
        mixed = {**self.body, 'messages': self.body['messages'] + [
            assistant([call('a1'), call('zz2')]),
            user([result('a1', PLACEHOLDER), result('zz2', PLACEHOLDER), text('task')])]}
        self.refused(mixed, 'history_prefix_mismatch')

    def test_forks_run_beside_each_other_but_not_past_a_busy_owner(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        first, second = self.fork([call('a1')], 'a1'), self.fork([call('a2')], 'a2')
        with self.pool.lease('tenant-a', first) as running:
            # The first fork's turn is in flight; the second starts beside it.
            with self.pool.lease('tenant-a', second) as beside:
                self.assertIsNot(beside, running)
            # Words alone in the same configuration may be the running turn's, so they wait.
            self.refused({**self.body, 'messages': self.body['messages'] + [
                assistant('some answer'), user('and then?')]}, 'session_busy')
            self.dispatched(running, first, [call('f1', 'Agent')], ['f1'])
        # While the parent itself runs, nobody is waiting for its new calls yet.
        real = {**self.body, 'messages': history + [user([result('a1'), result('a2')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertEqual(continued.directory, parent.directory)
            early = {**self.body, 'messages': real['messages'] + [
                assistant([call('n1')]), user([result('n1', PLACEHOLDER), text('task')])]}
            self.refused(early, 'session_busy')


class BranchRequest(unittest.TestCase):
    """The branch runs through the ordinary import path: history in a transcript, one new turn dispatched."""
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    setUp = Branches.setUp
    dispatched = Branches.dispatched
    parent_turn = Branches.parent_turn
    fork = Branches.fork
    bill_one_turn = sibling.PaidSiblingTests.bill_one_turn

    def test_a_fork_imports_the_parents_history_and_dispatches_only_its_own_turn(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            fork_history = self.bill_one_turn(child, body)
            self.assertEqual(child.cold_reason, 'import')
            claim = read_json(child.directory / 'caller-grants' / (child.caller_request_sha + '.json'))
            # The claim records what the call was answered with, as a digest.
            self.assertEqual(set(claim['tool_results']), {'a1'})
            self.assertNotIn(PLACEHOLDER, str(claim))
            transcript = next((self.root / 'profile' / 'projects').glob('*/' + child.native_id + '.jsonl'))
            kinds = [json.loads(line)['type'] for line in transcript.read_text().splitlines()]
            self.assertEqual(kinds, ['user', 'assistant', 'user', 'assistant'])
        # The parent still owns both calls and continues natively.
        real = {**self.body, 'messages': history + [user([result('a1'), result('a2')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIs(continued, parent)
        # The fork's own next turn stays in the fork's channel.
        with self.pool.lease('tenant-a', {**self.body, 'messages': fork_history + [user('more')]}) as again:
            self.assertIs(again, child)


class Digests(unittest.TestCase):
    def given(self, block):
        return given_results(message_shape(user([block])), signature)

    def test_one_result_has_one_digest_however_it_is_spelled(self):
        plain = self.given(result('a1', 'same'))
        self.assertEqual(plain, self.given({**result('a1', [text('same')]), 'is_error': False}))
        self.assertEqual(plain, self.given({**result('a1', [{**text('same'), 'cache_control': {'type': 'ephemeral'}}]),
                                            'cache_control': {'type': 'ephemeral'}}))
        self.assertEqual({tool for tool, _ in plain}, {'a1'})

    def test_another_result_another_call_or_an_error_differs(self):
        plain = self.given(result('a1', 'same'))
        for other in (result('a1', 'other'), result('a2', 'same'), {**result('a1', 'same'), 'is_error': True}):
            with self.subTest(other=other):
                self.assertNotEqual(plain, self.given(other))

    def test_a_turn_without_results_gives_none(self):
        self.assertEqual(given_results(message_shape(user('words')), signature), frozenset())


class SnapshotShape(unittest.TestCase):
    key = 'a' * 64

    def snapshot(self, **fields):
        identity = Identity(self.key, 'opus', 'b' * 64, 'c' * 64)
        channel = Channel(self.key, identity, 'awaiting_tools', 4, 'd' * 64, pending_ids=frozenset({'a1'}))
        return Snapshot(self.key, (channel,), frozenset(), True, 1, issued_tool_ids=frozenset({'a1'}), **fields)

    def test_recorded_results_must_be_well_formed(self):
        good = frozenset({frozenset({('a1', 'e' * 64)})})
        self.assertTrue(consistent_snapshot(self.snapshot(taken_results=good,
                                                          branchable_tools=frozenset({'a1'})), native))
        for bad in ({'taken_results': {frozenset({('a1', 'e' * 64)})}},
                    {'taken_results': frozenset({frozenset()})},
                    {'taken_results': frozenset({frozenset({('a1', 'short')})})},
                    {'taken_results': frozenset({frozenset({('', 'e' * 64)})})},
                    {'taken_results': frozenset({frozenset({('a1',)})})},
                    {'branchable_tools': {'a1'}},
                    {'branchable_tools': frozenset({'never issued'})}):
            with self.subTest(bad=bad):
                self.assertFalse(consistent_snapshot(self.snapshot(**bad), native))


if __name__ == '__main__':
    unittest.main()
