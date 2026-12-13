"""Reproduce the observed zero-stream 529 using the worker's actual lease path."""
import copy
import json
import unittest

import test_native_terminal_error as fixtures
from native_bridge_session import ContractError
from native_channel_store import read_json, write_json
from native_terminal_error import failed_request


def overloaded(native_id):
    events = [
        {'type': 'user', 'message': {'role': 'user', 'content': []}},
        {'type': 'system', 'subtype': 'status'},
        {'type': 'assistant', 'api_error_status': 529, 'is_api_error_message': True, 'error': 'unknown',
         'message': {'type': 'message', 'role': 'assistant', 'model': '<synthetic>',
                     'stop_reason': 'stop_sequence', 'content': [{'type': 'text', 'text': 'API Error: Overloaded'}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': True, 'terminal_reason': 'api_error',
         'num_turns': 17, 'api_error_status': 529, 'result': 'API Error: Overloaded'},
    ]
    return [dict(e, session_id=native_id) for e in events]


def write_events(path, batch):
    path.write_text(''.join(json.dumps(e) + '\n' for e in batch))


class OverloadTests(unittest.TestCase):
    setUp = fixtures.TerminalErrorTests.setUp
    tearDown = fixtures.TerminalErrorTests.tearDown
    new_pool = fixtures.TerminalErrorTests.new_pool
    failed = fixtures.TerminalErrorTests.failed

    def test_consumed_grant_preserved_only_new_input_can_continue(self):
        old, stdout = self.failed()
        write_events(stdout, overloaded(old.native_id))
        claims = old.directory / 'caller-grants'
        receipts = old.directory / 'dispatch'
        protected = {p: p.read_bytes() for p in [stdout, *claims.glob('*.json'), *receipts.glob('*.json')]}
        self.pool.close()
        self.pool = self.new_pool()
        with self.assertRaisesRegex(ContractError, '^(request_already_consumed|native_request_consumed_no_replay)$'):
            with self.pool.lease('tenant-a', self.body):
                self.fail('consumed request obtained a second lease')
        fresh = dict(self.body, messages=[{'role': 'user', 'content': 'new caller input'}])
        with self.pool.lease('tenant-a', fresh) as child:
            self.assertNotEqual(child.directory, old.directory)
        self.assertEqual({p: p.read_bytes() for p in protected}, protected)

    def test_ambiguous_evidence_is_never_retired(self):
        old, stdout = self.failed()
        events = overloaded(old.native_id)
        state = read_json(old.directory / 'continuation.json')
        claims = {p.stem: read_json(p) for p in (old.directory / 'caller-grants').glob('*.json')}
        patches = [
            (0, {'session_id': 'other'}), (1, {'subtype':'unknown'}),
            (2, {'is_api_error_message':False}), (2, {'error':'refusal'}), (2, {'api_error_status':429}),
            (2, {'message':dict(events[2]['message'], model='real-model')}),
            (2, {'message':dict(events[2]['message'], content=[{'type':'text','text':'quota exhausted'}])}),
            (3, {'is_error':False}), (3, {'api_error_status':429}), (3, {'terminal_reason':'end_turn'}),
            (3, {'result':'denied'}), (3, {'session_id':'other'}), (3, {'num_turns':True}),
        ]
        for index, patch in patches:
            changed = copy.deepcopy(events)
            changed[index].update(patch)
            with self.subTest(index=index, patch=patch):
                write_events(stdout, changed)
                self.assertIsNone(failed_request(old.directory, state, claims))
        for changed in [events[:-1], [events[0], {'type':'stream_event','event':{}}, *events[1:]], events*2]:
            write_events(stdout, changed)
            self.assertIsNone(failed_request(old.directory, state, claims))
        write_events(stdout, events)
        write_json(old.directory/'dispatch/final.safe.json', {'upstream_attempts':1, 'denied':1})
        self.assertIsNone(failed_request(old.directory, state, claims))
