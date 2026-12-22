"""A channel that continues a turn this relay ran starts from that turn's own transcript.

A subagent forked at a tool call sends the parent's history, the call and a
placeholder result. Rebuilt from that history, the new channel's transcript
differs from the parent's from the first turn on (the CLI's environment, model
and date notes sit elsewhere, the thinking is gone), so the provider's prompt
cache is missed for the whole conversation: 37,141 tokens written and none read
on 34060, 2026-12-14. Copying the parent's transcript up to the answer keeps
the prefix the provider already holds.
"""
import copy
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import native_bridge_session as native
import native_history
import test_native_configuration_channels as fixtures
import test_native_paid_sibling as sibling
import test_tool_call_branches as branches
from native_bridge_session import ContractError
from native_channel_store import BRANCH_FAILURES, read_json
from native_history import HistoryError, answer_message, native_prefix, transcript_path, write_transcript
from native_channel_store import write_json
from test_tool_call_branches import PLACEHOLDER, assistant, call, result, text, user


def compact(entry):
    """One line the way the CLI writes it."""
    return json.dumps(entry, separators=(',', ':'), ensure_ascii=False)


def native_lines(session_id, cwd, history, message_id, answer):
    """A CLI transcript of `history` and then the answer `message_id`, one line per block.

    Returns the lines and how many of them precede the answer.
    """
    lines, parent = [], None

    def chained(entry):
        nonlocal parent
        entry = {'parentUuid': parent, 'isSidechain': False, **entry, 'uuid': str(uuid.uuid4()),
                 'cwd': cwd, 'sessionId': session_id, 'version': '2.1.304'}
        parent = entry['uuid']
        lines.append(compact(entry))
        return entry

    for index, message in enumerate(history):
        content = message['content']
        blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
        if message['role'] == 'assistant':
            chained({'type': 'assistant', 'message': {'id': 'msg_earlier%d' % index, 'role': 'assistant',
                                                      'content': blocks, 'stop_reason': 'end_turn'}})
            continue
        chained({'type': 'user', 'message': {'role': 'user', 'content': blocks}})
        if index == 0:
            # What the CLI adds after the first user turn, and never again.
            chained({'type': 'attachment', 'attachment': {
                'type': 'environment', 'snapshot': {'workingDirectory': cwd, 'platform': 'linux'}},
                'rendered': [{'content': 'Working directory: ' + cwd}], 'renderedRole': 'system'})
            chained({'type': 'attachment', 'attachment': {'type': 'date', 'date': '2026-12-14'},
                     'rendered': [{'content': 'Today is 2026-12-14'}], 'renderedRole': 'system'})
            lines.append(compact({'type': 'atis-latch', 'atis': '', 'sessionId': session_id}))
    # The request record names the session inside its parameters, ahead of the line's own field.
    lines.append(compact({'type': 'api-request', 'id': str(uuid.uuid4()),
                          'params': {'metadata': {'sessionId': session_id, 'cwd': cwd}, 'max_tokens': 64},
                          'requestDigest': 'd' * 64, 'sessionId': session_id}))
    before = len(lines)
    for block in answer:
        chained({'type': 'assistant', 'requestRef': 'r1',
                 'message': {'id': message_id, 'role': 'assistant', 'stop_reason': 'tool_use',
                             'content': [{**block, 'name': 'mcp__caller__' + block['name']}
                                         if block['type'] == 'tool_use' else block]}})
    lines.append(compact({'type': 'last-prompt', 'leafUuid': parent, 'sessionId': session_id}))
    return lines, before


