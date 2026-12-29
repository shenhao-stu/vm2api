"""Candidate native-CLI backend; keep outside shared routing until accepted.

Reuses the existing relay's HTTP limits, authentication and bounded audit.
This supported subset requires an explicit caller session and text history.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
from pathlib import Path
import select
import signal
import socket
import threading
import time
from urllib.parse import urlsplit

from adapter import Limits, Rejection, RelayHandler, RelayServer, load_relay_key, request_trace, validate_body
from native_bridge_session import (ContractError, NativeProviderError, NativeRateLimit, PromptTooLong, RequestRejected,
                                   Session, Turn)
from native_bridge_session import ProviderRefusal, ProviderUnauthorized, grant_token_revoked, _account_ids
from native_closed_sessions import CODE as SESSION_CLOSED, ClosedSessions
from native_bridge_session import POLICY_PROBE_SECONDS, POLICY_WAIT_SECONDS
from native_session_pool import SessionPool, host_memory_low, memory_pressure, session_key
from native_health import DAEMON_STALE, NativeHealth, UNANSWERED_SYNC_GRACE_SECONDS, validate_official
from native_bridge_session import REQUEST_FIELDS, history_shape, signature, unknown_field_message, with_inline_tools
from native_reply_cache import REPLAYABLE, ZERO_USAGE, ReplyCache, without_usage
from native_launch_backoff import LAUNCH_REFUSED, LaunchBackoff
from native_refusal_hold import FAILED_CHECK as REFUSAL_HOLD, RefusalHold
from native_terminal_error import unbilled_gateway_failure
from native_quota_rejection import refused_before_reset
from native_performance import PerformanceWindow
from native_prompt_limit import CODE as PROMPT_TOO_LONG, LongPrompts
from native_body_delta import FIELDS as BODY_FIELDS, HEADER as BODY_HEADER, KEPT as BODY_KEPT, STORED as BODY_STORED
from native_body_delta import MISMATCH as BODY_MISMATCH, BodyStore
from native_retention import Retention, lost_channels
from native_usage import UsageProbeError, UsageStore, UsageSync, windows_from_report, probe as usage_probe
from native_web_search import Searches, SearchSession, server_tool

# Refusals that start nothing and clear once another turn on this relay ends.
ADMISSION_WAIT_CODES = frozenset({"session_busy", "native_session_capacity", "native_memory_pressure"})


def reply_signature(body, account):
    """Keep the dispatch ledger unchanged. Only the response transport may differ."""
    payload = {k: v for k, v in body.items() if k != "stream"}
    return hashlib.sha256(json.dumps(
        ["native-reply-v2", account, payload], sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()


class NativeServer(RelayServer):
    request_queue_size = 32

    def __init__(
        self,
        address,
        health,
        key,
        root,
        factory,
        *,
        limits,
        proof=lambda: True,
        idle_seconds=1800,
        private_host=None,
        max_requests=None,
        recover=None,
        allow_prewarm=False,
        prepared_idle_seconds=120,
        memory_high_bytes=0,
        memory_current_file=Path("/sys/fs/cgroup/memory.current"),
        host_memory_low_bytes=0,
        host_memory_file=Path("/proc/meminfo"),
        allow_history_import=False,
        configuration_channels=False,
        native_branches=True,
        require_principal=False,
        resident_capacity=None,
        usage_sync_seconds=0,
        read_usage=None,
        search_factory=None,
        search_capacity=2,
        retention_seconds=0,
        profile=None,
        body_delta=True,
        keep_alive_seconds=0,
        gateway_failover=False,
    ):
        if type(memory_high_bytes) is not int or memory_high_bytes < 0:
            raise ValueError("invalid_memory_high_bytes")
        if type(host_memory_low_bytes) is not int or host_memory_low_bytes < 0:
            raise ValueError("invalid_host_memory_low_bytes")
        self.memory_high_bytes, self.memory_current_file = memory_high_bytes, memory_current_file
        self.host_memory_low_bytes, self.host_memory_file = host_memory_low_bytes, host_memory_file
        root = Path(root)
        root.mkdir(mode=0o700, exist_ok=True)
        if private_host:
            host = ipaddress.ip_address(private_host)
            if not host.is_private or host.is_unspecified or host.is_multicast:
                raise ValueError("explicit private host required")
        super().__init__(
            address,
            health,
            key,
            root / "audit.jsonl",
            limits=limits,
            latch_file=root / "auth-latch.json",
            allowed_bind_hosts=(private_host,) if private_host else (),
        )
        self.RequestHandlerClass = NativeHandler
        # How long a connection waits for its next request after a streamed answer; 0 closes it.
        # A gateway reaches this relay through a forwarded port, where every new connection
        # costs a round trip of the link before the request can leave (2026-12-15: about half
        # a second per request). The wait must outlast the gateway's own idle time for a
        # connection, so that it is always the gateway that gives an idle one up.
        self.keep_alive_seconds = keep_alive_seconds
        if keep_alive_seconds:
            # Waiting connections hold a place each, beside the ones that are answering.
            self.connections = threading.BoundedSemaphore(2 * limits.concurrency + 8)
        self.pool = SessionPool(
            root / "sessions",
            factory,
            limits.concurrency if resident_capacity is None else resident_capacity,
            idle_seconds,
            recover=recover,
            prepared_idle_seconds=prepared_idle_seconds,
            under_pressure=lambda: memory_pressure(memory_current_file, memory_high_bytes),
            host_low=lambda: host_memory_low(host_memory_file, host_memory_low_bytes),
            allow_history_import=allow_history_import,
            configuration_channels=configuration_channels,
            native_branches=native_branches,
        )
        # A caller's web search runs in a CLI of its own, beside the conversations'.
        self.searches = None if search_factory is None else Searches(
            root / "searches", search_factory, search_capacity,
            under_pressure=self.short_of_memory,
            make_room=self.pool.release_idle)
        # What is kept of a conversation nobody continued for this long is removed. 0 keeps all.
        self.retention = None if not retention_seconds else Retention(
            self.pool, root / "searches", profile, retention_seconds,
            searching=lambda: self.searches.directories() if self.searches else ())
        # Bodies a gateway asked to have kept, so that its next body can arrive as what differs.
        self.bodies = BodyStore(root / "bodies") if body_delta else None
        self.maintenance_error = None
        # Conversations this relay can only refuse; see native_lost_conversations.py.
        self.lost_conversations, self.lost_due = None, 0
        self.tenant = hashlib.sha256(key.encode()).hexdigest()
        self.require_principal = require_principal
        self.proof = proof
        self.profile = profile
        self.allow_prewarm = allow_prewarm
        self.gateway_failover = gateway_failover
        self.stop_reaper = threading.Event()
        self.max_requests = max_requests
        self.accepted = 0
        self.counter_lock = threading.Lock()
        self.active_requests = 0
        self.management_pause = root / "management-paused"
        self.replies = ReplyCache(root / "replies")
        self.closed = ClosedSessions(root / "closed-sessions.json")
        self.refusals = RefusalHold(evidence_required=profile is not None)
        self.long_prompts = LongPrompts()
        self.launches = LaunchBackoff()
        self.performance = PerformanceWindow()
        self.performance.seed(root / "audit.jsonl")
        # The account's own plan windows, as its CLI reports them.
        self.usage = UsageStore(root / "usage-windows.safe.json", usage_sync_seconds)
        self.usage_sync = None
        if read_usage is not None:
            self.usage_sync = UsageSync(self.usage, lambda: self.take_reading(read_usage), self.usage_ready,
                                        root / "usage-sync.request", usage_sync_seconds,
                                        awaited=self.refusals.reading_due)
            self.usage_sync.start()
        # A caller whose turn may belong to a busy channel, or whose relay has no
        # free CLI or memory, waits here for a bounded time instead of being refused.
        self.admission_wait_seconds = 45.0
        self.admission_lock = threading.Lock()
        self.admission_waiting = {}
        self.reaper = threading.Thread(target=self.reap, daemon=True)
        self.reaper.start()

    def audit(self, record):
        super().audit(record)
        self.performance.add(record)

    def short_of_memory(self):
        """No room for a CLI outside the pool: this relay is at its own limit, or its machine is nearly full."""
        return (memory_pressure(self.memory_current_file, self.memory_high_bytes)
                or host_memory_low(self.host_memory_file, self.host_memory_low_bytes))

    def usage_ready(self):
        """A reading starts a CLI of its own: not while launches are paused or memory is short."""
        launches = self.launches.snapshot()
        return (not self.latched and not self.relay.failed_health_checks()
                and not launches["retry_in_seconds"] and not launches["probing"]
                and not self.short_of_memory())

    def take_reading(self, read):
        """One /usage reading: the provider's answer to this account through the seat's own CLI.

        After a refused turn it is the evidence that ends the hold. After refused launches it
        is the one launch on trial.

        A request is that launch while requests come. A manager or a pool that sends none here
        would leave the pause standing for good (33871, 2026-12-23: 2 h 45 min), so the reading
        that falls due anyway may end it. None is taken earlier for this. A whole report means
        that the CLI started and the provider answered this account; anything else lengthens
        the pause, as a refused request does.
        """
        epoch = self.launches.admit()[0] if self.launches.snapshot()["failures"] else 0
        if epoch is None:
            raise UsageProbeError("usage_probe_launches_paused")
        asked_at = self.refusals.clock()
        try:
            report = read()
            windows_from_report(report, 0)
        except BaseException:
            if epoch:
                self.launches.failed(epoch)
            raise
        if epoch:
            self.launches.succeeded()
        self.refusals.proved(asked_at)
        return report

    def reap(self):
        while not self.stop_reaper.wait(30):
            self.maintain_pool()

    def reply_account(self):
        # Profile-less API workers use their authenticated principal and root.
        binding = getattr(self.relay, "binding", None)
        if self.profile is None:
            return () if binding is None else None
        org, account = _account_ids(self.profile)
        return (binding, org, account) if account else None

    def maintain_pool(self):
        self.replies.sweep()
        reclaimed, error = 0, None
        try:
            reclaimed = self.pool.expire()
        except ContractError as exc:
            error = str(exc)
        if reclaimed or error != self.maintenance_error:
            self.audit({"at": time.time(), "operation": "pool_maintenance",
                        "attempts": 0, "retired": reclaimed, "error": error,
                        "status": 503 if error else 200})
        self.maintenance_error = error
        if self.bodies is not None:
            self.bodies.sweep()
        if time.monotonic() >= self.lost_due:
            self.lost_due = time.monotonic() + 600
            try:
                self.lost_conversations = len(lost_channels(self.pool.root))
            except OSError:
                self.lost_conversations = None
        # Not while a release holds this relay: it compares the grants and receipts
        # before and after its restart, and they must be the same files.
        held = self.retention is None or self.management_pause.exists()
        removed = None if held else self.retention.maintain()
        if removed and (removed.get("error") or any(
                removed[k] for k in ("conversations", "channels", "searches", "staging", "transcripts"))):
            self.audit({"at": time.time(), "operation": "retention", "attempts": 0,
                        "status": 500 if removed.get("error") else 200, **removed})

    def server_close(self):
        self.stop_reaper.set()
        if self.usage_sync is not None:
            self.usage_sync.stopped.set()
        self.reaper.join(timeout=1)
        if self.searches is not None:
            self.searches.close()
        self.pool.close()
        super().server_close()


def delta_field(event):
    """Which nonblank content field reached the stream first? Never record its value."""
    delta = event.get("delta")
    if event.get("type") == "content_block_delta" and isinstance(delta, dict):
        for field in ("text", "thinking", "partial_json"):
            value = delta.get(field)
            if isinstance(value, str) and value.strip():
                return field
    return None


def collect(observation, event):
    if event["type"] == "message_start":
        observation.message = json.loads(json.dumps(event["message"]))
    elif event["type"] == "content_block_start":
        block = event["content_block"]
        observation.message["content"].append(json.loads(json.dumps(block)))
        if block["type"] in ("tool_use", "server_tool_use"):
            observation.inputs[event["index"]] = []
    else:
        observation.event(event)


def incompatible_history(messages):
    """Only explicit foreign wire formats, never text, tool IDs or a missing local receipt."""
    for message in messages:
        if not isinstance(message, dict) or message.get('role') != 'assistant':
            continue
        calls, reasoning = message.get('tool_calls'), message.get('reasoning_content')
        if isinstance(reasoning, str) and reasoning.strip():
            return True
        if isinstance(calls, list) and any(isinstance(call, dict) and call.get('type') == 'function'
                                           and isinstance(call.get('function'), dict) for call in calls):
            return True
        blocks = message.get('content')
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get('type')
            if (kind == 'reasoning'
                    or (kind in ('function_call', 'custom_tool_call') and isinstance(block.get('call_id'), str))
                    or isinstance(block.get('functionCall'), dict)
                    or isinstance(block.get('thoughtSignature'), str)
                    or block.get('thought') is True):
                return True
    return False


def final_turn_shape(body):
    """The kinds and sizes of a request's last turn; never what it says.

    For a request refused as already consumed: whether the caller added text to
    results it had sent before, or was given new system text, shows in the
    blocks' kinds and lengths.
    """
    def kind(block):
        name = block.get("type") if isinstance(block, dict) else None
        name = name if isinstance(name, str) and re.fullmatch(r"[a-z_]{1,24}", name) else "other"
        text = block.get("text") if name == "text" else None
        return name + ":" + str(len(text)) if isinstance(text, str) else name

    def blocks(message):
        content = message.get("content")
        return [kind(b) for b in content[:16]] if isinstance(content, list) else (
            ["text:" + str(len(content))] if isinstance(content, str) else ["other"])

    messages = [m for m in body.get("messages", []) if isinstance(m, dict)] if isinstance(
        body.get("messages"), list) else []
    last = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") != "system"), None)
    if last is None:
        return None
    return {"role": str(messages[last].get("role"))[:9], "blocks": blocks(messages[last]),
            "system_after": [blocks(m) for m in messages[last + 1:][:4]]}


def safe_thinking_summary(thinking):
    """Bounded diagnostic enums only; never retain arbitrary caller values or keys."""
    if not isinstance(thinking, dict):
        return {"shape": "other"}
    keys = sorted(key for key in ("type", "display", "budget_tokens") if key in thinking)
    result = {"shape": "object", "keys": keys, "unknown_key_count": len(thinking) - len(keys)}
    for field, allowed in (
        ("type", ("adaptive", "enabled", "disabled")),
        ("display", ("summarized", "omitted", "updates", "highlights")),
    ):
        value = thinking.get(field)
        result["mode" if field == "type" else field] = (
            "absent" if field not in thinking else value if value in allowed else "other"
        )
    return result


def dropped_thinking(message):
    """How many thinking blocks the provider left out of this request, by the reason it gives.

    A thinking block is tied to the account that produced it and to everything
    sent before it. The provider drops one that no longer fits, answers without
    that reasoning, and lists it in `input_transformations` of the answer.
    Counts only: the paths there index the relay's transcript, not the caller's
    messages, and say nothing a reader of this record needs.
    """
    items = message.get("input_transformations") if isinstance(message, dict) else None
    counts = {}
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and item.get("type") == "thinking_dropped":
            reason = item.get("reason")
            if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
                reason = "other"
            counts[reason] = counts.get(reason, 0) + 1
    return counts or None


# Keep only an identical repeat below the API kernel's response-header timeout.
# The owner retains its entire inference deadline. On expiry, keep the normal
# no-replay rejection and leave the finished answer available in the cache.
REPEAT_HEADER_BUDGET = 240.0


def first_upstream_error(receipts):
    """Diagnostic only. Never decide retry, usage, billing or policy from it."""
    best = None
    for receipt in receipts:
        grant = receipt.name.removesuffix(".consumed.json")
        marker = receipt.with_name(grant + ".first-error.json")
        try:
            if (marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 512
                    or receipt.is_symlink() or receipt.stat().st_size > 4096):
                continue
            witness = json.loads(marker.read_bytes())
            spent = json.loads(receipt.read_bytes())
            if (witness.get("id") != grant or spent.get("id") != grant
                    or type(spent.get("at_ms")) is not int):
                continue
            status, phase = witness.get("status"), witness.get("phase")
            if type(status) is not int or not (
                    (phase == "http" and 400 <= status <= 599)
                    or (phase == "transport" and 0 <= status <= 399)):
                continue
            sample = (spent["at_ms"], status, phase)
            if best is None or sample < best:
                best = sample
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    if best:
        return {"status": best[1], "phase": best[2]}


def consumed_gateway_status(receipts):
    """Only the grant consumed by this HTTP request can explain its failure."""
    if len(receipts) != 1:
        return None
    receipt = next(iter(receipts))
    grant = receipt.name.removesuffix(".consumed.json")
    try:
        witness = json.loads(receipt.with_name(grant + ".gateway-error.json").read_bytes())
        if (not isinstance(witness, dict) or witness.get("id") != grant
                or json.loads(receipt.read_bytes()).get("id") != grant):
            return None
        status = witness.get("status")
        return status if type(status) is int and status in (502, 503, 504) else None
    except (OSError, ValueError, AttributeError):
        return None


def refused_unbilled(session):
    """This turn's own failure is already proved to be an unbilled gateway refusal."""
    try:
        directory = session.directory
        state = json.loads((directory / "continuation.json").read_bytes())
        claims = {path.stem: json.loads(path.read_bytes())
                  for path in (directory / "caller-grants").glob("*.json")}
        request = unbilled_gateway_failure(directory, state, claims)
        return request is not None and request == session.caller_request_sha
    except (OSError, ValueError, AttributeError):
        return False


