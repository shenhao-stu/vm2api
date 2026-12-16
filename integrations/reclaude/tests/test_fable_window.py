"""A used-up Fable window stops Fable on that account and nothing else.

Fable has a weekly window of its own. When it is used up the account still
serves every other model, so the seat must stay ready, refuse only Fable, and
refuse it in the one form (429, unbilled, naming the model and its reset) that
lets a pool continue the same conversation on an account with Fable left. The
events below have the shape of a refusal recorded in production on 2026-11-11.
"""
import http.client
import json
import time
import unittest
import uuid
from unittest.mock import patch

import test_native_configuration_channels as channels
import test_native_http as http_fixtures
import test_quota_failover as proof_fixtures
from native_bridge_session import NativeRateLimit
from native_http import quota_failover

FABLE, OTHER_FABLE, SONNET = 'claude-fable-5-2', 'claude-fable-5-1', 'claude-sonnet-5-5'
WINDOW, CREDITS = 'seven_day_overage_included', 'model_requires_usage_credits'


def fable_info(reset, fable=1.01):
    return {'status': 'rejected', 'resetsAt': reset, 'rateLimitType': WINDOW, 'overageStatus': 'rejected',
            'overageDisabledReason': 'org_level_disabled', 'isUsingOverage': False,
            'unifiedWindows': {'five_hour': {'utilization': 0.04, 'resetsAt': reset - 7200},
                               'seven_day': {'utilization': 0.95, 'resetsAt': reset},
                               WINDOW: {'utilization': fable, 'resetsAt': reset}}}


class FableRefusalProof(unittest.TestCase):
    """The provider's own refusal of a dispatched Fable turn is proved unbilled."""

    save = proof_fixtures.QuotaFailoverProof.save

    def setUp(self):
        base = channels.ChannelTests.setUp

        def fable_body(fixture):
            base(fixture)
            fixture.body = {**fixture.body, 'model': FABLE}

        with patch.object(channels.ChannelTests, 'setUp', fable_body):
            proof_fixtures.QuotaFailoverProof.setUp(self)
        self.info = fable_info(self.reset)
        self.events[0]['rate_limit_info'] = self.info
        for event in self.events[1:]:
            event['api_error'] = CREDITS
        self.save()

    def refusal(self):
        return NativeRateLimit(FABLE, self.info, CREDITS)

    def test_a_first_turn_refused_at_the_fable_window_may_move(self):
        self.assertTrue(3598 <= quota_failover(self.session, self.refusal(), self.now) <= 3600)
        details = self.refusal().details
        self.assertEqual((details['quota_scope'], details['quota_family'], details['rate_limit_type']),
                         ('model', 'fable', WINDOW))

    def test_a_turn_deep_in_a_running_conversation_may_move_too(self):
        # A resident CLI repeats the totals of its earlier turns in the refusal's result.
        self.events[1].update(is_api_error_message=True, message={'model': '<synthetic>', 'usage': dict(proof_fixtures.ZERO)})
        self.events[-1].update(total_cost_usd=0.02, modelUsage={FABLE: {
            'inputTokens': 3, 'outputTokens': 2, 'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}})
        self.save()
        self.assertIsNotNone(quota_failover(self.session, self.refusal(), self.now))

    def test_a_weekly_reset_days_away_is_still_offered(self):
        self.reset = int(self.now) + 6 * 86400
        self.info = fable_info(self.reset)
        self.events[0]['rate_limit_info'] = self.info
        self.save()
        self.assertTrue(6 * 86400 - 2 <= quota_failover(self.session, self.refusal(), self.now) <= 6 * 86400)


class FableWindowOverHttp(unittest.TestCase):
    tearDown = http_fixtures.NativeHTTPTests.tearDown
    body = http_fixtures.NativeHTTPTests.body
    request = http_fixtures.NativeHTTPTests.request
    audit = http_fixtures.NativeHTTPTests.audit

    def setUp(self):
        original = http_fixtures.Limits
        with patch.object(http_fixtures, 'Limits',
                          lambda **kw: original(**{**kw, 'models': (SONNET, OTHER_FABLE, FABLE)})):
            http_fixtures.NativeHTTPTests.setUp(self)
        self.server.pool.capacity = 10
        self.reset = int(time.time()) + 30 * 3600

    def ask(self, model, **changes):
        self.identity = str(uuid.uuid4())
        status, data = self.request(self.body(model=model, **changes))
        return status, data

    def healthz(self):
        c = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        c.request('GET', '/healthz')
        r = c.getresponse()
        value = r.status, json.loads(r.read())
        c.close()
        return value

    def refuse_one_fable_turn(self):
        """One dispatched Fable turn meets the provider's refusal, as the session reports it."""
        original, info, usage = http_fixtures.FixtureSession.request, fable_info(self.reset), self.server.usage

        def refused(session, body):
            iterator = original(session, body)
            next(iterator)
            iterator.close()
            usage.observe_turn(body['model'], info)
            raise NativeRateLimit(body['model'], info, CREDITS)
            yield

        with patch.object(http_fixtures.FixtureSession, 'request', refused), \
                patch('native_http.quota_failover', return_value=30 * 3600):
            return self.ask(FABLE, stream=True)

    def test_the_refused_turn_moves_and_the_account_keeps_serving_other_models(self):
        status, data = self.refuse_one_fable_turn()
        error = json.loads(data)['error']
        self.assertEqual((status, error['code']), (429, 'native_rate_limit'))
        self.assertEqual({k: error['details'][k] for k in ('model', 'unbilled', 'quota_family', 'reset_at')},
                         {'model': FABLE, 'unbilled': True, 'quota_family': 'fable', 'reset_at': self.reset})

        # Other models: served, by the same seat, straight away and for both answer forms.
        self.assertEqual(self.ask(SONNET)[0], 200)
        self.assertEqual(self.ask(SONNET, stream=True)[0], 200)

        # Nothing about the seat itself changed.
        code, health = self.healthz()
        self.assertEqual((code, health['ok'], health['failed']), (200, True, []))
        self.assertFalse(health['provider_refusal']['holding'])
        self.assertFalse(self.server.latched)

    def test_later_fable_turns_of_either_version_move_without_a_dispatch(self):
        self.refuse_one_fable_turn()
        for turn, model in enumerate((FABLE, OTHER_FABLE, FABLE), 2):
            status, data = self.ask(model, stream=True)
            error = json.loads(data)['error']
            row = self.audit(turn)[-1]
            with self.subTest(turn=turn, model=model):
                self.assertEqual((status, error['code'], error['details']['model'], error['details']['unbilled']),
                                 (429, 'native_rate_limit', model, True))
                self.assertTrue(30 * 3600 - 5 <= error['details']['reset_seconds'] <= 30 * 3600)
                self.assertEqual((row['attempts'], row['quota_admission']), (0, 'seven_day_fable'))

    def test_one_percent_left_is_still_served(self):
        self.server.usage.observe_turn(FABLE, {**fable_info(self.reset, fable=0.99), 'status': 'allowed'})
        self.assertEqual(self.ask(FABLE)[0], 200)


if __name__ == '__main__':
    unittest.main()
