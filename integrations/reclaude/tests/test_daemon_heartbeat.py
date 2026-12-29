"""A daemon that died or hangs leaves `running: true, healthy: true` behind. It is not ready.

2026-12-29, read-only on eight seats: health only read what the daemon had last written. An
hour after the last heartbeat, and with no such process left, `/healthz` still answered 200,
turns were sent and `prepare` let the worker start.
"""
import http.client
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import native_bridge_session as native
import native_http
import test_native_configuration_channels as channels
import test_native_health as fixtures
import test_provider_refusal_closes_session as refusals
from native_health import HEARTBEAT_LIMIT_SECONDS, NativeHealth
from native_service_control import prepare
from test_no_visible_output import StoppedProxy

STALE = "native_daemon_stale"
NOW = 1793480000.0


class Heartbeat(unittest.TestCase):
    tearDown, write_state = fixtures.NativeHealthTests.tearDown, fixtures.NativeHealthTests.write_state

    def setUp(self):
        fixtures.NativeHealthTests.setUp(self)
        self.wall, self.monotonic = NOW, 1000.0
        clock = patch("native_health.time.time", side_effect=lambda: self.wall)
        clock.start()
        self.addCleanup(clock.stop)
        self.beat()
        self.health = self.reader()

    def reader(self, **options):
        return NativeHealth(self.home, 123, clock=lambda: self.monotonic, **options)

    def beat(self, alive=None, gateway=None):
        self.state["daemon"]["last_alive_at_ms"] = int((self.wall if alive is None else alive) * 1000)
        self.state["identities"]["claude"]["gateway"]["last_check_at_ms"] = int(
            (self.wall if gateway is None else gateway) * 1000)
        self.write_state()

    def later(self, seconds):
        self.wall += seconds
        self.monotonic += seconds

    def test_three_missed_minutes_are_waited_for_and_four_are_not(self):
        self.assertGreaterEqual(HEARTBEAT_LIMIT_SECONDS, 4 * 60)
        self.assertEqual(self.health.failed_health_checks(), [])
        self.later(HEARTBEAT_LIMIT_SECONDS)
        self.assertEqual(self.health.failed_health_checks(), [])
        self.assertFalse(self.health.dispatch_blocked())
        self.later(1)
        for health in (self.health, self.reader()):  # the worker's own reading, and one that reads once
            self.assertEqual(health.failed_health_checks(), [STALE])
            self.assertTrue(health.dispatch_blocked())
        self.beat()
        self.assertEqual(self.health.failed_health_checks(), [])

    def test_either_of_the_two_stamps_may_stop(self):
        old = NOW - HEARTBEAT_LIMIT_SECONDS - 1
        for stamps in (dict(alive=old), dict(gateway=old)):
            self.beat(**stamps)
            self.assertEqual(self.reader().failed_health_checks(), [STALE], stamps)

    def test_a_daemon_that_has_just_started_counts_from_its_start(self):
        # The file still holds the previous daemon's stamps, or none yet.
        self.state["daemon"]["started_at_ms"] = int(NOW * 1000)
        self.beat(alive=NOW - 86400, gateway=NOW - 86400)
        self.assertEqual(self.reader().failed_health_checks(), [])
        del self.state["daemon"]["last_alive_at_ms"]
        self.write_state()
        health = self.reader()
        self.assertEqual(health.failed_health_checks(), [])
        self.later(HEARTBEAT_LIMIT_SECONDS + 1)
        self.assertEqual(health.failed_health_checks(), [STALE])

    def test_a_state_without_any_heartbeat_is_not_alive(self):
        for value in (None, "1793480000000", True, 1793480000000.5):
            self.state["daemon"]["last_alive_at_ms"] = value
            self.write_state()
            self.assertEqual(self.reader().failed_health_checks(), [STALE], value)

    def test_a_wall_clock_that_jumps_does_not_take_a_live_seat_down(self):
        self.assertEqual(self.health.failed_health_checks(), [])
        for jump in (7200, -86400):
            self.later(30)
            self.wall += jump
            self.assertEqual(self.health.failed_health_checks(), [], jump)
            self.later(30)
            self.beat()
            self.assertEqual(self.health.failed_health_checks(), [], jump)
            # The next heartbeat is written just before the clock is set, and read just after.
            self.later(60)
            self.beat()
            self.wall += jump
            self.assertEqual(self.health.failed_health_checks(), [], jump)

    def test_a_clock_set_back_does_not_keep_a_dead_daemon_alive_in_the_worker(self):
        self.assertEqual(self.health.failed_health_checks(), [])
        self.wall -= 86400
        self.later(HEARTBEAT_LIMIT_SECONDS + 1)
        self.assertEqual(self.health.failed_health_checks(), [STALE])

    def test_a_beat_written_long_ago_is_not_fresh_because_it_is_new_to_the_reader(self):
        self.assertEqual(self.health.failed_health_checks(), [])
        self.later(1000)
        self.beat(alive=self.wall - 300, gateway=self.wall - 300)
        self.assertEqual(self.health.failed_health_checks(), [STALE])

    def test_the_process_must_be_there_alive_and_a_daemon(self):
        health = self.reader(proc=self.proc)
        self.assertEqual(health.failed_health_checks(), [])
        cases = {"zombie": (), "another program": ("/usr/sbin/other", "_daemon"),
                 "the worker": ("/usr/bin/python3", "native_http.py", "--reclaude", "/opt/native/reclaude"),
                 "the CLI launcher": ("/opt/native/reclaude", "--org", "1", "cli")}
        for name, argv in cases.items():
            fixtures.daemon_proc(self.home, argv=argv)
            self.assertEqual(health.failed_health_checks(), [STALE], name)
            self.assertTrue(health.dispatch_blocked(), name)
        fixtures.daemon_proc(self.home, argv=("/opt/native/reclaude", "service", "run"))
        self.assertEqual(health.failed_health_checks(), [])
        for pid in (43, 0, None, "42"):
            self.state["daemon"]["pid"] = pid
            self.write_state()
            self.assertEqual(health.failed_health_checks(), [STALE], pid)

    def test_a_reader_outside_the_container_goes_by_the_heartbeat_alone(self):
        # A PID in the file belongs to the container; on the host it is another process, or none.
        self.state["daemon"]["pid"] = 999999
        self.write_state()
        self.assertEqual(self.reader().failed_health_checks(), [])

    def test_prepare_does_not_start_a_worker_on_what_a_dead_daemon_left(self):
        root = self.home / "seat"
        root.mkdir()
        prepare(root, self.home, 123, "127.0.0.1", 0, self.proc)
        fixtures.daemon_proc(self.home, argv=())
        with self.assertRaisesRegex(RuntimeError, "native_not_ready"):
            prepare(root, self.home, 123, "127.0.0.1", 0, self.proc)
        fixtures.daemon_proc(self.home)
        self.later(3600)
        with self.assertRaisesRegex(RuntimeError, "native_not_ready"):
            prepare(root, self.home, 123, "127.0.0.1", 0, self.proc)

    def test_no_grant_is_written_when_the_daemon_dies_after_admission(self):
        health = self.reader(proc=self.proc)
        self.assertEqual(health.failed_health_checks(), [])
        fixtures.daemon_proc(self.home, argv=())
        session = SimpleNamespace(dispatch_proxy=True, dispatch_process=Mock(poll=Mock(return_value=None)),
                                  dispatch_blocked=health.dispatch_blocked)
        with self.assertRaisesRegex(native.ContractError, "native_account_not_ready_no_dispatch"):
            native.Session.authorize_dispatch(session)
        self.assertFalse(hasattr(session, "last_grant_id"))

    def test_the_worker_looks_for_the_process(self):
        argv = ["native_http", "--home", str(self.home), "--root", str(self.home), "--key-file", "unused",
                "--dispatch-proxy", "unused", "--binding", "123", "--org", "1", "--model", "fixture"]
        with (patch("sys.argv", argv), patch.object(native_http, "load_relay_key", return_value="fixture"),
              patch.object(native_http, "NativeServer", side_effect=RuntimeError("built")) as server):
            with self.assertRaisesRegex(RuntimeError, "built"):
                native_http.main()
        self.assertEqual(str(server.call_args.args[1].proc), "/proc")