# A provider window further away than this is not offered to a pool as a cooldown.
QUOTA_FAILOVER_MAX_SECONDS = 7 * 24 * 60 * 60


def quota_failover(session, error, now=None):
    """Seconds until the provider window that refused this turn, unbilled, resets.

    The turn was dispatched once and the provider answered with its usage
    limit: no output, no tokens, no cost. Only then may a pool cool this model
    on this relay and give the same request to another account. Anything less
    than the full proof keeps the consumed request closed, as before.
    """
    try:
        details = error.details
        reset = details.get("reset_at")
        now = time.time() if now is None else now
        if type(reset) is not int or not 0 < reset - now <= QUOTA_FAILOVER_MAX_SECONDS:
            return None
        directory = session.directory
        state = json.loads((directory / "continuation.json").read_bytes())
        claims = {path.stem: json.loads(path.read_bytes())
                  for path in (directory / "caller-grants").glob("*.json")}
        if (refused_before_reset(directory, state, claims, now)
                != (session.caller_request_sha, details.get("model"), reset)):
            return None
        return max(1, int(reset - now))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


class QuotaClosed(Rejection):
    """Refused before anything is started: the account's usage window is closed.

    The answer has the shape of the provider's own unbilled refusal, so the seat
    gateway and a pool treat both the same way: cool this model on this account
    until the reset and continue on another account.
    """

    def __init__(self, model, window, reset_at, now=None):
        super().__init__(429, "native_rate_limit")
        now = time.time() if now is None else now
        self.details = {"upstream_type": "rate_limit_error", "model": model, "rate_limit_type": window,
                        "reset_at": reset_at, "unbilled": True, "local_admission": True,
                        "reset_seconds": max(1, int(reset_at - now))}


