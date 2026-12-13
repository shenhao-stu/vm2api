"""A closed 502 that is also proved unbilled must not lock the conversation.

Production 2026-12-09 (33871): the provider's gateway answered 502 before any
stream. The turn was proved unbilled, so the caller was told it could send the
same request again. It also qualified for the text continuation of a closed
gateway. With both proofs the request left the consumed set while the channel
still named it as extendable; the snapshot then failed its own consistency
check and every later request of that conversation, repeated or new, was
refused with native_session_evidence_unknown.
"""
import copy
import unittest
from unittest.mock import Mock

import test_native_configuration_channels as fixture
from test_native_overload import overloaded, write_events
from test_native_paid_sibling import result, tool, user
from native_bridge_session import ContractError, history_shape, signature
from native_channel_store import read_json, write_json
from native_http import refused_unbilled

ZERO = {'input_tokens': 0, 'output_tokens': 0, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}
MARKER = 'API Error: 400 native_gateway_error_no_replay'


class UnbilledClosedGateway(unittest.TestCase):
    setUp = fixture.ChannelTests.setUp
    tearDown = fixture.ChannelTests.tearDown
    new_pool = fixture.ChannelTests.new_pool
    completed = fixture.ChannelTests.completed

    def refuse(self, request):
        """Dispatch the request once; the gateway closes it with 502, nothing counted."""
        with self.pool.lease('tenant-a', request) as session:
            session.caller_request_sha = signature(history_shape(request['messages']))
            session.dispatch_process = Mock(poll=lambda: None)
            (session.directory / 'dispatch').mkdir(exist_ok=True)
            session.authorize_dispatch()
            path = session.directory / 'dispatch'
            grant = read_json(path / 'grant.json')
            write_json(path / (grant['id'] + '.consumed.json'), grant, exclusive=True)
            write_json(path / (grant['id'] + '.gateway-error.json'), {'id': grant['id'], 'status': 502})
            write_json(path / 'final.safe.json', {'upstream_attempts': 1, 'denied': 0})
            session.dispatch_process = None
            session.failed = True
            session.checkpoint('failed')
            events = overloaded(session.native_id)
            assistant, final = events[-2:]
            assistant['api_error_status'] = final['api_error_status'] = 400
            assistant['message'].update(content=[{'type': 'text', 'text': MARKER}], usage=dict(ZERO))
            final.update(result=MARKER, total_cost_usd=0, modelUsage={}, usage=dict(ZERO), num_turns=1)
            write_events(session.directory / 'stdout.private.jsonl', events)
            self.assertTrue(refused_unbilled(session))
            directory = session.directory
        self.pool.close()
        self.pool = self.new_pool()
        return directory

    def test_the_same_request_new_text_and_a_new_turn_are_all_served(self):
        request = dict(self.body, messages=[user('first question')])
        failed = self.refuse(request)
        before = {p: p.read_bytes() for d in ('dispatch', 'caller-grants') for p in (failed / d).glob('*.json')}

        different = dict(self.body, messages=[user('another question')])
        with self.pool.lease('tenant-a', different) as other:
            self.assertNotEqual(other.directory, failed)

        extended = copy.deepcopy(request)
        extended['messages'][-1] = user([{'type': 'text', 'text': 'first question'},
                                         {'type': 'text', 'text': 'Continue'}])
        with self.pool.lease('tenant-a', extended) as continued:
            self.assertNotEqual(continued.directory, failed)

        with self.pool.lease('tenant-a', request) as again:
            self.assertNotEqual(again.directory, failed)
            self.completed(again, request)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', request):
                self.fail('the completed retry ran a second time')
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_tool_results_refused_unbilled_can_be_sent_again(self):
        with self.pool.lease('tenant-a', self.body) as session:
            history = self.completed(session, self.body, [tool('call_once')], ['call_once'])
        request = dict(self.body, messages=history + [user([result('call_once')])])
        failed = self.refuse(request)
        with self.pool.lease('tenant-a', request) as again:
            self.assertNotEqual(again.directory, failed)


if __name__ == '__main__':
    unittest.main()
