"""A failed channel the worker itself shut down gives way to the next turn at once.

Before this, any turn that failed after dispatch without a recognised terminal
(a deadline, a broken stream, a CLI crash) held the whole conversation, its
subagents included, for ten minutes: every different turn was refused with
native_session_evidence_unknown although the worker had already stopped the
CLI and its dispatch proxy, so nothing of that turn could still arrive. The
ten minutes remain for a channel whose processes were not seen to stop.
"""
import json
import unittest
import uuid
from types import SimpleNamespace

import native_channel_store
import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, history_shape, signature
from native_channel_store import closed_locally, read_json, write_json
from test_abandoned_channel_recovery import age
from test_native_paid_sibling import result, tool, user


class Stopped:
    """A process that has exited."""

    stdin = stdout = None

    def poll(self):
        return 0


class Running(Stopped):
    def poll(self):
        return None


class LocalClosure(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def dispatch(self, session, body):
        session.caller_request_sha = signature(history_shape(body['messages']))
        session.dispatch_process = SimpleNamespace(poll=lambda: None)
        (session.directory / 'dispatch').mkdir(exist_ok=True)
        session.authorize_dispatch()
        grant = read_json(session.directory / 'dispatch/grant.json')
        write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)
        session.checkpoint('in_flight')
        session.dispatch_process = None

    def failed_turn(self, *, close=True, pending=()):
        """A completed first turn, then a dispatched second turn that failed without a terminal."""
        body = {**self.body, 'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
        with self.pool.lease('tenant-a', body) as active:
            content = [tool(call) for call in pending] or 'first answer'
            history = self.completed(active, body, content, pending)
        tail = user([result(call) for call in pending]) if pending else user('second turn')
        second = {**body, 'messages': history + [tail]}
        with self.pool.lease('tenant-a', second) as active:
            self.dispatch(active, second)
            active.failed = True
            if close:
                active.close()
            else:
                active.checkpoint('failed')
        return active, history, second

    def test_a_different_turn_continues_at_once_and_the_failed_request_stays_consumed(self):
        active, history, second = self.failed_turn()
        self.assertTrue((active.directory / 'local-closure.json').is_file())
        later = {**second, 'messages': history + [user('a different second turn')]}
        for restarted in (False, True):
            if restarted:
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restarted=restarted):
                with self.assertRaisesRegex(ContractError, '^native_request_consumed_no_replay$'):
                    with self.pool.lease('tenant-a', second):
                        self.fail('the failed request ran again')
                with self.pool.lease('tenant-a', later) as fresh:
                    self.assertNotEqual(fresh.directory, active.directory)
                    self.assertFalse(fresh.history)
        self.assertEqual(len(list((active.directory / 'dispatch').glob('*.consumed.json'))), 2)

    def test_tool_results_with_new_text_continue_through_the_callers_history(self):
        active, history, second = self.failed_turn(pending=('call_once',))
        follow = {**second, 'messages': history + [user([result('call_once'),
                                                         {'type': 'text', 'text': 'continue'}])]}
        with self.pool.lease('tenant-a', follow) as fresh:
            self.assertNotEqual(fresh.directory, active.directory)
            self.assertFalse(fresh.history)
        with self.assertRaisesRegex(ContractError, '^native_request_consumed_no_replay$'):
            with self.pool.lease('tenant-a', second):
                self.fail('the failed tool submission ran again')

    def test_a_subagent_of_the_conversation_is_not_held_by_the_failed_channel(self):
        active, _, second = self.failed_turn()
        subagent = {**second, 'model': 'sonnet', 'system': 'subagent system',
                    'messages': [user('subagent task')]}
        with self.pool.lease('tenant-a', subagent) as side:
            self.assertNotEqual(side.directory, active.directory)

    def test_without_the_witness_the_quiet_period_still_applies(self):
        active, history, second = self.failed_turn(close=False)
        self.assertFalse((active.directory / 'local-closure.json').exists())
        later = {**second, 'messages': history + [user('a different second turn')]}
        with self.assertRaisesRegex(ContractError, 'evidence_unknown|failed_no_replay'):
            with self.pool.lease('tenant-a', later):
                self.fail('nothing shows this channel stopped')
        age(active.directory, native_channel_store.ABANDON_AFTER_SECONDS + 5)
        with self.pool.lease('tenant-a', later) as fresh:
            self.assertNotEqual(fresh.directory, active.directory)

    def test_no_witness_is_written_while_anything_of_the_channel_may_still_run(self):
        for name in ('process', 'dispatch_process', 'reader'):
            self.body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
            with self.pool.lease('tenant-a', self.body) as active:
                self.dispatch(active, self.body)
                active.failed = True
                active.process = active.dispatch_process = Stopped()
                active.reader = SimpleNamespace(is_alive=lambda: False)
                if name == 'reader':
                    active.reader = SimpleNamespace(is_alive=lambda: True)
                else:
                    setattr(active, name, Running())
                active._write_local_closure()
                with self.subTest(alive=name):
                    self.assertFalse((active.directory / 'local-closure.json').exists())
                active.process = active.dispatch_process = active.reader = None

    def test_a_witness_for_another_session_grant_or_state_proves_nothing(self):
        active, history, second = self.failed_turn()
        directory = active.directory
        state = read_json(directory / 'continuation.json')
        claims = {p.stem: read_json(p) for p in (directory / 'caller-grants').glob('*.json')}
        witness = read_json(directory / 'local-closure.json')
        self.assertTrue(closed_locally(directory, state, claims))
        for name, changed_witness, changed_state in (
                ('other_session', {**witness, 'native_id': 'other'}, state),
                ('older_grant', {**witness, 'grant_id': '0' * 36}, state),
                ('no_grant_named', {**witness, 'grant_id': None}, state),
                ('extra_field', {**witness, 'note': 'x'}, state),
                ('not_failed', witness, {**state, 'status': 'in_flight'}),
                ('state_of_another_session', witness, {**state, 'native_id': 'other'})):
            (directory / 'local-closure.json').write_text(json.dumps(changed_witness))
            with self.subTest(name):
                self.assertFalse(closed_locally(directory, changed_state, claims))
        (directory / 'local-closure.json').write_text('not json')
        self.assertFalse(closed_locally(directory, state, claims))
        later = {**second, 'messages': history + [user('a different second turn')]}
        with self.assertRaisesRegex(ContractError, 'evidence_unknown|failed_no_replay'):
            with self.pool.lease('tenant-a', later):
                self.fail('an invalid witness admitted a turn')

    def test_a_restored_session_that_fails_before_any_grant_of_its_own_is_accepted(self):
        with self.pool.lease('tenant-a', self.body) as active:
            history = self.completed(active, self.body)
        self.pool.close()
        self.pool = self.new_pool()
        second = {**self.body, 'messages': history + [user('second turn')]}
        with self.pool.lease('tenant-a', second) as restored:
            self.assertIsNone(restored.last_grant_id)
            restored.failed = True
            restored.close()
            directory = restored.directory
        state = read_json(directory / 'continuation.json')
        claims = {p.stem: read_json(p) for p in (directory / 'caller-grants').glob('*.json')}
        self.assertTrue(closed_locally(directory, state, claims))
        for claim in claims.values():
            claim['state'] = 'claimed'
        self.assertFalse(closed_locally(directory, state, claims))
        with self.pool.lease('tenant-a', second) as fresh:
            self.assertNotEqual(fresh.directory, directory)


if __name__ == '__main__':
    unittest.main()
