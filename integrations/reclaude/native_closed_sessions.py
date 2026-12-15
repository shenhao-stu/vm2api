"""Conversations the provider refused outright. They are not offered to an account again."""

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

CODE = "upstream_refused_session_closed"
KEEP_SECONDS = 30 * 86400
_KEY = re.compile(r"[0-9a-f]{64}")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _nothing_counted(usage):
    return (isinstance(usage, dict) and usage.get("input_tokens") == 0
            and usage.get("output_tokens") == 0)


def refusal_reason(assistant):
    """The provider's own word for it when it refused this turn with a 403, else None.

    The CLI reports an API error as one synthetic message. A 403 is the
    provider declining to answer this account for this conversation at all:
    nothing ran and nothing was counted. The local gate never answers 403.
    """
    if not isinstance(assistant, dict) or assistant.get("type") != "assistant":
        return None
    message = assistant.get("message")
    if (assistant.get("is_api_error_message") is not True
            or assistant.get("api_error_status") != 403
            or not isinstance(message, dict) or message.get("model") != "<synthetic>"
            or not _nothing_counted(message.get("usage"))):
        return None
    for name in ("api_error_code", "error"):
        reason = assistant.get(name)
        if isinstance(reason, str) and _REASON.fullmatch(reason):
            return reason
    return "forbidden"


def refusal_confirmed(result):
    """Whether the CLI's result for the same turn agrees: a 403, an error, nothing produced."""
    return (isinstance(result, dict) and result.get("type") == "result"
            and result.get("is_error") is True and result.get("terminal_reason") == "api_error"
            and result.get("api_error_status") == 403 and _nothing_counted(result.get("usage")))


def details(reason):
    """What a caller is told. A pool in front reads `session_closed` and stops the conversation."""
    return {"session_closed": True, "upstream_status": 403,
            "upstream_type": reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "forbidden"}


class ClosedSessions:
    """Session keys the provider refused on this seat, kept across restarts.

    One small file. A file that cannot be read counts as empty: the seat keeps
    serving, and the caller's own record of the refusal still stands.
    """

    def __init__(self, path, keep_seconds=KEEP_SECONDS, limit=4096, clock=time.time):
        self.path, self.keep_seconds, self.limit, self.clock = Path(path), keep_seconds, limit, clock
        self.lock = threading.Lock()
        self.entries = self._read()

    def _read(self):
        try:
            sessions = json.loads(self.path.read_text())["sessions"]
            return {key: {"at": entry["at"], "reason": details(entry["reason"])["upstream_type"]}
                    for key, entry in sessions.items()
                    if _KEY.fullmatch(key) and type(entry["at"]) in (int, float)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _current(self):
        oldest = self.clock() - self.keep_seconds
        return {key: entry for key, entry in self.entries.items() if entry["at"] > oldest}

    def get(self, key):
        """The details for a closed session, or None."""
        with self.lock:
            entry = self.entries.get(key)
            if entry is None or entry["at"] <= self.clock() - self.keep_seconds:
                return None
            return details(entry["reason"])

    def close(self, key, reason):
        """Remember the refusal and return the details the caller is told."""
        told = details(reason)
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            return told
        with self.lock:
            entries = self._current()
            entries.setdefault(key, {"at": self.clock(), "reason": told["upstream_type"]})
            if len(entries) > self.limit:
                newest = sorted(entries, key=lambda k: entries[k]["at"])[-self.limit:]
                entries = {k: entries[k] for k in newest}
            self.entries = entries
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".closed-")
                with os.fdopen(handle, "w") as file:
                    json.dump({"sessions": entries}, file)
                os.replace(temporary, self.path)
            except OSError:
                pass  # still closed for as long as this process runs
        return told
