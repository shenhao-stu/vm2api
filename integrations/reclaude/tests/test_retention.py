"""What a relay keeps of a conversation is removed once nobody continued it for the period.

Before 2026-12-14 nothing was removed: one seat held 173 channel directories
and 60 MB of CLI transcripts. A conversation goes whole or not at all, never
while one of its channels has a CLI, and never by following a link.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_native_configuration_channels as channels
from native_bridge_session import ContractError
from native_retention import Retention, project_directory

DAY = 86400
NOW = 2_000_000_000.0


def key(letter):
    return letter * 64


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.root, self.searches, self.profile = base / "state/sessions", base / "state/searches", base / "profile"
        for path in (self.root / ".configuration-channels", self.searches, self.profile / "projects"):
            path.mkdir(parents=True)
        self.pool = SimpleNamespace(root=self.root, lock=threading.Lock(), entries={})
        self.running = []
        self.retention = Retention(self.pool, self.searches, self.profile, 7 * DAY,
                                   searching=lambda: self.running, clock=lambda: NOW, first_after=0)

    def tearDown(self):
        self.temp.cleanup()

    def age(self, path, days):
        """Everything of `path` was last written `days` ago."""
        at = NOW - days * DAY
        for directory, _, files in os.walk(path, topdown=False):
            for name in files:
                os.utime(os.path.join(directory, name), (at, at))
            os.utime(directory, (at, at))
        if path.is_file():
            os.utime(path, (at, at))

    def channel(self, name, logical=None, days=30, registered=True):
        directory = self.root / name
        (directory / "dispatch").mkdir(parents=True)
        (directory / "caller-grants").mkdir()
        (directory / "continuation.json").write_text("{}")
        (directory / "dispatch/grant.json").write_text("{}")
        (directory / "stdout.private.jsonl").write_text("private\n")
        if logical is not None:
            (directory / ".configuration-channel.json").write_text(json.dumps(
                {"version": 1, "logical": logical, "channel": name}))
            if registered:
                registry = self.root / ".configuration-channels" / (logical + ".json")
                document = (json.loads(registry.read_text()) if registry.exists()
                            else {"version": 1, "logical": logical, "channels": {}})
                document["channels"][name] = {"logical_key": logical}
                registry.write_text(json.dumps(document))
                self.age(registry, days)
        transcripts = project_directory(self.profile, directory)
        (transcripts / "memory").mkdir(parents=True)
        (transcripts / "00000000-0000-4000-8000-000000000000.jsonl").write_text("private\n")
        self.age(directory, days)
        self.age(transcripts, days)
        return directory, transcripts

    def left(self):
        return sorted(p.name for p in self.root.iterdir() if p.name not in (".configuration-channels", ".retired"))

    def registries(self):
        return sorted(p.name for p in (self.root / ".configuration-channels").iterdir())


class Conversations(Fixture):
    def test_a_conversation_quiet_for_the_period_is_removed_whole(self):
        logical = key("a")
        main, main_transcripts = self.channel(logical, logical)
        side, side_transcripts = self.channel(key("b"), logical)
        (self.root / ".configuration-channels" / (logical + ".no-branch")).touch()
        self.age(self.root / ".configuration-channels" / (logical + ".no-branch"), 30)
        kept, kept_transcripts = self.channel(key("c"), key("c"), days=2)
        (self.root / ".configuration-channels/pool.lock").touch()
        result = self.retention.sweep()
        self.assertEqual((result["conversations"], result["channels"], result["more"]), (1, 2, False))
        self.assertEqual(self.left(), [key("c")])
        self.assertEqual(self.registries(), [key("c") + ".json", "pool.lock"])
        self.assertFalse(main_transcripts.exists() or side_transcripts.exists())
        self.assertTrue(kept_transcripts.exists())
        self.assertEqual(list((self.root / ".retired").iterdir()), [])

    def test_one_recent_channel_keeps_the_whole_conversation(self):
        logical = key("a")
        self.channel(logical, logical)
        recent, _ = self.channel(key("b"), logical, days=30)
        (recent / "dispatch/another.consumed.json").write_text("{}")
        os.utime(recent / "dispatch/another.consumed.json", (NOW - DAY, NOW - DAY))
        self.assertEqual(self.retention.sweep()["conversations"], 0)
        self.assertEqual(self.left(), [key("a"), key("b")])
        self.assertEqual(self.registries(), [logical + ".json"])

    def test_a_channel_with_a_cli_keeps_the_whole_conversation(self):
        logical = key("a")
        self.channel(logical, logical)
        self.channel(key("b"), logical)
        self.pool.entries[key("b")] = object()
        self.assertEqual(self.retention.sweep()["conversations"], 0)
        self.assertEqual(self.left(), [key("a"), key("b")])
        del self.pool.entries[key("b")]
        self.assertEqual(self.retention.sweep()["conversations"], 1)

    def test_a_caller_who_returns_between_the_look_and_the_removal_keeps_everything(self):
        logical = key("a")
        directory, transcripts = self.channel(logical, logical)
        quiet = self.retention.quiet
        calls = []

        def returned(*arguments):
            calls.append(1)
            if len(calls) == 2:
                # The second look is the one under the pool's lock.
                self.assertTrue(self.pool.lock.locked())
                (directory / "continuation.json").write_text("{}")
                os.utime(directory / "continuation.json", (NOW, NOW))
            return quiet(*arguments)
        self.retention.quiet = returned
        self.assertEqual(self.retention.sweep()["conversations"], 0)
        self.assertTrue(directory.exists() and transcripts.exists())
        self.assertEqual(self.registries(), [logical + ".json"])

    def test_a_directory_from_before_the_registry_is_a_conversation_of_its_own(self):
        old, transcripts = self.channel(key("d"))
        young, _ = self.channel(key("e"), days=1)
        self.assertEqual(self.retention.sweep()["conversations"], 1)
        self.assertEqual(self.left(), [key("e")])
        self.assertFalse(transcripts.exists())

    def test_a_channel_its_registry_never_listed_still_belongs_to_its_conversation(self):
        logical = key("a")
        self.channel(logical, logical, days=30)
        self.channel(key("b"), logical, days=1, registered=False)
        self.assertEqual(self.retention.sweep()["conversations"], 0)
        self.assertEqual(self.left(), [key("a"), key("b")])

    def test_what_cannot_be_read_is_kept(self):
        logical = key("a")
        self.channel(logical, logical)
        registry = self.root / ".configuration-channels" / (logical + ".json")
        registry.write_text("{not json")
        self.age(registry, 30)
        broken, _ = self.channel(key("b"), key("b"))
        (broken / ".configuration-channel.json").write_text("[]")
        self.age(broken, 30)
        self.assertEqual(self.retention.sweep()["conversations"], 0)
        self.assertEqual(self.left(), [key("a"), key("b")])

    def test_a_link_is_neither_followed_nor_removed(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        self.age(outside, 30)
        os.symlink(outside, self.root / key("f"))
        os.symlink(outside, self.searches / ("f" * 32))
        os.symlink(outside, project_directory(self.profile, self.root / key("9")))
        self.retention.sweep()
        self.assertTrue((outside / "keep").exists())
        self.assertTrue((self.root / key("f")).is_symlink())

    def test_a_backlog_is_removed_a_batch_at_a_time(self):
        self.retention.batch = 2
        for letter in "abcde":
            self.channel(key(letter), key(letter))
        first = self.retention.sweep()
        self.assertEqual((first["conversations"], first["more"]), (2, True))
        self.retention.sweep()
        last = self.retention.sweep()
        self.assertEqual((last["conversations"], last["more"]), (1, False))
        self.assertEqual(self.left(), [])

    def test_what_a_stopped_relay_left_moved_aside_is_finished(self):
        directory, transcripts = self.channel(key("a"), key("a"))
        (self.root / ".retired").mkdir()
        os.rename(directory, self.root / ".retired" / key("a"))
        (self.root / ".configuration-channels" / (key("a") + ".json")).unlink()
        self.assertEqual(self.retention.sweep()["channels"], 1)
        self.assertFalse(transcripts.exists())
        self.assertEqual(list((self.root / ".retired").iterdir()), [])


class ReturningCaller(unittest.TestCase):
    """The real pool and registry: after removal the conversation is one this relay has not seen."""
    setUp = channels.ChannelTests.setUp
    tearDown = channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool
    completed = channels.ChannelTests.completed

    def old(self, days):
        at = time.time() - days * DAY
        for directory, _, files in os.walk(self.root):
            for name in files:
                os.utime(os.path.join(directory, name), (at, at))
            os.utime(directory, (at, at))

    def test_an_exact_repeat_is_refused_within_the_period_and_served_anew_after_it(self):
        other = {**self.body, 'model': 'sonnet', 'messages': [{'role': 'user', 'content': 'another query'}]}
        with self.pool.lease('tenant', self.body) as session:
            self.completed(session, self.body)
            first = session.directory
        with self.pool.lease('tenant', other) as session:
            self.completed(session, other)
            second = session.directory
        self.assertNotEqual(first, second)
        self.pool.close()
        self.pool = self.new_pool()
        retention = Retention(self.pool, None, self.root / 'profile', 7 * DAY)
        self.old(6)
        self.assertEqual(retention.sweep()['conversations'], 0)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant', self.body):
                self.fail('a repeat within the period ran again')
        self.old(8)
        result = retention.sweep()
        self.assertEqual((result['conversations'], result['channels']), (1, 2))
        self.assertFalse(first.exists() or second.exists())
        with self.pool.lease('tenant', self.body) as session:
            self.assertEqual(session.history, [])
            self.assertFalse(session.failed)
            self.completed(session, self.body)
        with self.assertRaisesRegex(ContractError, '^request_already_consumed$'):
            with self.pool.lease('tenant', self.body):
                self.fail('the new conversation lost its own claim')

    def test_a_conversation_whose_cli_is_up_is_not_removed_however_old_its_files(self):
        with self.pool.lease('tenant', self.body) as session:
            self.completed(session, self.body)
            directory = session.directory
        self.old(30)
        retention = Retention(self.pool, None, self.root / 'profile', 7 * DAY)
        self.assertEqual(retention.sweep()['conversations'], 0)
        self.assertTrue(directory.exists())


class InTheWorker(unittest.TestCase):
    def test_the_workers_upkeep_removes_old_conversations_and_says_so_in_its_audit(self):
        from adapter import Limits
        from native_http import NativeServer
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "state"
            health = SimpleNamespace(failed_health_checks=lambda: [], authorization_revoked=lambda: False)
            server = NativeServer(("127.0.0.1", 0), health, "k" * 40, root, lambda path, body: None,
                                  limits=Limits(models=("claude-sonnet-5-5",), concurrency=1),
                                  retention_seconds=7 * DAY, profile=root.parent / "profile",
                                  search_factory=lambda path, body: None)
            try:
                self.assertGreater(server.retention.due, time.time() + 300)
                old, young = root / "sessions" / key("a"), root / "sessions" / key("b")
                for directory in (old, young, root / "searches" / ("c" * 32)):
                    directory.mkdir()
                    (directory / "continuation.json").write_text("{}")
                at = time.time() - 8 * DAY
                for directory in (old, root / "searches" / ("c" * 32)):
                    os.utime(directory / "continuation.json", (at, at))
                    os.utime(directory, (at, at))
                server.maintain_pool()
                self.assertTrue(old.exists())
                server.retention.due = 0
                # A release holds the relay and compares its grants across the restart.
                server.management_pause.write_text("release")
                server.maintain_pool()
                self.assertTrue(old.exists())
                server.management_pause.unlink()
                server.maintain_pool()
                self.assertFalse(old.exists())
                self.assertTrue(young.exists())
                self.assertEqual(list((root / "searches").iterdir()), [])
                rows = [json.loads(line) for line in (root / "audit.jsonl").read_text().splitlines()]
                row = next(r for r in rows if r["operation"] == "retention")
                self.assertEqual((row["conversations"], row["channels"], row["searches"], row["status"]), (1, 1, 1, 200))
                # Nothing more to remove: no further record until something is.
                server.retention.due = 0
                server.maintain_pool()
                self.assertEqual(sum(r["operation"] == "retention" for r in (
                    json.loads(line) for line in (root / "audit.jsonl").read_text().splitlines())), 1)
            finally:
                server.server_close()

    def test_without_a_period_nothing_is_ever_removed(self):
        from adapter import Limits
        from native_http import NativeServer
        with tempfile.TemporaryDirectory() as temp:
            health = SimpleNamespace(failed_health_checks=lambda: [], authorization_revoked=lambda: False)
            server = NativeServer(("127.0.0.1", 0), health, "k" * 40, Path(temp) / "state", lambda path, body: None,
                                  limits=Limits(models=("claude-sonnet-5-5",), concurrency=1))
            try:
                self.assertIsNone(server.retention)
                server.maintain_pool()
            finally:
                server.server_close()


class Others(Fixture):
    def search(self, name, days):
        directory = self.searches / name
        (directory / "dispatch").mkdir(parents=True)
        (directory / "search.safe.json").write_text("{}")
        transcripts = project_directory(self.profile, directory)
        transcripts.mkdir()
        self.age(directory, days)
        self.age(transcripts, days)
        return directory, transcripts

    def test_old_searches_go_with_their_transcripts_and_a_running_one_stays(self):
        old, old_transcripts = self.search("a" * 32, 8)
        young, _ = self.search("b" * 32, 6)
        running, _ = self.search("c" * 32, 8)
        self.running.append(running)
        (self.searches / "not-a-search").mkdir()
        self.age(self.searches / "not-a-search", 30)
        self.assertEqual(self.retention.sweep()["searches"], 1)
        self.assertEqual(sorted(p.name for p in self.searches.iterdir()), ["b" * 32, "c" * 32, "not-a-search"])
        self.assertFalse(old_transcripts.exists())

    def test_transcripts_whose_directory_is_gone_are_removed_and_others_are_not_touched(self):
        gone = project_directory(self.profile, self.root / key("a"))
        recent = project_directory(self.profile, self.root / key("b"))
        probe = project_directory(self.profile, self.root.parent / "usage-probe")
        for path in (gone, recent, probe):
            path.mkdir()
            (path / "t.jsonl").write_text("private\n")
            self.age(path, 30)
        self.age(recent, 1)
        self.assertEqual(self.retention.sweep()["transcripts"], 1)
        self.assertEqual(sorted(p.name for p in (self.profile / "projects").iterdir()),
                         sorted([recent.name, probe.name]))

    def test_a_directory_a_channel_was_being_prepared_in_is_removed_once_old(self):
        for name, days in ((".prepare-channel-old", 30), (".prepare-channel-new", 1)):
            (self.root / name / key("a")).mkdir(parents=True)
            self.age(self.root / name, days)
        self.assertEqual(self.retention.sweep()["staging"], 1)
        self.assertEqual(self.left(), [".prepare-channel-new"])

    def test_a_pass_runs_when_due_and_a_backlog_continues_at_the_next_call(self):
        clock = [NOW]
        retention = Retention(self.pool, self.searches, self.profile, 7 * DAY, clock=lambda: clock[0],
                              first_after=600, interval=3600, batch=1)
        self.channel(key("a"), key("a"))
        self.channel(key("b"), key("b"))
        self.assertIsNone(retention.maintain())
        clock[0] += 600
        first = retention.maintain()
        self.assertEqual((first["conversations"], first["more"]), (1, True))
        # More is waiting: the next call goes on, without waiting for the interval.
        self.assertEqual(retention.maintain()["conversations"], 1)
        self.assertIsNone(retention.maintain())
        self.assertEqual(self.left(), [])
        clock[0] += 3600
        self.assertIsNotNone(retention.maintain())

    def test_a_period_under_an_hour_is_refused(self):
        with self.assertRaises(ValueError):
            Retention(self.pool, self.searches, self.profile, 60)


if __name__ == "__main__":
    unittest.main()
