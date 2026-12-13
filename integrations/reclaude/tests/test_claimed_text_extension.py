"""New caller text after a claimed tool-result request is a turn of its own.

Production 2026-12-11 (33871): a turn spent its whole 32000-token output on
thinking and stopped at max_tokens. Claude Code drops a thinking-only answer
and asks again with the same tool results plus its own recovery text. The
channel had already consumed those results and was idle, so no channel waited
for them and the request was refused seven times in a row with
request_already_consumed, although it was not a repeat of anything.

Tool results alone still prove nothing: a client can report one history in
several shapes. Text appended to the exact claimed input does.
"""
import copy
import unittest
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, history_shape, initial_request, signature
from native_channel_store import read_json, write_json
from test_native_overload import overloaded, write_events
from test_native_paid_sibling import result, tool, user

RECOVERY = {'type': 'text', 'text': 'Output token limit hit. Resume directly.'}
REMINDER = {'type': 'text', 'text': '<system-reminder>todo list</system-reminder>'}


class ClaimedTextExtension(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def tool_turn(self):
        """A tool call, then its results answered by a turn the caller cannot use."""
        self.body = {**self.body, 'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
        with self.pool.lease('tenant-a', self.body) as session:
            history = self.completed(session, self.body, [tool('call_once')], ['call_once'])
        submitted = {**self.body, 'messages': history + [user([result('call_once')])]}
        return history, submitted

    def answered_only_with_thinking(self):
        history, submitted = self.tool_turn()
        with self.pool.lease('tenant-a', submitted) as session:
            self.completed(session, submitted, [{'type': 'thinking', 'thinking': 'cut off', 'signature': 's'}])
            channel = session.directory
        return history, submitted, channel

    def test_recovery_text_after_a_truncated_answer_runs_once_in_its_own_channel(self):
        history, submitted, channel = self.answered_only_with_thinking()
        again = copy.deepcopy(submitted)
        again['messages'][-1]['content'] += [RECOVERY, REMINDER]
        before = {p: p.read_bytes() for d in ('dispatch', 'caller-grants') for p in (channel / d).glob('*.json')}
        for restarted in (False, True):
            if restarted:
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restarted=restarted):
                with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
                    with self.pool.lease('tenant-a', submitted):
                        self.fail('the answered request ran again')
                with self.pool.lease('tenant-a', again) as fresh:
                    self.assertNotEqual(fresh.directory, channel)
                    self.assertFalse(fresh.history)
                    imported, tail = initial_request(again, allow_history_import=True)
                    self.assertEqual(imported, history_shape(history))
                    self.assertEqual(tail, history_shape(again['messages'])[-1]['content'])
        with self.pool.lease('tenant-a', again) as fresh:
            answered = self.completed(fresh, again, 'the answer')
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', again):
                self.fail('the recovery turn ran a second time')
        following = {**again, 'messages': answered + [user('next question')]}
        with self.pool.lease('tenant-a', following) as continued:
            self.assertEqual(continued.directory, fresh.directory)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_only_text_appended_to_the_exact_claimed_input_counts(self):
        history, submitted, _ = self.answered_only_with_thinking()

        def variant(change):
            body = copy.deepcopy(submitted)
            change(body['messages'])
            return body

        cases = {
            'results_only_in_another_shape': lambda m: m[-2]['content'][0]['input'].update(path='reworded'),
            'edited_result_with_text': lambda m: (m[-1]['content'][0].update(content='edited'),
                                                 m[-1]['content'].append(RECOVERY)),
            'edited_history_with_text': lambda m: (m[0].update(content='another first message'),
                                                  m[-1]['content'].append(RECOVERY)),
            'blank_text': lambda m: m[-1]['content'].append({'type': 'text', 'text': '  '}),
            'text_before_the_results_changed': lambda m: m[-1]['content'].extend(
                [{'type': 'text', 'text': ''}, RECOVERY]),
            'image_instead_of_text': lambda m: m[-1]['content'].append({'type': 'image', 'source': {
                'type': 'base64', 'media_type': 'image/png', 'data': 'AA=='}}),
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ContractError, 'consumed|mismatch|branch'):
                with self.pool.lease('tenant-a', variant(change)):
                    self.fail('an unproved resubmission of consumed tool results was admitted')

    def test_text_after_a_request_that_ended_in_a_proved_provider_error(self):
        history, submitted = self.tool_turn()
        with self.pool.lease('tenant-a', submitted) as session:
            session.caller_request_sha = signature(history_shape(submitted['messages']))
            session.dispatch_process = Mock(poll=lambda: None)
            session.authorize_dispatch()
            path = session.directory / 'dispatch'
            grant = read_json(path / 'grant.json')
            write_json(path / (grant['id'] + '.consumed.json'), grant, exclusive=True)
            # A gateway timeout: the turn is over, its cost is unknown, no text continuation proof.
            write_json(path / (grant['id'] + '.gateway-error.json'), {'id': grant['id'], 'status': 504})
            write_json(path / 'final.safe.json', {'upstream_attempts': 2, 'denied': 0})
            session.dispatch_process = None
            session.failed = True
            session.checkpoint('failed')
            events = overloaded(session.native_id)
            text = 'API Error: 400 native_gateway_error_no_replay'
            assistant, final = events[-2:]
            assistant['api_error_status'] = final['api_error_status'] = 400
            assistant['message']['content'] = [{'type': 'text', 'text': text}]
            final['result'] = text
            write_events(session.directory / 'stdout.private.jsonl', events)
            failed = session.directory
        with self.assertRaisesRegex(ContractError, 'consumed'):
            with self.pool.lease('tenant-a', submitted):
                self.fail('the timed-out request ran again')
        continued = copy.deepcopy(submitted)
        continued['messages'][-1]['content'].append({'type': 'text', 'text': 'continue'})
        with self.pool.lease('tenant-a', continued) as fresh:
            self.assertNotEqual(fresh.directory, failed)
            self.assertFalse(fresh.history)

    def test_a_running_request_is_waited_for_not_branched(self):
        history, submitted = self.tool_turn()
        again = copy.deepcopy(submitted)
        again['messages'][-1]['content'].append(RECOVERY)
        with self.pool.lease('tenant-a', submitted) as session:
            session.caller_request_sha = signature(history_shape(submitted['messages']))
            session.dispatch_process = Mock(poll=lambda: None)
            session.authorize_dispatch()
            with self.assertRaisesRegex(ContractError, '^session_busy$'):
                with self.pool.lease('tenant-a', again):
                    self.fail('text was added while the request it extends is still running')
            session.dispatch_process = None


if __name__ == '__main__':
    unittest.main()
