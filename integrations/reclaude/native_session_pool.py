"""Bounded native session leases; caller identity is scoped to an authenticated key."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import uuid

from native_bridge_session import ContractError, initial_request, native_options
from native_channel_policy import BACKGROUND, POOL_CAPACITY_MAX


def check_admission(decision):
    if decision.action == 'reject':
        error = ContractError(decision.code)
        error.admission_reason = decision.admission_reason
        raise error


def memory_pressure(path, high_bytes):
    if high_bytes == 0:
        return False
    try:
        with Path(path).open() as file:
            raw = file.read(64).strip()
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError()
        current = int(raw)
    except (OSError, ValueError):
        raise ContractError("native_memory_not_ready") from None
    try:
        stat = dict(line.split() for line in Path(path).with_name("memory.stat").read_text().splitlines())
        inactive = int(stat["inactive_file"])
    except (OSError, ValueError, KeyError):
        inactive = 0
    # Match vm2api's cgroup working set; inconsistent stats cannot lower usage.
    return current - (inactive if 0 <= inactive <= current else 0) >= high_bytes


def host_memory_low(path, low_bytes):
    """Whether the machine all relays share has less memory available than `low_bytes`.

    A relay's own limit bounds its own CLIs. Relays beside it are bounded by
    theirs, and the limits together may exceed the machine: this is what keeps
    the last of its memory from being handed out. 0 turns the check off.
    """
    if low_bytes == 0:
        return False
    try:
        for line in Path(path).read_text().splitlines():
            name, _, rest = line.partition(":")
            if name == "MemAvailable":
                value, unit = rest.split()
                if unit != "kB" or not value.isascii() or not value.isdecimal():
                    raise ValueError()
                return int(value) * 1024 < low_bytes
    except (OSError, ValueError):
        pass
    raise ContractError("native_memory_not_ready")


def idle(entry):
    return not entry.busy and (
        entry.session.failed or getattr(entry.session, "suspended", False)
        or not getattr(entry.session, "pending_ids", set())
    )


def session_identity(body):
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ContractError("caller_session_required")
    value = metadata.get("user_id")
    if not isinstance(value, str):
        raise ContractError("caller_session_required")
    try:
        parsed = json.loads(value)
        value = parsed["session_id"]
    except (ValueError, TypeError, KeyError):
        match = re.fullmatch(
            r"user_[a-f0-9]+_account_[a-zA-Z0-9-]*_session_([a-f0-9-]{36})", value
        )
        if match:
            value = match.group(1)
    try:
        identifier = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ContractError("invalid_caller_session") from None
    if identifier != value:
        raise ContractError("invalid_caller_session")
    return identifier


def session_key(tenant, body):
    return hashlib.sha256((tenant + "\0" + session_identity(body)).encode()).hexdigest()


@dataclass
class Entry:
    session: object
    touched: float
    busy: bool = False
    # Caller history signature of the turn holding this lease, if any.
    request: str | None = None
    # Only the call IDs being answered, never the tool outputs.
    result_ids: frozenset[str] | None = None


def leased_result_ids(body):
    """The policy already validated this caller history before granting the lease."""
    last = next((m for m in reversed(body['messages']) if m['role'] != 'system'), None)
    if not last or last['role'] != 'user':
        return None
    content = last['content']
    if isinstance(content, str):
        return frozenset()
    if not isinstance(content, list):
        return None
    return frozenset(b['tool_use_id'] for b in content
                     if isinstance(b, dict) and b.get('type') == 'tool_result')


class SessionPool:
    def __init__(
        self,
        root,
        factory,
        capacity=10,
        idle_seconds=1800,
        clock=time.monotonic,
        recover=None,
        prepared_idle_seconds=120,
        under_pressure=lambda: False,
        host_low=lambda: False,
        allow_history_import=False,
        configuration_channels=False,
        native_branches=True,
    ):
        if type(capacity) is not int or not 1 <= capacity <= POOL_CAPACITY_MAX or not 0 < idle_seconds <= 86400:
            raise ValueError("invalid_native_pool_limits")
        if not 0 < prepared_idle_seconds <= 86400:
            raise ValueError("invalid_prepared_idle_limit")
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.factory, self.capacity, self.idle_seconds, self.clock = (
            factory,
            capacity,
            idle_seconds,
            clock,
        )
        self.recover = recover
        self.allow_history_import = allow_history_import
        self.under_pressure = under_pressure
        # Whether the machine this relay shares with others has no memory to spare
        # for one more CLI. A turn for a CLI that is already up is not held by it.
        self.host_low = host_low
        self.prepared_idle_seconds = min(idle_seconds, prepared_idle_seconds)
        self.entries = {}
        self.lock = threading.Lock()
        self.stopped = False
        self.channel_store = None
        if configuration_channels:
            from native_channel_store import ChannelStore
            self.channel_store = ChannelStore(self.root, native_branches=native_branches)

    def expire(self):
        now = self.clock()
        with self.lock:
            expired = [
                (key, e)
                for key, e in self.entries.items()
                if idle(e)
                and now - e.touched >= (
                    self.prepared_idle_seconds
                    if getattr(e.session, "prepared", False)
                    else self.idle_seconds
                )
            ]
            for _, entry in expired:
                entry.busy = True
        for key, entry in expired:
            self.retire(key, entry)
        reclaimed = len(expired)
        while self.under_pressure() or self.host_low():
            with self.lock:
                selected = self.reserve_idle()
            if selected is None:
                break
            self.retire(*selected)
            reclaimed += 1
        return reclaimed

    def reserve_idle(self, exclude=()):
        """Called under the pool lock; closing entries remain capacity-reserved."""
        candidates = [(e.touched, k) for k, e in self.entries.items()
                      if k not in exclude and self.recover and idle(e)]
        if not candidates:
            return None
        key = min(candidates)[1]
        entry = self.entries[key]
        entry.busy = True
        return key, entry

    def release_idle(self):
        """Stop the longest-idle CLI to make room for a process outside the pool.

        False when no CLI is idle. Its conversation continues from its checkpoint.
        """
        with self.lock:
            selected = self.reserve_idle()
        if selected is None:
            return False
        self.retire(*selected)
        return True

    def snapshot(self):
        branches = self.channel_store.branch_state() if self.channel_store is not None else None
        with self.lock:
            return {**({"native_branches": branches} if branches else {}),
                    "capacity": self.capacity, "resident": len(self.entries),
                    "busy": sum(e.busy for e in self.entries.values()),
                    "pending_tools_sessions": sum(
                        bool(getattr(e.session, "pending_ids", set()))
                        and not e.session.failed
                        and not getattr(e.session, "suspended", False)
                        for e in self.entries.values()),
                    "prepared": sum(bool(getattr(e.session, "prepared", False))
                                    for e in self.entries.values()),
                    "idle_seconds": self.idle_seconds,
                    "prepared_idle_seconds": self.prepared_idle_seconds}

    def retire(self, key, entry):
        # Keep closing processes counted, but never wait under the pool lock.
        entry.session.close(graceful=True)
        with self.lock:
            if self.entries.get(key) is entry:
                self.entries.pop(key)

    def _decision(self, tenant, body, key):
        """What lease() would decide now, or None where no channel decides. Called under the lock; reads only."""
        if self.channel_store is None:
            return None
        import native_bridge_session as native
        from native_channel_policy import select_channel
        snapshot = self.channel_store.snapshot(key, self.entries, self.capacity, requested_model=body["model"])
        return None if snapshot is None else select_channel(
            tenant, body, snapshot, native=native, session_identity=session_identity,
            allow_history_import=self.allow_history_import, check_capacity=False, aside=False)

    def claim(self, tenant, body):
        """The code lease() would refuse this request with, or None. Creates and marks nothing."""
        try:
            native_options(body)
            with self.lock:
                decision = None if self.stopped else self._decision(tenant, body, session_key(tenant, body))
            return decision.code if decision is not None and decision.action == 'reject' else None
        except (ContractError, OSError, ValueError, KeyError, TypeError):
            return None

    def running(self, tenant, body):
        """Whether lease() would hand this request a CLI that is already up.

        Nothing is created, retired or marked busy. The answer can be stale by
        the time lease() runs, so the caller checks the leased session again.
        """
        try:
            native_options(body)
            key = session_key(tenant, body)
            with self.lock:
                if self.stopped:
                    return False
                decision = self._decision(tenant, body, key)
                if decision is not None:
                    if decision.action == 'reject':
                        return False
                    key = decision.channel_key
                entry = self.entries.get(key)
                if entry is None or entry.session.failed:
                    return False
                process = getattr(entry.session, "process", None)
                return process is not None and process.poll() is None
        except (ContractError, OSError, ValueError, KeyError, TypeError):
            return False

    @contextmanager
    def lease(self, tenant, body, aside=True):
        """Hold the conversation's CLI for one turn. `aside` is that of select_channel()."""
        native_options(body)
        key = session_key(tenant, body)
        logical = key
        # The reaper handles expiry; hot requests need not wait for other CLIs.
        while True:
            retiring = None
            decision = None
            with self.lock:
                if self.stopped:
                    raise ContractError("native_pool_stopped")
                if self.channel_store is not None:
                    import native_bridge_session as native
                    from native_channel_policy import select_channel
                    snapshot = self.channel_store.snapshot(
                        logical, self.entries, self.capacity, requested_model=body["model"])
                    if snapshot is not None:
                        decision = select_channel(
                            tenant, body, snapshot, native=native,
                            session_identity=session_identity,
                            allow_history_import=self.allow_history_import, check_capacity=False,
                            aside=aside)
                        check_admission(decision)
                        key = decision.channel_key
                entry = self.entries.get(key)
                if entry is not None:
                    if entry.busy:
                        raise ContractError("session_busy")
                    if entry.session.failed:
                        raise ContractError("native_session_failed_no_replay")
                else:
                    existing = (self.root / key).exists()
                    if existing and self.recover is None:
                        raise ContractError("native_session_expired_no_replay")
                    if not existing:
                        initial_request(body, self.allow_history_import)
                pressure = self.under_pressure()
                full = entry is None and len(self.entries) >= self.capacity
                scarce = entry is None and not full and self.host_low()
                if (decision and decision.code == BACKGROUND
                        and (pressure or scarce or not self.channel_store.can_branch(logical, body))):
                    # Not worth memory the host lacks, nor an import of its own: the
                    # question runs in the conversation's channel, as it always did.
                    aside, key = False, logical
                    continue
                if pressure or full or scarce:
                    # A full pool gives a question on the side its longest-idle CLI, as it gave
                    # one to the rebuilt channel of the user's next message; never the
                    # conversation's own. The CLI is stopped again with the answer.
                    beside = decision.beside if decision else None
                    retiring = self.reserve_idle(exclude=(key, beside))
                    if retiring is None and beside:
                        aside, key = False, logical
                        continue
                    if retiring is None:
                        raise ContractError("native_memory_pressure" if pressure or scarce
                                            else "native_session_capacity")
                elif entry is None and retiring is None:
                    if existing and self.channel_store is not None and snapshot is None and self.allow_history_import:
                        from native_rejected_legacy import retire_rejected_legacy
                        initial_request(body, allow_history_import=True)
                        if retire_rejected_legacy(self.root / key):
                            existing = False
                            snapshot = self.channel_store.snapshot(logical, self.entries, self.capacity, requested_model=body["model"])
                            decision = select_channel(
                                tenant, body, snapshot, native=native, session_identity=session_identity,
                                allow_history_import=True, check_capacity=False)
                            check_admission(decision)
                    if decision and decision.action == 'create':
                        session = self.channel_store.prepare_channel(decision, body, self.factory, self.recover)
                    else:
                        if self.channel_store is not None and not existing:
                            self.channel_store.register(logical, key, body)
                        session = (self.recover if existing else self.factory)(self.root / key, body)
                        if self.channel_store is not None and self.channel_store.document(logical) is not None:
                            self.channel_store.attach(session, logical)
                    entry = self.entries[key] = Entry(session, self.clock())
                if retiring is None:
                    entry.result_ids = leased_result_ids(body) if decision else None
                    entry.busy = True
                    entry.request = decision.request_sha256 if decision else None
                    if decision and decision.code == BACKGROUND:
                        entry.session.background = True
            if retiring is None:
                break
            self.retire(*retiring)
        try:
            yield entry.session
        finally:
            retiring = None
            with self.lock:
                entry.touched = self.clock()
                entry.request = None
                entry.result_ids = None
                # Nothing continues from a question on the side, unless its answer calls tools.
                aside_done = (getattr(entry.session, "background", False) is True
                              and not entry.session.pending_ids)
                if aside_done or getattr(entry.session, "suspended", False):
                    retiring = key, entry
                else:
                    entry.busy = False
            if retiring:
                self.retire(*retiring)

    def close(self):
        with self.lock:
            self.stopped = True
            sessions = [entry.session for entry in self.entries.values()]
            self.entries.clear()
        for session in sessions:
            session.close()
        if self.channel_store is not None:
            self.channel_store.close()
