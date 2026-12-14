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
"""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time

from adapter import Rejection


HEADER = "X-Native-Relay-Body"
STORED = "X-Native-Relay-Body-Stored"
HANDLE = re.compile(r"([0-9a-f]{64})/([0-9a-f]{64})")
UNKNOWN = "native_body_base_unknown"
MISMATCH = "native_body_delta_mismatch"


class BodyStore:
    """Bodies kept as bases, a few per conversation, for as long as it stays active."""

    def __init__(self, root, keep=3, idle_seconds=1800, clock=time.time):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.keep, self.idle_seconds, self.clock = keep, idle_seconds, clock

    def store(self, scope, raw, digest=None):
        """Keep `raw` for the conversation `scope`. Returns its handle, or None when it could not be kept."""
        if not re.fullmatch(r"[0-9a-f]{64}", scope):
            return None
        digest = digest or hashlib.sha256(raw).hexdigest()
        directory = self.root / scope
        target = directory / digest
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                return None
            if target.exists():
                os.utime(target)
            else:
                temp = directory / (digest + ".tmp")
                with os.fdopen(os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as out:
                    out.write(raw)
                os.replace(temp, target)
            kept = sorted((p for p in directory.iterdir() if re.fullmatch(r"[0-9a-f]{64}", p.name)),
                          key=lambda p: p.stat().st_mtime, reverse=True)
            for old in kept[self.keep:]:
                old.unlink(missing_ok=True)
            os.utime(directory)
        except OSError:
            # A base that was not kept costs the next body its shortcut, nothing else.
            return None
        return scope + "/" + digest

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
        """Forget the bodies of conversations that stopped sending. Returns how many conversations."""
        removed = 0
        limit = self.clock() - self.idle_seconds
        try:
            entries = list(os.scandir(self.root))
        except OSError:
            return removed
        for entry in entries:
            try:
                if (re.fullmatch(r"[0-9a-f]{64}", entry.name) and entry.is_dir(follow_symlinks=False)
                        and entry.stat(follow_symlinks=False).st_mtime < limit):
                    shutil.rmtree(entry.path)
                    removed += 1
            except OSError:
                continue
        return removed
