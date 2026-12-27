"""Durable configuration channels within one authenticated logical session."""
from dataclasses import asdict, dataclass, replace
import fcntl
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import native_bridge_session as native
from native_history_boundary import BoundaryError, control_record, pending_record, validate_record
from native_paid_sibling import CompletedBoundary, PaidSibling
from native_channel_policy import Channel, Identity, Snapshot, request_identity
from native_quota_rejection import rejected_request, retired_request
from native_tool_handoff import ToolHandoff, accompanying_words, given_results
from native_terminal_error import terminal_failure, unauthorized_refusal, unbilled_gateway_failure


# An unknown terminal may still be executing upstream. Only after the channel's
# evidence has been quiet this long may a different caller turn continue the
# conversation in a new channel (its claimed requests remain consumed).
ABANDON_AFTER_SECONDS = 600

# An identical request whose turn the provider's gateway refused unbilled may be
# dispatched again this many times within one conversation.
UNBILLED_REDISPATCHES = 2

# After this many branches in a row failed at their first turn, new channels are
# imported from the caller's history again until the worker restarts.
BRANCH_FAILURES = 3


@dataclass(frozen=True)
class BranchPoint:
    """A paid tool turn of this conversation that a new channel's history ends at."""
    channel: str
    directory: Path
    native_id: str
    # None while the turn's answer is still being written: its transcript names it by its calls.
    message_id: str | None
    request: str
    # The answer as it was issued, in the bridge's history shape; None when no witness is kept.
    answer: dict | None
    tool_ids: frozenset = frozenset()
    # Additional messages the caller supplies between this answer and its last one.
    rewrite_tail: int = 0
    issued_thinking: frozenset = frozenset()
    # In memory only, from the exact paid prefix validated by _issued_turn.
    prefix_replies: tuple = ()
    # The conversation as it stood with this answer, as its checkpoint recorded it.
    history_sha256: str | None = None


def quiet_seconds(directory, now):
    newest = 0.0
    for path in (directory / 'continuation.json', directory / 'stdout.private.jsonl'):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            pass
    for sub in ('caller-grants', 'dispatch'):
        try:
            for path in (directory / sub).iterdir():
                newest = max(newest, path.stat().st_mtime)
        except OSError:
            pass
    return now - newest


def closed_locally(directory, state, claims):
    """The worker itself stopped this failed channel's CLI, proxy and reader.

    The witness names the native session and the last grant that session
    object authorized. It must still be the channel's newest grant: a grant
    issued after the witness, another session's witness, or a channel that is
    not failed (a worker restart leaves in_flight) proves nothing, and those
    wait out the quiet period. A session restored after a restart that failed
    before authorizing anything is accepted when the newest grant belongs to a
    completed turn.
    """
    try:
        path = directory / 'local-closure.json'
        if (state.get('status') != 'failed' or directory.is_symlink() or path.is_symlink()
                or path.stat().st_size > 4096):
            return False
        witness = json.loads(path.read_text())
        if (not isinstance(witness, dict) or set(witness) != {'native_id', 'grant_id'}
                or not isinstance(state.get('native_id'), str)
                or witness['native_id'] != state['native_id']):
            return False
        grant = directory / 'dispatch/grant.json'
        if not grant.exists():
            return witness['grant_id'] is None
        if grant.is_symlink() or grant.stat().st_size > 16384:
            return False
        newest = json.loads(grant.read_text()).get('id')
        if not isinstance(newest, str) or not newest:
            return False
        if witness['grant_id'] is None:
            return any(claim.get('grant_id') == newest and claim.get('state') == 'complete'
                       for claim in claims.values())
        return witness['grant_id'] == newest
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def durable_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise native.ContractError('native_channel_evidence_unknown')
    sync_directory(path.parent)


