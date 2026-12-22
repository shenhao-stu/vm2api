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
