import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from native_bridge_session import ContractError
import test_native_reply_cache as fixtures

class ConsumeFeedback(unittest.TestCase):
    setUp = fixtures.ReplyCacheHTTP.setUp
    tearDown = fixtures.ReplyCacheHTTP.tearDown
    request = fixtures.ReplyCacheHTTP.request
    body = fixtures.ReplyCacheHTTP.body
    audit = fixtures.ReplyCacheHTTP.audit

    def test_no_billing_claim_on_zero_attempt_rejection(self):
        @contextmanager
        def ongoing(*_, **options):
            raise ContractError('request_already_consumed')
            yield
        with patch.object(self.server.pool, 'lease', ongoing):
            status, body = self.request(self.body())
        self.assertEqual(status, 400)
        err = json.loads(body)['error']
        self.assertEqual(err['code'], 'request_already_consumed')
        self.assertNotIn('计入一次调用', err['message'])
        row, = self.audit(1)
        self.assertEqual(row['attempts'], 0)
