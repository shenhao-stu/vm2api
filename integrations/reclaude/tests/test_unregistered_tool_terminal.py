"""Regression tests for aborted unregistered-tool / synthetic-retry turns."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import test_native_configuration_channels as fixtures
import test_native_reply_cache as http_fixtures
from test_native_paid_sibling import user, tool, result
from native_bridge_session import ContractError, NativeRateLimit, history_shape, signature
from native_channel_store import read_json, write_json
from native_terminal_error import failed_request


class UnregisteredToolTerminalTests(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def test_aborted_unregistered_tool_turn_retires_channel_and_allows_continue_without_replay(self):
        with self.pool.lease('tenant-a', self.body) as active:
            history = self.completed(active, self.body, [tool('call_read')], ['call_read'])
        tool_turn = dict(self.body, messages=history + [user([result('call_read')])])
        with self.pool.lease('tenant-a', tool_turn) as active:
            active.caller_request_sha = signature(history_shape(tool_turn['messages']))
            active.dispatch_process = Mock(poll=lambda: None, stdout=None)
            active.authorize_dispatch()
            grant = read_json(active.directory / 'dispatch/grant.json')
            write_json(active.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant, exclusive=True)
            write_json(active.directory / 'dispatch/final.safe.json', {'upstream_attempts': 2, 'denied': 0})
            log = active.directory / 'stdout.private.jsonl'
            offset = read_json(next((active.directory / 'caller-grants').glob('*.json')))['stdout_offset']
            self.assertGreaterEqual(log.stat().st_size if log.exists() else 0, offset)
            with log.open('a') as stream:
                for ev in (
                    {'type': 'system', 'subtype': 'status', 'session_id': active.native_id},
                    {'type': 'stream_event', 'session_id': active.native_id,
                     'event': {'type': 'message_start', 'message': {
                         'id': 'msg_bad_tool', 'type': 'message', 'role': 'assistant',
                         'model': self.body['model'], 'content': [], 'stop_reason': None,
                         'usage': {'input_tokens': 10, 'output_tokens': 1,
                                   'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}}}},
                    {'type': 'stream_event', 'session_id': active.native_id,
                     'event': {'type': 'content_block_start', 'index': 0,
                               'content_block': {'type': 'tool_use', 'id': 'toolu_bad',
                                                 'name': 'mcp__caller:Read', 'input': {}}}},
                ):
                    stream.write(json.dumps(ev) + '\n')
            # Simulate Session._close() after killing both CLI and dispatch_proxy
            active.process = Mock(poll=lambda: -9, stdin=None)
            active.dispatch_process = Mock(poll=lambda: 0, stdout=None)
            active.dispatch_address = None
            active.reader = None
            active.abort_terminal_reason = 'native_requested_an_unregistered_tool'
            active.failed = True
            active.close()
            witness = active.directory / 'dispatch' / (grant['id'] + '.aborted-terminal.json')
            self.assertTrue(witness.is_file())

        self.pool.close()
        # The abort witness is examined on its own, without the general stop witness.
        (active.directory / 'local-closure.json').unlink()
        self.pool = self.new_pool()

        # 1. Exact retry of the consumed tool_result turn MUST still be blocked (zero replay).
        with self.assertRaisesRegex(ContractError, 'consumed'):
            with self.pool.lease('tenant-a', tool_turn):
                self.fail('consumed unregistered-tool turn must never replay')

        # 2. Tampering with or removing the aborted-terminal witness MUST fail closed.
        stamp = read_json(witness)
        full_log = log.read_text()
        for variant in ('missing_witness', 'wrong_grant', 'wrong_session', 'unknown_reason', 'no_message_start'):
            if variant == 'missing_witness':
                witness.unlink()
            else:
                bad = dict(stamp)
                if variant == 'wrong_grant':
                    bad['id'] = '00000000-0000-0000-0000-000000000000'
                elif variant == 'wrong_session':
                    bad['session_id'] = 'other-native-id'
                elif variant == 'unknown_reason':
                    bad['reason'] = 'arbitrary_crash'
                write_json(witness, bad)
            if variant == 'no_message_start':
                write_json(witness, stamp)
                log.write_text(json.dumps({'type': 'system', 'subtype': 'status',
                                           'session_id': active.native_id}) + '\n')
            continued_probe = copy.deepcopy(tool_turn)
            continued_probe['messages'][-1]['content'].append({'type': 'text', 'text': 'Continue'})
            with self.subTest(variant=variant), self.assertRaisesRegex(ContractError, 'evidence_unknown'):
                with self.pool.lease('tenant-a', continued_probe):
                    self.fail('unverified abort witness must not retire channel')
            log.write_text(full_log)
            write_json(witness, stamp)

        # 3. Appending user text ("Continue") succeeds immediately in a fresh channel (0s lockout).
        continued = copy.deepcopy(tool_turn)
        continued['messages'][-1]['content'].append({'type': 'text', 'text': 'Continue'})
        with self.pool.lease('tenant-a', continued) as child:
            self.assertNotEqual(child.directory, active.directory)
            self.completed(child, continued)

    def test_text_only_tool_use_stop_then_denied_synthetic_retry_retires_channel(self):
        with self.pool.lease('tenant-a', self.body) as active:
            (active.directory / 'dispatch').mkdir(mode=0o700, exist_ok=True)
            active.caller_request_sha = signature(history_shape(self.body['messages']))
            active.dispatch_process = Mock(poll=lambda: None)
            active.authorize_dispatch()
            grant = read_json(active.directory / 'dispatch/grant.json')
            write_json(active.directory / 'dispatch' / (grant['id'] + '.consumed.json'), grant, exclusive=True)
            write_json(active.directory / 'dispatch/final.safe.json', {'upstream_attempts': 1, 'denied': 1})
            active.dispatch_process = None
            active.failed = True
            active.checkpoint('failed')
            nid = active.native_id
            batch = [
                {'type': 'system', 'subtype': 'init', 'session_id': nid},
                {'type': 'system', 'subtype': 'status', 'session_id': nid},
                {'type': 'stream_event', 'session_id': nid, 'event': {
                    'type': 'message_start', 'message': {
                        'id': 'msg_fe7f', 'type': 'message', 'role': 'assistant',
                        'model': self.body['model'], 'content': [], 'stop_reason': None,
                        'usage': {'input_tokens': 2, 'cache_creation_input_tokens': 2446,
                                  'cache_read_input_tokens': 1077, 'output_tokens': 3}}}},
                {'type': 'stream_event', 'session_id': nid, 'event': {
                    'type': 'content_block_start', 'index': 0,
                    'content_block': {'type': 'text', 'text': ''}}},
                {'type': 'stream_event', 'session_id': nid, 'event': {
                    'type': 'content_block_delta', 'index': 0,
                    'delta': {'type': 'text_delta', 'text': 'partial'}}},
                {'type': 'assistant', 'session_id': nid, 'message': {
                    'id': 'msg_fe7f', 'model': self.body['model'], 'role': 'assistant',
                    'stop_reason': None, 'content': [{'type': 'text', 'text': 'partial'}]}},
                {'type': 'stream_event', 'session_id': nid, 'event': {
                    'type': 'content_block_stop', 'index': 0}},
                {'type': 'stream_event', 'session_id': nid, 'event': {
                    'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'},
                    'usage': {'input_tokens': 2, 'cache_creation_input_tokens': 2446,
                              'cache_read_input_tokens': 1077, 'output_tokens': 74}}},
                {'type': 'stream_event', 'session_id': nid, 'event': {'type': 'message_stop'}},
                {'type': 'rate_limit_event', 'session_id': nid,
                 'rate_limit_info': {'status': 'allowed_warning', 'resetsAt': 1796653800,
                                     'rateLimitType': 'five_hour'}},
                {'type': 'user', 'session_id': nid, 'isSynthetic': True,
                 'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'continue'}]}},
                {'type': 'system', 'subtype': 'status', 'session_id': nid},
                {'type': 'rate_limit_event', 'session_id': nid,
                 'rate_limit_info': {'status': 'rejected', 'isUsingOverage': False}},
                {'type': 'assistant', 'session_id': nid, 'error': 'rate_limit',
                 'api_error_status': 429, 'is_api_error_message': True,
                 'message': {'model': '<synthetic>', 'stop_reason': 'stop_sequence',
                             'content': [{'type': 'text', 'text': 'API Error: 429 native_dispatch_already_consumed'}]}},
                {'type': 'result', 'subtype': 'success', 'session_id': nid,
                 'is_error': True, 'terminal_reason': 'api_error', 'api_error_status': 429, 'num_turns': 2},
            ]
            log = active.directory / 'stdout.private.jsonl'
            log.write_text(''.join(json.dumps(e) + '\n' for e in batch))

        self.pool.close()
        self.pool = self.new_pool()

        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant-a', self.body):
                self.fail('consumed turn leased twice')

        fresh = {**self.body, 'messages': [user('follow-up turn in same session')]}
        with self.pool.lease('tenant-a', fresh) as child:
            self.assertNotEqual(child.directory, active.directory)

        state = read_json(active.directory / 'continuation.json')
        claims = {p.stem: read_json(p) for p in (active.directory / 'caller-grants').glob('*.json')}
        for reason, mutate in (
            ('real_quota', lambda b: b[-3]['rate_limit_info'].update(resetsAt=1799999999)),
            ('external_user', lambda b: b[-5].update(isSynthetic=False)),
            ('tool_block', lambda b: b[3]['event']['content_block'].update(type='tool_use')),
            ('wrong_model', lambda b: b[2]['event']['message'].update(model='other-model')),
        ):
            changed = copy.deepcopy(batch)
            mutate(changed)
            log.write_text(''.join(json.dumps(e) + '\n' for e in changed))
            with self.subTest(reason=reason):
                self.assertIsNone(failed_request(active.directory, state, claims))


class ConsumedGuidanceHTTPTests(unittest.TestCase):
    setUp = http_fixtures.ReplyCacheHTTP.setUp
    tearDown = http_fixtures.ReplyCacheHTTP.tearDown
    request = http_fixtures.ReplyCacheHTTP.request
    body = http_fixtures.ReplyCacheHTTP.body
    audit = http_fixtures.ReplyCacheHTTP.audit

    def test_consumed_rate_limit_message_distinguishes_seat_cooldown_from_incomplete_turn(self):
        original = http_fixtures.FixtureSession.request

        def post_dispatch_rate_limit(session, body):
            it = original(session, body)
            next(it)
            it.close()
            raise NativeRateLimit(body['model'], {
                'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 1796800000})
            yield

        with patch.object(http_fixtures.FixtureSession, 'request', post_dispatch_rate_limit):
            status, raw = self.request(self.body(stream=True))
        self.assertEqual(status, 400)
        err = json.loads(raw)['error']
        self.assertEqual(err['code'], 'native_request_consumed_no_replay')
        self.assertTrue(err['message'].startswith('native_request_consumed_no_replay：'))
        self.assertIn('无需 /clear', err['message'])
        self.assertIn('自动切换可用席位', err['message'])
