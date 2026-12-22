"""The caller's history is evidence of delivery, not of who issued every reply."""
import copy
import json
from unittest.mock import patch

from test_native_branch import BranchFixture
from test_tool_call_branches import assistant, text, user


class TurnOwnership(BranchFixture):
    def dispatch(self, body):
        with self.pool.lease('tenant-a', body) as session:
            with patch.object(session, 'authorize_dispatch', session.authorize_dispatch):                history = self.bill_one_turn(session, body)
            lines = [json.loads(line) for line in self.transcript(session)]
            blocks = [b for line in lines if line['type'] == 'assistant'
                      for b in line['message']['content']]
            return session, history, blocks

    def test_import_cannot_become_a_locally_issued_turn(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.tearDown()
                self.setUp()
                other = [{'type': 'thinking', 'thinking': '', 'signature': 'outside'},
                         {'type': 'redacted_thinking', 'data': 'opaque'}]
                body = {**self.body, 'messages': [user('start'), assistant(other + [text('elsewhere')]),
                                                   user('next')]}
                original = copy.deepcopy(body)
                parent, history, imported = self.dispatch(body)
                self.assertEqual(imported, [text('elsewhere')])
                self.assertEqual(body, original)
                if restart:
                    self.pool.close()
                    self.pool = self.new_pool()
                more = {**body, 'messages': history + [user('q'), assistant('another answer'), user('end')]}
                session, _, imported = self.dispatch(more)
                self.assertEqual(parent.directory, session.directory)
                self.assertEqual([b['type'] for b in imported], ['text', 'text', 'text'])

    def test_identity_is_for_the_issued_turn_not_every_copy_of_its_blocks(self):
        self.body["messages"] = [user("start")]
        own = [{'type': 'thinking', 'thinking': '', 'signature': 'local'},
               {'type': 'redacted_thinking', 'data': 'opaque'}, text('issued')]
        with self.pool.lease('tenant-a', self.body) as parent:
            history = self.dispatched(parent, self.body, own)
        more = {**self.body, 'messages': history + [user('q'), assistant(copy.deepcopy(own)), user('end')]}
        _, _, imported = self.dispatch(more)
        self.assertEqual(imported, own + [text('issued')])

    def test_same_org_replacement_is_not_the_original_issuer(self):
        def switch(name):
            (self.profile / '.claude.json').write_text(json.dumps({
                'oauthAccount': {'organizationUuid': 'org-one', 'accountUuid': name}}))
        switch('first')
        self.body['messages'] = [user('start')]
        with self.pool.lease('tenant-a', self.body) as parent:
            history = self.dispatched(parent, self.body, [self.thinking, text('issued')])
        switch('other')
        self.pool.close()
        self.pool = self.new_pool()
        more = {**self.body, 'messages': history + [user('end')]}
        _, _, imported = self.dispatch(more)
        self.assertEqual(imported, [text('issued')])

    def test_a_branch_preserves_pre_branch_own_thinking_across_subsequent_reimports(self):
        from test_tool_call_branches import call, result
        t0 = {'type': 'thinking', 'thinking': 'turn-0', 'signature': 'sig-0'}
        t1 = {'type': 'thinking', 'thinking': 'turn-1', 'signature': 'sig-1'}
        foreign = {'type': 'thinking', 'thinking': 'foreign', 'signature': 'sig-foreign'}
        start = {**self.body, 'messages': [user('foreign-seed'), assistant([foreign, text('ext')]), user('q0')]}
        with self.pool.lease('tenant-a', start) as parent:
            h0 = self.dispatched(parent, start, [t0, text('ans0')])
            step1 = {**self.body, 'messages': h0 + [user('q1')]}
            answer1 = [t1, call('a1'), call('a2')]
            h1 = self.dispatched(parent, step1, answer1, pending={'a1', 'a2'})
            self.transcribed(parent, h1, answer1)
        fork_body = {**self.body, 'messages': h1[:-1] + [assistant([t1, call('a1')]), user([result('a1')])]}
        child, child_hist, _ = self.dispatch(fork_body)
        self.assertEqual(child.issued_thinking, {1, 2})
        # Force a subsequent re-import on the branched channel (e.g. caller appended an extra turn).
        reimport_body = {**self.body, 'messages': child_hist + [user('q2'), assistant('ext2'), user('q3')]}
        child2, _, blocks = self.dispatch(reimport_body)
        self.assertEqual(child.directory, child2.directory)
        self.assertIn(t0, blocks)
        self.assertIn(t1, blocks)
        self.assertNotIn(foreign, blocks)

    def test_branch_thinking_rejects_mutated_duplicated_or_reordered_tool_calls(self):
        import native_bridge_session as bridge
        t1 = {'type': 'thinking', 'thinking': 'turn-1', 'signature': 'sig-1'}
        c1 = {'type': 'tool_use', 'id': 'a1', 'name': 'Read', 'input': {'path': 'a.py'}}
        c2 = {'type': 'tool_use', 'id': 'a2', 'name': 'Read', 'input': {'path': 'b.py'}}
        witness = {'role': 'assistant', 'content': [t1, c1, c2]}
        # Genuine ordered subsets with identical tool inputs match.
        self.assertTrue(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1, c1]}))
        self.assertTrue(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1, c2]}))
        # Mutated tool arguments, duplicated calls, reordered calls, or missing tools are rejected.
        mutated = {'type': 'tool_use', 'id': 'a1', 'name': 'Read', 'input': {'path': 'tampered.py'}}
        self.assertFalse(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1, mutated]}))
        self.assertFalse(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1, c1, c1]}))
        self.assertFalse(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1, c2, c1]}))
        self.assertFalse(bridge._branch_thinking_matches(witness, {'role': 'assistant', 'content': [t1]}))