def write_json(path, value, *, exclusive=False):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    target = path if exclusive else path.with_suffix('.tmp')
    descriptor = os.open(target, flags | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    if not exclusive:
        os.replace(target, path)
    sync_directory(path.parent)


def read_json(path):
    if path.is_symlink():
        raise native.ContractError('native_channel_evidence_unknown')
    try:
        with path.open() as stream:
            return json.load(stream)
    except (OSError, ValueError):
        raise native.ContractError('native_channel_evidence_unknown') from None


class ChannelStore:
    def __init__(self, root, native_branches=True):
        self.root = Path(root)
        self.native_branches = native_branches
        self.branch_lock = threading.Lock()
        self.branch_counts = {'started': 0, 'completed': 0, 'failed': 0, 'failures_in_a_row': 0}
        self.directory = self.root / '.configuration-channels'
        durable_directory(self.directory)
        self.lease = (self.directory / 'pool.lock').open('a')
        try:
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lease.close()
            raise native.ContractError('native_pool_already_running') from None

    def close(self):
        if not self.lease.closed:
            fcntl.flock(self.lease, fcntl.LOCK_UN)
            self.lease.close()

    def document(self, logical):
        path = self.directory / (logical + '.json')
        if not path.exists():
            # Old directories have no complete caller-to-grant index. They retain
            # their existing path and guards; never infer a fresh paid branch.
            if (self.root / logical / '.configuration-channel.json').exists():
                raise native.ContractError('native_channel_evidence_unknown')
            return None if (self.root / logical).exists() else {
                'version': 1, 'logical': logical, 'channels': {}}
        value = read_json(path)
        if (value.get('version') != 1 or value.get('logical') != logical
                or not isinstance(value.get('channels'), dict)):
            raise native.ContractError('native_channel_evidence_unknown')
        return value

    def register(self, logical, key, body, sibling=None, tool_handoff=None):
        document = self.document(logical)
        if document is None or key in document['channels']:
            raise native.ContractError('native_channel_evidence_unknown')
        identity = asdict(request_identity(logical, body, native))
        if sibling:
            identity['paid_sibling'] = sibling.serialize()
        if tool_handoff:
            identity['tool_handoff'] = asdict(tool_handoff)
        document['channels'][key] = identity
        write_json(self.directory / (logical + '.json'), document)

    def prepare_channel(self, decision, body, factory, recover):
        """Publish membership last; a failed preparation cannot poison the parent's registry."""
        logical, key = decision.logical_key, decision.channel_key
        registry = self.directory / (logical + '.json')
        if not registry.exists():
            write_json(registry, {'version': 1, 'logical': logical, 'channels': {}}, exclusive=True)
        target = self.root / key
        if target.exists():
            # The atomic directory move may have succeeded before a process exit.
            # Only an attached, never-dispatched prepared directory can finish publication.
            marker = {'version': 1, 'logical': logical, 'channel': key}
            if (target.is_symlink() or read_json(target / '.configuration-channel.json') != marker
                    or read_json(target / 'continuation.json').get('status') != 'prepared'
                    or any((target / 'caller-grants').glob('*.json'))
                    or any((target / 'dispatch').glob('*.json')) or recover is None):
                raise native.ContractError('native_channel_evidence_unknown')
            session = recover(target, body)
        else:
            with tempfile.TemporaryDirectory(prefix='.prepare-channel-', dir=self.root) as staging:
                initial = Path(staging) / key
                session = factory(initial, body)
                session.checkpoint('prepared')
                self.attach(session, logical)
                os.rename(initial, target)
                session.directory = target
                sync_directory(self.root)
        self.attach(session, logical)
        self.register(logical, key, body, decision.sibling, decision.tool_handoff)
        return session

    def attach(self, session, logical):
        if session.budget_options:
            raise native.ContractError('native_channel_session_budget_unsupported')
        path = session.directory / '.configuration-channel.json'
        expected = {'version': 1, 'logical': logical, 'channel': session.directory.name}
        if path.exists():
            if read_json(path) != expected:
                raise native.ContractError('native_channel_evidence_unknown')
        else:
            write_json(path, expected, exclusive=True)
        session.channel_store = self
        session.policy_scope = logical

    def policy_path(self, logical):
        if (not isinstance(logical, str) or len(logical) != 64
                or set(logical) - set('0123456789abcdef')):
            raise native.ContractError('native_channel_evidence_unknown')
        return self.directory / (logical + '.policy-closed')

    def policy_closed(self, logical):
        try:
            self.policy_path(logical).lstat()
        except FileNotFoundError:
            return False
        return True

    def check_policy(self, logical):
        if self.policy_closed(logical):
            raise native.ContractError('upstream_policy_refused_no_replay')

    def snapshot(self, logical, entries, capacity, *, stopped=False, pressure=False, requested_model=None):
        self.check_policy(logical)
        document = self.document(logical)
        if document is None:
            return None
        channels, consumed, issued_tools = [], set(), set()
        unbilled = {}
        unbilled_retries = set()
        complete, unknown = True, False
        paid = {}
        # A channel whose own turn failed or never reached a terminal is
        # abandoned: its claimed requests stay consumed (never replayed), but
        # its evidence no longer decides a different caller turn.
        abandoned, abandoned_requests, abandoned_tools, live_tools = set(), set(), set(), set()
        inflight_requests = set()
        inflight_results = set()
        # Tool results every claim was given, the calls each completed turn issued
        # with its dispatch time, and the newest claim that recorded no results.
        taken_results, issued_at, unwitnessed = set(), {}, 0
        # The same results with what each such claim recorded the caller said along with them.
        taken_words = set()
        # Calls that answers still being written have issued so far.
        streaming = set()
        for key, raw_identity in document['channels'].items():
            if (len(key) != 64 or any(c not in '0123456789abcdef' for c in key)
                    or raw_identity.get('logical_key') != logical):
                raise native.ContractError('native_channel_evidence_unknown')
            directory = self.root / key
            entry = entries.get(key)
            busy = bool(entry and entry.busy)
            if busy and getattr(entry, 'request', None):
                inflight_requests.add(entry.request)
            if busy and inflight_results is not None:
                ids = getattr(entry, 'result_ids', None)
                if ids is None:
                    inflight_results = None
                else:
                    inflight_results.update(ids)
            if busy:
                streaming.update(t for t in getattr(entry.session, 'streaming_tools', ())
                                 if isinstance(t, str) and t)
            # A busy channel's own turn is still writing its evidence. It cannot
            # decide another channel's turn; that turn's policy keeps clear of it.
            settled, certain = True, True
            state_path = directory / 'continuation.json'
            state = read_json(state_path) if state_path.exists() else {}
            session = entry.session if entry else None
            if not state and session is not None and not session.history and not session.failed:
                state = {'status': 'prepared'}
            status = 'failed' if session is not None and session.failed else state.get('status', 'unknown')
            length = state.get('history_length', 0)
            history_sha = state.get('history_sha256', native.signature([]))
            controls = native.checkpoint_controls(directory, state)
            pending_witness = native.checkpoint_pending(directory, state)
            if controls is None and session is not None and session.history:
                controls = control_record(native.history_shape(session.history))
            if (pending_witness is None and session is not None and session.history
                    and status == 'awaiting_tools'):
                pending_witness = pending_record(native.history_shape(session.history))
            paid_input = None
            completed = []
            pending = frozenset(getattr(session, 'pending_ids', ()))
            # A nonresident tool wait cannot be branched: the existing native
            # recover() still verifies the exact result set on its own path.
            claims = directory / 'caller-grants'
            claim_values = {path.stem: read_json(path) for path in claims.glob('*.json')}
            rejected = rejected_request(directory, state, claim_values, time.time(), requested_model=requested_model) if status == 'failed' else None
            retired_quota = rejected or (retired_request(directory, state, claim_values, time.time(),
                                                        requested_model=requested_model) if status == 'failed' else None)
            terminal = terminal_failure(directory, state, claim_values) if status == 'failed' else None
            terminal_error = terminal.request if terminal else None
            refused_unbilled = ((unbilled_gateway_failure(directory, state, claim_values)
                                 or unauthorized_refusal(directory, state, claim_values))
                                if terminal_error and not retired_quota else None)
            if refused_unbilled:
                unbilled[refused_unbilled] = unbilled.get(refused_unbilled, 0) + 1
            if retired_quota:
                status = 'quota_rejected'
            elif terminal_error:
                status = 'terminal_error'
            known_grants = set()
            channel_unknown = False
            channel_tools = set()
            for request, claim in claim_values.items():
                if (len(request) != 64 or any(c not in '0123456789abcdef' for c in request)
                        or claim.get('request_sha256') != request):
                    raise native.ContractError('native_channel_evidence_unknown')
                if request not in {rejected, refused_unbilled}:
                    consumed.add(request)
                adoption_sha = claim.get('history_adoption_sha256')
                if adoption_sha is not None:
                    adoption = directory / 'history-adoptions' / (request + '.json')
                    value = read_json(adoption)
                    if (value.get('channel') != key or value.get('request_sha256') != request
                            or hashlib.sha256(adoption.read_bytes()).hexdigest() != adoption_sha):
                        raise native.ContractError('native_channel_evidence_unknown')
                    witness = native.checkpoint_pending(directory, {**value, 'status': 'awaiting_tools'})
                    if (witness is None or native.signature(witness['assistant'])
                            != value.get('original_assistant_sha256')):
                        raise native.ContractError('native_channel_evidence_unknown')
                grant_id = claim.get('grant_id')
                if (not isinstance(grant_id, str) or len(grant_id) != 36
                        or any(c not in '0123456789abcdef-' for c in grant_id)):
                    raise native.ContractError('native_channel_evidence_unknown')
                known_grants.add(grant_id)
                # During tool-result adoption the CLI clears its live IDs before
                # publishing the next checkpoint. Pair the published history
                # with the IDs from its own claim when the entry is busy.
                if (status == 'awaiting_tools'
                        and (session is None or (entry.busy and claim.get('state') == 'complete'))
                        and state.get('request_sha256') == request
                        and state.get('history_sha256') == claim.get('history_sha256')):
                    pending = frozenset(claim.get('pending_ids', ()))
                record = directory / 'dispatch' / (grant_id + '.consumed.json')
                receipt = read_json(record) if record.is_file() else {}
                given = claim.get('tool_results')
                at_ms = receipt.get('at_ms')
                if isinstance(given, dict):
                    if any(not isinstance(tool, str) or not tool or not isinstance(digest, str)
                           or len(digest) != 64 or set(digest) - set('0123456789abcdef')
                           for tool, digest in given.items()):
                        raise native.ContractError('native_channel_evidence_unknown')
                    words = claim.get('tool_turn_words')
                    if words is not None and (not isinstance(words, str) or len(words) != 64
                                              or set(words) - set('0123456789abcdef')):
                        raise native.ContractError('native_channel_evidence_unknown')
                    if given:
                        taken_results.add((request, frozenset(given.items())))
                        taken_words.add((request, frozenset(given.items()), words))
                else:
                    # A claim from before results were recorded: nothing it may have
                    # been given is known, so no later call can be told apart from it.
                    unwitnessed = max(unwitnessed, at_ms if type(at_ms) is int and at_ms > 0 else float('inf'))
                if (claim.get('state') == 'complete' and type(at_ms) is int and at_ms > 0
                        and isinstance(claim.get('pending_ids'), list)):
                    for tool in claim['pending_ids']:
                        if isinstance(tool, str) and tool:
                            issued_at[tool] = max(at_ms, issued_at.get(tool, 0))
                if (claim.get('state') == 'policy_refused' and receipt.get('id') == grant_id
                        and valid_usage(claim.get('terminal_usage'))):
                    status = 'policy_refused'
                    continue
                if request in {retired_quota, terminal_error}:
                    continue
                if claim.get('state') != 'complete':
                    # The request is known (its claim is durable), so an exact
                    # resend stays consumed; only its terminal is unknown.
                    channel_unknown = True
                elif receipt.get('id') != grant_id:
                    certain = False
                elif (isinstance(claim.get('terminal_usage'), dict)
                      and all(type(claim['terminal_usage'].get(k)) is int and claim['terminal_usage'][k] >= 0
                              for k in ('input_tokens', 'output_tokens'))):
                    paid[(key, request)] = claim.get('history_sha256')
                    tool_ids = claim.get('pending_ids', [])
                    if not isinstance(tool_ids, list) or any(not isinstance(t, str) or not t for t in tool_ids):
                        raise native.ContractError('native_channel_evidence_unknown')
                    issued_tools.update(tool_ids)
                    channel_tools.update(tool_ids)
                    if claim.get('pending_ids') == [] and type(claim.get('history_length')) is int:
                        completed.append(claim)
                    if (status == 'awaiting_tools' and request == state.get('request_sha256')
                            and claim.get('history_sha256') == history_sha and claim.get('history_length') == length
                            and frozenset(claim['pending_ids']) == pending and state.get('history_pending_sha256')
                            and receipt.get('session_id') == state.get('native_id')):
                        paid_input = request
            grant_path = directory / 'dispatch/grant.json'
            if grant_path.exists() and read_json(grant_path).get('id') not in known_grants:
                settled = False
            records = list((directory / 'dispatch').glob('*.consumed.json'))
            for path in records:
                grant = path.name.removesuffix('.consumed.json')
                if grant not in known_grants or read_json(path).get('id') != grant:
                    settled = False
            if status == 'prepared' and (records or known_grants):
                settled = False
            if (status not in {'quota_rejected', 'terminal_error', 'policy_refused'} and session is not None and session.history
                    and (length != len(session.history)
                         or history_sha != native.signature(native.history_shape(session.history)))):
                if session.failed:
                    channel_unknown = True
                else:
                    settled = False
            idle_dead = session is None and status in {'in_flight', 'closing'}
            if (not (entry and entry.busy) and (status == 'failed' or idle_dead or channel_unknown)
                    and (quiet_seconds(directory, time.time()) >= ABANDON_AFTER_SECONDS
                         or closed_locally(directory, state, claim_values))):
                abandoned.add(key)
                abandoned_requests.update(r for r, c in claim_values.items()
                                          if r not in {retired_quota, terminal_error})
                abandoned_tools.update(channel_tools)
            else:
                live_tools.update(channel_tools)
                if channel_unknown:
                    certain = False
            if not busy:
                complete = complete and settled
                unknown = unknown or not certain
            try:
                fields = dict(raw_identity)
                marker = fields.pop('paid_sibling', None)
                sibling = PaidSibling(**marker) if marker is not None else None
                transfer = fields.pop('tool_handoff', None)
                tool_handoff = (ToolHandoff(**{**transfer, 'tool_ids': tuple(transfer['tool_ids'])})
                                if transfer is not None else None)
                identity = Identity(**fields)
                if sibling and not sibling.valid(key, native.signature):
                    raise ValueError('invalid paid sibling')
                if tool_handoff and not tool_handoff.valid(key, native.signature):
                    raise ValueError('invalid tool handoff')
            except (KeyError, TypeError, ValueError):
                raise native.ContractError('native_channel_evidence_unknown') from None
            if refused_unbilled:
                unbilled_retries.add((refused_unbilled, identity))
            boundaries = []
            for claim in sorted(completed, key=lambda c: c['history_length'], reverse=True)[:8]:
                digest, count = claim['history_sha256'], claim['history_length']
                if (not isinstance(digest, str) or len(digest) != 64
                        or set(digest) - set('0123456789abcdef') or count < 2):
                    raise native.ContractError('native_channel_evidence_unknown')
                witness = directory / 'history-controls' / (digest + '.json')
                record = read_json(witness) if witness.exists() else None
                if record is not None:
                    try:
                        validate_record(record, count)
                    except BoundaryError:
                        raise native.ContractError('native_channel_evidence_unknown') from None
                boundaries.append(CompletedBoundary(claim['request_sha256'], digest, count, record))
            channels.append(Channel(key, identity, status, length, history_sha,
                                    resident=entry is not None, busy=busy,
                                    pending_ids=pending, history_controls=controls,
                                    history_pending=pending_witness, paid_input=paid_input, sibling=sibling,
                                    completed=tuple(boundaries), tool_handoff=tool_handoff,
                                    extendable_request=terminal_error if status == 'terminal_error' and terminal.allows_text_extension else None))
        consumed.update(request for request, failures in unbilled.items()
                        if failures > UNBILLED_REDISPATCHES)
        parents = {c.key: c.identity for c in channels}
        for channel in channels:
            sibling = channel.sibling
            if sibling and (parents.get(sibling.parent) != channel.identity or
                            paid.get((sibling.parent, sibling.paid_input)) != sibling.paid_history):
                raise native.ContractError('native_channel_evidence_unknown')
            transfer = channel.tool_handoff
            if transfer and (transfer.parent not in parents
                    or parents[transfer.parent].logical_key != logical
                    or paid.get((transfer.parent, transfer.paid_input)) != transfer.paid_history):
                raise native.ContractError('native_channel_evidence_unknown')
        for channel in channels:
            if channel.key not in abandoned and channel.tool_handoff:
                live_tools.update(channel.tool_handoff.tool_ids)
        return Snapshot(logical, tuple(channels), frozenset(consumed), complete,
                        len(entries), capacity, unknown_dispatch=unknown,
                        inflight=any(c.busy for c in channels),
                        stopped=stopped, memory_pressure=pressure,
                        issued_tool_ids=frozenset(issued_tools),
                        abandoned=frozenset(abandoned),
                        abandoned_requests=frozenset(abandoned_requests & consumed),
                        abandoned_tool_ids=frozenset(abandoned_tools - live_tools),
                        inflight_requests=frozenset(inflight_requests),
                        background=frozenset(c.key for c in channels
                                             if c.busy and getattr(entries[c.key].session, 'background', False) is True),
                        inflight_result_ids=(frozenset(inflight_results) if inflight_results is not None else None),
                        unbilled_retries=frozenset(pair for pair in unbilled_retries if pair[0] not in consumed),
                        # A request that may run again (refused unbilled) has taken nothing.
                        taken_results=frozenset(given for request, given in taken_results if request in consumed),
                        taken_turns=frozenset((given, words) for request, given, words in taken_words
                                              if request in consumed and words),
                        taken_unworded=frozenset(given for request, given, words in taken_words
                                                 if request in consumed and not words),
                        branchable_tools=frozenset(tool for tool, at_ms in issued_at.items()
                                                   if at_ms > unwitnessed and tool in issued_tools),
                        streaming_tools=frozenset(streaming))

    def branch_state(self):
        with self.branch_lock:
            return {'enabled': self.native_branches
                    and self.branch_counts['failures_in_a_row'] < BRANCH_FAILURES, **self.branch_counts}

    def can_branch(self, logical, body):
        """Whether a new channel for this request would start at the text answer it follows.

        Asked before there is a session, so the account is not compared: after a
        change of account the channel is imported, as the conversation's own is.
        """
        document = self.document(logical)
        if (document is None or not self.branch_state()['enabled']
                or (self.directory / (logical + '.no-branch')).exists()):
            return False
        messages = native.history_shape(body['messages'])
        position = max((i for i, m in enumerate(messages) if m['role'] == 'assistant'), default=None)
        if position is None:
            return False
        request = native.signature(messages[:position])
        answered = native.signature(messages[:position + 1])
        fixed = native.signature(native.fixed_configuration(body))
        for key in document['channels']:
            path = self.root / key / 'caller-grants' / (request + '.json')
            if path.is_symlink() or not path.is_file():
                continue
            claim = read_json(path)
            checkpoint = claim.get('completed_checkpoint')
            if (claim.get('state') == 'complete' and isinstance(checkpoint, dict)
                    and checkpoint.get('status') == 'idle'
                    and checkpoint.get('history_sha256') == answered
                    and checkpoint.get('fixed_configuration') == fixed):
                return True
        return False

    def branch_point(self, session, body):
        """The turn a new channel's history ends at, when this relay ran it and can start there.

        The caller's history is everything a turn of this conversation was
        asked, then that turn's answer as the caller composed it (the whole
        answer, or the one call a subagent was forked at), then results for
        calls of that answer, or new words after an answer that called nothing.
        The latter is a caller that edits its last message, or whose client asked
        something on the side in between (see background_prompt): 58 of the 61
        turns after such a question were rebuilt from the caller's history, 4.5M
        tokens written to the cache (33871, 2026-12-21 to 12-22).
        The turn must be paid and complete, on a channel
        of the same model, system text and tools, and produced by the account
        this relay still has; its transcript then holds the caller's history
        up to the answer exactly as the provider last saw it.

        Returns (point, None) or (None, why not). Nothing is written.
        """
        if not self.native_branches:
            return None, 'off'
        if self.branch_state()['failures_in_a_row'] >= BRANCH_FAILURES:
            return None, 'paused'
        if (session.directory / 'native-branch.safe.json').exists():
            # One attempt per channel: a start that failed before any dispatch is not repeated.
            return None, 'tried'
        membership = session.directory / '.configuration-channel.json'
        logical = read_json(membership).get('logical') if membership.exists() else None
        document = self.document(logical) if isinstance(logical, str) else None
        if document is None:
            return None, 'unregistered'
        if (self.directory / (logical + '.no-branch')).exists():
            return None, 'failed_before'
        messages = native.history_shape(body['messages'])
        position = max((i for i, m in enumerate(messages) if m['role'] == 'assistant'), default=None)
        if position is None:
            return None, 'no_answer'
        answered = {b['tool_use_id'] for m in messages[position + 1:] if m['role'] == 'user'
                    for b in m['content'] if b['type'] == 'tool_result'}
        request = native.signature(messages[:position])
        channels = document['channels']
        point, why = self._issued_turn(session, channels, request, answered)
        if point and not answered and point.history_sha256 == native.signature(messages[:position + 1]):
            # The caller returned the answer exactly as it was issued. No witness
            # of a text answer is kept; the digest of its history proves it.
            point = replace(point, answer=messages[position])
        if why == 'no_turn' and answered and getattr(native, 'SUPPORTS_HANDOFF_PREFIX', False):
            # A caller may correct the last historical system control when
            # returning tool results. Keep only an earlier, proven prefix.
            transfer = channels.get(session.directory.name, {}).get('tool_handoff')
            if transfer:
                point = self._before_control_edit(session, channels, transfer, messages, position, answered)
                if point:
                    position -= point.rewrite_tail
                    why = None
        if point:
            replies = native.visible_replies(messages[:position])
            point = replace(point, prefix_replies=tuple(native.signature(m) for m in replies))
        return point, why

    def _before_control_edit(self, session, channels, transfer, messages, position, answered):
        # Limit the search to one earlier tool answer in the handoff's own
        # parent. The four visible entries must also be four imported entries.
        start = position - 3
        if start < 1 or [m['role'] for m in messages[start:position + 1]] != [
                'assistant', 'user', 'system', 'assistant']:
            return None
        results = {b['tool_use_id'] for b in messages[start + 1]['content'] if b['type'] == 'tool_result'}
        if not results:
            return None
        handoff = ToolHandoff(**{**transfer, 'tool_ids': tuple(transfer['tool_ids'])})
        if (not handoff.valid(session.directory.name, native.signature)
                or handoff.parent not in channels or set(handoff.tool_ids) != answered
                or handoff.first_request != native.signature(messages)):
            return None
        parent = (handoff.parent,)
        last, _ = self._issued_turn(session, parent, handoff.paid_input, answered)
        if last is None or last.message_id is None:
            return None
        path = last.directory / 'caller-grants' / (last.request + '.json')
        saved = read_json(path)['completed_checkpoint']
        if saved.get('history_sha256') != handoff.paid_history or saved.get('history_length') != position + 1:
            return None
        controls = native.checkpoint_controls(last.directory, saved)
        if not controls or not controls['systems']:
            return None
        old = controls['systems'][-1]
        # Substitution is for proving the old digest only. Never send the old
        # control or discard any caller changes in the rebuilt suffix.
        if (old['index'] != position - 1
                or native.signature(messages[:position - 1] + [old['message']]) != last.request):
            return None
        point, _ = self._issued_turn(session, parent, native.signature(messages[:start]), results)
        if point is None or point.message_id is None or point.native_id != last.native_id:
            return None
        return replace(point, rewrite_tail=position - start)

    def _issued_turn(self, session, channels, request, answered):
        why = 'no_turn'
        for key in channels:
            directory = self.root / key
            path = directory / 'caller-grants' / (request + '.json')
            if (key == session.directory.name or len(key) != 64 or set(key) - set('0123456789abcdef')
                    or path.is_symlink() or not path.is_file()):
                continue
            claim = read_json(path)
            checkpoint = claim.get('completed_checkpoint')
            receipt_path = directory / 'dispatch' / (str(claim.get('grant_id')) + '.consumed.json')
            receipt = read_json(receipt_path) if receipt_path.is_file() else {}
            try:
                recorded = read_json(directory / 'organization.safe.json').get('organization')
            except native.ContractError:
                recorded = None
            current, issuer = native._account_ids(session.history_profile)
            if (claim.get('state') == 'claimed' and claim.get('request_sha256') == request
                    and receipt.get('id') == claim.get('grant_id') and isinstance(claim.get('native_id'), str)):
                if not answered:
                    # Nothing can follow an answer that calls nothing before it has ended.
                    why = 'turn_unusable'
                    continue
                # The turn is running now: a subagent was started at one of its calls while
                # the rest of the answer is still being written. The answer has no checkpoint
                # yet; the session reads which answer issued the calls from the transcript.
                if claim.get('fixed_configuration') != session.fixed_signature:
                    why = 'configuration'
                elif (not isinstance(current, str) or recorded not in (None, current)
                      or not issuer or claim.get('thinking_account') != issuer):
                    why = 'organization'
                else:
                    prior = frozenset(
                        i for i in claim.get('issued_thinking', ())
                        if type(i) is int and i >= 0
                    )
                    return BranchPoint(key, directory, claim['native_id'], None, request, None,
                                       frozenset(answered), issued_thinking=prior), None
                continue
            if (claim.get('state') != 'complete' or claim.get('request_sha256') != request
                    or not valid_usage(claim.get('terminal_usage'))
                    or receipt.get('id') != claim.get('grant_id')
                    or not isinstance(claim.get('pending_ids'), list)
                    or not answered <= set(claim['pending_ids'])
                    or bool(answered) != bool(claim['pending_ids'])
                    or not isinstance(checkpoint, dict)
                    or checkpoint.get('request_sha256') != request
                    or checkpoint.get('native_id') != claim.get('native_id')
                    or not isinstance(checkpoint.get('message_id'), str) or not checkpoint['message_id']):
                why = 'turn_unusable'
                continue
            if checkpoint.get('fixed_configuration') != session.fixed_signature:
                why = 'configuration'
                continue
            account = checkpoint.get('thinking_account')
            if (not isinstance(recorded, str) or recorded != current
                    or not issuer or account != issuer):
                # Its thinking is signed for an account this relay no longer has, or cannot name.
                why = 'organization'
                continue
            try:
                witness = native.checkpoint_pending(directory, checkpoint)
            except native.ContractError:
                witness = None
            prior = frozenset(
                i for i in checkpoint.get('issued_thinking', ())
                if type(i) is int and i >= 0
            )
            return BranchPoint(key, directory, claim['native_id'], checkpoint['message_id'], request,
                               witness['assistant'] if witness else None, frozenset(answered),
                               issued_thinking=prior, history_sha256=checkpoint.get('history_sha256')), None
        return None, why

    def branch_started(self, session, point, lines, message_id=None):
        """Durable before the CLI starts: what this channel's transcript was copied from."""
        write_json(session.directory / 'native-branch.safe.json', {
            'version': 1, 'channel': point.channel, 'native_id': point.native_id,
            'request_sha256': point.request, 'message_id': message_id or point.message_id, 'lines': lines},
            exclusive=True)
        self.branch_counted()

    def branch_counted(self):
        with self.branch_lock:
            self.branch_counts['started'] += 1

    def own_start(self, session):
        """Whether a channel may start a turn from a copy of its own transcript.

        The same switch, and the same stop after failures, as for a channel that
        starts from another's: both give the CLI a transcript made of its own lines.
        """
        if not self.branch_state()['enabled']:
            return False
        membership = session.directory / '.configuration-channel.json'
        logical = read_json(membership).get('logical') if membership.exists() else None
        return not (isinstance(logical, str) and (self.directory / (logical + '.no-branch')).exists())

    def branch_settled(self, session, ok):
        """The first turn of a branched channel ended. A failure stops branching for this conversation."""
        with self.branch_lock:
            self.branch_counts['completed' if ok else 'failed'] += 1
            self.branch_counts['failures_in_a_row'] = 0 if ok else self.branch_counts['failures_in_a_row'] + 1
        if ok:
            return
        try:
            logical = read_json(session.directory / '.configuration-channel.json').get('logical')
            if isinstance(logical, str) and len(logical) == 64:
                (self.directory / (logical + '.no-branch')).touch(mode=0o600)
        except (OSError, native.ContractError):
            pass

    def bind(self, session, request_sha, grant_id):
        # Another channel of the same caller may have been refused since lease.
        self.check_policy(getattr(session, 'policy_scope', session.directory.name))
        directory = session.directory / 'caller-grants'
        durable_directory(directory)
        path = directory / (request_sha + '.json')
        claim = {'request_sha256': request_sha, 'grant_id': grant_id, 'state': 'claimed'}
        log = session.directory / 'stdout.private.jsonl'
        if log.is_symlink():
            raise native.ContractError('native_channel_evidence_unknown')
        claim.update(stdout_offset=log.stat().st_size if log.exists() else 0,
                     native_id=session.native_id)
        # Model, system text and tools of the turn, for a branch that starts while it runs.
        if isinstance(getattr(session, 'fixed_signature', None), str):
            claim['fixed_configuration'] = session.fixed_signature
            admitted = getattr(session, 'admitted_issuer', None)
            account = admitted[1] if admitted else native.thinking_account(getattr(session, 'history_profile', None))
            if account:
                claim['thinking_account'] = account
            issued = getattr(session, 'issued_thinking', None)
            if issued:
                claim['issued_thinking'] = sorted(issued)
        # What this turn answers each tool call with. Digests only; see Snapshot.taken_results.
        final = next((m for m in reversed(getattr(session, 'history', None) or ())
                      if m.get('role') != 'system'), None)
        claim['tool_results'] = (dict(sorted(given_results(native.message_shape(final), native.signature)))
                                 if final is not None and final.get('role') == 'user' else {})
        if claim['tool_results']:
            # What the caller said along with them; see Snapshot.taken_turns.
            history = session.history
            start = max(i for i, m in enumerate(history) if m is final)
            claim['tool_turn_words'] = accompanying_words(
                [native.message_shape(m) for m in history[start:]], native.signature)
        adoption = session.directory / 'history-adoptions' / (request_sha + '.json')
        if adoption.exists():
            value = read_json(adoption)
            if value.get('channel') != session.directory.name or value.get('request_sha256') != request_sha:
                raise native.ContractError('native_channel_evidence_unknown')
            claim['history_adoption_sha256'] = hashlib.sha256(adoption.read_bytes()).hexdigest()
        try:
            write_json(path, claim, exclusive=True)
        except FileExistsError:
            raise native.ContractError('request_already_consumed') from None

    def terminal_claim(self, session, request_sha, usage):
        path = session.directory / 'caller-grants' / (request_sha + '.json')
        claim = read_json(path)
        consumed = session.directory / 'dispatch' / (claim['grant_id'] + '.consumed.json')
        receipt = read_json(consumed) if consumed.is_file() else {}
        if (not valid_usage(usage)
                or claim.get('state') != 'claimed'
                or claim.get('request_sha256') != request_sha
                or claim.get('native_id') != session.native_id
                or receipt.get('id') != claim['grant_id']):
            raise native.ContractError('native_channel_evidence_unknown')
        return path, claim, receipt

    def refuse(self, session, request_sha, usage):
        path, claim, _ = self.terminal_claim(session, request_sha, usage)
        # Only a valid terminal and consumed grant reach this point. Leave a
        # per-session marker independent of transcript and reply-cache retention.
        marker = self.policy_path(getattr(session, 'policy_scope', session.directory.name))
        try:
            write_json(marker, {'version': 1, 'reason': 'refusal'}, exclusive=True)
        except FileExistsError:
            pass  # Concurrent refusals each retain their own usage.
        write_json(path, {**claim, 'state': 'policy_refused', 'terminal_usage': usage})

    def complete_without_resume(self, session, request_sha, usage):
        """A delivered answer that left the CLI's transcript nothing to resume at.

        The session has already stopped its CLI and proxy and published the
        failed checkpoint, so this channel is never selected again. The claim
        records the paid terminal, without a history boundary: the request
        stays consumed, and a later turn imports the caller's own history.
        """
        path, claim, _ = self.terminal_claim(session, request_sha, usage)
        state = read_json(session.directory / 'continuation.json')
        if (state.get('status') != 'failed' or state.get('native_id') != session.native_id
                or session.pending_ids or not session.failed):
            raise native.ContractError('native_channel_evidence_unknown')
        write_json(path, {**claim, 'state': 'complete', 'terminal_usage': usage, 'pending_ids': []})

    def complete(self, session, request_sha, usage):
        path, claim, receipt = self.terminal_claim(session, request_sha, usage)
        state = read_json(session.directory / 'continuation.json')
        if (state.get('status') not in {'idle', 'awaiting_tools'}
                or state.get('request_sha256') != request_sha):
            raise native.ContractError('native_channel_evidence_unknown')
        claim.update(state='complete', terminal_usage=usage,
                     history_sha256=state['history_sha256'],
                     history_length=state['history_length'], pending_ids=sorted(session.pending_ids))
        # Record only resume metadata from a paid turn. A later turn or a failed
        # startup may overwrite continuation.json. Admission never consults
        # this historical copy or treats it as permission for a new dispatch.
        required = {'version', 'status', 'native_id', 'assistant_uuid', 'message_id',
                    'configuration', 'fixed_configuration', 'request_sha256', 'history_length',
                    'history_sha256'}
        optional = {'history_controls_sha256', 'issued_thinking', 'thinking_account'}
        if session.pending_ids:
            required.add('history_pending_sha256')
            # A structured answer was delivered in other words than the transcript holds.
            optional.add('structured_output')
        if (state['status'] == ('awaiting_tools' if session.pending_ids else 'idle')
                and required <= state.keys() <= required | optional
                and state['native_id'] == session.native_id
                and receipt.get('session_id') == session.native_id):
            claim['completed_checkpoint'] = state
        write_json(path, claim)


def valid_usage(usage):
    return isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0
                                         for k in ('input_tokens', 'output_tokens'))
