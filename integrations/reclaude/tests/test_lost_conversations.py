"""A conversation whose channel directories are gone while its registry still names them."""
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
import uuid

import native_lost_conversations as lost
from native_bridge_session import ContractError
from test_seat_switch import MODEL, Seat, call, result, text, tool, user

HOUR = 3600


class LostConversations(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.place = Path(self.temp.name) / 'seat'
        self.root = self.place / 'state'
        self.registry = self.root / 'sessions/.configuration-channels'
        self.seat = None
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.seat = Seat(self.place)

    def stop(self):
        if self.seat:
            self.seat.stop()
            self.seat = None

    def body(self, *messages):
        return {'model': MODEL, 'max_tokens': 64, 'stream': True, 'system': 'p', 'tools': [tool('Read')],
                'metadata': {'user_id': str(uuid.uuid4())}, 'messages': list(messages)}

    def conversation(self, *more):
        """One answered turn. Returns the next request and the name of its registry."""
        before = set(self.registry.glob('*.json'))
        body = self.body(user('one'))
        kept = self.seat.turn(body, [call('toolu_1')])
        (path,) = set(self.registry.glob('*.json')) - before
        return {**body, 'messages': [user('one'), kept, user(result('toolu_1', [text('r')])), *more]}, path

    def channels(self, path):
        return [self.root / 'sessions' / key for key in json.loads(path.read_text())['channels']]

    def lose(self, *paths):
        for path in paths:
            for directory in self.channels(path):
                shutil.rmtree(directory)

    def age(self, hours, audit=True):
        """As if everything so far had happened that many hours ago."""
        then = time.time() - hours * HOUR
        for path in self.registry.iterdir():
            os.utime(path, (then, then))
        if audit:
            log = self.root / 'audit.jsonl'
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            log.write_text(''.join(json.dumps({**row, 'at': row['at'] - hours * HOUR}) + '\n' for row in rows))

    def command(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            lost.main(['--root', str(self.root), *arguments])
        return json.loads(out.getvalue())

    def files(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob('*') if p.is_file()}

    def test_it_is_refused_for_good_until_it_is_set_aside_and_then_runs_once(self):
        body, path = self.conversation()
        whole, other = self.conversation()
        self.stop()
        self.lose(path)
        self.age(25)
        self.start()
        for _ in range(2):
            self.assertEqual(self.seat.post(body)[1]['code'], 'native_session_incomplete_no_replay')
        self.stop()

        before = self.files()
        listed = self.command()
        self.assertEqual((listed['conversations'], listed['lost'], listed['partly_lost'], listed['movable']),
                         (2, 1, 0, 1))
        self.assertEqual(sum(listed['last_dispatch_by_day'].values()), 1)
        self.assertEqual(self.files(), before)  # it only counts

        moved = self.command('--apply')
        self.assertEqual(moved['moved'], 1)
        self.assertFalse(path.exists())
        self.assertTrue(other.exists())
        self.assertNotIn(path.stem, json.dumps([listed, moved]))
        self.start()
        sent = self.seat.dispatches()
        answer = self.seat.turn(body, [text('taken')])
        self.assertEqual(self.seat.imported()[0], ('user', [text('one')]))
        self.assertEqual(self.seat.post(body), (200, answer))
        self.assertEqual(self.seat.dispatches(), sent + 1)
        self.seat.turn(whole, [text('as before')])

    def test_one_used_within_a_day_stays(self):
        _, path = self.conversation()
        self.stop()
        self.lose(path)
        self.age(23)
        self.assertEqual((self.command()['lost'], self.command('--apply')['moved']), (1, 0))
        self.age(25)
        os.utime(path)  # a channel was added since, though no row of the audit tells of it
        self.assertEqual(self.command('--apply')['moved'], 0)
        self.age(25)
        self.assertEqual(self.command('--apply')['moved'], 1)

    def test_a_request_sent_since_counts_as_use_and_a_refused_one_does_not(self):
        body, path = self.conversation()
        self.stop()
        self.age(48)
        self.start()
        self.seat.turn(body, [text('later, in the same channel')])
        self.stop()
        self.lose(path)
        os.utime(path, (1, 1))
        self.assertEqual(self.command('--apply')['moved'], 0)
        self.age(25)
        self.start()
        self.assertEqual(self.seat.post({**body, 'messages': [user('another')]})[0], 400)
        self.stop()
        self.assertEqual(self.command('--apply')['moved'], 1)

    def test_without_an_audit_that_reaches_back_a_day_nothing_moves(self):
        _, path = self.conversation()
        self.stop()
        self.lose(path)
        self.age(25, audit=False)
        self.assertEqual(self.command('--apply')['moved'], 0)
        (self.root / 'audit.jsonl').unlink()
        self.assertEqual(self.command('--apply')['moved'], 0)
        self.assertTrue(path.exists())

    def test_nothing_moves_while_a_worker_has_the_state(self):
        _, path = self.conversation()
        self.lose(path)
        self.age(25)
        for step in (['--apply'], ['--restore', '20261229T000000Z']):
            with self.assertRaisesRegex(ContractError, 'native_pool_already_running'):
                self.command(*step)
        self.assertTrue(path.exists())
        self.assertEqual(self.command()['movable'], 1)

    def test_one_that_still_has_a_channel_stays(self):
        body, path = self.conversation()
        # The parent's own next turn in another configuration: a second channel.
        self.seat.turn({**body, 'system': 'another prompt'}, [text('beside')])
        self.assertEqual(len(self.channels(path)), 2)
        self.stop()
        shutil.rmtree(self.channels(path)[0])
        self.age(25)
        listed = self.command('--apply')
        self.assertEqual((listed['lost'], listed['partly_lost'], listed['moved']), (0, 1, 0))

    def test_restored_it_is_what_it_was(self):
        body, path = self.conversation()
        _, second = self.conversation()
        path.with_suffix('.no-branch').touch()
        self.stop()
        self.lose(path, second)
        self.age(25)
        before = self.files()
        name = self.command('--apply')['set_aside_in']
        self.assertFalse(path.with_suffix('.no-branch').exists())
        restored = self.command('--restore', name)
        self.assertEqual((restored['restored'], restored['in_use']), (2, 0))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / lost.ASIDE).exists())
        self.start()
        self.assertEqual(self.seat.post(body)[1]['code'], 'native_session_incomplete_no_replay')

    def test_one_that_came_back_meanwhile_is_not_overwritten(self):
        body, path = self.conversation()
        self.stop()
        self.lose(path)
        self.age(25)
        name = self.command('--apply')['set_aside_in']
        self.start()
        self.seat.turn(body, [text('taken')])
        self.stop()
        now = path.read_bytes()
        restored = self.command('--restore', name)
        self.assertEqual((restored['restored'], restored['in_use']), (0, 1))
        self.assertEqual(path.read_bytes(), now)
        with self.assertRaises(ValueError):
            self.command('--restore', '../sessions')

    def test_one_the_provider_refused_stays_closed(self):
        body, path = self.conversation()
        path.with_suffix('.policy-closed').touch()
        self.stop()
        self.lose(path)
        self.age(25)
        self.assertEqual(self.command('--apply')['moved'], 1)
        self.start()
        self.assertEqual(self.seat.post(body)[1]['code'], 'upstream_refused_session_closed')

    def test_the_worker_says_how_many_it_has(self):
        def health():
            connection = http.client.HTTPConnection(*self.seat.server.server_address, timeout=10)
            self.addCleanup(connection.close)
            connection.request('GET', '/healthz')
            response = connection.getresponse()
            return response.status, json.loads(response.read())['lost_conversations']

        body, path = self.conversation()
        self.conversation()
        self.assertEqual(health(), (200, None))
        self.seat.server.maintain_pool()
        self.assertEqual(health(), (200, 0))
        self.lose(path)
        self.seat.server.maintain_pool()
        self.assertEqual(health(), (200, 0))  # counted every ten minutes
        self.seat.server.lost_due = 0
        self.seat.server.maintain_pool()
        self.assertEqual(health(), (200, 1))


if __name__ == '__main__':
    unittest.main()
