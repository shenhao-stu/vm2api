"""Receive a request body as the part that differs from one already received.

A conversation sends its whole history with every turn. Between the seat
gateway and this relay that body crosses a link that carries one to two
megabytes a second: a 10 MB body took 6 seconds at the median and 27 at the
worst tenth before the relay could even start on the turn (2026-12-14, three
seats, two days), and while it crossed, every other request on the link waited.

Consecutive bodies of a conversation begin with the same bytes: the earlier
messages, serialized the same way. A gateway that says so (`X-Native-Relay-Body`)
has each body it sends kept here for a short while, under a handle this relay
returns. Its next body may then arrive as a handle, how many of that body's
first bytes to keep, and the rest.

The relay never trusts the arithmetic. The rebuilt body must have the length
and the SHA-256 the gateway computed over the whole body it meant to send;
anything else, or a handle no longer kept, is answered 409 and the gateway
sends the body whole. Nothing about a body is interpreted here: bytes in,
the same bytes out.

A 409 costs the turn a round trip and the whole body, so a body is kept for
as long as a gateway may still lean on it: half an hour from its arrival,
which every answer says (`X-Native-Relay-Body-Kept`), and the gateway forgets
a handle sooner than that. Until 2026-12-15 a conversation kept its three
newest bodies. A gateway learns a body's handle with the first event of the
answer, seconds after the body arrived; a conversation that runs several
subagents at once had sent three more by then, and the next body of that
subagent named a base already gone: 301 of one seat's 1246 requests that day.
Room is the only other limit: when a conversation or the relay holds too
much, the oldest bodies go first.
"""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time

from adapter import Rejection


HEADER = "X-Native-Relay-Body"
STORED = "X-Native-Relay-Body-Stored"
# For how many seconds a body this relay stored can be a base.
KEPT = "X-Native-Relay-Body-Kept"
# The request fields this relay takes. A gateway refuses any other where it is,
# in the words this relay would use, instead of sending the body over first.
FIELDS = "X-Native-Relay-Fields"
HANDLE = re.compile(r"([0-9a-f]{64})/([0-9a-f]{64})")
UNKNOWN = "native_body_base_unknown"
MISMATCH = "native_body_delta_mismatch"


class BodyStore:
    """Bodies kept as bases for as long as a gateway may lean on them, within the room given."""

    def __init__(self, root, idle_seconds=1800, scope_bytes=2**30, total_bytes=3 * 2**30, clock=time.time):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.idle_seconds, self.clock = idle_seconds, clock
        self.scope_bytes, self.total_bytes = scope_bytes, total_bytes

    def store(self, scope, raw, digest=None):
        """Keep `raw` for the conversation `scope`. Returns its handle, or None when it could not be kept."""
        if not re.fullmatch(r"[0-9a-f]{64}", scope):
            return None
        digest = digest or hashlib.sha256(raw).hexdigest()
        directory = self.root / scope
        target = directory / digest
        now = self.clock()
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                return None
            if not target.exists():
                # A name of its own: the same body may be arriving on another connection.
                temp = directory / f"{digest}.{os.getpid()}.{threading.get_ident()}.tmp"
                with os.fdopen(os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as out:
                    out.write(raw)
                os.replace(temp, target)
            os.utime(target, (now, now))
            self.trim(directory, digest, now)
            os.utime(directory, (now, now))
        except OSError:
            # A base that was not kept costs the next body its shortcut, nothing else.
            return None
        return scope + "/" + digest

    def trim(self, directory, newest, now):
        """Drop a conversation's bodies no gateway leans on any more, then its oldest while it holds too much."""
        kept = []
        for entry in os.scandir(directory):
            try:
                status = entry.stat(follow_symlinks=False)
                if entry.name == newest:
                    continue
                if re.fullmatch(r"[0-9a-f]{64}", entry.name) and status.st_mtime >= now - self.idle_seconds:
                    kept.append((status.st_mtime, status.st_size, entry.path))
                elif status.st_mtime < now - self.idle_seconds:
                    # A body past its time, or what an interrupted write left behind.
                    os.unlink(entry.path)
            except OSError:
                continue
        room = self.scope_bytes - (directory / newest).stat().st_size
        held = sum(size for _, size, _ in kept)
        for _, size, path in sorted(kept):
            if held <= room:
                break
            try:
                os.unlink(path)
            except OSError:
                pass
            held -= size

    def rebuild(self, envelope, limit):
        """The whole body a delta stands for. Raises a 409 the gateway answers by sending it whole."""
        try:
            delta = json.loads(envelope)
            handle, keep, digest = delta["base"], delta["keep"], delta["sha256"]
            length, tail = delta["length"], delta["tail"]
            match = HANDLE.fullmatch(handle) if isinstance(handle, str) else None
            if (set(delta) != {"base", "keep", "sha256", "length", "tail"} or not match
                    or type(keep) is not int or type(length) is not int or not isinstance(tail, str)
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or not 0 < keep <= length):
                raise ValueError
            tail = tail.encode("utf-8")
        except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            raise Rejection(400, "invalid_body_delta") from None
        if length > limit:
            raise Rejection(413, "request_body_too_large")
        if keep + len(tail) != length:
            raise Rejection(409, MISMATCH)
        path = self.root / match.group(1) / match.group(2)
        try:
            if path.is_symlink():
                raise OSError
            with path.open("rb") as base:
                head = base.read(keep)
        except OSError:
            raise Rejection(409, UNKNOWN) from None
        raw = head + tail
        if len(head) != keep or hashlib.sha256(raw).hexdigest() != digest:
            raise Rejection(409, MISMATCH)
        return raw

    def sweep(self):
        """Forget the bodies of conversations that stopped sending, and the oldest while the relay
        holds too much. Returns how many conversations were forgotten."""
        removed = 0
        limit = self.clock() - self.idle_seconds
        try:
            entries = list(os.scandir(self.root))
        except OSError:
            return removed
        bodies = []
        for entry in entries:
            try:
                if not (re.fullmatch(r"[0-9a-f]{64}", entry.name) and entry.is_dir(follow_symlinks=False)):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime < limit:
                    shutil.rmtree(entry.path)
                    removed += 1
                    continue
                for body in os.scandir(entry.path):
                    status = body.stat(follow_symlinks=False)
                    bodies.append((status.st_mtime, status.st_size, body.path))
            except OSError:
                continue
        held = sum(size for _, size, _ in bodies)
        for _, size, path in sorted(bodies):
            if held <= self.total_bytes:
                break
            try:
                os.unlink(path)
            except OSError:
                pass
            held -= size
        return removed
