"""A changed historical control must survive a cache-preserving handoff."""
import json

from test_native_branch import BranchFixture, ContractError, call, result, user, read_json


def hint(value):
    return {'role': 'system', 'content': value}


class HandoffPrefix(BranchFixture):
    def two_turns(self):
        parent, history, _, prefix = self.parent(['one', 'two'])
        previous = read_json(parent.directory / 'continuation.json')
        owner = {**self.body, 'messages': history + [
            user([result('one'), result('two')]), hint('old historical hint')]}
        calls = ['next%d' % n for n in range(6)]
        with self.pool.lease('tenant-a', owner) as session:
            self.assertIs(session, parent)
            history = self.dispatched(session, owner, [call(k) for k in calls], calls)
        history[-2] = hint('corrected historical hint')
        body = {**owner, 'messages': history + [user([result(k) for k in calls]), hint('current hint')]}
        return parent, previous, body, prefix

    def test_only_identical_earlier_turn_is_copied(self):
        parent, earlier, body, prefix = self.two_turns()
        original = self.transcript(parent)
        with self.pool.lease('tenant-a', body) as child:
            self.assertIsNot(child, parent)
            self.bill_one_turn(child, body)
            self.assertEqual(child.cold_reason, 'branch')
            marker = read_json(child.directory / 'native-branch.safe.json')
            self.assertEqual(marker['request_sha256'], earlier['request_sha256'])
            lines = self.transcript(child)
            self.assertEqual(len(lines), len(prefix) + 4)
            self.assertIn('"type":"environment"', ''.join(lines[:len(prefix)]))
            tail = [json.loads(line) for line in lines[len(prefix):]]
            self.assertEqual([entry['type'] for entry in tail],
                             ['assistant', 'user', 'attachment', 'assistant'])
            self.assertEqual(tail[2]['attachment']['content'], ['corrected historical hint'])
            self.assertNotIn('old historical hint', ''.join(lines))
            self.assertNotIn('current hint', ''.join(lines))
            self.assertEqual([len(tail[n]['message']['content']) for n in (0, 1, 3)], [2, 2, 6])
            self.assertEqual(len(list((child.directory / 'dispatch').glob('*.consumed.json'))), 1)
        self.assertEqual(self.transcript(parent), original)
        with self.assertRaises(ContractError):
            with self.pool.lease('tenant-a', body):
                self.fail('replayed a completed handoff')

    def test_changed_earlier_user_text_is_imported(self):
        _, _, body, _ = self.two_turns()
        body['messages'][2] = user('different earlier request')
        with self.pool.lease('tenant-a', body) as child:
            self.assertIsNone(child.channel_store.branch_point(child, body)[0])

    def test_changed_tool_result_is_imported(self):
        _, _, body, _ = self.two_turns()
        body['messages'][-5]['content'][0]['content'] = 'corrected result'
        with self.pool.lease('tenant-a', body) as child:
            self.assertIsNone(child.channel_store.branch_point(child, body)[0])

    def test_changed_organization_is_not_copied(self):
        _, _, body, _ = self.two_turns()
        with self.pool.lease('tenant-a', body) as child:
            self.account('org-two')
            self.assertIsNone(child.channel_store.branch_point(child, body)[0])

    def test_unproven_earlier_receipt_is_not_copied(self):
        parent, earlier, body, _ = self.two_turns()
        with self.pool.lease('tenant-a', body) as child:
            claim = read_json(parent.directory / 'caller-grants' / (earlier['request_sha256'] + '.json'))
            (parent.directory / 'dispatch' / (claim['grant_id'] + '.consumed.json')).unlink()
            self.assertIsNone(child.channel_store.branch_point(child, body)[0])

    def test_mixed_release_keeps_ordinary_import(self):
        from unittest.mock import patch
        _, _, body, _ = self.two_turns()
        with self.pool.lease('tenant-a', body) as child:
            with patch('native_bridge_session.SUPPORTS_HANDOFF_PREFIX', False):
                self.assertIsNone(child.channel_store.branch_point(child, body)[0])

    def test_another_configuration_is_not_copied(self):
        _, _, body, _ = self.two_turns()
        body['system'] = 'a different top-level system'
        with self.pool.lease('tenant-a', body) as child:
            self.assertIsNone(child.channel_store.branch_point(child, body)[0])
