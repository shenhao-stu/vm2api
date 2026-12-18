import copy
from pathlib import Path
import tempfile
import unittest
import uuid

from native_bridge_session import (Session, dispatch_blocks, history_shape, initial_request,
                                   signature, text_cache_index)


def prompt():
    blocks = [{'type': 'text', 'text': str(i) + ' long input' * 500} for i in range(30)]
    for i in (24, 25):
        blocks[i]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
    return {'model': 'fixture', 'max_tokens': 256, 'messages': [{'role': 'user', 'content': blocks}]}


class TextCachePrefixTests(unittest.TestCase):
    def test_one_explicit_interior_hour_without_changing_identity(self):
        body = prompt()
        original = copy.deepcopy(body)
        self.assertEqual(text_cache_index(body), 25)
        self.assertEqual(body, original)
        wire = dispatch_blocks(initial_request(body)[1])
        self.assertFalse(any('cache_control' in block for block in wire))
        wire[25]['cache_control'] = body['messages'][0]['content'][25]['cache_control']
        self.assertEqual(history_shape(body['messages']), history_shape([{'role': 'user', 'content': wire}]))

    def test_excludes_unverified_shapes(self):
        for field, value in [('tools', [{'name': 'SomeTool'}]), ('cache_control', {'type': 'ephemeral'}),
                             ('output_config', {'format': {}})]:
            with self.subTest(field=field):
                self.assertIsNone(text_cache_index({**prompt(), field: value}))
        for edit in ('string', 'more', 'media', 'short', '5m', 'scope', 'last', 'empty', 'implicit'):
            body = prompt()
            items = body['messages'][0]['content']
            if edit == 'string':
                body['messages'][0]['content'] = 'one'
            if edit == 'more':
                body['messages'].append({'role': 'user', 'content': 'two'})
            if edit == 'media':
                items[-1] = {'type': 'image'}
            if edit == 'short':
                for item in items:
                    item['text'] = 'x'
            if edit == 'empty':
                items[25]['text'] = ''
            if edit == 'last':
                del items[26:]
            for item in items[24:26]:
                if edit == '5m':
                    item['cache_control']['ttl'] = '5m'
                if edit == 'scope':
                    item['cache_control']['scope'] = 'future'
                if edit == 'implicit':
                    del item['cache_control']['ttl']
            with self.subTest(edit=edit):
                self.assertIsNone(text_cache_index(body))

    def test_clean_continuation_survives_restore_and_switch_off(self):
        body = prompt()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'session'
            session = Session(path, ['unused'], {}, body, history_profile=root, cache_text_prefix=True)
            history = history_shape(body['messages']) + [
                {'role': 'assistant', 'content': [{'type': 'text', 'text': 'done'}]}]
            session.history = history
            session.has_text_prefix = True
            session.resume_point = lambda _: str(uuid.uuid4())
            session.checkpoint('idle', signature(history_shape(body['messages'])), 'msg_one')
            session.close()
            tail = [{'role': 'user', 'content': 'next'}]
            following = {**body, 'messages': history + tail}
            for enabled in (True, False):
                restored = Session(path, ['unused'], {}, following, restore=True,
                                   history_profile=root, cache_text_prefix=enabled)
                try:
                    self.assertTrue(restored.has_text_prefix)
                    self.assertEqual(restored.continuation_import(following) is None, enabled)
                    for change in ({'cache_control': {'type': 'ephemeral', 'ttl': '5m'}},
                                   {'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}):
                        imported, blocks = restored.continuation_import({**following, **change})
                        self.assertEqual(imported, history)
                        self.assertEqual(blocks, [{'type': 'text', 'text': 'next'}])
                finally:
                    restored.close()