class GrantTime(unittest.TestCase):
    """The daemon dies after the request was admitted and before its one model request is granted."""
    setUp, tearDown = channels.ChannelTests.setUp, channels.ChannelTests.tearDown
    new_pool = channels.ChannelTests.new_pool

    def turn(self, blocked):
        with self.pool.lease("tenant-a", self.body) as session:
            session.prepare = lambda: None
            session.dispatch_process = StoppedProxy()
            session.dispatch_blocked = lambda: blocked
            (session.directory / "dispatch").mkdir(exist_ok=True)

            def dispatch(_):
                session.authorize_dispatch()
                raise native.ContractError("fixture_granted")

            session.dispatch_user_input = dispatch
            try:
                list(session.request(self.body))
            except native.ContractError as error:
                return session.directory / "dispatch", str(error)

    def test_the_caller_may_send_it_again_and_only_then_is_it_granted(self):
        dispatch, code = self.turn(blocked=True)
        self.assertEqual(code, "native_account_not_ready_no_dispatch")
        self.assertEqual(native_http.failure_status(native.ContractError(code), code), 503)
        self.assertEqual(list(dispatch.glob("*grant*")) + list(dispatch.glob("*.consumed.json")), [])
        dispatch, code = self.turn(blocked=False)
        self.assertEqual(code, "fixture_granted")
        self.assertTrue((dispatch / "grant.json").exists())


