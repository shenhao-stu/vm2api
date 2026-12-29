"""Pure configuration-channel selection; never dispatches.

The caller must hold SessionPool.lock through selection and Entry.busy reservation.
Snapshots are trusted projections of that pool and its durable dispatch evidence,
not fields accepted from an HTTP client. No files, sessions or grants are mutated.
"""

from dataclasses import dataclass
import hashlib

from native_paid_sibling import CompletedBoundary, PaidSibling, proven_user_extension
from native_tool_handoff import ToolHandoff, accompanying_words, given_results, prove_handoff

# One confirmed refusal closes this tenant's whole logical conversation.
# This also covers evidence written before the durable hold marker existed.
REFUSALS_HELD = 1

# What Claude Code asks on its own once an answer has ended: a guess at the user's next
# message, and a recap for a user coming back. It sends the whole conversation with one
# of these behind it, and never shows the exchange to the model again.
BACKGROUND_PROMPTS = ('[SUGGESTION MODE:', 'The user stepped away and is coming back.')
# The decision that gives such a question a channel of its own.
BACKGROUND = 'background_prompt'

# The most CLIs one relay may keep. Each is a process of a quarter of a gigabyte:
# what a relay is given is set where it is started, against the memory it has.
POOL_CAPACITY_MAX = 64


@dataclass(frozen=True)
class Identity:
    logical_key: str
    model: str
    system_sha256: str
    anchor_sha256: str


@dataclass(frozen=True)
class Channel:
    key: str
    identity: Identity
    status: str
    history_length: int
    history_sha256: str
    resident: bool = True
    busy: bool = False
    pending_ids: frozenset[str] = frozenset()
    history_controls: dict | None = None
    history_pending: dict | None = None
    paid_input: str | None = None
    sibling: PaidSibling | None = None
    completed: tuple[CompletedBoundary, ...] = ()
    tool_handoff: ToolHandoff | None = None
    extendable_request: str | None = None


@dataclass(frozen=True)
class Snapshot:
    logical_key: str
    channels: tuple[Channel, ...]
    consumed: frozenset[str]
    evidence_complete: bool
    resident_total: int
    capacity: int = 10
    unknown_dispatch: bool = False
    inflight: bool = False
    stopped: bool = False
    memory_pressure: bool = False
    issued_tool_ids: frozenset[str] = frozenset()
    # Channels whose own turn failed or lost its terminal. Their claimed
    # requests remain consumed; a different caller turn may import its own
    # complete history into a new channel instead of being refused forever.
    abandoned: frozenset[str] = frozenset()
    abandoned_requests: frozenset[str] = frozenset()
    abandoned_tool_ids: frozenset[str] = frozenset()
    # Caller histories (signatures) that busy channels of this scope are serving now,
    # known from the lease before any claim of theirs is durable.
    inflight_requests: frozenset[str] = frozenset()
    unbilled_retries: frozenset[tuple[str, Identity]] = frozenset()
    # The tool results each claimed request was given, one set of (tool id,
    # digest) pairs per request, and the issued calls that every later claim
    # recorded its results for. A call may be answered differently by two turns
    # (a subagent forked at the call, then the parent's own continuation); the
    # same answer is the same turn in whatever shape it is sent.
    taken_results: frozenset[frozenset[tuple[str, str]]] = frozenset()
    # What the caller said along with such results (its other blocks in that turn
    # and the system text after it), per claim that recorded it, and the results
    # of claims from before it was recorded. A caller that interrupts an answer
    # and types on sends the same results with new words: a turn it composed.
    taken_turns: frozenset[tuple[frozenset[tuple[str, str]], str]] = frozenset()
    taken_unworded: frozenset[frozenset[tuple[str, str]]] = frozenset()
    branchable_tools: frozenset[str] = frozenset()
    # Calls issued so far by answers that busy channels are still writing. Results
    # for them are a branch at such an answer (a subagent started while its parent
    # is still speaking): the answer's own continuation cannot exist before it ends.
    streaming_tools: frozenset[str] = frozenset()
    # None when any busy lease lacks evidence of its incoming tool results.
    inflight_result_ids: frozenset[str] | None = None
    # Busy channels answering a client's own question on the side (see background_prompt).
    # The conversation never continues from one, so its next turn does not wait for it.
    background: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Decision:
    action: str
    code: str
    logical_key: str
    request_sha256: str
    channel_key: str | None = None
    sibling: PaidSibling | None = None
    tool_handoff: ToolHandoff | None = None
    admission_reason: str | None = None
    # The conversation's own channel, for a question answered beside it.
    beside: str | None = None


