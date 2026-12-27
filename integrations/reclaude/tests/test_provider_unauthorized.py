"""A turn the provider refuses for the account's login is not the conversation's failure.

Seat 34064, 2026-12-21. 15:19:35 the last answer. 15:23:33 the one request of
the next turn was answered `401 authentication_error: OAuth access token has
been revoked.` The CLI asked once more, this relay's one-dispatch gate answered
that second request, and the caller was told the request had been consumed and
must not be resent (400). The same happened to the caller's next attempt at
15:24:06. The platform's account event came at 15:24:06 as well, its sync at
15:25:02, and scheduling stopped at 15:25:36. Five other seats met the same
401 as the first sign that their account was gone (12-17 and 12-18).

Nothing ran and nothing was counted for such a request. The caller now gets
the 503 of a seat that is not ready, so a pool continues the very same request
on another account; the seat takes nothing new at once instead of two minutes
later; and the request may be dispatched here again once the account is in
order. The conversation is not closed: that is for a 403 about the
conversation itself.
"""
import copy
import http.client
import json
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import test_native_configuration_channels as fixtures
import test_provider_refusal_closes_session as refusals
from adapter import GUIDANCE
from native_bridge_session import (UNAUTHORIZED, ContractError, NativeRateLimit, ProviderUnauthorized,
                                   history_shape, signature)
from native_channel_store import UNBILLED_REDISPATCHES, read_json, write_json
from native_http import failure_status, provider_refusal
from native_refusal_hold import FAILED_CHECK
from native_terminal_error import (failed_request, unauthorized_refusal, unauthorized_terminal,
                                   unbilled_gateway_failure)
from test_no_visible_output import StoppedProxy

ZERO = {'input_tokens': 0, 'output_tokens': 0, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}
DENIAL = 'API Error: Server is temporarily limiting requests (not your usage limit) · native_dispatch_already_consumed'
REJECTED = {'status': 'rejected', 'isUsingOverage': False}


def unauthorized_turn(native_id, status=401, **result):
    """The CLI's output for the turn, as recorded on 34064 (identifiers and unrelated fields removed)."""
    return [
        {'type': 'system', 'subtype': 'status', 'status': 'requesting', 'session_id': native_id},
        {'type': 'system', 'subtype': 'api_retry', 'attempt': 0, 'max_retries': 0, 'retry_delay_ms': 306,
         'error_status': status, 'error': 'authentication_failed', 'session_id': native_id},
        {'type': 'rate_limit_event', 'rate_limit_info': dict(REJECTED), 'session_id': native_id},
        {'type': 'assistant', 'session_id': native_id, 'error': 'rate_limit', 'is_api_error_message': True,
         'api_error_status': 429, 'message': {
             'model': '<synthetic>', 'role': 'assistant', 'type': 'message', 'stop_reason': 'stop_sequence',
             'usage': dict(ZERO), 'content': [{'type': 'text', 'text': DENIAL}]}},
        {'type': 'result', 'session_id': native_id, 'subtype': 'success', 'is_error': True,
         'terminal_reason': 'api_error', 'api_error_status': 429, 'num_turns': 1, 'duration_api_ms': 0,
         'total_cost_usd': 0, 'modelUsage': {}, 'usage': dict(ZERO), 'result': DENIAL, **result}]