class Served(unittest.TestCase):
    """New requests are refused before anything starts; a turn already running goes on."""
    start, stop, tearDown = refusals.OverHttp.start, refusals.OverHttp.stop, refusals.OverHttp.tearDown
    body, post, audit = refusals.OverHttp.body, refusals.OverHttp.post, refusals.OverHttp.audit

    def setUp(self):
        refusals.OverHttp.setUp(self)
        self.failed = []
        self.health.failed_health_checks = lambda: list(self.failed)

    def test_health_and_new_turns_say_not_ready_and_nothing_is_started(self):
        self.failed = [STALE]
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        self.assertEqual((response.status, json.loads(response.read())["failed"]), (503, [STALE]))
        status, document = self.post(self.body())
        self.assertEqual((status, document["error"]["code"]), (503, "native_not_ready"))
        self.assertEqual(self.created, [])
        self.assertEqual((self.audit()[-1]["attempts"], self.audit()[-1]["readiness_failures"]), (0, [STALE]))
        self.failed = []
        self.assertEqual(self.post(self.body())[0], 200)

    def test_a_turn_already_running_is_answered_and_accounted_for(self):
        session = str(refusals.uuid.uuid4())
        self.assertEqual(self.post(self.body(session))[0], 200)
        self.created[0].wait = threading.Event()
        answers = []
        body = self.body(session)
        body["messages"] += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}]
        caller = threading.Thread(target=lambda: answers.append(self.post(body)))
        caller.start()
        while self.server.active_requests == 0 or len(list(self.root.rglob("*.consumed.json"))) < 2:
            native_http.time.sleep(0.01)
        self.failed = [STALE]
        self.assertEqual(self.post(self.body())[0], 503)
        self.created[0].wait.set()
        caller.join(5)
        self.assertEqual(answers[0][0], 200)
        self.assertIn(b"message_stop", answers[0][1])
        done = [row for row in self.audit() if row["status"] == 200][-1]
        self.assertTrue(done["complete"])
        self.assertTrue(done["usage"])


if __name__ == "__main__":
    unittest.main()