class SessionClosed(Rejection):
    """The provider refused this conversation on this seat earlier: nothing is launched for it.

    A 400, like the refusal itself, so that no pool moves the conversation to
    another account on its own.
    """

    def __init__(self, details):
        super().__init__(400, SESSION_CLOSED)
        self.details = details


def provider_refusal(error):
    """The provider's reason when this failure is its outright refusal of the turn, else None."""
    if isinstance(error, ProviderRefusal):
        return error.details["upstream_type"]
    if isinstance(error, NativeProviderError) and error.details.get("upstream_status") == 403:
        return "forbidden"
    return None


def failure_status(error, code, expired=False):
    """Conversation evidence failures must not invite another account to retry."""
    if isinstance(error, Rejection):
        return error.status
    if code in {'session_busy', 'native_session_capacity', 'native_memory_pressure', 'native_rate_limit'}:
        return 429
    if (code.endswith('_no_replay') or code in {
        'request_already_consumed', 'history_prefix_mismatch', 'session_configuration_changed',
        'native_session_recovery_unavailable', 'native_session_history_not_imported',
        'native_session_evidence_unknown', 'native_channel_evidence_unknown',
        'native_pending_tools_no_branch', 'native_channel_ambiguous', 'native_channel_collision',
        SESSION_CLOSED,
    }):
        return 400
    if expired:
        return 504
    if 'not_ready' in code:
        return 503
    return 400 if isinstance(error, RequestRejected) or not code.startswith('native_') else 502


