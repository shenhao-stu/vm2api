"""What a stopped CLI recorded for calls still out never stands in for the caller's results.

A CLI that is stopped while its tool calls are out records them as failed
("Connection closed"). The process that takes over is given the caller's
results; the one after it reads the transcript and sends the failure instead.
On one seat, 2026-12-16, that replaced the caller's result in seven of eight
restarts of one conversation and had 314k tokens written to the cache again.
tests/offline_tool_restart.py shows the same with the real CLI.
"""
import io
import json
import os
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import native_bridge_session as native
import native_history
from native_bridge_session import Session
from native_history import HistoryError, drop_unsent_results, transcript_path


def line(kind, parent=None, content=None, **more):
    entry = {'parentUuid': parent, 'isSidechain': False, 'type': kind, 'uuid': str(uuid.uuid4()),
             'sessionId': 'session', **more}
    if content is not None:
        entry['message'] = {'role': kind, 'content': content}
    return entry


def call(tool_id):
    return {'type': 'tool_use', 'id': tool_id, 'name': 'mcp__caller__Read', 'input': {}}


def failed(tool_id, parent):
    """The record a seat's CLI leaves for a call it was waiting on when it is stopped."""
    return line('user', parent, [{'type': 'tool_result', 'content': 'Connection closed', 'is_error': True,
                                  'tool_use_id': tool_id}],
                toolUseResult='Error: Connection closed', sourceToolAssistantUUID=parent)


