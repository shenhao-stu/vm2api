"""A fresh text turn can follow a proven pre-stream gateway failure."""
import copy
import unittest
from unittest.mock import Mock

import test_native_configuration_channels as fixture
from test_native_overload import overloaded, write_events
from test_native_paid_sibling import user, tool, result
from native_bridge_session import ContractError, history_shape, signature
from native_channel_store import read_json, write_json


class GatewayContinuation(unittest.TestCase):
    setUp = fixture.ChannelTests.setUp
    tearDown = fixture.ChannelTests.tearDown
    new_pool = fixture.ChannelTests.new_pool
    completed = fixture.ChannelTests.completed

    def failed_tool_delivery(self):
        with self.pool.lease('tenant-a', self.body) as session:
            history = self.completed(session, self.body, [tool('call_once')], ['call_once'])
        request = dict(self.body, messages=history + [user([result('call_once')])])
        with self.pool.lease('tenant-a', request) as session:
            session.caller_request_sha = signature(history_shape(request['messages']))
            session.dispatch_process = Mock(poll=lambda: None)
            session.authorize_dispatch()
            path = session.directory / 'dispatch'
            grant = read_json(path/'grant.json')
            write_json(path/(grant['id']+'.consumed.json'), grant, exclusive=True)
            witness = path/(grant['id']+'.gateway-error.json')
            write_json(witness, {'id':grant['id'], 'status':502})
            write_json(path/'final.safe.json', {'upstream_attempts':2,'denied':0})
            session.dispatch_process = None
            session.failed = True
            session.checkpoint('failed')
            events = overloaded(session.native_id)
            text = 'API Error: 400 native_gateway_error_no_replay'
            assistant, final = events[-2:]
            assistant['api_error_status'] = final['api_error_status'] = 400
            assistant['message']['content'] = [{'type':'text','text':text}]
            final['result'] = text
            log = session.directory/'stdout.private.jsonl'
            write_events(log,events)
        self.pool.close()
        # The gateway proof alone decides here: no stop of this channel was witnessed.
        (log.parent / 'local-closure.json').unlink(missing_ok=True)
        self.pool = self.new_pool()
        return request, log, events, witness

    def test_can_extend_exact_consumed_tool_with_new_text_only(self):
        old, log, events, witness = self.failed_tool_delivery()
        with self.assertRaises(ContractError):
            with self.pool.lease('tenant-a',old): self.fail('duplicate dispatched')
        fresh = copy.deepcopy(old)
        fresh['messages'][-1]['content'].append({'type':'text','text':'Continue'})
        stamp = read_json(witness)
        for variant in ('real_quota','wrong_grant','missing_witness','partial_stream','edited_tool','blank','different_anchor'):
            changed = copy.deepcopy(fresh)
            trace = copy.deepcopy(events)
            proof = stamp.copy()
            if variant=='real_quota': proof['status']=429
            if variant=='wrong_grant': proof['id']='other'
            if variant=='partial_stream': trace.insert(1,{'type':'stream_event','session_id':trace[0]['session_id']})
            if variant=='edited_tool': changed['messages'][-1]['content'][0]['content']='changed result'
            if variant=='blank': changed['messages'][-1]['content'][-1]['text']='  '
            if variant=='different_anchor': changed['messages'][0]=user('different input')
            if variant=='missing_witness': witness.unlink()
            else: write_json(witness,proof)
            write_json(witness.parent/'final.safe.json',{'upstream_attempts':2,'denied':0})
            write_events(log,trace)
            with self.subTest(variant), self.assertRaises(ContractError):
                with self.pool.lease('tenant-a',changed): self.fail('unverified continuation was admitted')
        # Without the closed-gateway proof the turn's end is still proved. New text after
        # the exact claimed input then runs as a claimed-text extension, in another channel.
        for variant in ('other_session','denied','refusal'):
            trace = copy.deepcopy(events)
            if variant=='other_session': trace[0]['session_id']='other'
            if variant=='refusal': trace[-2]['error']='refusal'
            write_json(witness,stamp)
            write_json(witness.parent/'final.safe.json',{'upstream_attempts':2,'denied':int(variant=='denied')})
            write_events(log,trace)
            with self.subTest(variant), self.pool.lease('tenant-a',fresh) as extension:
                self.assertNotEqual(extension.directory, log.parent)
                self.assertFalse(extension.history)
        write_json(witness,stamp)
        write_json(witness.parent/'final.safe.json',{'upstream_attempts':2,'denied':0})
        write_events(log,events)
        immutable={p:p.read_bytes() for d in ('dispatch','caller-grants') for p in (log.parent/d).glob('*.json')}
        with self.pool.lease('tenant-a',fresh) as child:
            self.assertNotEqual(child.directory, log.parent)
            self.completed(child,fresh)
        with self.assertRaises(ContractError):
            with self.pool.lease('tenant-a',fresh): self.fail('new text executed twice')
        self.assertEqual(immutable,{p:p.read_bytes() for p in immutable})
