"""Rolling figures of what this relay served, taken from its own audit records.

Bounded numbers only: no request content, no identifiers. The window is the
last hour, or the last day while the hour holds too few requests to mean much.
"""
from collections import Counter, deque
import json
from pathlib import Path
import threading
import time

HOUR, DAY = 3600, 86400
MINIMUM_FOR_HOUR = 20


def _number(value):
    return value if type(value) in (int, float) and value >= 0 else None


def _percentile(values, share):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * share))]


class PerformanceWindow:
    def __init__(self, clock=time.time, capacity=6000):
        self.clock = clock
        self.rows = deque(maxlen=capacity)
        self.lock = threading.Lock()

    def add(self, record):
        """Keep the few numbers of one finished model request."""
        try:
            if record.get('operation') != 'messages' or record.get('replayed'):
                return
            at, status = float(record['at']), record.get('status')
            if type(status) is not int:
                return
            usage = record.get('usage') if isinstance(record.get('usage'), dict) else {}
            reused = record.get('native_cli_reused')
            row = (at, status, record.get('error') if isinstance(record.get('error'), str) else None,
                   reused if type(reused) is bool else None,
                   _number(record.get('first_event_ms')), _number(record.get('first_content_ms')),
                   _number(usage.get('input_tokens')) or 0, _number(usage.get('cache_read_input_tokens')) or 0,
                   _number(usage.get('cache_creation_input_tokens')) or 0, _number(usage.get('output_tokens')) or 0)
        except (KeyError, TypeError, ValueError):
            return
        with self.lock:
            self.rows.append(row)

    def seed(self, path, limit_bytes=4 * 1024 * 1024):
        """Start from the audit log's tail, so a restart does not blank the figures."""
        try:
            with Path(path).open('rb') as file:
                file.seek(max(0, file.seek(0, 2) - limit_bytes))
                lines = file.read().decode('utf-8', errors='replace').splitlines()[1:]
        except OSError:
            return
        since = self.clock() - DAY
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict) and float(record.get('at', 0)) >= since:
                    self.add(record)
            except (ValueError, TypeError):
                continue

    def snapshot(self):
        now = self.clock()
        with self.lock:
            rows = [row for row in self.rows if now - row[0] <= DAY]
        hour = [row for row in rows if now - row[0] <= HOUR]
        window, rows = (HOUR, hour) if len(hour) >= MINIMUM_FOR_HOUR else (DAY, rows)
        succeeded = [row for row in rows if row[1] == 200]
        # A caller that went away is neither a success nor a relay failure.
        failed = [row for row in rows if row[1] >= 400 and row[1] != 499]
        prompt = sum(row[6] + row[7] + row[8] for row in succeeded)
        launched = [row for row in succeeded if row[3] is not None]
        cold = sum(1 for row in launched if row[3] is False)
        first_event = [row[4] for row in succeeded if row[4] is not None]
        return {
            'window_seconds': window, 'requests': len(rows), 'succeeded': len(succeeded), 'failed': len(failed),
            'errors': [{'code': code, 'count': count} for code, count in
                       Counter(row[2] or 'status_%d' % row[1] for row in failed).most_common(5)],
            'cache_read_ratio': round(sum(row[7] for row in succeeded) / prompt, 4) if prompt else None,
            'first_event_ms_p50': _percentile(first_event, 0.5),
            'first_event_ms_p90': _percentile(first_event, 0.9),
            'first_text_ms_p50': _percentile([row[5] for row in succeeded if row[5] is not None], 0.5),
            'cold_starts': cold,
            'warm_reuse_ratio': round(1 - cold / len(launched), 4) if launched else None,
            'input_tokens': int(prompt), 'output_tokens': int(sum(row[9] for row in succeeded)),
        }