class Prefix(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.old, self.new = str(uuid.uuid4()), str(uuid.uuid4())
        self.cwd, self.new_cwd = '/work/sessions/' + 'a' * 64, '/work/sessions/' + 'b' * 64
        self.history = [user('first'), assistant('earlier answer'), user('do three things')]
        self.answer = [{'type': 'thinking', 'thinking': 'plan', 'signature': 'sig'}, call('t1'), call('t2')]
        self.lines, self.before = native_lines(self.old, self.cwd, self.history, 'msg_now', self.answer)
        self.source = self.root / 'parent.jsonl'
        self.source.write_text('\n'.join(self.lines) + '\n', encoding='utf-8')

    def prefix(self, message_id='msg_now', **changed):
        arguments = {'session_id': self.old, 'cwd': self.cwd, 'new_session_id': self.new,
                     'new_cwd': self.new_cwd, **changed}
        return native_prefix(self.source, arguments['session_id'], arguments['cwd'], message_id,
                             arguments['new_session_id'], arguments['new_cwd'])

    def test_the_lines_before_the_answer_are_copied_and_only_their_address_changes(self):
        lines, parent = self.prefix()
        self.assertEqual(len(lines), self.before)
        for copied, original in zip(lines, self.lines):
            was, now = json.loads(original), json.loads(copied)
            expected = {**was, 'sessionId': self.new, **({'cwd': self.new_cwd} if 'cwd' in was else {})}
            self.assertEqual(now, expected)
            # Nothing else in the line moved: the request records carry digests of their content.
            self.assertEqual(len(copied) - len(original), len(self.new_cwd) - len(self.cwd) if 'cwd' in was else 0)
        # The answer followed the last line of the chain: here the turn's own user message.
        chained = [json.loads(line) for line in lines if 'uuid' in json.loads(line)]
        self.assertEqual(parent, chained[-1]['uuid'])
        self.assertEqual(chained[-1]['message']['content'][0]['text'], 'do three things')

    def test_input_cache_point_never_leaks_into_a_fork(self):
        records = list(map(json.loads, self.lines))
        user = next(x['message'] for x in records if x.get('type') == 'user')
        user['content'][0]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
        user['content'].append({'type': 'text', 'text': 'tail'})
        self.source.write_text(''.join(compact(row) + '\n' for row in records))
        with self.assertRaisesRegex(HistoryError, 'native_prefix_cache_control'):
            self.prefix()

    def test_the_same_spelling_deeper_inside_a_line_is_left_alone(self):
        lines, _ = self.prefix()
        record = next(json.loads(line) for line in lines if json.loads(line)['type'] == 'api-request')
        self.assertEqual(record['params']['metadata'], {'sessionId': self.old, 'cwd': self.cwd})
        self.assertEqual(record['sessionId'], self.new)
        environment = next(json.loads(line) for line in lines
                           if json.loads(line).get('attachment', {}).get('type') == 'environment')
        # What the provider was shown stays what it was shown.
        self.assertEqual(environment['attachment']['snapshot']['workingDirectory'], self.cwd)
        self.assertEqual(environment['rendered'], [{'content': 'Working directory: ' + self.cwd}])
        self.assertEqual(environment['cwd'], self.new_cwd)

    def test_text_that_quotes_the_address_is_not_rewritten(self):
        quoted = 'see "sessionId":"%s" and "cwd":"%s"' % (self.old, self.cwd)
        lines, _ = native_lines(self.old, self.cwd, [user(quoted)], 'msg_now', self.answer)
        self.source.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        copied, _ = self.prefix()
        self.assertEqual(json.loads(copied[0])['message']['content'][0]['text'], quoted)
        self.assertEqual(json.loads(copied[0])['sessionId'], self.new)

    def test_lines_this_relay_wrote_itself_are_readdressed_too(self):
        # An imported channel's first lines are spelled by Python, with spaces after the colons.
        imported = [json.dumps(json.loads(line)) for line in self.lines]
        self.source.write_text('\n'.join(imported) + '\n', encoding='utf-8')
        lines, parent = self.prefix()
        self.assertEqual(len(lines), self.before)
        self.assertTrue(all(json.loads(line)['sessionId'] == self.new for line in lines))
        self.assertIn('"sessionId": "%s"' % self.new, lines[0])

    def test_text_outside_ascii_survives_as_written(self):
        lines, _ = native_lines(self.old, self.cwd, [user('子代理 — “引号”')], 'msg_now', self.answer)
        self.source.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        copied, _ = self.prefix()
        self.assertIn('子代理 — “引号”', copied[0])

    def test_a_transcript_that_cannot_be_copied_exactly_is_refused(self):
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            self.prefix('msg_unknown')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_line_unsupported'):
            self.prefix(session_id=str(uuid.uuid4()))
        with patch.object(native_history, 'NATIVE_PREFIX_BYTES', 100):
            with self.assertRaisesRegex(HistoryError, 'native_prefix_unavailable'):
                self.prefix()
        link = self.root / 'link.jsonl'
        os.symlink(self.source, link)
        with self.assertRaisesRegex(HistoryError, 'native_prefix_unavailable'):
            native_prefix(link, self.old, self.cwd, 'msg_now', self.new, self.new_cwd)
        with self.assertRaisesRegex(HistoryError, 'native_prefix_unavailable'):
            native_prefix(self.root / 'absent.jsonl', self.old, self.cwd, 'msg_now', self.new, self.new_cwd)

    def test_an_answer_whose_parent_was_not_copied_is_refused(self):
        broken = [line for line in self.lines]
        first = next(i for i, line in enumerate(broken) if json.loads(line).get('message', {}).get('id') == 'msg_now')
        broken[first] = compact({**json.loads(broken[first]), 'parentUuid': str(uuid.uuid4())})
        self.source.write_text('\n'.join(broken) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_detached'):
            self.prefix()

    def test_a_line_still_being_written_ends_the_copy(self):
        self.source.write_text('\n'.join(self.lines[:2]) + '\n' + self.lines[2][:20], encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            self.prefix()
        self.source.write_text('\n'.join(self.lines[:2]) + '\n{"type":\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_line_unsupported'):
            self.prefix()

    def test_an_answer_is_found_by_the_calls_it_issued(self):
        self.assertEqual(answer_message(self.source, {'t1'}), 'msg_now')
        self.assertEqual(answer_message(self.source, {'t1', 't2'}), 'msg_now')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            answer_message(self.source, {'t1', 't9'})
        # Calls of two different answers are no single branch point.
        later, _ = native_lines(self.old, self.cwd, [], 'msg_later', [call('t3')])
        self.source.write_text('\n'.join(self.lines + later) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            answer_message(self.source, {'t1', 't3'})
        self.assertEqual(answer_message(self.source, {'t3'}), 'msg_later')

    def test_while_a_turn_runs_its_whole_transcript_is_what_precedes_the_answer(self):
        # The CLI writes an answer's lines only when the answer has ended.
        self.source.write_text('\n'.join(self.lines[:self.before]) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            self.prefix(None)
        lines, parent = native_prefix(self.source, self.old, self.cwd, None, self.new, self.new_cwd, running=True)
        self.assertEqual(len(lines), self.before)
        chained = [json.loads(line) for line in lines if 'uuid' in json.loads(line)]
        self.assertEqual((parent, chained[-1]['type']), (chained[-1]['uuid'], 'user'))
        # With the answer written, the same call must be told which answer to stop at.
        self.source.write_text('\n'.join(self.lines) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            native_prefix(self.source, self.old, self.cwd, None, self.new, self.new_cwd, running=True)
        self.assertEqual(len(native_prefix(self.source, self.old, self.cwd, 'msg_now', self.new,
                                           self.new_cwd, running=True)[0]), self.before)

    def test_a_transcript_that_does_not_end_at_a_sent_request_is_no_running_turn(self):
        request = next(i for i, line in enumerate(self.lines) if json.loads(line)['type'] == 'api-request')
        # The turn's input is written but no request for it is recorded yet.
        self.source.write_text('\n'.join(self.lines[:request]) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            native_prefix(self.source, self.old, self.cwd, None, self.new, self.new_cwd, running=True)
        # The conversation ends at an answer: nothing is running.
        ended = [line for line in self.lines[:self.before] if json.loads(line).get('type') != 'user'
                 or json.loads(line)['message']['content'][0].get('text') != 'do three things']
        self.source.write_text('\n'.join(ended) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(HistoryError, 'native_prefix_answer_missing'):
            native_prefix(self.source, self.old, self.cwd, None, self.new, self.new_cwd, running=True)

    def test_the_rest_of_the_history_follows_the_copied_lines(self):
        lines, parent = self.prefix()
        shown = assistant([{**call('t1'), 'name': 'mcp__caller__Agent'}])
        messages = self.history + [shown]
        profile, directory = self.root / 'profile', self.root / 'child'
        directory.mkdir()
        last = write_transcript(profile, directory, self.new, messages, initial_effort='high',
                                prefix=(lines, parent, len(self.history)))
        written = transcript_path(profile, directory, self.new).read_text(encoding='utf-8').splitlines()
        self.assertEqual(written[:-1], lines)
        entry = json.loads(written[-1])
        self.assertEqual((entry['uuid'], entry['parentUuid'], entry['type']), (last, parent, 'assistant'))
        self.assertEqual(entry['message'], shown)
        self.assertEqual((entry['sessionId'], entry['perTurnEffort']), (self.new, 'high'))


class BranchFixture(unittest.TestCase):
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    dispatched = branches.Branches.dispatched
    parent_turn = branches.Branches.parent_turn
    fork = branches.Branches.fork
    bill_one_turn = sibling.PaidSiblingTests.bill_one_turn
    thinking = {'type': 'thinking', 'thinking': 'plan', 'signature': 'sig-own'}

    def setUp(self):
        branches.Branches.setUp(self)
        self.profile = self.root / 'profile'
        self.account('org-one')

    def account(self, organization):
        self.profile.mkdir(exist_ok=True)
        (self.profile / '.claude.json').write_text(json.dumps(
            {'oauthAccount': {'accountUuid': 'synthetic-user', 'organizationUuid': organization}}))

    def transcribed(self, parent, history, answer):
        """Give a parent turn the transcript its CLI would have written."""
        state = read_json(parent.directory / 'continuation.json')
        lines, before = native_lines(state['native_id'], str(parent.directory.resolve()),
                                     history[:-1], state['message_id'], answer)
        path = transcript_path(self.profile, parent.directory, state['native_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return lines[:before]

    def parent(self, calls, before=()):
        parent, history, answer = self.parent_turn(calls, before=before)
        return parent, history, answer, self.transcribed(parent, history, answer)

    def transcript(self, session, native_id=None):
        path = transcript_path(self.profile, session.directory, native_id or session.native_id)
        return path.read_text(encoding='utf-8').splitlines()


class BranchPoints(BranchFixture):
    def point(self, body):
        with self.pool.lease('tenant-a', body) as child:
            return child, child.channel_store.branch_point(child, body)

    def test_a_fork_ends_at_the_parents_paid_tool_turn(self):
        parent, history, answer, _ = self.parent(['a1', 'a2'], before=[self.thinking])
        child, (point, why) = self.point(self.fork([call('a1')], 'a1'))
        self.assertIsNone(why)
        state = read_json(parent.directory / 'caller-grants' / (point.request + '.json'))['completed_checkpoint']
        self.assertEqual((point.channel, point.native_id, point.message_id),
                         (parent.directory.name, state['native_id'], state['message_id']))
        self.assertEqual(point.request, native.signature(native.history_shape(self.body['messages'])))
        self.assertEqual(point.answer, native.message_shape(assistant(answer)))

    def test_results_for_calls_of_no_turn_here_have_no_branch_point(self):
        self.parent(['a1'])
        elsewhere = {**self.body, 'messages': [user('another conversation'), assistant([call('z9')]),
                                               user([result('z9')])]}
        _, (point, why) = self.point(elsewhere)
        self.assertEqual((point, why), (None, 'no_turn'))

    def test_another_configuration_or_account_has_no_branch_point(self):
        parent, history, answer, _ = self.parent(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            store = child.channel_store
            with patch.object(child, 'fixed_signature', 'f' * 64):
                self.assertEqual(store.branch_point(child, body), (None, 'configuration'))
            # The seat's account was replaced: its thinking is signed for the one before.
            self.account('org-two')
            self.assertEqual(store.branch_point(child, body), (None, 'organization'))
            self.account('org-one')
            self.assertIsNotNone(store.branch_point(child, body)[0])
            (parent.directory / 'organization.safe.json').unlink()
            self.assertEqual(store.branch_point(child, body), (None, 'organization'))

    def test_a_turn_without_its_paid_checkpoint_has_no_branch_point(self):
        parent, history, answer, _ = self.parent(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        request = native.signature(native.history_shape(self.body['messages']))
        path = parent.directory / 'caller-grants' / (request + '.json')
        claim = read_json(path)
        with self.pool.lease('tenant-a', body) as child:
            store = child.channel_store
            for broken in ({**claim, 'state': 'unknown'},
                           {k: v for k, v in claim.items() if k != 'completed_checkpoint'},
                           {**claim, 'pending_ids': ['a2']},
                           {**claim, 'completed_checkpoint': {**claim['completed_checkpoint'], 'native_id': 'x'}}):
                path.write_text(json.dumps(broken))
                self.assertEqual(store.branch_point(child, body), (None, 'turn_unusable'))
            path.write_text(json.dumps(claim))
            self.assertIsNotNone(store.branch_point(child, body)[0])

    def test_branching_stops_after_failures_and_can_be_switched_off(self):
        self.parent(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            store = child.channel_store
            self.assertTrue(store.branch_state()['enabled'])
            store.branch_settled(child, False)
            # One failed branch is enough for its own conversation.
            self.assertEqual(store.branch_point(child, body), (None, 'failed_before'))
            for _ in range(BRANCH_FAILURES - 2):
                store.branch_settled(child, False)
            store.branch_settled(child, True)
            self.assertEqual(store.branch_state()['failures_in_a_row'], 0)
            for _ in range(BRANCH_FAILURES):
                store.branch_settled(child, False)
            self.assertFalse(store.branch_state()['enabled'])
            self.assertEqual(store.branch_point(child, body), (None, 'paused'))
            store.native_branches = False
            self.assertEqual(store.branch_point(child, body), (None, 'off'))
        self.assertEqual(self.pool.snapshot()['native_branches']['failed'], BRANCH_FAILURES * 2 - 1)


class BranchTurns(BranchFixture):
    def test_a_fork_starts_from_the_parents_transcript_and_dispatches_only_its_own_turn(self):
        parent, history, answer, native_before = self.parent(['a1', 'a2'], before=[self.thinking])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            started = child.native_id
            fork_history = self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, child.branch_note), ('branch', None))
            lines = self.transcript(child, started)
            self.assertEqual(len(lines), len(native_before) + 1)
            for copied, original in zip(lines, native_before):
                was = json.loads(original)
                self.assertEqual(json.loads(copied), {
                    **was, 'sessionId': started,
                    **({'cwd': str(child.directory.resolve())} if 'cwd' in was else {})})
            shown = json.loads(lines[-1])
            chain = [json.loads(line) for line in lines[:-1] if 'uuid' in json.loads(line)]
            self.assertEqual(shown['parentUuid'], chain[-1]['uuid'])
            # Only the call the fork was shown, under the name the CLI knows it by. The
            # answer's thinking belongs to the whole answer and is not sent with a part of it.
            self.assertEqual(shown['message']['content'], [{**call('a1'), 'name': 'mcp__caller__Agent'}])
            marker = read_json(child.directory / 'native-branch.safe.json')
            self.assertEqual((marker['channel'], marker['lines']), (parent.directory.name, len(native_before)))
            self.assertNotIn(PLACEHOLDER, json.dumps(marker))
            counts = child.channel_store.branch_state()
            self.assertEqual((counts['started'], counts['completed'], counts['failed']), (1, 1, 0))
        # The parent still owns both calls and continues natively; the fork goes on in its own channel.
        real = {**self.body, 'messages': history + [user([result('a1'), result('a2')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIs(continued, parent)
        with self.pool.lease('tenant-a', {**self.body, 'messages': fork_history + [user('more')]}) as again:
            self.assertIs(again, child)

    def test_the_parents_real_result_after_a_single_fork_keeps_the_answers_own_thinking(self):
        parent, history, answer, native_before = self.parent(['a1'], before=[self.thinking])
        fork = self.fork(answer, 'a1')
        with self.pool.lease('tenant-a', fork) as taken:
            self.assertIs(taken, parent)
            self.dispatched(taken, fork, 'fork done')
        real = {**self.body, 'messages': history + [user([result('a1')])]}
        with self.pool.lease('tenant-a', real) as continued:
            self.assertIsNot(continued, parent)
            started = continued.native_id
            self.bill_one_turn(continued, real)
            self.assertEqual(continued.cold_reason, 'branch')
            lines = self.transcript(continued, started)
            self.assertEqual(len(lines), len(native_before) + 1)
            # The whole answer, as this account issued it: its thinking is its own.
            self.assertEqual(json.loads(lines[-1])['message']['content'],
                             [self.thinking, {**call('a1'), 'name': 'mcp__caller__Agent'}])

    def test_thinking_that_is_not_the_issued_answers_is_left_out(self):
        self.parent(['a1', 'a2'], before=[self.thinking])
        forged = {'type': 'thinking', 'thinking': 'plan', 'signature': 'sig-other'}
        body = self.fork([forged, call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            started = child.native_id
            self.bill_one_turn(child, body)
            self.assertEqual(child.cold_reason, 'branch')
            shown = json.loads(self.transcript(child, started)[-1])['message']['content']
            self.assertEqual([b['type'] for b in shown], ['tool_use'])

    def test_a_fork_that_arrives_before_the_parent_wrote_its_answer_waits_for_the_line(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        state = read_json(parent.directory / 'continuation.json')
        lines, before = native_lines(state['native_id'], str(parent.directory.resolve()),
                                     history[:-1], state['message_id'], answer)
        path = transcript_path(self.profile, parent.directory, state['native_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(lines[:before]) + '\n', encoding='utf-8')
        waits = []

        def written_meanwhile(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                with path.open('a', encoding='utf-8') as out:
                    out.write('\n'.join(lines[before:]) + '\n')

        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child, patch.object(native.time, 'sleep', written_meanwhile):
            started = child.native_id
            self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, waits), ('branch', [0.1, 0.1]))
            self.assertEqual(len(self.transcript(child, started)), before + 1)

    def test_a_parent_that_never_writes_its_answer_does_not_hold_the_fork_long(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        state = read_json(parent.directory / 'continuation.json')
        lines, before = native_lines(state['native_id'], str(parent.directory.resolve()),
                                     history[:-1], state['message_id'], answer)
        path = transcript_path(self.profile, parent.directory, state['native_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(lines[:before]) + '\n', encoding='utf-8')
        waits = []
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child, patch.object(native.time, 'sleep', waits.append):
            self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, child.branch_note), ('import', 'native_prefix_answer_missing'))
            self.assertEqual(len(waits), native.BRANCH_TRANSCRIPT_READS - 1)

    def test_without_a_usable_transcript_the_fork_is_imported_as_before(self):
        parent, history, answer = self.parent_turn(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            started = child.native_id
            self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, child.branch_note), ('import', 'native_prefix_unavailable'))
            kinds = [json.loads(line)['type'] for line in self.transcript(child, started)]
            self.assertEqual(kinds, ['user', 'assistant', 'user', 'assistant'])
            self.assertFalse((child.directory / 'native-branch.safe.json').exists())
            self.assertEqual(child.channel_store.branch_state()['started'], 0)

    def test_switched_off_every_fork_is_imported(self):
        self.pool.close()
        self.pool = self.new_pool()
        self.pool.channel_store.native_branches = False
        self.parent(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, child.branch_note), ('import', None))

    def test_a_branch_whose_first_turn_fails_is_not_tried_again_in_this_conversation(self):
        self.parent(['a1', 'a2'])
        first = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', first) as child:
            store = child.channel_store

            def no_answer():
                # The CLI started from the copied transcript and then ended without an answer.
                child.process = Mock(stdin=Mock(), poll=lambda: None)
                child.dispatch_process = Mock(poll=lambda: None)
                (child.directory / 'dispatch').mkdir(exist_ok=True)
                child.events.put(None)

            child.prepare = no_answer
            try:
                with patch.object(child, 'authorize_dispatch', lambda: None), \
                     patch.object(child, 'close', lambda *a, **k: None):
                    with self.assertRaisesRegex(ContractError, 'native_stream_incomplete'):
                        list(child.request(first))
            finally:
                child.process = child.dispatch_process = None
            self.assertEqual(child.cold_reason, 'branch')
        counts = store.branch_state()
        self.assertEqual((counts['started'], counts['failed'], counts['failures_in_a_row']), (1, 1, 1))
        self.assertTrue(any(store.directory.glob('*.no-branch')))


class WhileTheParentSpeaks(BranchFixture):
    """A subagent is started at a call as soon as the call is complete, before the answer ends."""

    def speaking(self, parent, issued, answer, written=False):
        """The parent's turn as it stands mid-answer: dispatched, some calls out, nothing complete."""
        parent.caller_request_sha = native.signature(native.history_shape(self.body['messages']))
        parent.history = copy.deepcopy(self.body['messages'])
        parent.dispatch_process = Mock(poll=lambda: None)
        (parent.directory / 'dispatch').mkdir(exist_ok=True)
        parent.authorize_dispatch()
        grant = read_json(parent.directory / 'dispatch/grant.json')
        write_json(parent.directory / 'dispatch' / (grant['id'] + '.consumed.json'),
                   {**grant, 'at_ms': next(branches.CLOCK)}, exclusive=True)
        parent.dispatch_process = None
        lines, before = native_lines(parent.native_id, str(parent.directory.resolve()),
                                     self.body['messages'], 'msg_speaking', answer)
        path = transcript_path(self.profile, parent.directory, parent.native_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # The CLI writes the answer's lines when the answer has ended, all at once.
        path.write_text('\n'.join(lines if written else lines[:before]) + '\n', encoding='utf-8')
        parent.streaming_tools = frozenset(issued)
        return lines[:before]

    def test_a_fork_at_a_call_already_out_starts_at_once_from_the_parents_transcript(self):
        answer = [self.thinking, call('a1'), call('a2'), call('a3')]
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', self.body) as parent:
            native_before = self.speaking(parent, {'a1'}, answer)
            with self.pool.lease('tenant-a', body) as child:
                self.assertIsNot(child, parent)
                started = child.native_id
                self.bill_one_turn(child, body)
                self.assertEqual((child.cold_reason, child.branch_note), ('branch', None))
                lines = self.transcript(child, started)
                self.assertEqual(len(lines), len(native_before) + 1)
                self.assertEqual(json.loads(lines[-1])['message']['content'],
                                 [{**call('a1'), 'name': 'mcp__caller__Agent'}])
                marker = read_json(child.directory / 'native-branch.safe.json')
                self.assertEqual((marker['channel'], marker['message_id']), (parent.directory.name, None))
            # A call the answer has not finished writing is nobody's to answer yet.
            with self.assertRaisesRegex(ContractError, '^session_busy$'):
                with self.pool.lease('tenant-a', self.fork([call('a2')], 'a2')):
                    self.fail('answered a call that is not out yet')
            # The same fork again, while its first turn is recorded, is not dispatched twice.
            with self.assertRaisesRegex(ContractError, '^native_request_in_flight_no_replay$'):
                with self.pool.lease('tenant-a', body):
                    self.fail('dispatched one fork twice')

    def test_a_fork_that_is_read_just_after_the_answer_was_written_stops_before_the_answer(self):
        answer = [self.thinking, call('a1'), call('a2')]
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', self.body) as parent:
            native_before = self.speaking(parent, {'a1', 'a2'}, answer, written=True)
            with self.pool.lease('tenant-a', body) as child:
                started = child.native_id
                self.bill_one_turn(child, body)
                self.assertEqual(child.cold_reason, 'branch')
                self.assertEqual(len(self.transcript(child, started)), len(native_before) + 1)
                self.assertEqual(read_json(child.directory / 'native-branch.safe.json')['message_id'], 'msg_speaking')

    def test_a_running_turn_whose_transcript_ends_elsewhere_is_imported(self):
        answer = [call('a1'), call('a2')]
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', self.body) as parent:
            self.speaking(parent, {'a1'}, answer)
            path = transcript_path(self.profile, parent.directory, parent.native_id)
            lines = path.read_text(encoding='utf-8').splitlines()
            # No request is recorded after the turn's input.
            path.write_text('\n'.join(l for l in lines if json.loads(l)['type'] != 'api-request') + '\n', encoding='utf-8')
            with self.pool.lease('tenant-a', body) as child, patch.object(native.time, 'sleep', lambda s: None):
                self.bill_one_turn(child, body)
                self.assertEqual((child.cold_reason, child.branch_note), ('import', 'native_prefix_answer_missing'))

    def test_once_the_answer_has_ended_its_calls_wait_for_the_parents_own_turn(self):
        answer = [call('a1')]
        with self.pool.lease('tenant-a', self.body) as parent:
            self.speaking(parent, {'a1'}, answer)
            # message_stop was seen: the caller may hold the whole answer and its real result.
            parent.streaming_tools = frozenset()
            real = {**self.body, 'messages': self.body['messages'] + [assistant(answer), user([result('a1')])]}
            with self.assertRaisesRegex(ContractError, '^session_busy$'):
                with self.pool.lease('tenant-a', real):
                    self.fail('took the parent\'s continuation away from its channel')

    def test_a_running_turn_of_another_configuration_or_account_is_imported(self):
        answer = [call('a1'), call('a2')]
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', self.body) as parent:
            self.speaking(parent, {'a1'}, answer)
            with self.pool.lease('tenant-a', body) as child:
                store = child.channel_store
                point, why = store.branch_point(child, body)
                self.assertEqual((point.message_id, point.tool_ids, why), (None, frozenset({'a1'}), None))
                with patch.object(child, 'fixed_signature', 'f' * 64):
                    self.assertEqual(store.branch_point(child, body), (None, 'configuration'))
                (parent.directory / 'organization.safe.json').write_text(json.dumps({'organization': 'other'}))
                self.assertEqual(store.branch_point(child, body), (None, 'organization'))

    def test_the_calls_of_an_answer_are_out_from_their_last_event_until_the_answer_ends(self):
        seen = []
        with self.pool.lease('tenant-a', self.body) as session:
            stdin = Mock()

            def prepare():
                session.process = Mock(stdin=stdin, poll=lambda: None)
                session.dispatch_process = Mock(poll=lambda: None)
                (session.directory / 'dispatch').mkdir(exist_ok=True)

            def provider():
                grant = {'id': str(uuid.uuid4())}
                session.last_grant_id = grant['id']
                session.assistants['msg_calls'] = str(uuid.uuid4())
                events = [{'type': 'message_start', 'message': {'type': 'message', 'id': 'msg_calls', 'role': 'assistant',
                           'model': 'opus', 'content': [], 'usage': {'input_tokens': 7, 'output_tokens': 0}}}]
                for index, tool in enumerate(('a1', 'a2')):
                    events += [
                        {'type': 'content_block_start', 'index': index, 'content_block': {
                            'type': 'tool_use', 'id': tool, 'name': 'mcp__caller__Agent', 'input': {}}},
                        {'type': 'content_block_delta', 'index': index,
                         'delta': {'type': 'input_json_delta', 'partial_json': '{"prompt":"x"}'}},
                        {'type': 'content_block_stop', 'index': index}]
                events += [{'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 3}},
                           {'type': 'message_stop'}]
                for event in events:
                    session.events.put(event)

            session.prepare = prepare
            try:
                with patch.object(session, 'authorize_dispatch', provider), \
                     patch.object(session, 'channel_store', None):
                    for event in session.request(self.body):
                        seen.append((event['type'], event.get('index'), set(session.streaming_tools)))
            finally:
                if session.tool_timer:
                    session.tool_timer.cancel()
                session.process = session.dispatch_process = None
        out = {(kind, index): tools for kind, index, tools in seen}
        self.assertEqual(out[('content_block_delta', 0)], set())
        self.assertEqual(out[('content_block_stop', 0)], {'a1'})
        self.assertEqual(out[('content_block_stop', 1)], {'a1', 'a2'})
        self.assertEqual(out[('message_delta', None)], {'a1', 'a2'})
        self.assertEqual(out[('message_stop', None)], set())
        self.assertEqual(session.streaming_tools, frozenset())


class BranchRetry(BranchFixture):
    def test_a_start_that_never_dispatched_is_imported_when_the_caller_asks_again(self):
        self.parent(['a1', 'a2'])
        body = self.fork([call('a1')], 'a1')
        with self.pool.lease('tenant-a', body) as child:
            point, why = child.channel_store.branch_point(child, body)
            child.channel_store.branch_started(child, point, 3)
            # The CLI never came up; the same request arrives again for this prepared channel.
            self.assertEqual(child.channel_store.branch_point(child, body), (None, 'tried'))
            started = child.native_id
            self.bill_one_turn(child, body)
            self.assertEqual((child.cold_reason, child.branch_note), ('import', 'tried'))
            kinds = [json.loads(line)['type'] for line in self.transcript(child, started)]
            self.assertEqual(kinds, ['user', 'assistant', 'user', 'assistant'])


if __name__ == '__main__':
    unittest.main()
