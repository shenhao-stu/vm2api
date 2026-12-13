"""A turn the provider refused at its usage window may continue on another account.

Production through 2026-12-10: when a seat ran out of quota mid-conversation the
dispatched turn came back as HTTP 429 from the provider, with no output and no
usage. The relay answered 400 native_request_consumed_no_replay, the pool kept
the conversation there, and the caller had to type "continue" to move seats
(122 such refusals across four seats). With the full unbilled proof the relay
now answers 429 naming the model and its reset, so the pool cools that model on
this account and gives the same request to another one.
"""
import copy
import json
import time
import unittest
import uuid
from unittest.mock import Mock, patch

import test_native_configuration_channels as fixtures
import test_native_http as http_fixtures
from native_bridge_session import NativeRateLimit, history_shape, signature
from native_channel_store import read_json, write_json
from native_http import quota_failover

ZERO = {k: 0 for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens',
                       'cache_creation_input_tokens')}


class QuotaFailoverProof(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ChannelTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.now = time.time()
        self.reset = int(self.now) + 3600
        with self.f.pool.lease('tenant', self.f.body) as session:
            history = self.f.completed(session, self.f.body)
        self.follow = {**self.f.body, 'messages': history + [{'role': 'user', 'content': 'next'}]}
        with self.f.pool.lease('tenant', self.follow) as session:
            self.session, self.path = session, session.directory
            session.caller_request_sha = signature(history_shape(self.follow['messages']))
            self.log = self.path / 'stdout.private.jsonl'
            self.log.write_text('{"type":"earlier-turn"}\n')
            session.dispatch_process = Mock(poll=lambda: None)
            session.authorize_dispatch()
            grant = read_json(self.path / 'dispatch/grant.json')
            write_json(self.path / 'dispatch' / (grant['id'] + '.consumed.json'),
                       {**grant, 'at_ms': int((self.now - 5) * 1000)})
            write_json(self.path / 'dispatch/final.safe.json', {'upstream_attempts': 2, 'denied': 0})
            native = session.native_id
            self.info = {'status': 'rejected', 'resetsAt': self.reset, 'rateLimitType': 'five_hour'}
            self.events = [
                {'type': 'rate_limit_event', 'session_id': native, 'rate_limit_info': self.info},
                {'type': 'assistant', 'session_id': native, 'error': 'rate_limit', 'api_error_status': 429,
                 'api_error': 'usage_limit_reached'},
                {'type': 'result', 'session_id': native, 'is_error': True, 'api_error_status': 429,
                 'api_error': 'usage_limit_reached', 'terminal_reason': 'api_error', 'modelUsage': {},
                 'total_cost_usd': 0, 'usage': dict(ZERO)}]
            self.save()
            session.failed = True
            session.dispatch_process = None
            session.checkpoint('failed')
        self.claim = self.path / 'caller-grants' / (session.caller_request_sha + '.json')

    def save(self):
        self.log.write_text('{"type":"earlier-turn"}\n' + ''.join(json.dumps(e) + '\n' for e in self.events))

    def error(self, **changes):
        return NativeRateLimit(self.follow['model'], {**self.info, **changes}, 'usage_limit_reached')

    def test_proved_refusal_reports_the_seconds_until_its_window_resets(self):
        seconds = quota_failover(self.session, self.error(), self.now)
        self.assertTrue(3598 <= seconds <= 3600, seconds)
        self.assertEqual(self.error().details['rate_limit_type'], 'five_hour')

    def test_the_request_stays_consumed_on_this_relay_until_the_window_resets(self):
        self.f.pool.close()
        self.f.pool = self.f.new_pool()
        with self.assertRaisesRegex(fixtures.ContractError, 'consumed'):
            with self.f.pool.lease('tenant', self.follow):
                self.fail('the refused request ran again before the reset')

    def test_anything_short_of_the_proof_keeps_the_request_closed(self):
        original = copy.deepcopy(self.events)
        cases = {
            'stream_started': lambda: self.events.insert(1, {
                'type': 'stream_event', 'session_id': self.session.native_id,
                'event': {'type': 'message_start'}}),
            'tokens_counted': lambda: self.events[-1]['usage'].update(input_tokens=9),
            'cost_counted': lambda: self.events[-1].update(total_cost_usd=0.01),
            'no_result': lambda: self.events.pop(),
            'other_session': lambda: self.events[-1].update(session_id='other'),
            'not_a_quota_code': lambda: [e.update(api_error='overloaded') for e in self.events[1:]],
            'allowed_window': lambda: self.events[0]['rate_limit_info'].update(status='allowed'),
        }
        for name, mutate in cases.items():
            self.events = copy.deepcopy(original)
            mutate()
            self.save()
            with self.subTest(name):
                self.assertIsNone(quota_failover(self.session, self.error(), self.now))
        self.events = original
        self.save()
        self.assertIsNotNone(quota_failover(self.session, self.error(), self.now))

    def test_reset_model_and_request_must_be_this_turns_own(self):
        self.assertIsNone(quota_failover(self.session, self.error(resetsAt=self.reset + 60), self.now))
        self.assertIsNone(quota_failover(self.session, NativeRateLimit('other-model', self.info), self.now))
        self.assertIsNone(quota_failover(self.session, NativeRateLimit(self.follow['model']), self.now))
        self.assertIsNone(quota_failover(self.session, self.error(), self.reset + 1))
        self.assertIsNone(quota_failover(self.session, self.error(), self.reset - 8 * 24 * 3600))
        self.session.caller_request_sha = '0' * 64
        self.assertIsNone(quota_failover(self.session, self.error(), self.now))

    def test_local_guard_denial_or_missing_offset_is_not_a_provider_refusal(self):
        write_json(self.path / 'dispatch/final.safe.json', {'upstream_attempts': 2, 'denied': 1})
        self.assertIsNone(quota_failover(self.session, self.error(), self.now))
        write_json(self.path / 'dispatch/final.safe.json', {'upstream_attempts': 2, 'denied': 0})
        claim = read_json(self.claim)
        claim.pop('stdout_offset')
        write_json(self.claim, claim)
        self.assertIsNone(quota_failover(self.session, self.error(), self.now))

    def test_resident_cli_totals_must_equal_its_earlier_completed_turns(self):
        grant = read_json(self.path / 'dispatch/grant.json')
        totals = {'inputTokens': 3, 'outputTokens': 2, 'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}
        self.events[1].update(is_api_error_message=True, message={'model': '<synthetic>', 'usage': dict(ZERO)})
        self.events[-1].update(modelUsage={grant['model']: totals}, total_cost_usd=0.02)
        self.save()
        # The CLI already completed one turn: its counters equal that turn alone.
        self.assertIsNotNone(quota_failover(self.session, self.error(), self.now))
        self.events[-1].update(modelUsage={grant['model']: {**totals, 'outputTokens': 5}})
        self.save()
        self.assertIsNone(quota_failover(self.session, self.error(), self.now))


class QuotaFailoverResponse(unittest.TestCase):
    setUp = http_fixtures.NativeHTTPTests.setUp
    tearDown = http_fixtures.NativeHTTPTests.tearDown
    body = http_fixtures.NativeHTTPTests.body
    request = http_fixtures.NativeHTTPTests.request
    audit = http_fixtures.NativeHTTPTests.audit

    def test_proved_refusal_answers_429_with_the_model_and_reset(self):
        original = http_fixtures.FixtureSession.request
        info = {'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 1793815200}

        def rate_limited(session, body):
            iterator = original(session, body)
            next(iterator)
            iterator.close()
            raise NativeRateLimit(body['model'], info, 'usage_limit_reached')
            yield

        self.server.pool.capacity = 10
        for turn, (proved, stream) in enumerate(((1800, False), (1800, True), (None, False)), 1):
            self.identity = str(uuid.uuid4())
            with patch.object(http_fixtures.FixtureSession, 'request', rate_limited), \
                    patch('native_http.quota_failover', return_value=proved):
                status, data = self.request(self.body(stream=stream))
            error = json.loads(data)['error']
            row = self.audit(turn)[-1]
            details = {'upstream_type': 'rate_limit_error', 'model': self.body()['model'],
                       'rate_limit_type': 'five_hour', 'reset_at': 1793815200,
                       'api_error': 'usage_limit_reached'}
            with self.subTest(proved=proved, stream=stream):
                if proved:
                    self.assertEqual((status, error['code']), (429, 'native_rate_limit'))
                    self.assertEqual(error['details'], {**details, 'unbilled': True, 'reset_seconds': 1800})
                    self.assertEqual((row['status'], row['error'], row.get('quota_failover'), row.get('no_replay')),
                                     (429, 'native_rate_limit', True, None))
                else:
                    self.assertEqual((status, error['code']), (400, 'native_request_consumed_no_replay'))
                    self.assertEqual(error['details'], {**details, 'no_replay': True})
                    self.assertIsNone(row.get('quota_failover'))
                self.assertEqual((row['attempts'], row['native_error']), (1, 'native_rate_limit'))
        self.assertFalse(self.server.latched)

    def test_a_gateway_failure_is_never_reported_as_a_quota_refusal(self):
        original = http_fixtures.FixtureSession.request

        def rejected(session, body):
            stream = original(session, body)
            next(stream)
            stream.close()
            receipt, = (session.directory / 'dispatch').glob('*.consumed.json')
            grant = receipt.name.split('.')[0]
            receipt.write_text(json.dumps({'id': grant}))
            receipt.with_name(grant + '.gateway-error.json').write_text(json.dumps({'id': grant, 'status': 504}))
            raise NativeRateLimit(body['model'], {'status': 'rejected', 'resetsAt': 1793815200})
            yield

        with patch.object(http_fixtures.FixtureSession, 'request', rejected), \
                patch('native_http.quota_failover', return_value=600) as proof:
            status, data = self.request()
        self.assertEqual((status, json.loads(data)['error']['code']), (400, 'native_request_consumed_no_replay'))
        proof.assert_not_called()


if __name__ == '__main__':
    unittest.main()