def logical_key(tenant, session_id):
    """Exactly the existing pool key; only authenticated tenant is permitted."""
    if not isinstance(tenant, str) or not tenant or "\0" in tenant:
        raise ValueError("invalid_trusted_tenant")
    return hashlib.sha256((tenant + "\0" + session_id).encode()).hexdigest()


def request_identity(scope, body, native):
    """Use the bridge's normalization; mutable controls and tools are not keys."""
    messages = native.history_shape(body["messages"])
    anchor = next(m for m in messages if m["role"] == "user")
    return Identity(scope, body["model"], native.signature(native.initial_system(body)),
                    native.signature(anchor))


def consistent_snapshot(snapshot, native):
    def digest(value):
        return isinstance(value, str) and len(value) == 64 and all(
            c in "0123456789abcdef" for c in value)

    if (type(snapshot.channels) is not tuple or type(snapshot.consumed) is not frozenset
            or type(snapshot.issued_tool_ids) is not frozenset
            or any(not isinstance(t, str) or not t for t in snapshot.issued_tool_ids)
            or any(type(v) is not frozenset for v in (
                snapshot.abandoned, snapshot.abandoned_requests, snapshot.abandoned_tool_ids))
            or not snapshot.abandoned <= {c.key for c in snapshot.channels}
            or not snapshot.abandoned_requests <= snapshot.consumed
            or not snapshot.abandoned_tool_ids <= snapshot.issued_tool_ids
            or any(type(flag) is not bool for flag in (
                snapshot.evidence_complete, snapshot.unknown_dispatch, snapshot.inflight,
                snapshot.stopped, snapshot.memory_pressure))
            or not digest(snapshot.logical_key) or not all(digest(s) for s in snapshot.consumed)
            or type(snapshot.inflight_requests) is not frozenset
            or not all(digest(s) for s in snapshot.inflight_requests)
            or (snapshot.inflight_result_ids is not None and (
                type(snapshot.inflight_result_ids) is not frozenset
                or any(not isinstance(t, str) or not t for t in snapshot.inflight_result_ids)))
            or type(snapshot.taken_results) is not frozenset
            or any(type(given) is not frozenset or not given
                   or any(type(pair) is not tuple or len(pair) != 2 or not isinstance(pair[0], str)
                          or not pair[0] or not digest(pair[1]) for pair in given)
                   for given in snapshot.taken_results)
            or type(snapshot.taken_turns) is not frozenset or type(snapshot.taken_unworded) is not frozenset
            or any(type(turn) is not tuple or len(turn) != 2 or turn[0] not in snapshot.taken_results
                   or not digest(turn[1]) for turn in snapshot.taken_turns)
            or not snapshot.taken_unworded <= snapshot.taken_results
            or type(snapshot.branchable_tools) is not frozenset
            or not snapshot.branchable_tools <= snapshot.issued_tool_ids
            or type(snapshot.streaming_tools) is not frozenset
            or any(not isinstance(t, str) or not t for t in snapshot.streaming_tools)
            or type(snapshot.background) is not frozenset
            or not snapshot.background <= {c.key for c in snapshot.channels if c.busy}
            or type(snapshot.unbilled_retries) is not frozenset
            or any(not digest(request) or type(identity) is not Identity
                   or identity.logical_key != snapshot.logical_key
                   or request in snapshot.consumed
                   for request, identity in snapshot.unbilled_retries)
            or any(type(c) is not Channel or type(c.identity) is not Identity
                   for c in snapshot.channels)):
        return False
    if snapshot.resident_total < sum(c.resident is True for c in snapshot.channels):
        return False
    for channel in snapshot.channels:
        if (type(channel.busy) is not bool or type(channel.resident) is not bool
                or type(channel.pending_ids) is not frozenset
                or type(channel.history_length) is not int or channel.history_length < 0
                or not all(digest(s) for s in (channel.key, channel.history_sha256,
                    channel.identity.logical_key, channel.identity.system_sha256,
                    channel.identity.anchor_sha256))):
            return False
        # A closed gateway refusal that is also proved unbilled leaves the consumed
        # set: the caller may send it again, or continue it with new text.
        if channel.extendable_request is not None and (
                channel.status != 'terminal_error' or not digest(channel.extendable_request)
                or (channel.extendable_request not in snapshot.consumed
                    and (channel.extendable_request, channel.identity) not in snapshot.unbilled_retries)):
            return False
        if (type(channel.completed) is not tuple or len(channel.completed) > 8
                or any(type(c) is not CompletedBoundary or type(c.length) is not int
                       or c.length < 2 or not digest(c.request_sha256)
                       or not digest(c.history_sha256) for c in channel.completed)):
            return False
        if channel.tool_handoff is not None and (type(channel.tool_handoff) is not ToolHandoff
                or not channel.tool_handoff.valid(channel.key, native.signature)):
            return False
        if channel.status == "prepared" and (channel.history_length != 0 or channel.pending_ids
                or channel.history_sha256 != native.signature([])):
            return False
        if channel.status in {"idle", "awaiting_tools"} and channel.history_length == 0:
            return False
        if ((channel.status == "awaiting_tools" and not channel.pending_ids)
                or (channel.status == "idle" and channel.pending_ids)):
            return False
    return True


