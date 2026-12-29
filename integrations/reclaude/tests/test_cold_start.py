"""After a reboot: container, daemon, a fresh heartbeat, then the HTTP worker. Scheduling stays with a person."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import native_service_control as control
import test_native_health as fixtures

FILES = Path(control.__file__).parent / 'cold-start'
EXIT = '203.0.113.7'


class DaemonStart(unittest.TestCase):
    tearDown, write_state = fixtures.NativeHealthTests.tearDown, fixtures.NativeHealthTests.write_state

    def setUp(self):
        fixtures.NativeHealthTests.setUp(self)
        self.root = self.home / 'worker'
        self.root.mkdir()
        self.asked, self.address, self.wall = [], EXIT, time.time()
        for name, value in (('time.sleep', self.sleep), ('time.monotonic', lambda: self.wall),
                            ('subprocess.run', self.run_command)):
            started = patch('native_service_control.' + name, side_effect=value)
            started.start()
            self.addCleanup(started.stop)
        now = patch('native_health.time.time', side_effect=lambda: self.wall)
        now.start()
        self.addCleanup(now.stop)
        # As a reboot leaves it: the last daemon's file, healthy, and no such process.
        self.reboot()

    def reboot(self):
        (self.proc / '42' / 'cmdline').unlink()
        self.state['daemon']['last_alive_at_ms'] = int(self.wall * 1000) - 30_000
        self.state['identities']['claude']['gateway']['last_check_at_ms'] = int(self.wall * 1000) - 30_000
        self.write_state()

    def sleep(self, seconds):
        self.wall += seconds
        self.on_sleep()

    def on_sleep(self):
        """The new daemon's first sync, a moment after its start."""
        if self.state['daemon']['pid'] != 42:
            self.beat()

    def beat(self):
        self.state['identities']['claude']['gateway']['last_check_at_ms'] = int(self.wall * 1000)
        self.state['daemon']['last_alive_at_ms'] = int(self.wall * 1000)
        self.write_state()

    def run_command(self, command, **options):
        self.asked.append((command, options))
        if command[0] == 'curl':
            return subprocess.CompletedProcess(command, 0, self.address + '\n')
        self.assertEqual(command, ['/opt/reclaude-v2.1.3', 'service', 'start'])
        self.state['daemon'].update(pid=77, started_at_ms=int(self.wall * 1000) + 1)
        self.write_state()
        fixtures.daemon_proc(self.home, 77)
        return subprocess.CompletedProcess(command, 0)

    def start(self):
        control.start_daemon(self.root, self.home, 123, '/opt/reclaude-v2.1.3', EXIT, self.proc)

    def starts(self):
        return [options for command, options in self.asked if command[0] != 'curl']

    def test_one_is_started_from_the_right_exit_and_waited_for(self):
        with self.assertRaisesRegex(RuntimeError, 'native_not_ready'):
            control.prepare(self.root, self.home, 123, '127.0.0.1', 0, self.proc)
        before = self.wall
        self.start()
        self.assertGreater(self.wall, before)  # the old file already said healthy
        (options,) = self.starts()
        self.assertEqual({k: options['env'][k] for k in ('HOME', 'RECLAUDE_AUTO_UPDATE', 'TZ')},
                         {'HOME': str(self.home), 'RECLAUDE_AUTO_UPDATE': '0', 'TZ': 'UTC'})
        control.prepare(self.root, self.home, 123, '127.0.0.1', 0, self.proc)

    def test_a_running_one_is_left_alone(self):
        fixtures.daemon_proc(self.home, 42)
        self.start()
        self.assertEqual(self.asked, [])

    def test_two_are_left_to_a_person(self):
        fixtures.daemon_proc(self.home, 42)
        fixtures.daemon_proc(self.home, 43)
        with self.assertRaisesRegex(RuntimeError, 'several_native_daemons'):
            self.start()
        self.assertEqual(self.asked, [])

    def test_nothing_starts_from_another_exit_or_an_unknown_one(self):
        for address in ('198.51.100.9', ''):
            self.address = address
            with self.assertRaisesRegex(RuntimeError, 'exit_not_verified'):
                self.start()
        with self.assertRaisesRegex(RuntimeError, 'exit_not_verified'):
            control.start_daemon(self.root, self.home, 123, '/opt/reclaude-v2.1.3', '', self.proc)
        self.assertEqual(self.starts(), [])

    def test_a_latched_seat_stays_down(self):
        (self.root / 'auth-latch.json').touch()
        with self.assertRaisesRegex(RuntimeError, 'native_not_ready'):
            self.start()
        self.assertEqual(self.asked, [])

    def test_one_that_never_syncs_is_not_waited_for_for_ever_nor_started_twice(self):
        self.on_sleep = lambda: None
        before = self.wall
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, 'native_daemon_not_ready'):
                self.start()
        self.assertEqual(len(self.starts()), 1)
        self.assertLess(self.wall - before, 200)

    def test_one_that_reports_a_refused_account_does_not_let_the_worker_start(self):
        def refused():
            self.state['identities']['claude']['last_error'] = {'kind': 'account_sync_failed', 'detail': 'device_revoked'}
            self.beat()
        self.on_sleep = refused
        with self.assertRaisesRegex(RuntimeError, 'native_device_revoked'):
            self.start()


