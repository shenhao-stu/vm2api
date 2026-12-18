"""Plan usage of this relay's account, read the way its own CLI reads it.

Two sources, never an estimate:

- every turn's ``rate_limit_event`` carries the provider's unified windows;
- ``/usage`` in a CLI of its own. Its dispatch proxy holds no grant, so no model
  request can leave it, and it shares nothing with a caller's conversation.

The windows belong to the whole account: other members and devices move them
too. A reading is therefore dated, and a closed window is acted on only while
its reading is recent.
"""
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid

SOURCES = ('cli_usage', 'turn')
# A reading is acted on for at least this long; a slower sync stretches it to two intervals.
ADMISSION_FRESH_MS = 20 * 60 * 1000
# From here on a window is read more often: the step to "used up" should not wait an interval.
NEAR_LIMIT_PERCENT = 90
# A closed window further away than this is not offered to a pool as a cooldown.
ADMISSION_MAX_SECONDS = 7 * 24 * 60 * 60
PROBE_SECONDS = 75
_KEY = re.compile(r'[a-z][a-z0-9_]{0,63}')
_REPORT_KINDS = {'session': 'five_hour', 'weekly_all': 'seven_day'}
_TURN_KEYS = ('five_hour', 'seven_day')
# The provider reports the Fable weekly window under this name on a Fable turn.
_FABLE_TURN_KEY = 'seven_day_overage_included'