def background_prompt(messages):
    """Whether this request is a question Claude Code asks on the side, not the user's turn.

    Told by the client's own fixed wording. A user who types the same words gets
    the same answer from the same history; only the channel it runs in differs.
    """
    last = next((m for m in reversed(messages) if m['role'] != 'system'), None)
    if last is None or last['role'] != 'user' or not isinstance(last['content'], list):
        return False
    if any(b.get('type') != 'text' for b in last['content']):
        return False
    return bool(last['content']) and last['content'][-1]['text'].startswith(BACKGROUND_PROMPTS)


def consumed_text_extension(channels, identity, messages, final_user, signature):
    """Match the exact consumed input after removing only newly appended caller text."""
    candidates = [c for c in channels if c.identity == identity and c.extendable_request]
    if not candidates:
        return None
    # Check a bounded number of trailing blocks without altering upstream history.
    index = next(i for i, message in enumerate(messages) if message is final_user)
    blocks = final_user['content']
    for split in range(len(blocks) - 1, max(0, len(blocks) - 17), -1):
        block = blocks[split]
        if block['type'] != 'text' or not block['text'].strip():
            break
        prefix = messages[:index] + [{**final_user, 'content': blocks[:split]}] + messages[index+1:]
        prior = signature(prefix)
        parents = [c for c in candidates if c.extendable_request == prior]
        if len(parents) == 1:
            return parents[0].key
        if parents:
            break
    return None


def appended_text_prior(consumed, messages, final_user, signature):
    """The claimed request this one equals once its newly appended caller text is removed.

    Tool results alone never prove a new turn: a client may report the same
    history in another shape and so repeat a paid request under a new digest.
    Text added after the exact claimed input does. At least one result block
    must remain, and the appended blocks must be non-empty text.
    """
    index = next(i for i, message in enumerate(messages) if message is final_user)
    blocks = final_user['content']
    # A bounded number of trailing blocks, without altering upstream history.
    for split in range(len(blocks) - 1, max(0, len(blocks) - 17), -1):
        block = blocks[split]
        if block['type'] != 'text' or not block['text'].strip():
            break
        prior = signature(messages[:index] + [{**final_user, 'content': blocks[:split]}]
                          + messages[index + 1:])
        if prior in consumed:
            return prior
    return None


def independent_tool_retry(snapshot, concurrent, identity, request, results):
    """Tool results that no idle channel waits for, and that still belong to no busy one.

    A retired channel has no pending IDs after eviction. Its refusal proof survives.
    Or no channel here issued any of the calls: the conversation was on another
    seat until now. Its subagents then arrive one beside the other, each with
    results for calls made there, and need not wait for each other.

    Only skip the wait behind unrelated anchors. The normal admission checks
    below still require a fresh channel and enforce the original retry limit.
    """
    refused = ((request, identity) in snapshot.unbilled_retries
               and results <= snapshot.issued_tool_ids - snapshot.abandoned_tool_ids)
    if (not results or not (refused or not results & snapshot.issued_tool_ids)
            or not concurrent or len(snapshot.inflight_requests) != len(concurrent)
            or snapshot.inflight_result_ids is None or results & snapshot.inflight_result_ids
            or results & snapshot.streaming_tools):
        return False
    if any(c.identity.anchor_sha256 == identity.anchor_sha256 for c in concurrent):
        return False
    if any(results & c.pending_ids or (c.tool_handoff and results.intersection(c.tool_handoff.tool_ids))
           for c in snapshot.channels):
        return False
    return not any(tool in results for claim in snapshot.taken_results for tool, _ in claim)