class Recognition(unittest.TestCase):
    def test_the_recorded_turn_is_recognised(self):
        self.assertTrue(unauthorized_terminal(unauthorized_turn('n'), 'n'))
        started = [{'type': 'control_response', 'response': {}},
                   {'type': 'system', 'subtype': 'init', 'session_id': 'n'}]
        self.assertTrue(unauthorized_terminal(started + unauthorized_turn('n'), 'n'))

    def test_only_a_401_before_the_gates_denial_with_nothing_counted_is(self):
        def changed(index, **fields):
            events = unauthorized_turn('n')
            events[index] = {**events[index], **fields}
            return events

        turn = unauthorized_turn('n')
        cases = {
            'another status': unauthorized_turn('n', 529),
            'a rate limit of the provider': unauthorized_turn('n', 429),
            'no status': changed(1, error_status=None),
            'two retries': turn[:2] + [turn[1]] + turn[2:],
            'no retry at all': turn[:1] + turn[2:],
            'the retry after the denial': turn[:1] + turn[2:4] + [turn[1]] + turn[4:],
            'a window of the provider': changed(2, rate_limit_info={**REJECTED, 'resetsAt': 1797849600}),
            'a named window': changed(2, rate_limit_info={**REJECTED, 'rateLimitType': 'five_hour'}),
            'an allowed window': changed(2, rate_limit_info={'status': 'allowed'}),
            'no window event': turn[:2] + turn[3:],
            'a provider code on the denial': changed(3, api_error='usage_limit_reached'),
            'a provider code on the result': changed(4, api_error='usage_limit_reached'),
            'not the gate': changed(3, message={**turn[3]['message'], 'content': [{'type': 'text', 'text': 'API Error'}]}),
            'tokens counted': changed(3, message={**turn[3]['message'], 'usage': {**ZERO, 'input_tokens': 9}}),
            'a real model': changed(3, message={**turn[3]['message'], 'model': 'claude-opus-5-5'}),
            'no result': turn[:4],
            'a result that is not an error': changed(4, is_error=False),
            'an answer had begun': turn[:2] + [{'type': 'stream_event', 'session_id': 'n',
                                                'event': {'type': 'message_start'}}] + turn[2:],
            'something else the CLI did': turn[:1] + [{'type': 'system', 'subtype': 'compact_boundary',
                                                       'session_id': 'n'}] + turn[1:],
            'another session': unauthorized_turn('other'),
        }
        for name, events in cases.items():
            self.assertFalse(unauthorized_terminal(events, 'n'), name)

    def test_the_caller_is_answered_as_by_a_seat_that_is_not_ready(self):
        error = ProviderUnauthorized()
        self.assertEqual(str(error), UNAUTHORIZED)
        self.assertEqual(error.details, {'upstream_type': 'authentication_error', 'upstream_status': 401,
                                         'unbilled': True})
        self.assertEqual(failure_status(error, UNAUTHORIZED), 503)
        self.assertIsNone(provider_refusal(error))  # the conversation is not what was refused
        message = UNAUTHORIZED + '：' + GUIDANCE[UNAUTHORIZED]
        self.assertLessEqual(len(message), 240)