STAND_IN = '''#!/bin/bash
echo "$(basename "$0") $*" >> "$STAND_IN/log"
case "$(basename "$0") $1" in
  "docker inspect")
    file="$STAND_IN/$4.$([[ $3 == *Running* ]] && echo running || echo sandbox)"
    [ -e "$file" ] && cat "$file";;
  "docker exec") [ ! -e "$STAND_IN/exec-fails" ];;
esac
'''


class SeatStart(unittest.TestCase):
    """The host script, with stand-ins for docker and systemctl."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        for name in ('bin', 'etc', 'run', 'state'):
            (self.temp / name).mkdir()
        for name in ('docker', 'systemctl', 'sleep'):
            path = self.temp / 'bin' / name
            path.write_text(STAND_IN)
            path.chmod(0o755)
        script = (FILES / 'reclaude-seat-start').read_text()
        self.assertEqual(script.count('seq 60'), 1)
        self.script = self.temp / 'script'
        self.script.write_text(script.replace('/etc/reclaude-seats', str(self.temp / 'etc'))
                               .replace('/run/reclaude-seats', str(self.temp / 'run/seats')).replace('seq 60', 'seq 3'))
        self.assertEqual(script.count('/etc/reclaude-seats'), 1)
        example = (FILES / 'seat.env.example').read_text()
        (self.temp / 'etc/100001.env').write_text(example)
        self.settings = dict(line.split('=', 1) for line in example.splitlines() if line and line[0] != '#')
        self.up(self.settings['EGRESS'])
        self.up(self.settings['CONTAINER'], 'ns-1')

    def up(self, name, sandbox=None):
        (self.temp / 'state' / (name + '.running')).write_text('true\n')
        if sandbox:
            (self.temp / sandbox).touch()
            (self.temp / 'state' / (name + '.sandbox')).write_text(str(self.temp / sandbox) + '\n')

    def run_script(self):
        log = self.temp / 'state/log'
        log.unlink(missing_ok=True)
        done = subprocess.run(['bash', self.script, 'reclaude-native-http-100001'], capture_output=True, text=True,
                              env={'PATH': '%s:%s' % (self.temp / 'bin', os.environ['PATH']),
                                   'STAND_IN': str(self.temp / 'state')})
        return done, [line for line in log.read_text().splitlines() if not line.startswith('docker inspect')]

    def test_the_ingress_follows_the_container_and_then_the_daemon_comes(self):
        done, asked = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        ingress = self.settings['INGRESS']
        link = self.temp / 'run/seats' / (ingress + '.netns')
        self.assertEqual(os.readlink(link), str(self.temp / 'ns-1'))
        self.assertEqual([line.split()[:2] for line in asked],
                         [['systemctl', 'stop'], ['systemctl', 'reset-failed'], ['systemctl', 'start'],
                          ['docker', 'exec'], ['docker', 'exec']])
        self.assertEqual(asked[2], 'systemctl start %s.socket' % ingress)
        self.assertIn(' native_service_control.py daemon ', asked[3])
        self.assertIn(' native_service_control.py prepare ', asked[4])
        for line in asked[3:]:
            self.assertIn('-w %(WORK)s %(CONTAINER)s python3' % self.settings, line)

        # The worker alone restarts: the ingress is not touched.
        self.assertEqual([line.split()[0] for line in self.run_script()[1]], ['docker', 'docker'])
        # The container did: it has another namespace.
        self.up(self.settings['CONTAINER'], 'ns-2')
        self.assertEqual(self.run_script()[1][0], 'systemctl stop %s.service' % ingress)
        self.assertEqual(os.readlink(link), str(self.temp / 'ns-2'))

    def test_without_its_container_or_its_exit_nothing_starts(self):
        for name in ('CONTAINER', 'EGRESS'):
            path = self.temp / 'state' / (self.settings[name] + '.running')
            path.write_text('false\n')
            done, asked = self.run_script()
            self.assertNotEqual(done.returncode, 0)
            self.assertIn('not running: ' + self.settings[name], done.stderr)
            self.assertEqual({line.split()[0] for line in asked}, {'sleep'})
            path.write_text('true\n')

    def test_a_failed_daemon_stops_the_worker(self):
        (self.temp / 'state/exec-fails').touch()
        done, asked = self.run_script()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(sum(line.startswith('docker exec') for line in asked), 1)

    def test_the_helper_takes_what_the_script_gives(self):
        asked = self.run_script()[1]
        for line, action in zip(asked[3:], ('daemon', 'prepare')):
            arguments = line.split('native_service_control.py ')[1].split()
            args = control.arguments(arguments)
            self.assertEqual((args.action, str(args.root), str(args.home), str(args.binding), args.host, str(args.port)),
                             (action, self.settings['WORK'] + '/state', '/home/reclaude', self.settings['BINDING'],
                              self.settings['HOST'], self.settings['PORT']))

    def test_no_file_names_a_namespace_or_touches_scheduling(self):
        for path in FILES.iterdir():
            text = path.read_text()
            self.assertNotRegex(text, r'netns/[0-9a-f]{12}')
            self.assertNotRegex(text, r'management-pause|schedulable|docker (start|restart|run)')


if __name__ == '__main__':
    unittest.main()