class UsageProbeError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _percent(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100000:
        raise ValueError('invalid_percent')
    return round(float(value), 2)


def windows_from_turn(model, info, now_ms):
    """The windows one turn's rate-limit event states. Unknown shapes give nothing."""
    if not isinstance(info, dict):
        return [], None
    unified = info.get('unifiedWindows')
    found = []
    if isinstance(unified, dict):
        for name, row in unified.items():
            fable = name == _FABLE_TURN_KEY and isinstance(model, str) and model.startswith('claude-fable-')
            if name not in _TURN_KEYS and not fable:
                continue
            try:
                utilization, reset = row['utilization'], row.get('resetsAt')
                if type(utilization) not in (int, float):
                    continue
                if reset is not None and (type(reset) is not int or not 0 < reset <= 253402300799):
                    continue
                found.append({'key': 'seven_day_fable' if fable else name, 'scope': 'Fable' if fable else None,
                              'used_percent': _percent(utilization * 100),
                              'resets_at_ms': None if reset is None else reset * 1000,
                              'observed_at_ms': now_ms, 'source': 'turn'})
            except (KeyError, TypeError, ValueError):
                continue
    overage = None
    if info.get('isUsingOverage') is True or info.get('overageStatus') == 'allowed':
        overage = True
    elif info.get('overageStatus') == 'rejected':
        overage = False
    return found, overage


def windows_from_report(report, now_ms):
    """The windows of a ``/usage`` report. A malformed report is refused whole."""
    limits = report['rate_limits']['limits']
    if not isinstance(limits, list) or not 0 < len(limits) <= 16:
        raise ValueError('invalid_limits')
    found, seen = [], set()
    for row in limits:
        kind, scope = row['kind'], None
        if kind in _REPORT_KINDS:
            key = _REPORT_KINDS[kind]
        elif kind == 'weekly_scoped':
            scope = row['scope']['model']['display_name']
            if not isinstance(scope, str) or not 0 < len(scope) <= 40:
                raise ValueError('invalid_scope')
            key = 'seven_day_' + re.sub(r'[^a-z0-9]+', '_', scope.lower()).strip('_')
        else:
            continue  # a window this relay does not know yet is left out, not guessed
        if not _KEY.fullmatch(key) or key in seen:
            raise ValueError('invalid_window')
        seen.add(key)
        reset = row.get('resets_at')
        if reset is not None:
            if not isinstance(reset, str):
                raise ValueError('invalid_reset')
            date = datetime.fromisoformat(reset.replace('Z', '+00:00'))
            if date.tzinfo is None:
                raise ValueError('missing_timezone')
            reset = int(date.timestamp() * 1000)
        found.append({'key': key, 'scope': scope, 'used_percent': _percent(row['percent']),
                      'resets_at_ms': reset, 'observed_at_ms': now_ms, 'source': 'cli_usage'})
    # Plans without a five-hour limit omit the session row entirely. The
    # account-wide weekly window is still required. A report replaces the
    # previous set, so an obsolete session limit cannot block this plan.
    if 'seven_day' not in seen:
        raise ValueError('incomplete_report')
    extra = report['rate_limits'].get('extra_usage')
    overage = extra.get('is_enabled') if isinstance(extra, dict) else None
    return found, overage if type(overage) is bool else None


class UsageStore:
    """The latest reading of each window, kept across worker restarts."""

    def __init__(self, path, interval_seconds=600, clock=time.time):
        self.path, self.interval, self.clock = Path(path), interval_seconds, clock
        self.lock = threading.Lock()
        self.windows = {}
        self.overage = None
        self.overage_at_ms = None
        self.sync = {'last_attempt_at_ms': None, 'last_success_at_ms': None, 'last_error': None,
                     'last_duration_ms': None, 'in_progress': False}
        try:
            saved = json.loads(self.path.read_text())
            now_ms = int(self.clock() * 1000)
            for row in saved['windows']:
                if (_KEY.fullmatch(row['key']) and row['source'] in SOURCES
                        and type(row['observed_at_ms']) is int and 0 < row['observed_at_ms'] <= now_ms + 10000
                        and (row['resets_at_ms'] is None or type(row['resets_at_ms']) is int)):
                    self.windows[row['key']] = {
                        'key': row['key'], 'scope': row.get('scope') if isinstance(row.get('scope'), str) else None,
                        'used_percent': _percent(row['used_percent']), 'resets_at_ms': row['resets_at_ms'],
                        'observed_at_ms': row['observed_at_ms'], 'source': row['source']}
            if type(saved.get('overage')) is bool and type(saved.get('overage_at_ms')) is int:
                self.overage, self.overage_at_ms = saved['overage'], saved['overage_at_ms']
            for key in ('last_attempt_at_ms', 'last_success_at_ms'):
                if type(saved.get('sync', {}).get(key)) is int:
                    self.sync[key] = saved['sync'][key]
        except (OSError, ValueError, KeyError, TypeError):
            self.windows = {}

    def _save(self):
        data = {'windows': list(self.windows.values()), 'overage': self.overage,
                'overage_at_ms': self.overage_at_ms,
                'sync': {k: self.sync[k] for k in ('last_attempt_at_ms', 'last_success_at_ms')}}
        name = None
        try:
            with tempfile.NamedTemporaryFile('w', dir=self.path.parent, delete=False) as tmp:
                name = tmp.name
                json.dump(data, tmp, allow_nan=False)
            os.replace(name, self.path)
        except (OSError, ValueError):
            # The reading stays in memory; only its survival of a restart is lost.
            if name:
                Path(name).unlink(missing_ok=True)

    def observe_turn(self, model, info):
        """Called from a session's reader thread; it never raises into the stream."""
        try:
            now_ms = int(self.clock() * 1000)
            found, overage = windows_from_turn(model, info, now_ms)
            if not found and overage is None:
                return
            with self.lock:
                for row in found:
                    self.windows[row['key']] = row
                if overage is not None:
                    self.overage, self.overage_at_ms = overage, now_ms
                self._save()
        except Exception:
            pass

    def observe_report(self, report):
        now_ms = int(self.clock() * 1000)
        found, overage = windows_from_report(report, now_ms)
        with self.lock:
            # A report is the whole picture: a window it no longer lists is gone.
            self.windows = {row['key']: row for row in found}
            if overage is not None:
                self.overage, self.overage_at_ms = overage, now_ms
            self._save()

    def sync_started(self):
        with self.lock:
            self.sync.update(in_progress=True, last_attempt_at_ms=int(self.clock() * 1000))

    def sync_finished(self, error, duration_ms):
        with self.lock:
            self.sync.update(in_progress=False, last_error=error, last_duration_ms=duration_ms)
            if error is None:
                self.sync['last_success_at_ms'] = int(self.clock() * 1000)
            self._save()

    def observation_ages(self):
        """Seconds since the newest and the oldest window were read, or (None, None)."""
        now_ms = int(self.clock() * 1000)
        with self.lock:
            times = [row['observed_at_ms'] for row in self.windows.values()]
        if not times:
            return None, None
        return (now_ms - max(times)) / 1000, (now_ms - min(times)) / 1000

    def trusted_ms(self):
        """How long one reading counts as current: it must outlast the wait for the next one."""
        return max(2 * self.interval * 1000, ADMISSION_FRESH_MS) if self.interval else ADMISSION_FRESH_MS

    def near_limit(self):
        """Some window is nearly or fully used, has not reset, and nothing lets the account run past it."""
        now_ms = int(self.clock() * 1000)
        with self.lock:
            return self.overage is not True and any(
                row['used_percent'] >= NEAR_LIMIT_PERCENT
                and (row['resets_at_ms'] is None or row['resets_at_ms'] > now_ms)
                for row in self.windows.values())

    def reset_passed(self):
        """Some window's reset time has gone by since it was read: what is held describes the old window."""
        now_ms = int(self.clock() * 1000)
        with self.lock:
            return any(row['resets_at_ms'] is not None and row['resets_at_ms'] <= now_ms
                       for row in self.windows.values())

    def seconds_to_reset(self):
        """Seconds until the next window resets, or None when no reset is ahead."""
        now_ms = int(self.clock() * 1000)
        with self.lock:
            ahead = [row['resets_at_ms'] - now_ms for row in self.windows.values()
                     if row['resets_at_ms'] is not None and row['resets_at_ms'] > now_ms]
        return min(ahead) / 1000 if ahead else None

    def snapshot(self):
        now_ms = int(self.clock() * 1000)
        with self.lock:
            rows = [dict(row) for row in self.windows.values()]
            sync = {'interval_seconds': self.interval, **self.sync}
            overage = self.overage
        if not rows:
            return {'observed_at_ms': None, 'stale': True, 'source': None, 'windows': [],
                    'extra_usage': None, 'sync': sync}
        newest = max(rows, key=lambda row: row['observed_at_ms'])
        limit = self.trusted_ms()
        stale = (now_ms - newest['observed_at_ms'] > limit
                 or any(row['resets_at_ms'] is not None and row['resets_at_ms'] <= now_ms for row in rows))
        order = {'five_hour': 0, 'seven_day': 1}
        rows.sort(key=lambda row: (order.get(row['key'], 2), row['key']))
        return {'observed_at_ms': newest['observed_at_ms'], 'stale': stale, 'source': newest['source'],
                'windows': rows, 'extra_usage': None if overage is None else {'is_enabled': overage},
                'sync': sync}

    def closed_window(self, model):
        """The window that would refuse a new turn for this model right now.

        Only a current reading at or over its limit with the reset still ahead
        counts, and only when extra usage is known to be off. A window does not
        empty before its reset, so the reading holds for as long as readings are
        trusted at all. Returns (key, reset_at_seconds) or None. Nothing is
        dispatched to find out.
        """
        now_ms = int(self.clock() * 1000)
        trusted = self.trusted_ms()
        with self.lock:
            if self.overage is not False or self.overage_at_ms is None:
                return None
            if now_ms - self.overage_at_ms > 24 * 3600 * 1000:
                return None
            closed = []
            for row in self.windows.values():
                reset = row['resets_at_ms']
                if row['scope'] is not None and not (
                        isinstance(model, str) and model.startswith('claude-' + row['scope'].lower() + '-')):
                    continue
                if (row['used_percent'] >= 100 and reset is not None and reset > now_ms
                        and reset - now_ms <= ADMISSION_MAX_SECONDS * 1000
                        and 0 <= now_ms - row['observed_at_ms'] <= trusted):
                    closed.append((reset, row['key']))
        if not closed:
            return None
        reset, key = max(closed)  # the window that stays closed longest decides
        return key, reset // 1000


def _stop(process):
    if process is None or process.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def _cli_exit_code(root):
    """Classify the private probe in place. No diagnostic text leaves its directory."""
    try:
        with (root / 'stderr.private.log').open('rb') as log:
            size = log.seek(0, 2)
            log.seek(max(0, size - 8192))
            tail = log.read(8192)
    except OSError:
        return 'usage_probe_cli_exited'
    for line in tail.lower().splitlines():
        if b'organization' in line and re.search(
                rb'\b(?:http|status(?:\s+code)?)(?:\s+|\s*[:=]\s*)429\b', line):
            return 'usage_probe_rate_limited'
    return 'usage_probe_cli_exited'


def probe(command, environment, dispatch_proxy, root, model, timeout=PROBE_SECONDS):
    """Ask a CLI of its own for ``/usage`` and return its report.

    The CLI runs in a private directory with the relay's usual environment and a
    dispatch proxy that never receives a grant: a model request would be refused
    by the proxy, and the probe fails if the proxy counted even an attempt.
    """
    root = Path(root)
    shutil.rmtree(root, ignore_errors=True)
    (root / 'dispatch').mkdir(mode=0o700, parents=True)
    session = str(uuid.uuid4())
    home = Path(environment['HOME']) / '.rec'
    proxy = cli = None
    try:
        try:
            port = json.loads((home / 'state.json').read_text())['daemon']['port']
        except (OSError, ValueError, KeyError, TypeError):
            raise UsageProbeError('usage_probe_daemon_unknown') from None
        if type(port) is not int or not 0 < port < 65536:
            raise UsageProbeError('usage_probe_daemon_unknown')
        with (root / 'dispatch/stderr.private.log').open('ab') as log:
            proxy = subprocess.Popen(
                [str(dispatch_proxy), '--listen', '127.0.0.1:0', '--directory', str(root / 'dispatch'),
                 '--session', session, '--upstream', '127.0.0.1:%d' % port,
                 '--ca', str(home / 'ca.pem'), '--ca-key', str(home / 'ca.key')],
                stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True)
        if not select.select([proxy.stdout], [], [], 5)[0]:
            raise UsageProbeError('usage_probe_proxy_not_ready')
        ready = json.loads(proxy.stdout.readline() or '{}')
        if not re.fullmatch(r'127\.0\.0\.1:[0-9]+', ready.get('listen', '')):
            raise UsageProbeError('usage_probe_proxy_not_ready')
        address = 'http://' + ready['listen']
        settings = {'env': {key: address for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy')}}
        argv = [*command, '--settings', json.dumps(settings), '--strict-mcp-config',
                '--mcp-config', json.dumps({'mcpServers': {}}), '--tools', '', '--model', model,
                '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                '--session-id', session, '-p']
        env = {**environment, 'CLAUDE_CODE_MAX_RETRIES': '0', 'ENABLE_CLAUDEAI_MCP_SERVERS': 'false'}
        with (root / 'stderr.private.log').open('ab') as log:
            cli = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=log, text=True, start_new_session=True)
        cli.stdin.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '/usage'}}) + '\n')
        cli.stdin.flush()
        report = None
        deadline = time.monotonic() + timeout
        while report is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageProbeError('usage_probe_timeout')
            if not select.select([cli.stdout], [], [], min(remaining, 1))[0]:
                if cli.poll() is not None:
                    raise UsageProbeError(_cli_exit_code(root))
                continue
            line = cli.stdout.readline()
            if not line:
                raise UsageProbeError(_cli_exit_code(root))
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if isinstance(event.get('usage_report'), dict) and event.get('session_id') == session:
                report = event['usage_report']
            elif event.get('type') == 'result':
                raise UsageProbeError('usage_probe_no_report')
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    address + '/healthz', timeout=3) as response:
                stats = json.load(response)
        except (OSError, ValueError):
            raise UsageProbeError('usage_probe_proxy_unreadable') from None
        if stats.get('upstream_attempts') != 0 or stats.get('denied') != 0:
            # Nothing may ever be dispatched for a reading; such a report is not used.
            raise UsageProbeError('usage_probe_dispatch_seen')
        return report
    except (OSError, ValueError) as exc:
        raise UsageProbeError('usage_probe_' + type(exc).__name__) from None
    finally:
        if cli is not None:
            try:
                cli.stdin.close()
            except OSError:
                pass
            try:
                cli.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        _stop(cli)
        _stop(proxy)
        # The CLI keeps a transcript of every session; a reading leaves none behind.
        for path in (Path(environment['HOME']) / '.rec/claude/accounts').glob(
                '*/config/projects/*/' + session + '.jsonl'):
            try:
                path.unlink()
            except OSError:
                pass
        shutil.rmtree(root, ignore_errors=True)


