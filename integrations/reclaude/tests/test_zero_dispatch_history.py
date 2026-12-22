import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from native_bridge_session import ContractError
from test_native_tool_handoff import ToolHandoffTests
import test_native_reply_cache as fixtures


class HistoryAuditTests(unittest.TestCase):
    setUp = ToolHandoffTests.setUp
    tearDown = ToolHandoffTests.tearDown
    new_pool = ToolHandoffTests.new_pool
    completed = ToolHandoffTests.completed

    def test_unverified_pending_tool_boundary_stays_blocked(self):
        _, request = ToolHandoffTests.pending(self)
        request['messages'][-2]['content'][0]['name'] = 'different_tool'
        with self.assertRaisesRegex(ContractError, '^history_prefix_mismatch$') as caught:
            with self.pool.lease('tenant-a', request):
                self.fail('admitted a mismatched tool')
        self.assertEqual(caught.exception.admission_reason, 'pending_tool_boundary_unverified')


class HistoryFeedbackTests(unittest.TestCase):
    setUp = fixtures.ReplyCacheHTTP.setUp
    tearDown = fixtures.ReplyCacheHTTP.tearDown
    body = fixtures.ReplyCacheHTTP.body
    request = fixtures.ReplyCacheHTTP.request
    audit = fixtures.ReplyCacheHTTP.audit

    def test_caller_can_continue_from_latest_response(self):
        @contextmanager
        def reject(*args, **options):
            raise ContractError('history_prefix_mismatch')
            yield

        with patch.object(self.server.pool, 'lease', reject):
            status, raw = self.request(self.body())
        error = json.loads(raw)['error']
        self.assertEqual((status, error['code']), (400, 'history_prefix_mismatch'))
        self.assertIn('最新回复', error['message'])
        self.assertEqual(self.audit(1)[0]['attempts'], 0)
