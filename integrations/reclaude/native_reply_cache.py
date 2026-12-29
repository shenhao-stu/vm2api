"""Answer an identical caller request again without a second model dispatch.

A caller that loses its connection, hedges with a non-streaming twin, or retries
a turn that already completed sends the very same history a second time. The
native channel correctly refuses to run a paid turn twice. Replaying the answer
it already produced keeps that guarantee and lets the caller continue.

Only a completed turn is kept, for a short time, scoped to the authenticated
tenant and caller session. The HTTP handler checks for a
policy closure before serving anything from this cache. A replay reports zero usage: nothing was
dispatched for it.

How long an answer is kept is a matter of time, not of how many came after it:
one caller session runs many threads at once, and a count small enough for a
single thread drops an answer within seconds of a busy one. Bytes bound what a
session and the whole cache may hold.
"""

import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time

# Refusals of a request this relay already ran. Only a turn that completed has a
# stored answer, whichever of these its repeat is refused with (the last one is
# the refusal after an answer that left its channel no resume point).
REPLAYABLE = frozenset({"request_already_consumed", "native_request_in_flight_no_replay",
                        "native_request_consumed_no_replay"})
ZERO_USAGE = {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
}
_DIGEST = re.compile(r"[0-9a-f]{64}")


def without_usage(event):
    """The same event, reporting that this response consumed nothing."""
    if event.get("type") == "message_start":
        return {**event, "message": {**event["message"], "usage": dict(ZERO_USAGE)}}
    if event.get("type") == "message_delta":
        return {**event, "usage": dict(ZERO_USAGE)}
    return event


class ReplyCache:
    def __init__(self, root, ttl_seconds=1800, per_scope=1024, max_bytes=4 << 20,
                 max_waiters=3, clock=time.time, scope_bytes=128 << 20, total_bytes=1 << 30):
        self.root = Path(root)
        self.ttl_seconds, self.per_scope, self.max_bytes = ttl_seconds, per_scope, max_bytes
        self.scope_bytes, self.total_bytes = scope_bytes, total_bytes
        self.max_waiters, self.clock = max_waiters, clock
        self.lock = threading.Lock()
        self.running = {}
        self.accounts = {}  # of each running request, the account it began on
        self.waiting = set()

    def path(self, scope, request):
        if not (isinstance(scope, str) and isinstance(request, str)
                and _DIGEST.fullmatch(scope) and _DIGEST.fullmatch(request)):
            return None
        return self.root / scope / (request + ".json")

    def store(self, scope, request, model, message, events, *, config=None):
        """Keep one completed answer. Returns whether it was kept."""
        path = self.path(scope, request)
        if path is None or not isinstance(message, dict) or message.get("stop_reason") is None:
            return False
        payload = {"at": self.clock(), "model": model, "message": message, "events": events}
        if config is not None:
            payload["config"] = config
        document = json.dumps(payload)
        if len(document) > self.max_bytes:
            return False
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".reply-")
            with os.fdopen(handle, "w") as file:
                file.write(document)
            with self.lock:
                os.replace(temporary, path)
                self.prune(path.parent, newest=path)
        except OSError:
            return False
        return True

    def prune(self, directory, *, newest=None):
        """Drop expired answers; of the rest keep the newest that fit one caller session.

        Returns what is left as (modified, bytes, path).
        """
        now = self.clock()
        fresh = []
        for path in directory.glob("*.json"):
            try:
                status = path.stat()
            except OSError:
                continue
            if now - status.st_mtime > self.ttl_seconds:
                path.unlink(missing_ok=True)
            else:
                # A clock correction or coarse mtime must not evict this write.
                fresh.append((path == newest, status.st_mtime, status.st_size, path))
        kept, room = [], self.scope_bytes
        for _, modified, size, path in sorted(fresh, reverse=True):
            # Once one does not fit, nothing older stays: what is kept has no gaps.
            if room is not None and len(kept) < self.per_scope and (size <= room or not kept):
                room -= size
                kept.append((modified, size, path))
            else:
                room = None
                path.unlink(missing_ok=True)
        return kept

    def sweep(self):
        """Periodic cleanup of every caller session; returns removed directories."""
        removed, kept = 0, []
        try:
            directories = [d for d in self.root.iterdir() if d.is_dir()]
        except OSError:
            return removed
        for directory in directories:
            with self.lock:
                kept += self.prune(directory)
                try:
                    directory.rmdir()
                    removed += 1
                except OSError:
                    pass
        # Every session within its own bound can still add up to more than the cache may hold.
        excess = sum(size for _, size, _ in kept) - self.total_bytes
        for _, size, path in sorted(kept):
            if excess <= 0:
                break
            with self.lock:
                path.unlink(missing_ok=True)
            excess -= size
        return removed

    def load(self, scope, request, model, *, config=None):
        path = self.path(scope, request)
        if path is None:
            return None
        try:
            reply = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return None
        if (not isinstance(reply, dict) or reply.get("model") != model
                or (config is not None and reply.get("config") != config)
                or self.clock() - reply.get("at", 0) > self.ttl_seconds
                or not isinstance(reply.get("message"), dict)
                or not isinstance(reply.get("events"), list)):
            return None
        return reply

    def begin(self, scope, request, account=None):
        """Mark the dispatching request so one identical repeat can join it."""
        key = (scope, request)
        with self.lock:
            if key in self.running:
                return None
            self.running[key] = threading.Event()
            self.accounts[key] = account
        return key

    def running_in(self, scope):
        """What runs in this session: each request, with the account it began on."""
        with self.lock:
            return [(request, account) for (owner, request), account in self.accounts.items() if owner == scope]

    def finish(self, key):
        if key is None:
            return
        with self.lock:
            finished = self.running.pop(key, None)
            self.accounts.pop(key, None)
        if finished:
            finished.set()

    def join(self, scope, request, model, seconds, *, config=None):
        """Wait for the identical request already running; bounded and exclusive."""
        key = (scope, request)
        with self.lock:
            finished = self.running.get(key)
            if finished is None or key in self.waiting or len(self.waiting) >= self.max_waiters:
                return None
            self.waiting.add(key)
        try:
            finished.wait(max(0, seconds))
        finally:
            with self.lock:
                self.waiting.discard(key)
        return self.load(scope, request, model, config=config)
