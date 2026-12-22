from contextlib import contextmanager
from dataclasses import replace
import json
import os
import time
import unittest
from unittest.mock import patch

import native_bridge_session as native
import native_channel_policy as policy
from native_session_pool import session_identity, session_key
from native_session_pool import check_admission
from native_tool_handoff import ToolHandoff
from native_reply_cache import ZERO_USAGE
import test_native_reply_cache as fixtures
from test_native_paid_sibling import user, assistant, tool, result


class AdmissionTrace(unittest.TestCase):
    setUp = fixtures.ReplyCacheHTTP.setUp
    tearDown = fixtures.ReplyCacheHTTP.tearDown
    request = fixtures.ReplyCacheHTTP.request
    body = fixtures.ReplyCacheHTTP.body
    audit = fixtures.ReplyCacheHTTP.audit

    def test_distinct_evidence_for_the_same_public_rejection(self):
        body = self.body()
        scope = session_key('test-tenant', body)
        snapshot = policy.Snapshot(scope, (), frozenset(), True, 0)
        exact = native.signature(native.history_shape(body['messages']))
        claimed = replace(snapshot, consumed=frozenset([exact]))
        padded = {**body, 'messages': [user([{'type':'text','text':'fixture'},
                                             {'type':'text','text':' '}])]}
        tool_body = {**body, 'messages': [user('fixture'), assistant([tool('tool_1')]),
                                          user([result('tool_1')])]}
        issued = replace(snapshot, issued_tool_ids=frozenset(['tool_1']))
        transfer = ToolHandoff('1'*64, '2'*64, '3'*64, '4'*64, ('tool_1',))
        channel = policy.Channel(transfer.key(native.signature),
                                 policy.request_identity(scope, tool_body, native),
                                 'prepared', 0, native.signature([]), tool_handoff=transfer)
        prepared = replace(issued, resident_total=1, channels=(channel,))
        for data, state, expected in [(body, claimed, 'exact_history_claim'),
                                      (padded, claimed, 'empty_text_normalized_claim'),
                                      (tool_body, issued, 'tool_result_without_pending_owner'),
                                      (tool_body, prepared, 'tool_handoff_mismatch')]:
            with self.subTest(expected=expected):
                choice = policy.select_channel('test-tenant', data, state, native=native,
                                               session_identity=session_identity, allow_history_import=True)
                with self.assertRaisesRegex(native.ContractError, '^request_already_consumed$') as raised:
                    check_admission(choice)
                self.assertEqual(raised.exception.admission_reason, expected)

    def test_audit_only_zero_dispatch(self):
        decision = policy.Decision('reject', 'request_already_consumed', 'a'*64, 'b'*64,
                                   admission_reason='tool_result_without_pending_owner')

        @contextmanager
        def blocked(*_, **options):
            check_admission(decision)
            yield

        with patch.object(self.server.pool, 'lease', blocked):
            status, body = self.request(self.body())
        self.assertEqual(status, 400)
        message = json.loads(body)['error']['message']
        self.assertTrue(message.startswith('request_already_consumed'))
        self.assertIn('重复执行保护', message)
        self.assertNotIn('计入一次调用', message)
        self.assertNotIn(decision.admission_reason.encode(), body)
        audit, = self.audit(1)
        self.assertEqual((audit['admission_reason'], audit['attempts'], audit['complete']),
                         (decision.admission_reason, 0, False))