class Evidence(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def refuse(self, events=None, final=None, first=None, gateway=None, prior=False):
        """Dispatch self.body once and leave what the closed channel of such a turn holds."""
        with self.pool.lease('tenant-a', self.body) as active:
            if prior:  # an earlier, completed turn of the same CLI
                history = self.completed(active, self.body)
                self.body = {**self.body, 'messages': history + [{'role': 'user', 'content': 'next'}]}
                active.history = history
            active.caller_request_sha = signature(history_shape(self.body['messages']))
            active.dispatch_process = SimpleNamespace(poll=lambda: None)
            (active.directory / 'dispatch').mkdir(exist_ok=True)
            active.authorize_dispatch()
            grant = read_json(active.directory / 'dispatch/grant.json')
            dispatch = active.directory / 'dispatch'
            write_json(dispatch / (grant['id'] + '.consumed.json'), grant)
            if first is not None:
                write_json(dispatch / (grant['id'] + '.first-error.json'), {'id': grant['id'], **first})
            if gateway is not None:
                write_json(dispatch / (grant['id'] + '.gateway-error.json'), {'id': grant['id'], 'status': gateway})
            write_json(dispatch / 'final.safe.json',
                       final or {'upstream_attempts': 2 if prior else 1, 'denied': 1})
            active.dispatch_process = None
            active.failed = True
            active.checkpoint('failed')
            if events is None:
                events = unauthorized_turn(active.native_id, **({'num_turns': 2, 'total_cost_usd': 0.01, 'modelUsage': {
                    grant['model']: {'inputTokens': 3, 'outputTokens': 2, 'cacheReadInputTokens': 0,
                                     'cacheCreationInputTokens': 0}}} if prior else {}))
            with (active.directory / 'stdout.private.jsonl').open('a') as log:
                log.write(''.join(json.dumps(e) + '\n' for e in (events(active.native_id) if callable(events) else events)))
        return active

    def proof(self, active):
        claims = {p.stem: read_json(p) for p in (active.directory / 'caller-grants').glob('*.json')}
        state = read_json(active.directory / 'continuation.json')
        return (unauthorized_refusal(active.directory, state, claims),
                failed_request(active.directory, state, claims),
                unbilled_gateway_failure(active.directory, state, claims))

    def request(self):
        return signature(history_shape(self.body['messages']))

    def test_revocation_needs_current_grant_proxy_and_structured_provider_error(self):
        from native_bridge_session import grant_token_revoked
        active = self.refuse(first={'status': 401, 'phase': 'http'})
        self.assertTrue(active.unauthorized_upstream())
        active.policy_log = active.directory / 'test.debug'
        dispatch = active.directory / 'dispatch'
        receipt = dispatch / (active.last_grant_id + '.consumed.json')
        data = read_json(receipt)
        receipt.write_text(json.dumps(dict(data, at_ms=1704067200000)))
        error = {'type': 'error', 'error': {'type': 'authentication_error',
                                            'message': 'OAuth access token has been revoked.'}}
        prefix = '2024-01-01T00:00:00.100Z [ERROR] API error (attempt 1/1): 401 401 '
        line = prefix + json.dumps(error)
        active.policy_log.write_text(line)
        self.assertTrue(grant_token_revoked(active))
        active.grant_debug_start = len(line)
        self.assertFalse(grant_token_revoked(active))
        active.grant_debug_start = 0
        for wrong in ('text ' + line, line.replace('2024-', '2023-'),
                      line.replace('revoked', 'expired'), line.replace('authentication_error', 'api_error')):
            active.policy_log.write_text(wrong)
            self.assertFalse(grant_token_revoked(active))
        active.policy_log.write_text(line)
        original = active.grant_issuer
        active.grant_issuer = ('different', 'identity')
        self.assertFalse(grant_token_revoked(active))
        active.grant_issuer = original
        (dispatch / (active.last_grant_id + '.first-error.json')).unlink()
        self.assertFalse(grant_token_revoked(active))

    def test_the_closed_channel_proves_the_refusal_and_is_a_known_end(self):
        active = self.refuse()
        self.assertEqual(self.proof(active), (self.request(), self.request(), None))
        self.assertTrue(active.unauthorized_upstream())

    def test_the_dispatch_proxys_own_record_must_agree_where_there_is_one(self):
        for first, proven in (({'status': 401, 'phase': 'http'}, True), ({'status': 400, 'phase': 'http'}, False),
                              ({'status': 529, 'phase': 'http'}, False), ({'status': 0, 'phase': 'transport'}, False),
                              ({'status': 401, 'phase': 'transport'}, False), ({'status': '401', 'phase': 'http'}, False)):
            with self.subTest(first=first):
                # Another conversation each time: one left without a proof stays in the way of its own.
                self.body = {**self.body, 'metadata': {'user_id': str(uuid.uuid4())}}
                active = self.refuse(first=first)
                self.assertEqual(self.proof(active)[0], self.request() if proven else None)
                self.assertEqual(active.unauthorized_upstream(), proven)

    def test_anything_less_keeps_the_request_consumed(self):
        cases = {
            'the gate denied nothing': dict(final={'upstream_attempts': 1, 'denied': 0}),
            'a gateway failure': dict(gateway=502),
            'the provider answered 529': dict(events=lambda native_id: unauthorized_turn(native_id, 529)),
            'cost was counted': dict(events=lambda native_id: unauthorized_turn(native_id, total_cost_usd=0.02)),
            'usage was counted': dict(events=lambda native_id: unauthorized_turn(
                native_id, modelUsage={'opus': {'inputTokens': 9, 'outputTokens': 1,
                                                'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}})),
        }
        for name, how in cases.items():
            with self.subTest(name):
                self.body = {**self.body, 'messages': [{'role': 'user', 'content': name}]}
                active = self.refuse(**how)
                self.assertIsNone(self.proof(active)[0])
                self.assertFalse(active.unauthorized_upstream())
                self.pool.close()
                self.pool = self.new_pool()
                with self.assertRaisesRegex(ContractError, 'consumed'):
                    with self.pool.lease('tenant-a', self.body):
                        self.fail('no proof that nothing ran')

    def test_a_later_turn_of_a_resident_cli_is_proved_against_its_earlier_ones(self):
        active = self.refuse(prior=True)
        self.assertEqual(self.proof(active)[0], self.request())

    def test_the_refused_request_is_dispatched_again_in_a_new_channel(self):
        first = self.refuse()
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
                self.fail('an account that stays refused is not asked without end')
        other = {**self.body, 'messages': [{'role': 'user', 'content': 'a different turn'}]}
        with self.pool.lease('tenant-a', other) as fresh:
            self.assertNotIn(fresh.directory, channels)


class TurnLoop(unittest.TestCase):
    """What the turn's caller is raised when the gate denied the CLI's retry."""

    def setUp(self):
        fixtures.ChannelTests.setUp(self)
        self.stats = {'upstream_attempts': 1, 'denied': 1, 'requests': 9}
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(fixture.stats).encode())

            def log_message(self, *args):
                pass

        self.proxy = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.thread.join()
        fixtures.ChannelTests.tearDown(self)

    new_pool = fixtures.ChannelTests.new_pool

    def turn(self, status):
        with self.pool.lease('tenant-a', self.body) as session:
            session.prepare = lambda: None
            session.dispatch_process = StoppedProxy()
            session.dispatch_address = 'http://%s:%s' % self.proxy.server_address
            (session.directory / 'dispatch').mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                grant = read_json(session.directory / 'dispatch/grant.json')
                write_json(session.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant)
                with (session.directory / 'stdout.private.jsonl').open('a') as log:
                    log.write(''.join(json.dumps(e) + '\n' for e in unauthorized_turn(session.native_id, status)))
                # What the reader makes of that output: a rate limit without any window of the provider.
                session.events.put(NativeRateLimit(session.model, dict(REJECTED)))

            session.dispatch_user_input = dispatch
            try:
                list(session.request(self.body))
            except ContractError as error:
                return session, error
        self.fail('the turn did not fail')

    def test_a_401_reaches_the_caller_as_the_accounts_refusal(self):
        session, error = self.turn(401)
        self.assertIsInstance(error, ProviderUnauthorized)
        self.assertTrue(session.failed)
        self.assertEqual(read_json(session.directory / 'continuation.json')['status'], 'failed')

    def test_any_other_denied_retry_is_reported_as_before(self):
        for status in (529, 500, 429):
            self.body = {**self.body, 'messages': [{'role': 'user', 'content': 'turn %d' % status}]}
            _, error = self.turn(status)
            self.assertEqual((type(error), str(error)), (ContractError, 'native_dispatch_retry_denied_no_replay'))


class OverHttp(unittest.TestCase):
    setUp, tearDown = refusals.OverHttp.setUp, refusals.OverHttp.tearDown
    start, stop = refusals.OverHttp.start, refusals.OverHttp.stop
    body, post, audit = refusals.OverHttp.body, refusals.OverHttp.post, refusals.OverHttp.audit

    def refused(self, session=None):
        self.refuse = ProviderUnauthorized()
        try:
            return self.post(self.body(session))
        finally:
            self.refuse = None

    def test_proven_login_revocation_keeps_the_device_eligible_for_verified_swap(self):
        from unittest.mock import patch
        from native_health import NativeHealth
        from native_bridge_session import _account_ids
        config = self.root / ".rec/claude/accounts/123/config"
        config.mkdir(parents=True)
        profile = config / ".claude.json"
        profile.write_text(json.dumps({"oauthAccount": {"organizationUuid": "A", "accountUuid": "X"}}))
        native = NativeHealth(self.root, 123, account_state=self.root)
        with patch("native_http.grant_token_revoked", return_value=True), \
                patch.object(refusals.RefusingSession, "grant_issuer", _account_ids(config), create=True), \
                patch.object(self.health, "retire_issuer", native.retire_issuer, create=True):
            status, doc = self.refused(str(uuid.uuid4()))
        self.assertEqual(status, 503)
        self.assertNotIn("retry", doc["error"]["details"])
        self.assertTrue(native.retired_account())
        self.assertFalse(self.server.latched)
        self.assertFalse((self.root / "auth-latch.json").exists())
        profile.write_text(json.dumps({"oauthAccount": {"organizationUuid": "B", "accountUuid": "Y"}}))
        self.assertFalse(native.retired_account())

    def test_confirmed_revocation_survives_hold_and_restart_without_closing_conversation(self):
        from unittest.mock import patch
        with patch('native_http.grant_token_revoked', return_value=True):
            status, doc = self.refused(str(uuid.uuid4()))
        self.assertEqual(status, 503)
        self.assertNotIn('retry', doc['error']['details'])
        self.assertTrue((self.root / 'auth-latch.json').exists())
        self.assertTrue(self.server.latched)
        self.assertTrue(self.audit()[-1]['oauth_token_revoked'])
        self.assertFalse(self.audit()[-1]['retry_same_request'])
        self.assertIsNone(self.server.closed.get(self.audit()[-1]['session_pool_key']))
        self.server.refusals.until = None
        self.assertEqual(self.post(self.body())[0], 503)
        self.stop()
        self.start()
        self.assertTrue(self.server.latched)
        before = len(self.created)
        self.assertEqual(self.post(self.body())[0], 503)
        self.assertEqual(len(self.created), before)

    def test_the_caller_gets_a_503_that_a_pool_continues_elsewhere_and_the_seat_holds(self):
        session = str(uuid.uuid4())
        status, document = self.refused(session)
        self.assertEqual(status, 503)
        self.assertEqual(document['error']['code'], UNAUTHORIZED)
        self.assertEqual(document['error']['message'], UNAUTHORIZED + '：' + GUIDANCE[UNAUTHORIZED])
        self.assertEqual(document['error']['details'], {
            'upstream_type': 'authentication_error', 'upstream_status': 401, 'unbilled': True,
            'retry': 'same_request'})
        row = self.audit()[-1]
        self.assertEqual((row['status'], row['error'], row['native_error'], row['attempts']),
                         (503, UNAUTHORIZED, UNAUTHORIZED, 1))
        self.assertTrue(row['retry_same_request'])
        self.assertEqual(row['refusal_hold_seconds'], 180)
        self.assertNotIn('no_replay', row)
        self.assertNotIn('session_closed', row)
        # Nothing new is started here meanwhile, for this conversation or any other.
        launched = len(self.created)
        for body in (self.body(session), self.body()):
            status, document = self.post(body)
            self.assertEqual((status, document['error']['code']), (503, 'native_not_ready'))
        self.assertEqual(len(self.created), launched)
        self.assertEqual(self.audit()[-1]['readiness_failures'], [FAILED_CHECK])
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        health = json.loads(response.read())
        self.assertEqual((response.status, health['failed']), (503, [FAILED_CHECK]))

    def test_the_conversation_is_not_closed_and_the_seat_takes_turns_again_after_the_hold(self):
        session = str(uuid.uuid4())
        self.assertEqual(self.refused(session)[0], 503)
        # Not the provider's refusal of a conversation: nothing is remembered against this one.
        # (Evidence above is where its request is admitted again, in a new channel.)
        self.assertIsNone(self.server.closed.get(self.audit()[-1]['session_pool_key']))
        self.assertFalse((self.root / 'closed-sessions.json').exists())
        self.server.refusals.until = None  # the hold is test_refusal_hold's subject
        self.assertEqual(self.post(self.body())[0], 200)
        self.assertEqual(self.post(self.body())[0], 200)

    def test_an_answer_that_had_begun_is_not_turned_into_a_503(self):
        # A committed stream cannot be taken back; the error is reported inside it as before.
        self.assertIsNone(provider_refusal(ProviderUnauthorized()))
        self.assertEqual(failure_status(ProviderUnauthorized(), 'native_request_deadline', expired=True), 504)


if __name__ == '__main__':
    unittest.main()
