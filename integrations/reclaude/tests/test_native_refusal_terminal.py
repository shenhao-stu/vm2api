"""A provider refusal is a completed turn: delivered once, never dispatched again, and terminal for the caller session."""
import unittest
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, history_shape, signature
from native_channel_policy import REFUSALS_HELD
from native_channel_store import read_json, write_json


class RefusalTerminalTests(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def refuse(self, body, tenant='tenant-a'):
        """Run `body` as a turn the provider refuses; returns its channel's directory."""
        with self.pool.lease(tenant, body) as session:
            session.prepare = lambda: None
            session.dispatch_process = Mock(poll=lambda: None)
            (session.directory / 'dispatch').mkdir(exist_ok=True)
            def dispatch(blocks):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)
                session.dispatch_process = None
            session.dispatch_user_input = dispatch
            for event in [
                {'type': 'message_start', 'message': {'id': 'msg_refusal', 'type': 'message',
                 'role': 'assistant', 'model': 'opus', 'content': [], 'stop_reason': None,
                 'usage': {'input_tokens': 32, 'output_tokens': 0,
                           'cache_creation_input_tokens': 1302, 'cache_read_input_tokens': 0}}},
                {'type': 'message_delta', 'delta': {'stop_reason': 'refusal'}, 'usage': {'output_tokens': 0}},
                {'type': 'message_stop'},
            ]:
                session.events.put(event)
            got = list(session.request(body))
            self.assertEqual(got[-1]['type'], 'message_stop')
            self.assertEqual(got[-2]['delta']['stop_reason'], 'refusal')
            claims = [read_json(path) for path in (session.directory / 'caller-grants').glob('*.json')]
            refused = [claim for claim in claims if claim['state'] == 'policy_refused']
            self.assertEqual(len(refused), 1)
            self.assertEqual(refused[0]['terminal_usage']['cache_creation_input_tokens'], 1302)
            self.assertIsNone(session.resume_uuid)
            self.assertTrue(session.failed)
            return session.directory

    def restart(self):
        self.pool.close()
        self.pool = self.new_pool()

    def dispatched(self, directory):
        return len(list((directory / 'dispatch').glob('*.consumed.json')))

    def asked(self, text):
        return {**self.body, 'messages': [{'role': 'user', 'content': text}]}

    def test_schema_request_preserves_refusal_instead_of_demanding_schema_output(self):
        self.body['output_config'] = {'format': {'type': 'json_schema', 'schema': {'type': 'object'}}}
        self.test_a_refused_turn_keeps_its_usage_and_is_never_dispatched_again()

    def test_a_refused_turn_keeps_its_usage_and_is_never_dispatched_again(self):
        original = self.refuse(self.body)
        self.restart()
        # The same history again, also under another model, is the turn that already ran.
        for body in (self.body, {**self.body, 'model': 'sonnet'}):
            with self.assertRaisesRegex(ContractError, '^upstream_policy_refused_no_replay$'):
                with self.pool.lease('tenant-a', body): self.fail('a refused request was leased again')
        self.assertEqual(self.dispatched(original), 1)
        with self.pool.lease('another-tenant', self.body) as other:
            self.assertNotEqual(other.directory, original)

    def test_first_refusal_closes_even_a_changed_request_after_restart(self):
        original = self.refuse(self.body)
        for restarted in (False, True):
            if restarted:
                self.restart()
            for body in (self.asked('Continue'), self.asked('different question'),
                         {**self.asked('new tool'), 'model':'sonnet', 'tools':[]},
                         {**self.asked('summary'), 'system':'other'}):
                with self.assertRaisesRegex(ContractError, '^upstream_policy_refused_no_replay$'):
                    with self.pool.lease('tenant-a', body):
                        self.fail('refusal did not close this session')
        self.assertEqual(self.dispatched(original), 1)

    def test_pending_channel_cannot_take_a_new_grant_after_refusal(self):
        with self.pool.lease('tenant-a', self.body) as pending:
            first = pending
        self.refuse({**self.asked('different question'), 'model':'sonnet'})
        import uuid
        with self.assertRaisesRegex(ContractError,'^upstream_policy_refused_no_replay$'):
            first.channel_store.bind(first,'d'*64,str(uuid.uuid4()))
        self.assertEqual(self.dispatched(first.directory),0)

    def test_a_refusal_mid_conversation_closes_the_logical_session(self):
        with self.pool.lease('tenant-a', self.body) as session:
            history = fixtures.ChannelTests.completed(self, session, self.body)
            first = session.directory
        refused = {**self.body, 'messages': history + [{'role': 'user', 'content': 'second question'}]}
        with self.pool.lease('tenant-a', refused) as session:
            self.assertEqual(session.directory, first)
            # What the session does at a refusal terminal, as fixtures' completed() does for an answer.
            session.caller_request_sha = signature(history_shape(refused['messages']))
            session.dispatch_process = Mock(poll=lambda: None)
            session.authorize_dispatch()
            grant = read_json(session.directory / 'dispatch/grant.json')
            write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant, exclusive=True)
            session.dispatch_process = None
            session.failed = True
            session.close()
            session.channel_store.refuse(session, session.caller_request_sha,
                                         {'input_tokens': 32, 'output_tokens': 0})
        self.restart()
        # Neither editing the refused message nor replaying an earlier turn reopens it.
        edited = {**self.body, 'messages': history + [{'role': 'user', 'content': 'second question, reworded'}]}
        for body in (edited, refused, self.body):
            with self.assertRaisesRegex(ContractError, '^upstream_policy_refused_no_replay$'):
                with self.pool.lease('tenant-a', body): self.fail('a request that already ran was leased again')
        self.assertEqual(self.dispatched(first), 2)

    def test_a_session_whose_turns_keep_being_refused_is_held(self):
        self.assertEqual(REFUSALS_HELD, 1)
        directories = []
        for attempt in range(REFUSALS_HELD):
            directories.append(self.refuse(self.asked('attempt %d' % attempt)))
            self.restart()
        self.assertEqual(len(set(directories)), REFUSALS_HELD)
        for body in (self.asked('one more'), self.asked('attempt 0'), {**self.asked('one more'), 'model': 'sonnet'}):
            with self.assertRaisesRegex(ContractError, '^upstream_policy_refused_no_replay$'):
                with self.pool.lease('tenant-a', body): self.fail('a held session was leased')
        self.assertEqual([self.dispatched(directory) for directory in directories], [1] * REFUSALS_HELD)
        # Another tenant, and another session of the same tenant, are not held.
        with self.pool.lease('another-tenant', self.asked('one more')) as other:
            self.assertNotIn(other.directory, directories)
        import uuid
        elsewhere = {**self.asked('one more'), 'metadata': {'user_id': str(uuid.uuid4())}}
        with self.pool.lease('tenant-a', elsewhere) as other:
            self.assertNotIn(other.directory, directories)


if __name__ == '__main__': unittest.main()