class NativeHandler(RelayHandler):
    chunked = False
    requests_served = 0

    def handle_one_request(self):
        if self.requests_served:
            # A kept connection waits for its next request; reading one has the usual limit again.
            self.connection.settimeout(self.server.keep_alive_seconds)
        self.chunked = False
        super().handle_one_request()

    def parse_request(self):
        self.connection.settimeout(self.server.limits.receive_seconds)
        return super().parse_request()

    def write_event(self, encoded):
        """One piece of a streamed answer, framed when the connection is kept."""
        self.wfile.write(b"%x\r\n%s\r\n" % (len(encoded), encoded) if self.chunked else encoded)
        self.wfile.flush()

    def lease_session(self, tenant, body, aside=True):
        if self.server.searches is not None and server_tool(body) is not None:
            return self.server.searches.lease(body)
        return self.server.pool.lease(tenant, body, aside=aside)

    def read_message(self):
        """The request, which a gateway may send as what differs from a body kept here."""
        started = time.monotonic()
        sent = self.read_body()
        # How long the body took to arrive: the link, not this relay's work.
        self.body_read_ms = round((time.monotonic() - started) * 1000)
        mode = self.headers.get(BODY_HEADER)
        bodies = self.server.bodies
        if mode is None or bodies is None:
            return sent, validate_body(sent, self.server.limits)
        if mode not in ("full", "delta"):
            raise Rejection(400, "invalid_body_mode")
        raw = sent
        if mode == "delta":
            if hasattr(bodies, "rebuild_scoped"):
                raw, self.range_scope = bodies.rebuild_scoped(sent, self.server.limits.body_bytes)
            else:
                raw = bodies.rebuild(sent, self.server.limits.body_bytes)
        body = validate_body(raw, self.server.limits)
        self.body_sent_bytes = len(sent)
        self.keep_body = True
        return raw, body

    def end_headers(self):
        stored = getattr(self, "stored_body", None)
        if stored:
            self.send_header(BODY_STORED, stored)
            if hasattr(self.server.bodies, "rebuild_scoped"):
                self.send_header("X-Native-Relay-Body-Parts", "1")
        bodies = getattr(self.server, "bodies", None)
        if bodies is not None:
            # On every answer, a refusal of a base included: how a gateway reads that
            # refusal depends on how this relay keeps bodies.
            self.send_header(BODY_KEPT, str(int(bodies.idle_seconds)))
            self.send_header(BODY_FIELDS, ",".join(sorted(REQUEST_FIELDS)))
        super().end_headers()

    def authenticated_tenant(self):
        tenant = self.server.tenant
        if self.server.require_principal:
            principals = self.headers.get_all('X-Native-Relay-Principal', [])
            if len(principals) != 1 or not re.fullmatch(r'[0-9a-f]{64}', principals[0]):
                raise Rejection(400, 'authenticated_relay_principal_required')
            tenant = hashlib.sha256((tenant + ':' + principals[0]).encode()).hexdigest()
        return tenant

    def send_json(self, status, body, headers=()):
        if not getattr(self, "request_body_read", False) and not headers:
            return super().send_json(status, body)
        # Close-delimited JSON makes EOF follow accounting and lease release.
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())
        self.wfile.flush()

    def do_GET(self):
        if self.path != "/healthz":
            return self.send_error_json(404, "not_found")
        failed = self.server.relay.failed_health_checks()
        if "native_device_revoked" in failed:
            self.server.latch()
        if self.server.latched:
            failed.append("authentication_latched")
        if self.server.maintenance_error:
            failed.append(self.server.maintenance_error)
        refusals = self.server.refusals.snapshot()
        if refusals["holding"]:
            failed.append(REFUSAL_HOLD)
        with self.server.counter_lock:
            paused = self.server.management_pause.exists()
            active = self.server.active_requests
        self.send_json(503 if failed or paused else 200, {
            "ok": not failed and not paused, "failed": failed,
            "management_paused": paused, "active_requests": active,
            "provider_refusal": refusals,
            "pool": self.server.pool.snapshot(),
            **({"searches": self.server.searches.snapshot()} if self.server.searches else {}),
            "execution_slots": self.server.limits.concurrency,
            "models": list(self.server.limits.models),
            "memory_high_bytes": self.server.memory_high_bytes,
            "host_memory_low_bytes": self.server.host_memory_low_bytes,
            "history_import_enabled": self.server.pool.allow_history_import,
            "gateway_failover": self.server.gateway_failover,
            "launch_backoff": self.server.launches.snapshot(),
            "plan_usage": self.server.usage.snapshot(),
            "performance": self.server.performance.snapshot(),
            "lost_conversations": self.server.lost_conversations,
        })

    def caller_gone(self):
        """The body was read whole and nothing may follow it on this connection,
        so a readable socket can only mean the caller closed its side."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def join_admission_queue(self, key):
        server = self.server
        with server.admission_lock:
            server.admission_waiting[key] = server.admission_waiting.get(key, 0) + 1

    def leave_admission_queue(self, key):
        server = self.server
        with server.admission_lock:
            left = server.admission_waiting[key] - 1
            if left:
                server.admission_waiting[key] = left
            else:
                del server.admission_waiting[key]

    def lease_when_admitted(self, tenant, body, record, started, expired, may_wait, aside=True):
        """Enter the conversation's lease, waiting while it may belong to a busy
        channel or the relay has no free CLI or memory.

        Subagents of a conversation run on channels of their own and do not wait.
        These refusals come before anything is started and clear when another turn
        on this relay ends, so the caller would only retry them. Waiting dispatches
        nothing, is bounded by half the request budget, and stops for a caller who
        has gone away. Every caller may wait; none is turned away for waiting.
        """
        server = self.server
        key = record["session_pool_key"]
        queued = False
        waited_from = deadline = None
        delay = 0.05
        try:
            while True:
                context = self.lease_session(tenant, body, aside=aside)
                try:
                    return context, context.__enter__()
                except ContractError as error:
                    reason = getattr(error, 'admission_reason', None)
                    if reason:
                        record['admission_reason'] = reason
                    if (not may_wait or str(error) not in ADMISSION_WAIT_CODES
                            or expired.is_set()):
                        raise
                    now = time.monotonic()
                    if waited_from is None:
                        waited_from = now
                        record["admission_wait_code"] = str(error)
                        budget = server.limits.request_seconds / 2 - (now - started)
                        deadline = now + min(server.admission_wait_seconds, budget)
                        self.join_admission_queue(key)
                        queued = True
                    if now >= deadline:
                        raise
                    pause = min(delay, deadline - now)
                time.sleep(pause)
                delay = min(1.0, delay * 2)
                if self.caller_gone():
                    raise Rejection(499, "caller_disconnected_while_waiting")
        finally:
            if queued:
                self.leave_admission_queue(key)
            if waited_from is not None:
                record["admission_wait_ms"] = round((time.monotonic() - waited_from) * 1000)

    def prompt_refusal(self, exc, body, record, code):
        """The provider's words when this request is longer than the model takes, else None."""
        long_prompts = self.server.long_prompts
        if not isinstance(exc, PromptTooLong) and (code not in REPLAYABLE or not long_prompts.said):
            return None
        try:
            key = record["session_pool_key"], body["model"], signature(history_shape(body["messages"]))
        except (KeyError, TypeError, ContractError):
            return exc.words if isinstance(exc, PromptTooLong) else None
        if isinstance(exc, PromptTooLong):
            long_prompts.remember(*key, exc.words)
        return long_prompts.get(*key)

    def policy_closed(self, scope):
        store = getattr(getattr(self.server, 'pool', None), 'channel_store', None)
        return store is not None and store.policy_closed(scope)

    def replay_allowed(self, scope, account):
        server = self.server
        try:
            return (account is not None and not server.latched
                    and not server.management_pause.exists()
                    and not server.maintenance_error
                    and server.refusals.admit() is not None
                    # A dead daemon cannot start a turn. Whose the finished answer is stays the same.
                    and server.relay.failed_health_checks() in ([], [DAEMON_STALE]) and server.proof()
                    and server.closed.get(scope) is None
                    and not self.policy_closed(scope)
                    and account == server.reply_account())
        except Exception:
            # Authorization could not be established. Preserve the original refusal.
            return False

    def serve_replay(self, body, record, code, started, account, request):
        """Answer an identical repeat from the completed turn. Never dispatches."""
        scope, model = record["session_pool_key"], body["model"]
        if request is None or not self.replay_allowed(scope, account):
            return False
        replies = self.server.replies
        reply = replies.load(scope, request, model, config=request)
        if reply is None and code == "native_request_in_flight_no_replay":
            # A waiting repeat runs nothing, so it gives its execution slot back.
            self.server.inference.release()
            self.permit_released = True
            remaining = min(self.server.limits.request_seconds - 5, REPEAT_HEADER_BUDGET) - (
                time.monotonic() - started)
            reply = replies.join(scope, request, model, remaining, config=request)
        # A wait can outlive the account, its proof or the caller's session.
        if reply is None or not self.replay_allowed(scope, account):
            return False
        record.update(replayed=True, replay_of=code, usage=dict(ZERO_USAGE),
                      message_id=reply["message"].get("id"))
        try:
            self.send_response(200)
            self.send_header("Connection", "close")
            if body.get("stream"):
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                for event in reply["events"]:
                    event = without_usage(event)
                    encoded = ("event: " + event["type"] + "\ndata: "
                               + json.dumps(event, separators=(",", ":")) + "\n\n").encode()
                    record["response_bytes"] += len(encoded)
                    self.wfile.write(encoded)
            else:
                encoded = json.dumps({**reply["message"], "usage": dict(ZERO_USAGE)}).encode()
                record["response_bytes"] += len(encoded)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(encoded)
            self.wfile.flush()
            record.update(status=200, complete=True)
        except OSError:
            record["status"] = 499
        return True

    def refuse_running(self, record, body):
        """Before any refusal that a pool takes as leave to run the request elsewhere.

        A repeat of a request that is running here is not one of those: it was dispatched
        and will be paid for, whatever has become of the seat since, and whether or not its
        account can still be read. Its caller gets the 429 of a busy conversation, which
        moves nothing to another account, and tries again.
        """
        for request, account in self.server.replies.running_in(record["session_pool_key"]):
            if request == reply_signature(body, account):
                raise Rejection(429, "session_busy")

    def refuse_unready(self, record, failed, tenant, body, original_body):
        """The 503 of an unready seat.

        Where only the daemon died the account is in order. A request this seat has already
        run is then answered as before: from the finished turn, or with the refusal to run it
        twice.
        """
        record["readiness_failures"] = failed
        self.refuse_running(record, original_body)
        claim = self.server.pool.claim(tenant, body) if failed == [DAEMON_STALE] else None
        if claim in REPLAYABLE:
            raise RequestRejected(claim)
        raise Rejection(503, "native_not_ready")

    def do_POST(self):
        self.request_body_read = False
        self.body_read_ms = self.body_sent_bytes = self.stored_body = None
        self.keep_body = False
        self.range_scope = None
        parsed = urlsplit(self.path)
        prewarm = parsed.path == "/v1/messages/prepare" and self.server.allow_prewarm
        if parsed.path != "/v1/messages" and not prewarm:
            return self.send_error_json(404, "not_found")
        if not self.authorized():
            return self.send_error_json(401, "invalid_relay_key")
        if (
            parsed.query not in {"", "beta=true"}
            or parsed.scheme
            or parsed.netloc
            or parsed.fragment
        ):
            return self.send_error_json(400, "invalid_query")
        if self.server.latched:
            return self.send_error_json(503, "upstream_authentication_latched")
        with self.server.counter_lock:
            if self.server.management_pause.exists():
                return self.send_error_json(503, "native_not_ready")
            if not self.server.inference.acquire(False):
                return self.send_error_json(429, "relay_concurrency_limit")
            self.server.active_requests += 1
        # An HTTP/1.1 caller that did not ask to close can be answered on a kept connection.
        # An HTTP/1.0 caller cannot read a chunked answer, whatever it asks for.
        keepable = (bool(self.server.keep_alive_seconds) and not self.close_connection
                    and self.request_version == "HTTP/1.1")
        self.close_connection = True
        record = {
            "at": time.time(),
            "attempts": 0,
            "complete": False,
            "response_bytes": 0,
            "operation": "prepare" if prewarm else "messages",
        }
        request_id = self.headers.get("X-Request-ID", "")
        if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", request_id):
            record["gateway_request_id"] = request_id
        started = time.monotonic()
        committed = False
        disconnected = False
        session = None
        iterator = None
        timer = None
        before = set()
        expired = threading.Event()
        observation = Turn([])
        lease = None
        body = None
        reply_key = None
        account = request_signature = None
        sent_events = []
        self.permit_released = False
        launch_epoch = None
        launch_settled = False
        hold_token = None

        def expire():
            expired.set()
            if session:
                session.failed = True
                session.close()
            try:
                self.connection.shutdown(2)
            except OSError:
                pass

        timer = threading.Timer(self.server.limits.request_seconds, expire)
        timer.daemon = True
        timer.start()
        try:
            raw, body = self.read_message()
            self.request_body_read = True
            tenant = self.authenticated_tenant()
            record.update(request_trace(body, len(raw)))
            record["session_pool_key"] = session_key(tenant, body)
            if self.range_scope is not None:
                if self.range_scope != record["session_pool_key"]:
                    raise Rejection(409, BODY_MISMATCH)
                record["body_ranges_reused"] = True
            record.update(
                {
                    "model": body["model"],
                    "stream": body.get("stream", False),
                    "request_sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            if incompatible_history(body['messages']):
                # Before caching, claiming a tool result or starting a native session.
                record.update(error='foreign_turn', status=400)
                message = 'foreign_turn: incompatible assistant history. Start a new conversation (/clear in Claude Code).'
                if record.get('gateway_request_id'):
                    message += ' (request_id: ' + record['gateway_request_id'] + ')'
                return self.send_json(
                    400,
                    {'type': 'error', 'error': {
                        'type': 'foreign_turn', 'code': 'foreign_turn', 'message': message}},
                    headers=(('x-should-retry', 'false'),),
                )
            if self.keep_body:
                self.stored_body = self.server.bodies.store(
                    record["session_pool_key"], raw, record["request_sha256"])
                if self.body_sent_bytes != len(raw):
                    record["body_sent_bytes"] = self.body_sent_bytes
            if self.policy_closed(record["session_pool_key"]):
                raise Rejection(400, 'upstream_policy_refused_no_replay')
            closed = self.server.closed.get(record["session_pool_key"])
            if closed is not None:
                # Asked before readiness: an unready seat answers 503, and a pool
                # takes a 503 as leave to run the conversation on another account.
                raise SessionClosed(closed)
            original_body = body
            offered = with_inline_tools(body)
            if offered is not body:
                # Tools the caller offers or withdraws inside the conversation.
                record["tools_offered"] = len(offered["tools"])
                body = offered
            failed = self.server.relay.failed_health_checks()
            if "native_device_revoked" in failed:
                self.server.latch()
            account = self.server.reply_account()
            if account is not None and not prewarm:
                request_signature = reply_signature(original_body, account)
            if failed or not self.server.proof():
                self.refuse_unready(record, failed or ["official_proof_unavailable"], tenant, body, original_body)
            if account is None:
                self.refuse_unready(record, ["native_identity_not_ready"], tenant, body, original_body)
            hold_token = self.server.refusals.admit()
            if hold_token is None:
                # The provider has just refused a turn here outright. A turn sent
                # now would be refused too and its conversation closed with it;
                # the 503 of an unready seat lets a pool use another account.
                self.refuse_unready(record, [REFUSAL_HOLD], tenant, body, original_body)
            closed = None if prewarm else self.server.usage.closed_window(body["model"])
            if closed is not None:
                # The account's own window is closed and its reading is recent. The
                # provider would refuse this turn after a dispatch; saying so now
                # dispatches nothing, keeps the conversation's channel untouched, and
                # lets a pool continue the same request on another account.
                if self.serve_replay(body, record, "native_rate_limit", started, account, request_signature):
                    return
                self.refuse_running(record, original_body)
                record["quota_admission"] = closed[0]
                raise QuotaClosed(body["model"], *closed)
            launch_epoch, launch_wait = self.server.launches.admit()
            if launch_epoch is None:
                # A recent launch got no policy confirmation. Start nothing, but a
                # turn this relay already finished can still be answered again.
                record["launch_backoff_seconds"] = launch_wait
                if not prewarm and self.serve_replay(
                        body, record, "request_already_consumed", started, account, request_signature):
                    return
                # The pause is about starting CLIs. A conversation whose own CLI
                # is already running starts nothing, so it is still served. Its
                # outcome neither ends nor lengthens the pause.
                self.refuse_running(record, original_body)
                if prewarm or not self.server.pool.running(tenant, body):
                    raise Rejection(503, LAUNCH_REFUSED)
                record["launch_backoff_bypassed"] = True
            lease_started = time.monotonic()
            # A launch probe decides whether launches resume; it is never held back.
            lease, session = self.lease_when_admitted(
                tenant, body, record, started, expired,
                may_wait=not prewarm and launch_epoch in (None, 0),
                # While launches are paused or on trial, a client's question on the side starts none.
                aside=launch_epoch == 0)
            record["pool_lease_ms"] = round((time.monotonic() - lease_started) * 1000)
            if getattr(session, "background", False) is True:
                record["background_prompt"] = True
            process = getattr(session, "process", None)
            record["native_cli_reused"] = process is not None and process.poll() is None
            # A launch that only probes whether launches may resume keeps its caller a short time.
            session.policy_wait_seconds = POLICY_PROBE_SECONDS if launch_epoch else POLICY_WAIT_SECONDS
            before = set((session.directory / "dispatch").glob("*.consumed.json"))
            if launch_epoch is None and not record["native_cli_reused"]:
                # The CLI went away between the check and the lease.
                raise Rejection(503, LAUNCH_REFUSED)
            if ("admission_wait_ms" in record and launch_epoch == 0
                    and not record["native_cli_reused"] and self.server.launches.snapshot()["failures"]):
                # A launch failed while this caller waited; its pause covers this launch too.
                raise Rejection(503, LAUNCH_REFUSED)
            if account != self.server.reply_account():
                raise Rejection(503, "native_identity_not_ready")
            if account and getattr(session, "history_profile", None) is not None:
                session.admitted_issuer = account[1:]
            if prewarm:
                result = session.prepare_request(body)
                if not result["reused"]:
                    # Only a launch that just happened proves the provider answered.
                    self.server.launches.succeeded()
                    launch_settled = True
                result["idle_ttl_seconds"] = (
                    self.server.pool.prepared_idle_seconds
                    if session.prepared else self.server.pool.idle_seconds
                )
                self.send_json(200, result)
                record.update(status=200, complete=True, reused=result["reused"])
                return
            with self.server.counter_lock:
                if (
                    self.server.max_requests is not None
                    and self.server.accepted >= self.server.max_requests
                ):
                    raise Rejection(429, "canary_budget_consumed")
                self.server.accepted += 1
            reply_key = self.server.replies.begin(record["session_pool_key"], request_signature, account)
            iterator = session.request(body)
            first = next(iterator)
            record["first_event_ms"] = round((time.monotonic() - started) * 1000)
            if launch_epoch is not None:
                self.server.launches.succeeded()
                launch_settled = True
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if keepable:
                    # The answer ends with its last chunk, which is written after this turn's
                    # accounting and the release of its lease, as closing the connection was.
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                committed = True
                try:
                    self.end_headers()
                    self.chunked = keepable
                except OSError:
                    disconnected = True

            def events():
                yield first
                yield from iterator

            for event in events():
                if "first_delta_ms" not in record:
                    field = delta_field(event)
                    if field is not None:
                        record["first_delta_ms"] = round((time.monotonic() - started) * 1000)
                        record["first_delta_field"] = field
                if (
                    "first_content_ms" not in record
                    and event.get("type") == "content_block_delta"
                    and event.get("delta", {}).get("type") == "text_delta"
                    and event["delta"].get("text")
                ):
                    record["first_content_ms"] = round((time.monotonic() - started) * 1000)
                collect(observation, event)
                if (event["type"] == "message_stop" and observation.message
                        and observation.message.get("stop_reason") == "refusal"):
                    record["model_refusal"] = True
                    scope = record["session_pool_key"]
                    # Search/legacy paths may have no configuration-channel store.
                    # Publish the hold before the terminal reaches the client.
                    if not self.policy_closed(scope):
                        self.server.closed.close(scope, "model_policy_refusal")
                sent_events.append(event)
                encoded = (
                    "event: "
                    + event["type"]
                    + "\ndata: "
                    + json.dumps(event, separators=(",", ":"))
                    + "\n\n"
                ).encode()
                record["response_bytes"] += len(encoded)
                if record["response_bytes"] > self.server.limits.response_bytes:
                    raise Rejection(502, "upstream_response_too_large")
                if body.get("stream") and not disconnected:
                    try:
                        self.write_event(encoded)
                    except OSError:
                        disconnected = True
                if observation.message:
                    record.update(
                        {
                            "message_id": observation.message["id"],
                            "usage": observation.message.get("usage", {}),
                        }
                    )
                    if event["type"] == "message_start":
                        dropped = dropped_thinking(observation.message)
                        if dropped:
                            record["thinking_dropped"] = dropped
                if event["type"] == "message_stop":
                    record["complete"] = True
            if (record["complete"] and not record.get("model_refusal")
                    and account == self.server.reply_account()):
                self.server.replies.store(record["session_pool_key"], request_signature,
                                          body["model"], observation.message, sent_events,
                                          config=request_signature)
            if not body.get("stream") and not disconnected:
                try:
                    encoded = json.dumps(observation.message).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Connection", "close")
                    committed = True
                    self.end_headers()
                    self.wfile.write(encoded)
                    self.wfile.flush()
                except OSError:
                    disconnected = True
            record["status"] = 499 if disconnected else 200
            if record["complete"]:
                # A whole answer from the provider: the account behind this seat takes turns.
                self.server.refusals.answered(hold_token)
            if disconnected:
                # The generator has committed its genuine terminal checkpoint.
                # Retire the transport, retaining history and consumed grants.
                session.suspended = True
                session.close(graceful=True)
        except Exception as exc:
            if isinstance(exc, ProviderUnauthorized) and grant_token_revoked(session):
                # A revoked upstream login and a revoked device have different
                # lifetimes. Keep the old login out even after verified swaps.
                record["oauth_token_revoked"] = True
                try:
                    self.server.relay.retire_issuer(session.grant_issuer)
                except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
                    # Ambiguous identity or unavailable storage: fail closed.
                    record["issuer_retirement_failed"] = True
                    try:
                        self.server.latch()
                    except OSError:
                        record["auth_latch_write_failed"] = True
            if session and not isinstance(exc, RequestRejected):
                session.failed = True
                session.close()
            code = (
                exc.code
                if isinstance(exc, Rejection)
                else (
                    str(exc).split(" ", 1)[0]
                    if isinstance(exc, ContractError)
                    else "native_transport_error"
                )
            )
            # Use the existing closed-session envelope understood by every gateway.
            # A queued request can reach this point after a sibling was refused.
            if code == "upstream_policy_refused_no_replay":
                exc = SessionClosed({"session_closed": True, "upstream_status": 403,
                                     "upstream_type": "model_policy_refusal"})
                code = exc.code
            elif expired.is_set():
                code = "native_request_deadline"
            if code == LAUNCH_REFUSED and launch_epoch is not None and not launch_settled:
                self.server.launches.failed(launch_epoch)
                launch_settled = True
            if (code in REPLAYABLE and not committed and not prewarm
                    and request_signature is not None
                    and self.serve_replay(body, record, code, started, account, request_signature)):
                return
            error_details = (dict(exc.details)
                             if isinstance(exc, (NativeRateLimit, NativeProviderError, QuotaClosed,
                                                 ProviderRefusal, ProviderUnauthorized, SessionClosed)) else None)
            if error_details:
                record["upstream_error"] = error_details
            if code == "unsupported_thinking_configuration" and isinstance(body, dict):
                record["thinking"] = safe_thinking_summary(body.get("thinking"))
            if code == "request_already_consumed" and isinstance(body, dict):
                record["final_turn"] = final_turn_shape(body)
            if code == "unsupported_request_parameter" and isinstance(body, dict):
                # Field names only, never values. A name this relay does not know is
                # kept when it has the shape of an API field name, so that a client's
                # new parameter can be identified (2026-12-13: `fallbacks`).
                known = {'model', 'messages', 'system', 'tools', 'metadata', 'max_tokens',
                         'stream', 'thinking', 'output_config', 'context_management',
                         'tool_choice', 'temperature', 'cache_control', 'top_p', 'top_k',
                         'stop_sequences', 'service_tier', 'betas', 'extra_body',
                         'speed', 'inference_geo', 'container', 'mcp_servers', 'fallbacks'}
                unknown = {key for key in body if isinstance(key, str)} - known
                record['parameter_keys'] = sorted(set(body) & known)
                record['unknown_parameter_count'] = len(set(body) - known)
                record['unknown_parameters'] = sorted(
                    key for key in unknown if re.fullmatch(r'[a-z][a-z0-9_]{0,39}', key))[:8]
            status = failure_status(exc, code, expired.is_set())
            consumed = (
                set((session.directory / "dispatch").glob("*.consumed.json")) - before
                if session else set()
            )
            if code == "native_request_consumed_no_replay":
                error_details = {"no_replay": True}
                record["no_replay"] = True
            refused = None if committed else provider_refusal(exc)
            too_long = None if committed or prewarm else self.prompt_refusal(exc, body, record, code)
            if isinstance(exc, SessionClosed):
                record["session_closed"] = True
            if refused is not None:
                # The provider declined this conversation outright: nothing ran and
                # nothing was counted. Say exactly that, and close the conversation
                # here. A 400, so that no pool runs it on another account by itself;
                # the caller in front reads `session_closed` and stops it everywhere.
                status, code = 400, SESSION_CLOSED
                error_details = self.server.closed.close(record.get("session_pool_key"), refused)
                record["upstream_error"] = error_details
                record["session_closed"] = True
                # And take nothing new for now: the next conversations would meet the same answer.
                record["refusal_hold_seconds"] = self.server.refusals.refused()
            elif too_long is not None:
                # The provider refused the input for its length: nothing ran and nothing
                # was counted. Its own words make the caller's client compact the
                # conversation and go on; the next request is another, shorter one.
                status, code, error_details = 400, PROMPT_TOO_LONG, None
                record.pop("no_replay", None)
                record["prompt_limit"] = too_long
            elif not committed and record.get("oauth_token_revoked"):
                # No automatic retry hint for a confirmed credential revocation.
                record.update(native_error=code, retry_same_request=False)
            elif not committed and isinstance(exc, ProviderUnauthorized):
                # The provider refused the login of the account behind this seat on
                # the one request sent: nothing ran and nothing was counted. That is
                # about the account, not the conversation, so the conversation stays
                # open and the caller gets the 503 of a seat that is not ready: a
                # pool continues the same request on another account. This seat takes
                # nothing new meanwhile; its own health learns of the account at the
                # next control-plane sync, a minute or more later (34064, 2026-12-21:
                # 401 at 15:23:33, account event 15:24:06, sync 15:25:02).
                error_details = {**error_details, "retry": "same_request"}
                record.update(native_error=code, upstream_error=error_details, retry_same_request=True,
                              refusal_hold_seconds=self.server.refusals.refused())
            elif not committed and consumed:
                # A 5xx can make an upstream pool redispatch this paid turn.
                # An inadmissible turn must not be retried by a pool or SDK.
                upstream_status = consumed_gateway_status(consumed)
                if upstream_status is not None:
                    code = "native_upstream_gateway_error"
                    error_details = {"upstream_type": "gateway_error", "upstream_status": upstream_status}
                    record["upstream_error"] = error_details
                record["native_error"] = code
                if upstream_status in (502, 503) and refused_unbilled(session):
                    # Nothing was produced or counted, so the same request is
                    # admitted again. Still a 400: the caller decides to resend,
                    # a pool must not move the turn to another account by itself.
                    status = 400
                    error_details = {**error_details, "retry": "same_request"}
                    record["retry_same_request"] = True
                    if self.server.gateway_failover:
                        # Unless the operator has accepted what cannot be seen from here: the
                        # provider may have worked on the turn before its gateway gave up. Then
                        # the 503 of a refused login: a pool continues on another account.
                        status = 503
                        error_details["unbilled"] = record["gateway_failover"] = True
                elif (isinstance(exc, NativeRateLimit) and upstream_status is None
                        and (reset_seconds := quota_failover(session, exc)) is not None):
                    # The provider refused the turn at its usage window: nothing was
                    # produced or counted. A 429 naming the model and its reset lets
                    # the pool cool this model here and continue on another account.
                    status, code = 429, "native_rate_limit"
                    error_details = {**exc.details, "unbilled": True, "reset_seconds": reset_seconds}
                    record["upstream_error"] = error_details
                    record["quota_failover"] = True
                elif getattr(session, "native_tools", ()):
                    # A search has no conversation to protect: nothing was answered,
                    # and the caller's model may simply search again. Still a 400,
                    # so that a pool does not run it on another account by itself.
                    status, code = 400, "native_search_failed"
                    error_details = {**(error_details or {}), "retry": "same_request"}
                    record["retry_same_request"] = True
                else:
                    status, code = 400, "native_request_consumed_no_replay"
                    record['no_replay'] = True
                    if error_details:
                        error_details = {**error_details, "no_replay": True}
                if self.server.relay.authorization_revoked():
                    self.server.latch()
                    code = 'device_revoked'
            record.update({"error": code, "status": 499 if disconnected else status})
            if not committed:
                try:
                    self.send_error_json(status, code, error_details, message=too_long or (
                        unknown_field_message(body) if code == "unsupported_request_parameter" else None))
                except OSError:
                    record["status"] = 499
            elif not disconnected and not record["complete"]:
                try:
                    self.write_event(
                        (
                            "event: error\ndata: "
                            + json.dumps(
                                {
                                    "type": "error",
                                    "error": {"type": "api_error", "message": code,
                                              **({"details": error_details} if error_details else {})},
                                }
                            )
                            + "\n\n"
                        ).encode()
                    )
                except OSError:
                    pass
        finally:
            if timer:
                timer.cancel()
            try:
                if iterator:
                    iterator.close()
                if session:
                    consumed = set(
                        (session.directory / "dispatch").glob("*.consumed.json")
                    )
                    record["attempts"] = len(consumed - before)
                    first = first_upstream_error(consumed - before)
                    if first:
                        record["first_upstream_error"] = first
                    for field in ("cold_reason", "launch_ms", "stop_sequence", "branch_note", "unsent_results",
                                  "search"):
                        value = getattr(session, field, None)
                        if value is not None:
                            record[field] = value
                    channel = getattr(session, "fixed_signature", None)
                    if isinstance(channel, str):
                        record["channel"] = channel[:12]
                if self.server.relay.authorization_revoked():
                    self.server.latch()
                record["duration_ms"] = round((time.monotonic() - started) * 1000)
                if self.requests_served:
                    # How many answers this connection carried before this request.
                    record["connection_reuse"] = self.requests_served
                if self.body_read_ms is not None:
                    record["body_read_ms"] = self.body_read_ms
                record["authentication_latched"] = self.server.latched
                self.server.audit(record)
            finally:
                try:
                    if lease:
                        if session is not None and getattr(session, "admitted_issuer", None):
                            session.admitted_issuer = None
                        lease.__exit__(None, None, None)
                finally:
                    self.server.replies.finish(reply_key)
                    if launch_epoch is not None and not launch_settled:
                        self.server.launches.release(launch_epoch)
                    if not self.permit_released:
                        self.server.inference.release()
                    with self.server.counter_lock:
                        self.server.active_requests -= 1
                    if self.chunked and record.get("status") == 200 and record["complete"]:
                        # A whole answer on a kept connection: end it, and wait for the next
                        # request. Anything else ends as a cut stream on a closed connection.
                        try:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                            self.close_connection = False
                            self.requests_served += 1
                        except OSError:
                            pass


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("--home", type=Path, required=True)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--dispatch-proxy", type=Path, required=True)
    p.add_argument("--binding", type=int, required=True)
    p.add_argument("--org", type=int, required=True)
    p.add_argument("--model", action="append", required=True)
    p.add_argument("--port", type=int, default=18786)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--max-body-mib", type=int, choices=range(1, 33), default=8)
    p.add_argument("--reclaude", default="/opt/native/reclaude")
    p.add_argument("--private-host")
    p.add_argument("--proof-file", type=Path)
    p.add_argument("--max-requests", type=int)
    p.add_argument("--session-budget-usd", type=float)
    p.add_argument("--idle-seconds", type=float, default=1800)
    p.add_argument("--recognize-personal-max", action="store_true")
    p.add_argument("--allow-prewarm", action="store_true")
    p.add_argument("--allow-history-import", action="store_true")
    p.add_argument("--cache-text-prefix", action="store_true",
                   help="Experimental: cache one explicit 1h text prefix on a verified CLI")
    p.add_argument("--prepared-idle-seconds", type=float, default=120)
    p.add_argument("--memory-high-bytes", type=int, default=0)
    p.add_argument("--memory-current-file", type=Path, default=Path("/sys/fs/cgroup/memory.current"))
    # Relays that share one machine: no new CLI while it has less memory available than this.
    p.add_argument("--host-memory-low-bytes", type=int, default=0)
    p.add_argument("--host-memory-file", type=Path, default=Path("/proc/meminfo"))
    p.add_argument("--configuration-channels", action="store_true")
    # A subagent's channel starts from the transcript of the turn it was forked at.
    # With this flag it is rebuilt from the caller's history, as before 2026-12-14.
    p.add_argument("--no-native-branches", action="store_true")
    # After this many seconds without a reading the relay reads /usage through a CLI
    # of its own; turns count as readings. 0 reads only on request.
    p.add_argument("--usage-sync-seconds", type=int, default=1800)
    # Without the reader nothing but a restart ends the hold after an outright refusal.
    p.add_argument("--no-usage-sync", action="store_true")
    # A caller's web search is run by a CLI of its own with the CLI's WebSearch tool.
    # With --no-web-search such a request is refused, as before 2026-12-14.
    p.add_argument("--no-web-search", action="store_true")
    p.add_argument("--search-capacity", type=int, choices=range(1, 9), default=2)
    # What the relay keeps of a conversation is removed once nobody has continued it
    # for this many days: channel directories, registry and the CLI's transcripts. 0 keeps all.
    p.add_argument("--session-retention-days", type=float, default=7.0)
    # A gateway may send a body as what differs from one this relay kept for it.
    # With --no-body-delta nothing is kept and every body arrives whole.
    p.add_argument("--no-body-delta", action="store_true")
    # A turn the provider's gateway refused with 502 or 503, with nothing produced or counted,
    # may then be run by a pool on another account. Without it the caller has to send it again.
    p.add_argument("--gateway-failover", action="store_true")
    # A streamed answer leaves its connection open this long for the gateway's next request.
    # Longer than a gateway keeps an idle connection itself (90 seconds); 0 closes every one.
    p.add_argument("--keep-alive-seconds", type=int, default=150)
    args = p.parse_args()
    if args.keep_alive_seconds and not 120 <= args.keep_alive_seconds <= 900:
        p.error("keep-alive is a number of seconds from 120 to 900, or 0 to close every connection")
    if args.session_retention_days and not 1 <= args.session_retention_days <= 3650:
        p.error("session retention is a number of days from 1 to 3650, or 0 to keep everything")
    if args.cache_text_prefix and (not args.allow_history_import or args.session_budget_usd is not None):
        p.error("text prefix caching requires history import and an account budget")
    if args.configuration_channels and args.session_budget_usd is not None:
        p.error("configuration channels require an account budget, not a per-CLI session budget")
    limits = Limits(models=tuple(args.model), concurrency=args.concurrency,
                    body_bytes=args.max_body_mib * 1024 * 1024)
    health = NativeHealth(args.home, args.binding, UNANSWERED_SYNC_GRACE_SECONDS,
                          account_state=args.root, proc="/proc")
    env = {
        "HOME": str(args.home),
        "USER": "reclaude",
        "LOGNAME": "reclaude",
        "PATH": "/opt/native:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TZ": "UTC",
        "TERM": "dumb",
    }

    observers = {}

    def read_usage():
        return usage_probe([args.reclaude, "--org", str(args.org), "cli"], env, args.dispatch_proxy,
                           args.root / "usage-probe", args.model[0])

    def factory(directory, body):
        session = build_session(directory, body)
        session.usage_observer = observers.get("usage")
        session.dispatch_blocked = lambda: server.latched or health.dispatch_blocked()
        return session

    def build_session(directory, body):
        return Session(
            directory,
            [args.reclaude, "--org", str(args.org), "cli"],
            env,
            body,
            timeout=limits.request_seconds,
            require_policy=True,
            personal_max_profile=(args.home / ".rec/claude/accounts" / str(args.binding) / "config"
                                  if args.recognize_personal_max else None),
            dispatch_proxy=args.dispatch_proxy,
            restore=True,
            cache_text_prefix=args.cache_text_prefix,
            session_budget_usd=args.session_budget_usd,
            history_profile=(args.home / '.rec/claude/accounts' / str(args.binding) / 'config'
                             if args.allow_history_import else None),
        )

    def search_factory(directory, body):
        session = SearchSession(
            directory,
            [args.reclaude, "--org", str(args.org), "cli"],
            env,
            body,
            timeout=limits.request_seconds,
            require_policy=True,
            personal_max_profile=(args.home / ".rec/claude/accounts" / str(args.binding) / "config"
                                  if args.recognize_personal_max else None),
            dispatch_proxy=args.dispatch_proxy,
            session_budget_usd=args.session_budget_usd,
        )
        session.usage_observer = observers.get("usage")
        session.dispatch_blocked = lambda: server.latched or health.dispatch_blocked()
        return session

    def proof():
        if args.proof_file is None:
            return True

        try:
            validate_official(
                json.loads(args.proof_file.read_text()),
                args.binding,
                args.org,
                time.time() * 1000,
            )
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    server = NativeServer(
        (args.private_host or "127.0.0.1", args.port),
        health,
        load_relay_key(args.key_file),
        args.root,
        factory,
        limits=limits,
        proof=proof,
        private_host=args.private_host,
        max_requests=args.max_requests,
        idle_seconds=args.idle_seconds,
        recover=factory,
        allow_prewarm=args.allow_prewarm,
        prepared_idle_seconds=args.prepared_idle_seconds,
        memory_high_bytes=args.memory_high_bytes,
        host_memory_low_bytes=args.host_memory_low_bytes,
        host_memory_file=args.host_memory_file,
        memory_current_file=args.memory_current_file,
        allow_history_import=args.allow_history_import,
        configuration_channels=args.configuration_channels,
        native_branches=not args.no_native_branches,
        usage_sync_seconds=max(0, args.usage_sync_seconds),
        read_usage=None if args.no_usage_sync else read_usage,
        search_factory=None if args.no_web_search else search_factory,
        search_capacity=args.search_capacity,
        retention_seconds=int(args.session_retention_days * 86400),
        profile=args.home / ".rec/claude/accounts" / str(args.binding) / "config",
        body_delta=not args.no_body_delta,
        keep_alive_seconds=args.keep_alive_seconds,
        gateway_failover=args.gateway_failover,
    )
    observers["usage"] = server.usage.observe_turn

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    (args.root / "server.ready.safe.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "listen": server.server_address,
                "concurrency": args.concurrency,
                "max_body_bytes": limits.body_bytes,
                "models": args.model,
                "idle_seconds": args.idle_seconds,
                "prepared_idle_seconds": server.pool.prepared_idle_seconds,
                "memory_high_bytes": args.memory_high_bytes,
                "host_memory_low_bytes": args.host_memory_low_bytes,
                "history_import_enabled": args.allow_history_import,
                "configuration_channels_enabled": args.configuration_channels,
            }
        )
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
        (args.root / "server.stopped.safe.json").write_text(
            json.dumps({"accepted_requests": server.accepted})
        )


if __name__ == "__main__":
    main()
