"""Only a gateway refusal with nothing produced and nothing counted admits the same request again."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_native_configuration_channels as fixtures
from native_bridge_session import ContractError, history_shape, initial_request, signature
from native_channel_store import UNBILLED_REDISPATCHES, read_json, write_json
from native_http import refused_unbilled
from native_terminal_error import failed_request, unbilled_gateway_failure

ZERO = {'input_tokens': 0, 'output_tokens': 0, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}


def refusal(native_id, **result):
    """What the CLI prints when the dispatch proxy answers a gateway failure."""
    return [
        {'type': 'system', 'subtype': 'init', 'session_id': native_id},
        {'type': 'assistant', 'session_id': native_id, 'error': 'unknown', 'is_api_error_message': True,
         'api_error_status': 400, 'message': {'model': '<synthetic>', 'usage': dict(ZERO), 'content': [
             {'type': 'text', 'text': 'API Error: 400 native_gateway_error_no_replay'}]}},
        {'type': 'result', 'session_id': native_id, 'subtype': 'success', 'is_error': True,
         'terminal_reason': 'api_error', 'api_error_status': 400, 'num_turns': 1,
         'total_cost_usd': 0, 'modelUsage': {}, 'usage': dict(ZERO), **result}]


class UnbilledRefusalTests(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool

    def refuse(self, status=503, events=None, final=None, prior_usage=False):
        """Dispatch self.body once and leave the evidence of a gateway failure."""
        with self.pool.lease('tenant-a', self.body) as active:
            active.caller_request_sha = signature(history_shape(self.body['messages']))
            active.dispatch_process = SimpleNamespace(poll=lambda: None)
            (active.directory / 'dispatch').mkdir(exist_ok=True)
            active.authorize_dispatch()
            grant = read_json(active.directory / 'dispatch/grant.json')
            write_json(active.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)
            write_json(active.directory / 'dispatch' / (grant['id'] + '.gateway-error.json'),
                       {'id': grant['id'], 'status': status})
            write_json(active.directory / 'dispatch/final.safe.json', final or {'upstream_attempts': 1, 'denied': 0})
            active.dispatch_process = None
            active.failed = True
            active.checkpoint('failed')
            if prior_usage:
                events = refusal(active.native_id, modelUsage={grant['model']: {
                    'inputTokens': 3, 'outputTokens': 2,
                    'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}})
                events[-1].update(num_turns=2, total_cost_usd=0.01)
            self.write(active, events or refusal(active.native_id))
        return active

    def refused_tool_turn(self, status=502):
        tool = 'toolu_read'
        self.body['tools'] = [{'name': 'Read', 'input_schema': {'type': 'object'}}]
        call = [{'type': 'tool_use', 'id': tool, 'name': 'Read', 'input': {}}]
        with self.pool.lease('tenant-a', self.body) as active:
            history = fixtures.ChannelTests.completed(self, active, self.body, call, pending=(tool,))
        result = {'type': 'tool_result', 'tool_use_id': tool, 'content': 'sample'}
        self.body['messages'] = history + [{'role': 'user', 'content': [result]}]
        failed = self.refuse(status, final={'upstream_attempts': 2, 'denied': 0}, prior_usage=True)
        self.pool.close()
        self.pool = self.new_pool()
        return failed

    def peer(self, text='independent task'):
        return {**self.body, 'messages': [{'role': 'user', 'content': text}]}

    def test_witnessed_tool_retry_while_an_unrelated_channel_runs(self):
        failed = self.refused_tool_turn()
        self.assertTrue(refused_unbilled(failed))
        grants = sorted((failed.directory / 'dispatch').glob('*.consumed.json'))
        with self.pool.lease('tenant-a', self.peer()) as peer:
            with self.pool.lease('tenant-a', self.body) as retry:
                self.assertNotIn(retry.directory, {peer.directory, failed.directory})
                with self.assertRaisesRegex(ContractError, '^session_busy$'):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('a second concurrent lease would duplicate this turn')
        self.assertEqual(grants, sorted((failed.directory / 'dispatch').glob('*.consumed.json')))

    def test_tool_retry_still_requires_the_proved_history_and_identity(self):
        self.refused_tool_turn()
        changed = copy.deepcopy(self.body)
        changed['messages'][-1]['content'][0]['content'] = 'another result'
        # One call was made here and one on another seat: what was made here still decides.
        mixed = copy.deepcopy(self.body)
        mixed['messages'][-2]['content'].append({'type': 'tool_use', 'id': 'toolu_there', 'name': 'Read', 'input': {}})
        mixed['messages'][-1]['content'].append({'type': 'tool_result', 'tool_use_id': 'toolu_there', 'content': 'x'})
        with self.pool.lease('tenant-a', self.peer()):
            for body in (changed, mixed, {**self.body, 'system': 'changed system'}):
                with self.assertRaisesRegex(ContractError, '^session_busy$'):
                    with self.pool.lease('tenant-a', body):
                        self.fail('a different turn has no refusal proof')

    def test_timeout_never_gets_the_parallel_tool_retry(self):
        self.refused_tool_turn(504)
        with self.pool.lease('tenant-a', self.peer()):
            with self.assertRaisesRegex(ContractError, '^native_request_in_flight_no_replay$'):
                with self.pool.lease('tenant-a', self.body):
                    self.fail('a timed out call might have run')

    def test_conflicting_or_incomplete_lease_evidence_still_waits(self):
        self.refused_tool_turn(503)
        with self.pool.lease('tenant-a', self.peer()) as peer:
            entry = self.pool.entries[peer.directory.name]
            self.assertEqual(entry.result_ids, frozenset())
            for ids in (None, frozenset({'toolu_read'})):
                with self.subTest(ids=ids), patch.object(entry, 'result_ids', ids):
                    with self.assertRaisesRegex(ContractError, '^session_busy$'):
                        with self.pool.lease('tenant-a', self.body):
                            self.fail('missing or overlapping tool ownership')
            with patch.object(entry, 'request', None):
                with self.assertRaisesRegex(ContractError, '^session_busy$'):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('the active history must be known')
            with self.pool.lease('tenant-a', self.body) as retry:
                retry_entry = self.pool.entries[retry.directory.name]
                self.assertEqual(retry_entry.result_ids, frozenset({'toolu_read'}))
            self.assertIsNone(retry_entry.result_ids)

    def test_same_anchor_still_waits_even_with_an_unbilled_proof(self):
        self.refused_tool_turn()
        other = {**self.body, 'messages': [self.body['messages'][0],
                                           {'role': 'assistant', 'content': 'another branch'},
                                           {'role': 'user', 'content': 'another task'}]}
        with self.pool.lease('tenant-a', other):
            with self.assertRaisesRegex(ContractError, '^session_busy$'):
                with self.pool.lease('tenant-a', self.body):
                    self.fail('the busy channel shares the first user turn')

    def test_proof_cannot_override_memory_or_capacity(self):
        self.refused_tool_turn()
        with self.pool.lease('tenant-a', self.peer()):
            with patch.object(self.pool, 'under_pressure', return_value=True):
                with self.assertRaisesRegex(ContractError, '^native_memory_pressure$'):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('a parallel lease must respect memory limits')
            with patch.object(self.pool, 'capacity', 1):
                with self.assertRaisesRegex(ContractError, '^native_session_capacity$'):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('a parallel lease must respect pool capacity')

    def test_unbilled_tool_result_can_retry_without_repeating_the_tool_call(self):
        tool_id = 'toolu_read'
        self.body['tools'] = [{'name': 'Read', 'input_schema': {'type': 'object'}}]
        assistant = [{'type': 'tool_use', 'id': tool_id, 'name': 'Read', 'input': {'path': 'sample.txt'}}]
        with self.pool.lease('tenant-a', self.body) as active:
            history = fixtures.ChannelTests.completed(self, active, self.body, assistant, pending=(tool_id,))
        result = {'type': 'tool_result', 'tool_use_id': tool_id, 'content': 'sample'}
        self.body['messages'] = history + [{'role': 'user', 'content': [result]}]
        first = self.refuse(final={'upstream_attempts': 2, 'denied': 0}, prior_usage=True)
        self.assertTrue(refused_unbilled(first))
        original_grants = sorted((first.directory / 'dispatch').glob('*.consumed.json'))
        self.pool.close()
        self.pool = self.new_pool()

        changed = copy.deepcopy(self.body)
        changed['messages'][-1]['content'][0]['content'] = 'different tool output'
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', changed):
                self.fail('an altered tool result has no retry proof')
        with self.pool.lease('tenant-a', self.body) as retry:
            self.assertNotEqual(retry.directory, first.directory)
            imported, tail = initial_request(self.body, allow_history_import=True)
            self.assertEqual(imported, history_shape(history))
            self.assertEqual(tail, history_shape(self.body['messages'])[-1]['content'])
        self.assertEqual(sorted((first.directory / 'dispatch').glob('*.consumed.json')), original_grants)

    def write(self, active, events):
        (active.directory / 'stdout.private.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))

    def proof(self, active):
        claims = {p.stem: read_json(p) for p in (active.directory / 'caller-grants').glob('*.json')}
        state = read_json(active.directory / 'continuation.json')
        return unbilled_gateway_failure(active.directory, state, claims), failed_request(active.directory, state, claims)

    def test_refused_request_is_dispatched_again_in_a_new_channel(self):
        for status in (502, 503):
            with self.subTest(status=status):
                self.body = {**self.body, 'messages': [{'role': 'user', 'content': 'turn %d' % status}]}
                first = self.refuse(status)
                self.assertTrue(refused_unbilled(first))
                before = sorted(p.name for p in (first.directory / 'dispatch').iterdir())
                self.pool.close()
                self.pool = self.new_pool()
                with self.pool.lease('tenant-a', self.body) as again:
                    self.assertNotEqual(again.directory, first.directory)
                    self.assertFalse(again.history)
                self.assertEqual(sorted(p.name for p in (first.directory / 'dispatch').iterdir()), before)

    def test_repeated_refusals_stop_after_the_allowed_redispatches(self):
        channels = {self.refuse().directory for _ in range(UNBILLED_REDISPATCHES + 1)}
        self.assertEqual(len(channels), UNBILLED_REDISPATCHES + 1)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', self.body):
                self.fail('a failing gateway must not be retried without end')
        other = {**self.body, 'messages': [{'role': 'user', 'content': 'a different turn'}]}
        with self.pool.lease('tenant-a', other) as fresh:
            self.assertNotIn(fresh.directory, channels)

    def test_second_dispatch_without_its_own_proof_stays_consumed(self):
        self.refuse()
        with self.pool.lease('tenant-a', self.body) as again:
            again.caller_request_sha = signature(history_shape(self.body['messages']))
            again.dispatch_process = SimpleNamespace(poll=lambda: None)
            (again.directory / 'dispatch').mkdir(exist_ok=True)
            again.authorize_dispatch()
            grant = read_json(again.directory / 'dispatch/grant.json')
            write_json(again.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)
            again.dispatch_process = None
            again.failed = True
            again.checkpoint('failed')
        with self.assertRaisesRegex(ContractError, 'consumed'):
            with self.pool.lease('tenant-a', self.body):
                self.fail('the second dispatch has no proof of its own')

    def test_anything_short_of_the_full_proof_stays_consumed(self):
        active = self.refuse()
        good = refusal(active.native_id)
        self.assertEqual(self.proof(active)[0], signature(history_shape(self.body['messages'])))
        cases = {
            'gateway_timeout': None,
            'no_usage_on_turn': lambda e: e[1]['message'].pop('usage'),
            'tokens_on_turn': lambda e: e[1]['message']['usage'].update(input_tokens=7),
            'cost_missing': lambda e: e[2].pop('total_cost_usd'),
            'cost_counted': lambda e: e[2].update(total_cost_usd=0.01),
            'usage_counted': lambda e: e[2].update(modelUsage={'opus': {'inputTokens': 3}}),
            'usage_missing': lambda e: e[2].pop('modelUsage'),
            'stream_started': lambda e: e.insert(1, {'type': 'stream_event', 'session_id': active.native_id,
                                                     'event': {'type': 'message_start'}}),
            'legacy_local_denial': lambda e: (e[1].update(api_error_status=429), e[2].update(api_error_status=429),
                                              e[1]['message']['content'][0].update(text='native_dispatch_already_consumed')),
            'cli_retried': None,
        }
        grant = read_json(active.directory / 'dispatch/grant.json')
        witness = active.directory / 'dispatch' / (grant['id'] + '.gateway-error.json')
        for name, change in cases.items():
            events = copy.deepcopy(good)
            write_json(witness, {'id': grant['id'], 'status': 504 if name == 'gateway_timeout' else 503})
            write_json(active.directory / 'dispatch/final.safe.json',
                       {'upstream_attempts': 1, 'denied': int(name == 'cli_retried')})
            if change:
                change(events)
            self.write(active, events)
            with self.subTest(case=name):
                self.assertIsNone(self.proof(active)[0])
                self.assertFalse(refused_unbilled(active))
                with self.assertRaises(ContractError):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('the original attempt may have been charged')

    def test_gateway_timeout_still_retires_the_cli_for_a_new_turn(self):
        active = self.refuse(504)
        unbilled, terminal = self.proof(active)
        self.assertIsNone(unbilled)
        self.assertIsNotNone(terminal)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', self.body):
                self.fail('the provider may have run the turn after its gateway gave up')
        with self.pool.lease('tenant-a', {**self.body, 'messages': [{'role': 'user', 'content': 'next'}]}) as fresh:
            self.assertNotEqual(fresh.directory, active.directory)

    def test_resident_cli_totals_must_equal_its_earlier_completed_turns(self):
        active = self.refuse()
        request = signature(history_shape(self.body['messages']))
        claims = {p.stem: read_json(p) for p in (active.directory / 'caller-grants').glob('*.json')}
        state = read_json(active.directory / 'continuation.json')
        grant = read_json(active.directory / 'dispatch/grant.json')
        earlier = ('1' * 8 + '-' + '2' * 4 + '-' + '3' * 4 + '-' + '4' * 4 + '-' + '5' * 12, 'a' * 64)
        older_cli = ('6' * 8 + '-' + '2' * 4 + '-' + '3' * 4 + '-' + '4' * 4 + '-' + '5' * 12, 'b' * 64)
        for (grant_id, key), native_id, tokens in ((earlier, active.native_id, 40), (older_cli, 'another-cli', 900)):
            write_json(active.directory / 'dispatch' / (grant_id + '.consumed.json'),
                       {'id': grant_id, 'session_id': native_id, 'model': grant['model']})
            claims[key] = {'request_sha256': key, 'grant_id': grant_id, 'state': 'complete', 'native_id': native_id,
                           'terminal_usage': {'input_tokens': 2, 'output_tokens': tokens,
                                              'cache_read_input_tokens': 500, 'cache_creation_input_tokens': 30}}
        write_json(active.directory / 'dispatch/final.safe.json', {'upstream_attempts': 2, 'denied': 0})
        totals = {'inputTokens': 2, 'outputTokens': 40, 'cacheReadInputTokens': 500, 'cacheCreationInputTokens': 30}
        for name, usage, expected in (
                ('equal', totals, request),
                ('one_more_token', {**totals, 'outputTokens': 41}, None),
                ('another_model', None, None),
                ('includes_other_cli', {**totals, 'outputTokens': 940}, None)):
            usage = {'sonnet': totals} if usage is None else {grant['model']: usage}
            self.write(active, refusal(active.native_id, num_turns=2, total_cost_usd=0.4, modelUsage=usage))
            with self.subTest(case=name):
                self.assertEqual(unbilled_gateway_failure(active.directory, state, claims), expected)


if __name__ == '__main__':
    unittest.main()