class UsageSync(threading.Thread):
    """Read ``/usage`` when the last reading is old, or when an operator asks.

    A reading starts a CLI, so it waits while launches are paused, while the
    relay is not ready, and while memory is short. A failure is retried later;
    it never touches a caller's request.
    """

    def __init__(self, store, run_probe, ready, request_file, interval_seconds, clock=time.monotonic):
        super().__init__(daemon=True)
        self.store, self.run_probe, self.ready = store, run_probe, ready
        self.request_file, self.interval, self.clock = Path(request_file), interval_seconds, clock
        self.stopped = threading.Event()
        self.next_at = clock() + 20
        self.guard = threading.Lock()

    def pace(self):
        """Seconds between readings: a third of the interval while a window is nearly used up.

        Other members of the account use the same windows, so the step from
        nearly full to full is seen here only by reading.
        """
        interval = self.interval or 600
        return max(300, interval / 3) if self.store.near_limit() else interval

    def until_next(self, *, rate_limited=False):
        """Seconds to wait after a reading: one pace, or less when a window resets before that."""
        wait = (self.interval or 600) if rate_limited else self.pace()
        reset = self.store.seconds_to_reset()
        return wait if reset is None else max(60, min(wait, reset + 30))

    def due(self):
        """An operator's request always; otherwise only when the windows are getting old.

        Turns keep the account windows current while there is traffic, so a busy
        relay starts no CLI for this. A reading is taken when nothing was observed
        for one pace, when some window (a model-scoped one no turn reports) was
        last read two intervals ago, or when a window has passed its reset.
        """
        if self.request_file.exists():
            return True
        if not self.interval or self.clock() < self.next_at:
            return False
        newest, oldest = self.store.observation_ages()
        return (newest is None or newest >= self.pace() or oldest >= 2 * self.interval
                or self.store.reset_passed())

    def run_once(self):
        """One reading; returns its error code or None. Safe to call concurrently."""
        if not self.guard.acquire(False):
            return 'usage_probe_busy'
        requested = self.request_file.exists()
        try:
            if not self.ready():
                self.next_at = self.clock() + 60
                return 'usage_probe_relay_not_ready'
            started = time.monotonic()
            self.store.sync_started()
            error = None
            try:
                self.store.observe_report(self.run_probe())
            except UsageProbeError as exc:
                error = exc.code
            except (KeyError, TypeError, ValueError, AttributeError):
                error = 'usage_probe_invalid_report'
            except Exception as exc:  # a reading must never take the worker down
                error = 'usage_probe_' + type(exc).__name__
            self.store.sync_finished(error, round((time.monotonic() - started) * 1000))
            if error is None:
                delay = self.until_next()
            elif error == 'usage_probe_rate_limited':
                # A rejected organization sync is not an account window. Avoid
                # accelerating automatic reads while the server throttles us.
                delay = max(120, self.until_next(rate_limited=True))
            else:
                delay = max(120, (self.interval or 600) / 4)
            self.next_at = self.clock() + delay
            return error
        finally:
            if requested:
                self.request_file.unlink(missing_ok=True)
            self.guard.release()

    def run(self):
        while not self.stopped.wait(2):
            try:
                if self.due():
                    self.run_once()
            except Exception:
                self.next_at = self.clock() + 120