class UnsentResults(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='unsent-results-'))
        self.path = self.root / 'transcript.jsonl'
        first = line('user', None, 'FIRST')
        self.thought = line('assistant', first['uuid'], [{'type': 'thinking', 'thinking': 'T', 'signature': 'S'}])
        self.a = line('assistant', self.thought['uuid'], [call('a')])
        self.b = line('assistant', self.a['uuid'], [call('b')])
        self.before = [first, self.thought, self.a, self.b]
        self.state = [{'type': 'last-prompt', 'leafUuid': first['uuid'], 'sessionId': 'session'},
                      {'type': 'mode', 'sessionId': 'session'}, {'type': 'cost-state', 'sessionId': 'session'}]

    def write(self, *after):
        entries = [*self.before, *self.state, *after]
        self.path.write_text(''.join(json.dumps(e) + '\n' for e in entries))
        os.chmod(self.path, 0o600)
        return entries

    def entries(self):
        return [json.loads(raw) for raw in self.path.read_text().splitlines()]

    def drop(self, ids=('a', 'b')):
        return drop_unsent_results(self.path, self.b['uuid'], set(ids))

    def test_real_result_is_never_treated_as_the_cli_shutdown_placeholder(self):
        for update in ({"content": "ok", "is_error": False}, {"content": "tool error"},
                       {"content": "Connection closed", "is_error": False}):
            real = failed('a', self.a['uuid'])
            real['message']['content'][0].update(update)
            written = self.write(real)
            self.assertEqual(self.drop(), 0)
            self.assertEqual(self.entries(), written)

    def test_preserve_results_without_the_shutdown_marker_or_from_another_session(self):
        for key, value in (('toolUseResult', None), ('sessionId', 'other'), ('isSidechain', True)):
            row = failed('a', self.a['uuid'])
            row[key] = value
            written = self.write(row)
            self.assertEqual(self.drop(), 0)
            self.assertEqual(self.entries(), written)

    def test_never_drop_a_real_message_descended_from_a_placeholder(self):
        record = failed('a', self.a['uuid'])
        real = line('user', record['uuid'], [{'type': 'text', 'text': 'new message'}])
        written = self.write(record, real)
        with self.assertRaisesRegex(HistoryError, 'native_unsent_result_ambiguous'):
            self.drop()
        self.assertEqual(self.entries(), written)

    def test_non_string_reference_leaves_the_record_untouched(self):
        for name in ('parentUuid', 'leafUuid'):
            tail = line('attachment')
            tail[name] = {}
            written = self.write(failed('a', self.a['uuid']), tail)
            with self.assertRaisesRegex(HistoryError, 'native_unsent_result_ambiguous'):
                self.drop()
            self.assertEqual(self.entries(), written)

    def test_the_failure_a_stopped_cli_recorded_is_removed_and_nothing_else(self):
        record = failed('a', self.a['uuid'])
        written = self.write(record)
        os.chmod(self.path, 0o640)
        file = self.path.stat().st_ino
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.entries(), [e for e in written if e is not record])
        self.assertEqual(self.path.read_bytes(),
                         ''.join(json.dumps(e) + '\n' for e in written if e is not record).encode())
        # The last thing in the file is cut off it: the same file, nothing copied.
        self.assertEqual((self.path.stat().st_ino, stat.S_IMODE(self.path.stat().st_mode)), (file, 0o640))
        self.assertEqual(os.listdir(self.root), ['transcript.jsonl'])

    def test_concurrent_append_aborts_both_truncate_and_replace(self):
        for keep in ([], [{'type': 'mode', 'sessionId': 'session'}]):
            self.write(failed('a', self.a['uuid']), *keep)
            was = self.path.read_bytes()
            original = json.loads
            def append_once(raw):
                if self.path.stat().st_size == len(was):
                    with self.path.open('ab') as out:
                        out.write(b'{"type":"user"}\n')
                return original(raw)
            with patch.object(native_history.json, 'loads', side_effect=append_once):
                with self.assertRaisesRegex(HistoryError, 'native_transcript_changed'):
                    self.drop()
            self.assertEqual(self.path.read_bytes(), was + b'{"type":"user"}\n')
            self.assertEqual(os.listdir(self.root), ['transcript.jsonl'])

    def test_one_record_for_every_call_that_was_out(self):
        self.write(failed('a', self.a['uuid']), failed('b', self.b['uuid']))
        self.assertEqual(self.drop(), 2)
        self.assertEqual(self.entries(), [*self.before, *self.state])

    def test_what_hangs_from_such_a_record_goes_with_it(self):
        record = failed('a', self.a['uuid'])
        hook = line('attachment', record['uuid'], attachment={'type': 'hook_success'})
        leaf = {'type': 'last-prompt', 'leafUuid': hook['uuid'], 'sessionId': 'session'}
        kept = {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': 'session'}
        self.write(record, hook, leaf, kept)
        self.assertEqual(self.drop(), 3)
        self.assertEqual(self.entries(), [*self.before, *self.state, kept])

    def test_a_transcript_without_such_a_record_is_not_rewritten(self):
        self.write()
        was = (self.path.stat().st_ino, self.path.stat().st_mtime_ns, self.path.read_bytes())
        self.assertEqual(self.drop(), 0)
        self.assertEqual((self.path.stat().st_ino, self.path.stat().st_mtime_ns, self.path.read_bytes()), was)
        self.assertEqual(os.listdir(self.root), ['transcript.jsonl'])

    def test_no_calls_out_means_nothing_is_read(self):
        self.assertEqual(drop_unsent_results(self.root / 'absent.jsonl', self.b['uuid'], set()), 0)

    def test_results_of_other_calls_and_messages_that_say_more_are_kept(self):
        other = failed('c', self.a['uuid'])
        said = line('user', self.b['uuid'], [{'type': 'tool_result', 'tool_use_id': 'a', 'content': 'R'},
                                             {'type': 'text', 'text': 'and a note'}])
        written = self.write(other, said)
        self.assertEqual(self.drop(), 0)
        self.assertEqual(self.entries(), written)

    def test_the_clis_own_record_of_a_message_it_sent_is_not_a_result(self):
        record = failed('a', self.a['uuid'])
        sent = {'type': 'api-request-blob', 'hash': 'h', 'sessionId': 'session', 'message': record['message']}
        self.write(record, sent)
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.entries(), [*self.before, *self.state, sent])

    def test_nothing_written_before_the_answer_is_looked_at(self):
        early = failed('a', self.thought['uuid'])
        self.before.insert(2, early)
        written = self.write(failed('a', self.a['uuid']))
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.entries(), written[:-1])
        self.assertIn(early, self.entries())

    def test_a_result_the_provider_already_answered_stays(self):
        record = failed('a', self.a['uuid'])
        answer = line('assistant', record['uuid'], [{'type': 'text', 'text': 'answered'}])
        written = self.write(record, answer)
        with self.assertRaisesRegex(HistoryError, 'native_unsent_result_answered'):
            self.drop()
        self.assertEqual(self.entries(), written)
        self.assertEqual(os.listdir(self.root), ['transcript.jsonl'])

    def test_only_the_end_of_the_file_is_read(self):
        written = self.write(failed('a', self.a['uuid']))
        with self.assertRaisesRegex(HistoryError, 'native_transcript_answer_missing'):
            drop_unsent_results(self.path, str(uuid.uuid4()), {'a'})
        self.assertEqual(self.entries(), written)
        after = sum(len(json.dumps(e)) + 1 for e in [*self.state, written[-1]])
        answer = len(json.dumps(self.b)) + 1
        limit = native_history.UNSENT_TAIL_BYTES
        try:
            # The answer the calls end at begins before what is read: nothing is known about the lines after it.
            native_history.UNSENT_TAIL_BYTES = after + answer - 1
            with self.assertRaisesRegex(HistoryError, 'native_transcript_answer_missing'):
                self.drop()
            self.assertEqual(self.entries(), written)
            # Read from inside the line before the answer, and from exactly where the answer begins.
            native_history.UNSENT_TAIL_BYTES = after + answer
            self.assertEqual(drop_unsent_results(self.path, self.b['uuid'], {'none'}), 0)
            native_history.UNSENT_TAIL_BYTES = after + answer + 5
            self.assertEqual(self.drop(), 1)
            self.assertEqual(self.entries(), written[:-1])
        finally:
            native_history.UNSENT_TAIL_BYTES = limit

    def test_a_missing_or_linked_transcript_is_refused(self):
        with self.assertRaisesRegex(HistoryError, 'native_transcript_unavailable'):
            drop_unsent_results(self.root / 'absent.jsonl', self.b['uuid'], {'a'})
        written = self.write(failed('a', self.a['uuid']))
        link = self.root / 'link.jsonl'
        link.symlink_to(self.path)
        with self.assertRaisesRegex(HistoryError, 'native_transcript_unavailable'):
            drop_unsent_results(link, self.b['uuid'], {'a'})
        self.assertEqual(self.entries(), written)

    def test_a_line_cut_short_stays_as_it_is(self):
        written = self.write(failed('a', self.a['uuid']))
        with self.path.open('a') as out:
            out.write('{"type": "user", "mess')
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.path.read_bytes(), (''.join(json.dumps(e) + '\n' for e in written[:-1])
                                                  + '{"type": "user", "mess').encode())

    def test_a_file_that_is_replaced_keeps_its_mode_and_no_other_file_is_left(self):
        kept = {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': 'session'}
        self.write(failed('a', self.a['uuid']), kept)
        os.chmod(self.path, 0o640)
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.entries(), [*self.before, *self.state, kept])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertEqual(os.listdir(self.root), ['transcript.jsonl'])

    def test_a_long_transcript_is_copied_whole_up_to_the_record(self):
        self.before[0]['message']['content'] = 'x' * (3 * 1024 * 1024)
        kept = {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': 'session'}
        self.write(failed('a', self.a['uuid']), kept)
        self.assertEqual(self.drop(), 1)
        self.assertEqual(self.entries(), [*self.before, *self.state, kept])


class SessionForgets(unittest.TestCase):
    """The session's side of it: where the transcript is, and that a turn is never refused over it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='unsent-session-'))
        self.session = object.__new__(Session)
        self.session.directory = self.root / 'channel'
        self.session.directory.mkdir()
        self.session.history_profile = self.root / 'profile'
        self.session.native_id = str(uuid.uuid4())
        self.session.unsent_results = None
        first = line('user', None, 'FIRST')
        self.answer = line('assistant', first['uuid'], [call('a')])
        self.session.resume_uuid = self.answer['uuid']
        self.session.pending_ids = {'a'}
        self.path = transcript_path(self.session.history_profile, self.session.directory, self.session.native_id)
        self.path.parent.mkdir(parents=True)
        self.written = [first, self.answer, failed('a', self.answer['uuid'])]
        self.path.write_text(''.join(json.dumps(e) + '\n' for e in self.written))

    def entries(self):
        return [json.loads(raw) for raw in self.path.read_text().splitlines()]

    def test_the_record_is_gone_before_the_next_cli_reads_the_transcript(self):
        self.session.forget_unsent_results()
        self.assertEqual(self.session.unsent_results, 1)
        self.assertEqual(self.entries(), self.written[:2])

    def test_a_turn_that_resumes_nothing_touches_nothing(self):
        for field, value in (('pending_ids', set()), ('resume_uuid', None), ('history_profile', None)):
            with self.subTest(field=field):
                session = object.__new__(Session)
                session.__dict__.update({**self.session.__dict__, field: value})
                session.forget_unsent_results()
                self.assertIsNone(session.unsent_results)
                self.assertEqual(self.entries(), self.written)

    def test_a_transcript_that_is_not_as_expected_is_noted_and_the_turn_goes_on(self):
        self.session.resume_uuid = str(uuid.uuid4())
        self.session.forget_unsent_results()
        self.assertEqual(self.session.unsent_results, 'native_transcript_answer_missing')
        self.assertEqual(self.entries(), self.written)
        self.path.unlink()
        self.session.forget_unsent_results()
        self.assertEqual(self.session.unsent_results, 'native_transcript_unavailable')
        self.session.native_id = 'not-a-session-id'
        self.session.forget_unsent_results()
        self.assertEqual(self.session.unsent_results, 'ValueError')

    def test_nothing_to_remove_is_not_a_note(self):
        self.path.write_text(''.join(json.dumps(e) + '\n' for e in self.written[:2]))
        self.session.forget_unsent_results()
        self.assertIsNone(self.session.unsent_results)

    def test_every_cli_that_resumes_the_calls_starts_from_the_cleaned_transcript(self):
        body = {'model': 'claude-sonnet-5-5', 'max_tokens': 64, 'messages': [{'role': 'user', 'content': 'FIRST'}]}
        self.session.directory.rmdir()
        session = Session(self.session.directory, ['cli'], {}, body, history_profile=self.session.history_profile)
        session.native_id, session.resume_uuid, session.pending_ids = (
            self.session.native_id, self.answer['uuid'], {'a'})
        seen = []

        def started(argv, **options):
            # What the CLI finds when it opens the transcript it was told to resume.
            seen.append((argv[argv.index('--resume-session-at') + 1], self.entries()))
            return Mock(stdin=io.StringIO(), stdout=io.StringIO(''), pid=1, poll=lambda: 0)
        with patch.object(native.subprocess, 'Popen', side_effect=started):
            session.launch()
        session.reader.join(5)
        self.assertEqual(seen, [(self.answer['uuid'], self.written[:2])])
        self.assertEqual(session.unsent_results, 1)


if __name__ == '__main__':
    unittest.main()
