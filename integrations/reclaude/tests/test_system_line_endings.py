import json
import tempfile
import unittest
from pathlib import Path

from native_bridge_session import ContractError, Session, signature, stored_system


class SystemLineEndingTests(unittest.TestCase):
    """A caller's system prompt is kept and compared with the line endings it came with."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'session'
        self.sessions = []

    def tearDown(self):
        for session in self.sessions:
            session.close()
        self.temp.cleanup()

    def body(self, system):
        return {'model': 'fixture', 'max_tokens': 1024, 'system': system,
                'messages': [{'role': 'user', 'content': 'prompt'}], 'tools': []}

    def session(self, body, restore=False):
        session = Session(self.path, ['unused'], {}, body, restore=restore)
        self.sessions.append(session)
        return session

    def test_a_prompt_with_windows_or_old_mac_line_endings_is_its_own_configuration(self):
        for name, system in [('crlf', 'first\r\nsecond\r\n'), ('cr', 'first\rsecond'),
                             ('mixed', 'first\r\nsecond\nthird\rfourth')]:
            with self.subTest(name):
                self.path = Path(self.temp.name) / name
                body = self.body(system)
                session = self.session(body)
                self.assertEqual((self.path / 'system.txt').read_bytes(), system.encode())
                self.assertEqual(stored_system(self.path), system)
                # The first turn of a new conversation: refused before 2026-12-15.
                self.assertFalse(session.validate_configuration(body))

    def test_a_system_message_ahead_of_the_conversation_keeps_its_line_endings(self):
        body = self.body('header')
        body['messages'].insert(0, {'role': 'system', 'content': 'context\r\nmore'})
        session = self.session(body)
        self.assertEqual((self.path / 'system.txt').read_bytes(), b'header\ncontext\r\nmore')
        self.assertFalse(session.validate_configuration(body))

    def test_the_same_words_with_other_line_endings_are_another_prompt(self):
        session = self.session(self.body('first\r\nsecond'))
        with self.assertRaisesRegex(ContractError, 'session_configuration_changed'):
            session.validate_configuration(self.body('first\nsecond'))

    def test_a_prepared_directory_is_taken_up_again_by_the_prompt_it_was_prepared_for(self):
        body = self.body('first\r\nsecond')
        self.session(body).checkpoint('prepared')
        state = json.loads((self.path / 'continuation.json').read_bytes())
        self.assertEqual(state['system_sha256'], signature('first\r\nsecond'))
        recovered = self.session(body, restore=True)
        self.assertTrue(recovered.prepared)
        self.assertFalse(recovered.validate_configuration(body))
        with self.assertRaisesRegex(ContractError, 'native_session_incomplete_no_replay'):
            self.session(self.body('first\r\nother'), restore=True)

    def test_a_directory_prepared_before_the_correction_is_taken_up_again(self):
        """Its checkpoint holds the digest of the prompt as it was read back then."""
        body = self.body('first\r\nsecond\rthird')
        self.session(body).checkpoint('prepared')
        path = self.path / 'continuation.json'
        state = json.loads(path.read_bytes())
        state['system_sha256'] = signature('first\nsecond\nthird')
        path.write_text(json.dumps(state))
        recovered = self.session(body, restore=True)
        self.assertTrue(recovered.prepared)
        self.assertFalse(recovered.validate_configuration(body))
        # The older digest admits no other prompt: the same words with LF are not this one.
        with self.assertRaisesRegex(ContractError, 'native_session_incomplete_no_replay'):
            self.session(self.body('first\nsecond\nthird'), restore=True)


if __name__ == '__main__':
    unittest.main()