def select_channel(tenant, body, snapshot, *, native, session_identity,
                   allow_history_import=False, check_capacity=True, aside=True):
    """Choose an existing directory, a new directory, or a rejection.

    `aside` lets a client's background question have a channel of its own. The
    caller withdraws it when no CLI can be started for one.

    Native validators remain authoritative and may raise ContractError. A create
    decision is NOT permission to replay: the normal factory/import/once path must
    still run, with only the final caller tail eligible for its existing grant.
    """
    native.native_options(body)
    scope = logical_key(tenant, session_identity(body))
    messages = native.history_shape(body["messages"])
    request_sha = native.signature(messages)

    def reject(code, reason=None):
        return Decision("reject", code, scope, request_sha, admission_reason=reason)

    if (type(snapshot.capacity) is not int or not 1 <= snapshot.capacity <= POOL_CAPACITY_MAX
            or type(snapshot.resident_total) is not int or snapshot.resident_total < 0):
        raise ValueError("invalid_native_pool_limits")
    if not consistent_snapshot(snapshot, native):
        return reject("native_session_evidence_unknown")
    if snapshot.logical_key != scope:
        return reject("session_scope_mismatch")
    channels = snapshot.channels
    if (any(c.identity.logical_key != scope for c in channels)
            or len({c.key for c in channels}) != len(channels)):
        return reject("session_scope_mismatch")
    if sum(c.status == 'policy_refused' for c in channels) >= REFUSALS_HELD:
        return reject('upstream_policy_refused_no_replay')
    concurrent = ()
    if snapshot.inflight:
        if request_sha in snapshot.consumed:
            return reject('native_request_in_flight_no_replay')
        # A turn that starts or continues a channel of its own, such as a
        # subagent's, runs beside the busy ones. A repeat of a running request,
        # a turn of a busy channel's configuration, or tool results that no idle
        # channel is waiting for may belong to a busy channel, so they wait.
        concurrent = tuple(c for c in channels if c.busy)
        channels = tuple(c for c in channels if not c.busy)
        try:
            native.initial_request(body, allow_history_import=True)
            identity = request_identity(scope, body, native)
            last = next(m for m in reversed(messages) if m['role'] != 'system')
            results = {b['tool_use_id'] for b in last['content'] if b['type'] == 'tool_result'}
            kept = [b for b in last['content'] if b['type'] != 'text' or b['text'].strip()]
        except (native.ContractError, KeyError, TypeError, StopIteration):
            return reject('session_busy')
        trimmed = native.signature([({**m, 'content': kept} if m is last else m) for m in messages])
        # Results that an idle channel is waiting for are that channel's turn, or a
        # branch at its call. They cannot be the busy channel's, whose own calls
        # nobody is waiting for yet, so subagents forked at one answer run side by side.
        # Results for calls of an answer still being written are a branch at that
        # answer and need not wait for it to end (17 to 37 seconds, 34060, 2026-12-13).
        awaited = frozenset().union(snapshot.streaming_tools, *(c.pending_ids for c in channels))
        owned = bool(results) and results <= awaited
        if {request_sha, trimmed} & snapshot.inflight_requests:
            return reject('session_busy')
        if not results <= awaited:
            if not (allow_history_import and trimmed == request_sha
                    and independent_tool_retry(snapshot, concurrent, identity, request_sha, results)):
                return reject('session_busy')
        elif not owned and any(c.identity == identity for c in concurrent
                               if c.key not in snapshot.background):
            return reject('session_busy')
    # A positive claim is decisive even when its terminal is unknown. A 5xx
    # here would invite another account to execute the very same request.
    if not snapshot.evidence_complete or snapshot.unknown_dispatch:
        if request_sha in snapshot.consumed:
            return reject("native_request_consumed_no_replay")
        return reject("native_session_evidence_unknown")
    abandoned = snapshot.abandoned
    if abandoned:
        if request_sha in snapshot.abandoned_requests:
            return reject("native_request_consumed_no_replay")
        if not allow_history_import:
            if any(c.key in abandoned and c.status == 'failed' for c in channels):
                return reject("native_session_failed_no_replay")
            return reject("native_session_evidence_unknown")
    if snapshot.stopped:
        return reject("native_pool_stopped")
    if any(c.key not in abandoned and (c.busy or c.status in {"in_flight", "closing"})
           for c in channels):
        return reject("session_busy")
    retired = tuple(c.key for c in channels
                    if c.status in {'quota_rejected', 'terminal_error', 'policy_refused'}
                    or c.key in abandoned)
    channels = tuple(c for c in channels if c.key not in retired)
    if any(c.status == "failed" for c in channels):
        return reject("native_session_failed_no_replay")
    if any(c.status not in {"prepared", "idle", "awaiting_tools"} for c in channels):
        return reject("native_session_incomplete_no_replay")
    if request_sha in snapshot.consumed:
        return reject("request_already_consumed", "exact_history_claim")

    # This validates the entire caller tool graph without importing or executing it.
    # It also rejects missing/duplicate results, rather than dropping them to fit.
    native.initial_request(body, allow_history_import=True)
    identity = request_identity(scope, body, native)
    final_user = next(m for m in reversed(messages) if m['role'] != 'system')
    final_results = {b['tool_use_id'] for b in final_user['content']
                     if b['type'] == 'tool_result'}
    meaningful = [b for b in final_user['content']
                  if b['type'] != 'text' or b['text'].strip()]
    if meaningful != final_user['content']:
        normalized = [({**m, 'content': meaningful} if m is final_user else m) for m in messages]
        if native.signature(normalized) in snapshot.consumed:
            return reject('request_already_consumed', 'empty_text_normalized_claim')
    given = given_results(final_user, native.signature)

    def taken():
        """Whether a claimed turn gave these very results and said the very same with them.

        The same results alone are the same turn for a claim that recorded no
        words, as they were before words were recorded.
        """
        if given not in snapshot.taken_results:
            return False
        said = {words for results, words in snapshot.taken_turns if results == given}
        return (given in snapshot.taken_unworded or not said
                or accompanying_words(messages, native.signature) in said)

    def other_results():
        """A turn that answers issued tool calls differently from every turn already claimed.

        The calls' own channel cannot take it: another turn has their results, or
        this one continues from a selection of the calls. A subagent forked at a
        call gives it a placeholder and its own task, and the parent later gives
        the same call its real result; both are turns the caller composed. So is
        one that gives the same results and says something else with them. The
        same results with the same words in another shape are the turn that
        already ran, and stay refused. The turn runs in a channel of its own,
        from the caller's history.
        """
        if not (allow_history_import and final_results
                and final_results <= snapshot.branchable_tools
                and not taken()):
            return None
        key = native.signature(['native-other-tool-results-v1', scope, request_sha])
        # A channel prepared for this very request that never dispatched is used again.
        target = next((c for c in channels if c.key == key), None)
        if target and (target.status != 'prepared' or target.identity != identity):
            return reject('native_channel_ambiguous')
        if not target and any(c.key == key for c in snapshot.channels):
            return reject('native_channel_collision')
        if snapshot.memory_pressure:
            return reject('native_memory_pressure')
        if (check_capacity and not (target and target.resident)
                and snapshot.resident_total >= snapshot.capacity):
            return reject('native_session_capacity')
        return Decision('reuse' if target else 'create', 'verified_other_tool_results',
                        scope, request_sha, key)

    transferred = [c for c in channels if c.tool_handoff
                   and final_results.intersection(c.tool_handoff.tool_ids)]
    if transferred:
        if len(transferred) != 1:
            return reject('native_channel_ambiguous')
        target = transferred[0]
        if (target.status != 'prepared' or target.tool_handoff.first_request != request_sha
                or target.identity != identity):
            return other_results() or reject('request_already_consumed', 'tool_handoff_mismatch')
        if snapshot.memory_pressure:
            return reject('native_memory_pressure')
        if check_capacity and not target.resident and snapshot.resident_total >= snapshot.capacity:
            return reject('native_session_capacity')
        return Decision('reuse', 'prepared_tool_handoff', scope, request_sha, target.key)
    # Results for tools issued by an abandoned turn continue that completed
    # tool_use through the caller's own history, never through its channel.
    issued = snapshot.issued_tool_ids - snapshot.abandoned_tool_ids
    owners = [c for c in channels if final_results & c.pending_ids]
    # A failed channel can still own issued IDs, even when its exact result
    # submission was rejected before output or usage. Import that witnessed
    # request into a fresh channel while keeping live owners authoritative.
    retry_retired_tools = (bool(final_results & issued) and not owners and allow_history_import
                           and (request_sha, identity) in snapshot.unbilled_retries)
    if not (final_results & issued) or retry_retired_tools:
        # An imported tool call need not have an issuer here. Its answer can
        # nevertheless have a durable claim in this logical session. A change
        # earlier in the history cannot authorize a second dispatch of that
        # same answer. Proven unbilled attempts are excluded by the store.
        if given and taken():
            return reject('native_request_consumed_no_replay', 'imported_tool_turn_taken')
        # A verified tool-use terminal is also a completed upstream turn. Its
        # pending client tools do not own unrelated caller history. Only results
        # for our own issued tools need the strict owner path below.
        compatible = []
        for channel in (() if retry_retired_tools else channels):
            if channel.identity != identity or (channel.status == 'prepared'
                    and channel.sibling and channel.sibling.first_request != request_sha):
                continue
            try:
                _, prefix = native.frozen_history_prefix(
                    messages, channel.history_length, channel.history_sha256,
                    channel.history_controls,
                    channel.history_pending if channel.status == 'awaiting_tools' else None)
            except native.ContractError as error:
                if str(error) != 'history_prefix_mismatch':
                    return reject(str(error))
                continue
            if prefix < len(messages):
                compatible.append((prefix, channel))
        compatible.sort(key=lambda match: match[0], reverse=True)
        if len(compatible) > 1 and compatible[0][0] == compatible[1][0]:
            return reject('native_channel_ambiguous')
        selected = compatible[0][1] if compatible else None
        if not selected and not allow_history_import and any(
                m['role'] == 'assistant' for m in messages):
            return reject('native_session_history_not_imported')
        if snapshot.memory_pressure:
            return reject('native_memory_pressure')
        if (check_capacity and (selected is None or not selected.resident)
                and snapshot.resident_total >= snapshot.capacity):
            return reject('native_session_capacity')
        if (selected and aside and allow_history_import and selected.status == 'idle'
                and not (check_capacity and snapshot.resident_total >= snapshot.capacity)
                and [m for m in messages[compatible[0][0]:] if m['role'] != 'system'] == [final_user]
                and background_prompt(messages)):
            # Answered in the conversation's own channel, the exchange becomes part of a
            # history the caller never sends: the user's next message matched nothing and
            # the whole conversation was rebuilt (see ChannelStore.branch_point). Beside
            # it, the question starts from the same cached prefix and leaves the channel,
            # its running CLI included, as the user left it.
            key = native.signature(['native-background-prompt-v1', scope, request_sha])
            target = next((c for c in snapshot.channels if c.key == key), None)
            if target is None or (target.status == 'prepared' and target.identity == identity
                                  and not target.busy):
                return Decision('reuse' if target else 'create', BACKGROUND, scope, request_sha, key,
                                beside=selected.key)
        if selected:
            return Decision('reuse', 'verified_existing_channel', scope, request_sha, selected.key)
        key = scope if not channels and not retired and not concurrent else native.signature([
            'native-caller-history-v1', scope, identity.model, identity.system_sha256,
            identity.anchor_sha256, request_sha, sorted(retired)])
        if any(c.key == key for c in snapshot.channels):
            return reject('native_channel_collision')
        return Decision('create', 'validated_caller_history', scope, request_sha, key)
    if not owners:
        # Old tool results may remain in a caller's merged Continue message.
        # Require the completed paid input plus newly appended text; tool-only
        # retries and unverified deliveries still cannot acquire another grant.
        extensions = [sibling for c in channels
                      if allow_history_import
                      and (sibling := proven_user_extension(
                          c, messages, request_sha, native.signature)) is not None]
        if len(extensions) > 1:
            return reject('native_channel_ambiguous')
        if extensions:
            if snapshot.memory_pressure:
                return reject('native_memory_pressure')
            if check_capacity and snapshot.resident_total >= snapshot.capacity:
                return reject('native_session_capacity')
            sibling = extensions[0]
            return Decision('create', 'verified_paid_user_extension', scope, request_sha,
                            sibling.key(native.signature), sibling=sibling)
        if allow_history_import:
            parent = consumed_text_extension(snapshot.channels, identity, messages, final_user, native.signature)
            if parent is not None:
                key = native.signature(['native-overload-continuation-v1', scope, parent, request_sha])
                target = next((c for c in channels if c.key == key), None)
                if target and (target.status != 'prepared' or target.identity != identity):
                    return reject('native_channel_ambiguous')
                if snapshot.memory_pressure:
                    return reject('native_memory_pressure')
                if check_capacity and not (target and target.resident) and snapshot.resident_total >= snapshot.capacity:
                    return reject('native_session_capacity')
                return Decision('reuse' if target else 'create', 'verified_overload_continuation',
                                scope, request_sha, key)
            # The caller sent a request this relay already claimed, and added its
            # own text after it: it did not receive, or could not use, that turn's
            # answer (an answer cut off inside its thinking, a turn that ended in a
            # provider error) and now asks again in its own words. That is a turn
            # the caller composed, not a repeat. It runs in a channel of its own
            # from the caller's history; the claimed request stays consumed.
            prior = appended_text_prior(snapshot.consumed, messages, final_user, native.signature)
            if prior is not None:
                key = native.signature(['native-claimed-extension-v1', scope, prior, request_sha])
                # A channel prepared for this very request that never dispatched is used again.
                target = next((c for c in channels if c.key == key), None)
                if target and (target.status != 'prepared' or target.identity != identity):
                    return reject('native_channel_ambiguous')
                if not target and any(c.key == key for c in snapshot.channels):
                    return reject('native_channel_collision')
                if snapshot.memory_pressure:
                    return reject('native_memory_pressure')
                if (check_capacity and not (target and target.resident)
                        and snapshot.resident_total >= snapshot.capacity):
                    return reject('native_session_capacity')
                return Decision('reuse' if target else 'create', 'verified_claimed_text_extension',
                                scope, request_sha, key)
        return other_results() or reject('request_already_consumed', 'tool_result_without_pending_owner')
    if len(owners) != 1:
        return reject('native_channel_ambiguous')
    selected = owners[0]
    try:
        if selected.identity != identity:
            raise native.ContractError('native_pending_tools_no_branch')
        _, prefix = native.frozen_history_prefix(
            messages, selected.history_length, selected.history_sha256,
            selected.history_controls, selected.history_pending)
    except native.ContractError as error:
        if str(error) not in {'history_prefix_mismatch', 'native_pending_tools_no_branch'}:
            return reject(str(error))
        handoff = prove_handoff(selected, messages, request_sha) if allow_history_import else None
        if not handoff:
            return other_results() or reject(str(error), 'pending_tool_boundary_unverified')
        if taken():
            return reject('request_already_consumed', 'tool_results_already_taken')
        if snapshot.memory_pressure:
            return reject('native_memory_pressure')
        if check_capacity and snapshot.resident_total >= snapshot.capacity:
            return reject('native_session_capacity')
        return Decision('create', 'verified_tool_handoff', scope, request_sha,
                        handoff.key(native.signature), tool_handoff=handoff)
    tail = [m for m in messages[prefix:] if m['role'] != 'system']
    ids = [b['tool_use_id'] for b in tail[0]['content']
           if b['type'] == 'tool_result'] if tail else []
    if (not tail or tail[0]['role'] != 'user' or len(ids) != len(set(ids))
            or set(ids) != selected.pending_ids):
        return reject('native_session_incomplete_no_replay')
    if taken():
        # These very results already ran as a branch, in another shape of this history.
        return reject('request_already_consumed', 'tool_results_already_taken')
    if snapshot.memory_pressure:
        return reject('native_memory_pressure')
    if check_capacity and not selected.resident and snapshot.resident_total >= snapshot.capacity:
        return reject('native_session_capacity')
    return Decision('reuse', 'verified_existing_channel', scope, request_sha, selected.key)
