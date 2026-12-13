"""The CLI can append Continue to a tool result delivered before an overload."""
import copy
import unittest
from unittest.mock import Mock

import test_native_configuration_channels as fixtures
from test_native_overload import overloaded, write_events
from test_native_paid_sibling import user, tool, result
from native_bridge_session import ContractError, history_shape, signature
from native_channel_store import read_json, write_json

class SwitchAfterOverload(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def test_continue_merged_after_consumed_tool_result(self):
        with self.pool.lease('tenant-a', self.body) as active:
            history = self.completed(active, self.body, [tool('call_local')], ['call_local'])
        tool_turn = dict(self.body, messages=history + [user([result('call_local')])])
        with self.pool.lease('tenant-a', tool_turn) as active:
            active.caller_request_sha = signature(history_shape(tool_turn['messages']))
            active.dispatch_process = Mock(poll=lambda:None)
            active.authorize_dispatch()
            grant = read_json(active.directory/'dispatch/grant.json')
            write_json(active.directory/'dispatch'/(grant['id']+'.consumed.json'), grant, exclusive=True)
            write_json(active.directory/'dispatch/final.safe.json', {'upstream_attempts':2,'denied':0})
            active.dispatch_process = None
            active.failed = True
            active.checkpoint('failed')
            write_events(active.directory/'stdout.private.jsonl', overloaded(active.native_id))
        self.pool.close(); self.pool = self.new_pool()
        with self.assertRaisesRegex(ContractError,'consumed'):
            with self.pool.lease('tenant-a', tool_turn):
                self.fail('original tool result dispatched again')
        continued = copy.deepcopy(tool_turn)
        continued['messages'][-1]['content'].append({'type':'text','text':'Continue'})
        for label in ('blank','edited tool result','edited anchor','reused tool id'):
            invalid=copy.deepcopy(continued)
            content=invalid['messages'][-1]['content']
            if label=='blank':
                content[-1]['text']='  '
            elif label=='edited tool result':
                content[0]['content']='different output'
            elif label=='edited anchor':
                invalid['messages'][0]=user('different source history')
            else:
                content.insert(0,copy.deepcopy(content[0]))
            with self.subTest(label=label), self.assertRaises(ContractError):
                with self.pool.lease('tenant-a',invalid):
                    self.fail('unproven continuation admitted')
        old_files=[p for dir in ('caller-grants','dispatch') for p in (active.directory/dir).glob('*.json')]
        old_records={p:p.read_bytes() for p in old_files}
        with self.pool.lease('tenant-a', continued) as child:
            self.assertEqual(child.native_id != active.native_id, True)
            self.assertNotEqual(child.directory, active.directory)
            child_history = self.completed(child, continued)
        with self.assertRaisesRegex(ContractError,'consumed'):
            with self.pool.lease('tenant-a', continued):
                self.fail('new continuation dispatched twice')
        with self.pool.lease('tenant-a', dict(continued,messages=child_history+[user('next')])) as next_turn:
            self.assertEqual(next_turn.directory,child.directory)
        self.assertEqual({p:p.read_bytes() for p in old_files},old_records)
