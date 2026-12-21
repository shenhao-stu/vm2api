"""Read-only proof that one consumed request ended in a native server error."""
import json
import re
from typing import NamedTuple

from native_quota_rejection import accounted_usage


ABORTED_TERMINAL_REASONS = frozenset({
    'native_requested_an_unregistered_tool',
    'native_stop_without_terminal_reason',
    'native_structured_output_incomplete_no_replay',
    'native_structured_output_invalid_no_replay',
    'native_structured_output_too_large',
})


class TerminalFailure(NamedTuple):
    request: str
    overload: bool
    closed_gateway: bool = False
    aborted_local: bool = False

    @property
    def allows_text_extension(self):
        return self.overload or self.closed_gateway or self.aborted_local


def gateway_terminal(events, native_id):
    relevant = [e for e in events if e.get('type') in {'assistant', 'result', 'stream_event'}]
    if (len(relevant) != 2 or [e['type'] for e in relevant] != ['assistant', 'result']
            or any(e.get('session_id') != native_id for e in relevant)):
        return False
    assistant, result = relevant
    message = assistant.get('message', {})
    if (assistant.get('is_api_error_message') is not True or message.get('model') != '<synthetic>'
            or result.get('is_error') is not True or result.get('terminal_reason') != 'api_error'
            or type(result.get('num_turns')) is not int or result['num_turns'] < 1):
        return False
    text = '\n'.join(b.get('text', '') for b in message.get('content', [])
                     if isinstance(b, dict) and b.get('type') == 'text')
    status = assistant.get('api_error_status')
    marker = {400: 'native_gateway_error_no_replay', 429: 'native_dispatch_already_consumed'}.get(status)
    return bool(marker and result.get('api_error_status') == status and marker in text)


def closed_gateway_extension(events, native_id):
    """The local gate's pre-stream failure ended without a model or tool result."""
    if len(events) < 4 or any(e.get('session_id') != native_id for e in events):
        return False
    echoes, (status, assistant, result) = events[:-3], events[-3:]
    marker = 'API Error: 400 native_gateway_error_no_replay'
    message = assistant.get('message', {})
    return (
        all(e.get('type') == 'user' and e.get('message', {}).get('role') == 'user' for e in echoes)
        and status.get('type') == 'system' and status.get('subtype') == 'status'
        and gateway_terminal(events, native_id)
        and assistant.get('error') == 'unknown' and assistant.get('api_error_status') == 400
        and message.get('type') == 'message' and message.get('role') == 'assistant'
        and message.get('stop_reason') == 'stop_sequence'
        and message.get('content') == [{'type': 'text', 'text': marker}]
        and result.get('result') == marker and result.get('subtype') == 'success'
    )


def overload_terminal(events, native_id):
    """Recognize the native CLI's closed, pre-stream 529 for this grant only."""
    if len(events) < 4 or any(e.get('session_id') != native_id for e in events):
        return False
    echoes, (status, assistant, result) = events[:-3], events[-3:]
    if (any(e.get('type') != 'user' or e.get('message', {}).get('role') != 'user' for e in echoes)
            or [status.get('type'), assistant.get('type'), result.get('type')] != ['system', 'assistant', 'result']
            or status.get('subtype') != 'status'):
        return False
    message = assistant.get('message', {})
    marker = result.get('result')
    if not isinstance(marker, str):
        return False
    if assistant.get('error') == 'unknown':
        matches = marker == 'API Error: Overloaded'
    else:
        matches = assistant.get('error') == 'server_error' and re.fullmatch(
            r'API Error: 529 Overloaded\. This is a server-side issue, usually temporary — try again in a moment\. '
            r'If it persists, check your inference gateway \([a-zA-Z0-9.\[\]:_-]+\)\.', marker
        ) is not None
    return (
        matches and assistant.get('is_api_error_message') is True
        and assistant.get('api_error_status') == result.get('api_error_status') == 529
        and message.get('model') == '<synthetic>' and message.get('type') == 'message'
        and message.get('role') == 'assistant' and message.get('stop_reason') == 'stop_sequence'
        and message.get('content') == [{'type': 'text', 'text': marker}]
        and result.get('is_error') is True and result.get('subtype') == 'success'
        and result.get('terminal_reason') == 'api_error' and result.get('result') == marker
        and type(result.get('num_turns')) is int and result['num_turns'] >= 1
    )


def terminal_usage(events, native_id):
    relevant = [(i, e) for i, e in enumerate(events)
                if e.get('type') in {'assistant', 'result', 'stream_event'}]
    if any(e.get('session_id') != native_id for _, e in relevant):
        return None
    assistants = [(i, e) for i, e in relevant if e['type'] == 'assistant']
    results = [(i, e) for i, e in relevant if e['type'] == 'result']
    streams = [(i, e['event']) for i, e in relevant if e['type'] == 'stream_event']
    starts = [(i, e) for i, e in streams if e.get('type') == 'message_start']
    deltas = [(i, e) for i, e in streams if e.get('type') == 'message_delta']
    stops = [(i, e) for i, e in streams if e.get('type') == 'message_stop']
    if any(len(group) != 1 for group in (assistants, results, starts, deltas, stops)):
        return None
    ai, assistant = assistants[0]
    ri, result = results[0]
    # The CLI counts turns since startup. This grant's stdout offset and single
    # start/delta/stop sequence identify the individual request.
    if (assistant.get('error') != 'server_error' or assistant.get('is_api_error_message') is not True
            or result.get('is_error') is not True or result.get('terminal_reason') != 'api_error'
            or type(result.get('num_turns')) is not int or result['num_turns'] < 1
            or not starts[0][0] < ai < deltas[0][0] < stops[0][0] < ri
            or ri != relevant[-1][0]):
        return None
    # Assistant/result usage can be zero placeholders or cumulative across turns.
    usage = {**starts[0][1]['message'].get('usage', {}), **deltas[0][1].get('usage', {})}
    keys = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
    return usage if all(type(usage.get(k)) is int and usage[k] >= 0 for k in keys) else None


def interrupted_terminal(events, native_id):
    """A closed partial stream plus a denied CLI retry is terminal, not replayable.

    This is deliberately not a success or zero-cost proof. The original claim
    stays consumed; only a different caller turn may import its own history.
    """
    relevant = [e for e in events if e.get('type') in {'assistant', 'result', 'stream_event'}]
    if (len(relevant) < 4 or not gateway_terminal(relevant[-2:], native_id)
            or relevant[-2].get('api_error_status') != 429):
        return False
    prefix = relevant[:-2]
    if any(e.get('session_id') != native_id or e.get('error')
           or e.get('is_api_error_message') for e in prefix):
        return False
    streams = [e['event'] for e in prefix if e['type'] == 'stream_event']
    boundaries = [e.get('type') for e in streams
                  if e.get('type') in {'message_start', 'message_delta', 'message_stop', 'error'}]
    if boundaries != ['message_start', 'message_stop']:
        return False
    if prefix[0].get('event', {}).get('type') != 'message_start' or prefix[-1].get('event', {}).get('type') != 'message_stop':
        return False
    return all(e.get('message', {}).get('stop_reason') is None
               for e in prefix if e['type'] == 'assistant')


def exhausted_output_then_local_retry(events, native_id, model):
    """A single empty max_tokens response ended before the CLI retried its spent grant."""
    steps = [e for e in events if e.get('type') != 'system']
    if ([e.get('type') for e in steps] != [
            'stream_event', 'stream_event', 'stream_event', 'rate_limit_event',
            'user', 'rate_limit_event', 'assistant', 'result']
            or any(e.get('session_id') != native_id for e in steps)
            or any(e.get('subtype') not in ('init', 'status') for e in events if e.get('type') == 'system')
            or not gateway_terminal(steps[-2:], native_id)):
        return False
    start, delta, stop = (e['event'] for e in steps[:3])
    if [start.get('type'), delta.get('type'), stop.get('type')] != [
            'message_start', 'message_delta', 'message_stop']:
        return False
    message = start['message']
    retry, limit, denial, result = steps[4], steps[5]['rate_limit_info'], steps[6], steps[7]
    if (message.get('role') != 'assistant' or message.get('type') != 'message'
            or not message.get('id') or not model or message.get('model') != model
            or message.get('content') != [] or message.get('stop_reason') is not None
            or delta.get('delta', {}).get('stop_reason') != 'max_tokens'
            or steps[3]['rate_limit_info'].get('status') != 'allowed'
            or retry.get('isSynthetic') is not True or retry.get('message', {}).get('role') != 'user'
            or limit.get('status') != 'rejected' or limit.get('resetsAt') is not None
            or limit.get('rateLimitType') is not None or denial.get('error') != 'rate_limit'
            or denial.get('api_error_status') != 429 or denial.get('api_error') or result.get('api_error')):
        return False
    final_usage = delta.get('usage', {})
    initial = message.get('usage', {})
    keys = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
    return all(type(initial.get(k)) is int and type(final_usage.get(k)) is int
               and final_usage[k] == initial[k] >= 0 for k in keys) and final_usage['output_tokens'] > 0


def tool_stop_without_tools_then_local_retry(events, native_id, model):
    """A single text-only turn ended with stop_reason=tool_use, then hit our local 429 guard."""
    steps = [e for e in events if e.get('type') != 'system']
    if (len(steps) < 9
            or any(e.get('session_id') != native_id for e in steps)
            or any(e.get('subtype') not in ('init', 'status', 'thinking_tokens')
                   for e in events if e.get('type') == 'system')
            or not gateway_terminal(steps[-2:], native_id)):
        return False
    prefix, tail = steps[:-5], steps[-5:]
    if [e.get('type') for e in tail] != [
            'rate_limit_event', 'user', 'rate_limit_event', 'assistant', 'result']:
        return False
    allowed, retry, rejected, denial, result = tail
    limit = rejected.get('rate_limit_info') or {}
    if ((allowed.get('rate_limit_info') or {}).get('status') not in ('allowed', 'allowed_warning')
            or retry.get('isSynthetic') is not True or retry.get('message', {}).get('role') != 'user'
            or limit.get('status') != 'rejected' or limit.get('resetsAt') is not None
            or limit.get('rateLimitType') is not None or denial.get('error') != 'rate_limit'
            or denial.get('api_error_status') != 429 or denial.get('api_error') or result.get('api_error')):
        return False
    if any(e.get('type') not in ('stream_event', 'assistant', 'user') for e in prefix):
        return False
    if any(e.get('error') or e.get('is_api_error_message')
           for e in prefix if e.get('type') == 'assistant'):
        return False
    streams = [e.get('event') or {} for e in prefix if e.get('type') == 'stream_event']
    if len(streams) < 5 or streams[0].get('type') != 'message_start' or streams[-1].get('type') != 'message_stop':
        return False
    if streams[-2].get('type') != 'message_delta':
        return False
    start, delta = streams[0], streams[-2]
    message = start.get('message') or {}
    if (message.get('role') != 'assistant' or message.get('type') != 'message'
            or not message.get('id') or not model or message.get('model') != model
            or message.get('content') != [] or message.get('stop_reason') is not None
            or delta.get('delta', {}).get('stop_reason') != 'tool_use'):
        return False
    middle = streams[1:-2]
    block_starts = [e for e in middle if e.get('type') == 'content_block_start']
    block_stops = [e for e in middle if e.get('type') == 'content_block_stop']
    if (not block_starts or len(block_starts) != len(block_stops)
            or any(e.get('type') not in ('content_block_start', 'content_block_delta', 'content_block_stop')
                   for e in middle)
            or any((e.get('content_block') or {}).get('type') not in ('text', 'thinking')
                   for e in block_starts)):
        return False
    final_usage = delta.get('usage', {})
    initial = message.get('usage', {})
    in_keys = ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
    return (all(type(initial.get(k)) is int and type(final_usage.get(k)) is int
                and final_usage[k] == initial[k] >= 0 for k in in_keys)
            and type(initial.get('output_tokens')) is int and initial['output_tokens'] >= 0
            and type(final_usage.get('output_tokens')) is int
            and final_usage['output_tokens'] >= initial['output_tokens']
            and final_usage['output_tokens'] > 0)


def unauthorized_terminal(events, native_id):
    """The provider refused this grant's one request for the account's login.

    Seat 34064, 2026-12-21 15:23:33 and 15:24:06: the provider had revoked the
    login of the account behind the seat ("OAuth access token has been
    revoked"), minutes before the platform said the account was under review.
    The CLI reports the provider's answer as `api_retry` with its status, asks
    once more, and that second request is answered by this relay's
    one-dispatch gate. No part of an answer exists: a request refused for its
    credentials is not run and not counted.
    """
    relevant = [e for e in events if e.get('type') in {'assistant', 'result', 'stream_event'}]
    if not gateway_terminal(relevant, native_id):
        return False
    denial, result = relevant
    signals = [e for e in events if e.get('type') in {'system', 'rate_limit_event'}]
    retries = [e for e in signals if e.get('subtype') == 'api_retry']
    limits = [e.get('rate_limit_info') or {} for e in signals if e.get('type') == 'rate_limit_event']
    if (any(e.get('session_id') != native_id for e in signals)
            or any(e.get('subtype') not in ('init', 'status', 'api_retry')
                   for e in signals if e.get('type') == 'system')
            or len(retries) != 1 or retries[0].get('error_status') != 401
            or events.index(retries[0]) > events.index(denial)
            or not limits or limits[-1].get('status') != 'rejected'
            or limits[-1].get('resetsAt') is not None or limits[-1].get('rateLimitType') is not None
            or denial.get('error') != 'rate_limit' or denial.get('api_error_status') != 429
            or denial.get('api_error') or result.get('api_error')):
        return False
    usage = denial.get('message', {}).get('usage')
    return isinstance(usage, dict) and all(
        type(usage.get(k)) is int and usage[k] == 0 for k in
        ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))


def aborted_turn_terminal(aborted_reason, events, native_id):
    """The worker killed both CLI and dispatch proxy after rejecting a local stream contract."""
    if aborted_reason not in ABORTED_TERMINAL_REASONS or not events:
        return False
    if any(e.get('session_id') not in (None, native_id) for e in events):
        return False
    return any(
        e.get('type') == 'stream_event'
        and e.get('session_id') == native_id
        and (e.get('event') or {}).get('type') == 'message_start'
        for e in events
    )


def terminal_evidence(directory, state, claims):
    """The failed channel's current grant, with its own slice of the CLI output."""
    def read(path):
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError('invalid terminal evidence')
        return json.loads(path.read_text())

    try:
        if (directory.is_symlink() or (directory / 'dispatch').is_symlink()
                or any((directory / 'dispatch').glob('*.tmp')) or state.get('status') != 'failed'):
            return None
        grant = read(directory / 'dispatch/grant.json')
        matches = [(request, c) for request, c in claims.items() if c.get('grant_id') == grant.get('id')]
        if len(matches) != 1:
            return None
        request, claim = matches[0]
        offset, native_id, grant_id = claim.get('stdout_offset'), state['native_id'], grant['id']
        if (claim.get('state') != 'claimed' or type(offset) is not int or offset < 0
                or claim.get('native_id') != native_id or grant.get('session_id') != native_id
                or not isinstance(grant_id, str) or len(grant_id) != 36
                or set(grant_id) - set('0123456789abcdef-')):
            return None
        receipt = read(directory / 'dispatch' / (grant_id + '.consumed.json'))
        final = read(directory / 'dispatch/final.safe.json')
        gateway_path = directory / 'dispatch' / (grant_id + '.gateway-error.json')
        gateway = read(gateway_path) if gateway_path.exists() else {}
        status = gateway.get('status') if gateway.get('id') == grant_id else None
        # The dispatch proxy's own record of the provider's first answer, where it writes one.
        first_path = directory / 'dispatch' / (grant_id + '.first-error.json')
        first = read(first_path) if first_path.exists() else None
        if first is not None:
            first = (first.get('status') if first.get('id') == grant_id and first.get('phase') == 'http'
                     and type(first.get('status')) is int else 0)
        aborted_path = directory / 'dispatch' / (grant_id + '.aborted-terminal.json')
        aborted = read(aborted_path) if aborted_path.exists() else {}
        aborted_reason = (aborted.get('reason')
                          if aborted.get('id') == grant_id and aborted.get('session_id') == native_id
                          else None)
        if (receipt.get('id') != grant_id or receipt.get('session_id') != native_id
                or receipt.get('model') != grant.get('model')
                or type(final.get('upstream_attempts')) is not int
                or not 1 <= final['upstream_attempts'] <= len(claims)
                or type(final.get('denied')) is not int
                or final['denied'] not in (0, 1)):
            return None
        # Gate counters span the resident CLI lifetime. The unique consumed
        # grant and this claim's stdout offset identify the current turn.
        log = directory / 'stdout.private.jsonl'
        if log.is_symlink() or not 0 < log.stat().st_size - offset <= 2 * 1024 * 1024:
            return None
        with log.open('rb') as stream:
            stream.seek(offset)
            events = [json.loads(line) for line in stream.read(2 * 1024 * 1024 + 1).splitlines() if line.strip()]
        return {'request': request, 'native_id': native_id, 'model': grant.get('model'), 'final': final,
                'gateway': status if type(status) is int and status in (502, 503, 504) else None,
                'first_error': first,
                'aborted_reason': aborted_reason if aborted_reason in ABORTED_TERMINAL_REASONS else None,
                'pending_ids': claim.get('pending_ids'),
                'events': events}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def terminal_failure(directory, state, claims):
    """The old request remains consumed; this proof only retires its broken CLI."""
    try:
        found = terminal_evidence(directory, state, claims)
        if found is None:
            return None
        final, events, native_id = found['final'], found['events'], found['native_id']
        is_overload = final['denied'] == 0 and overload_terminal(events, native_id)
        complete = is_overload or (final['denied'] == 0 and terminal_usage(events, native_id) is not None)
        # Header failure can have unknown provider cost. Keep the old grant
        # consumed; this only permits a different, newly authored caller turn.
        complete = complete or (found['gateway'] is not None and gateway_terminal(events, native_id))
        complete = complete or (final['denied'] == 1 and interrupted_terminal(events, native_id))
        if not complete and final['denied'] == final['upstream_attempts'] == len(claims) == 1:
            complete = exhausted_output_then_local_retry(events, native_id, found['model'])
        complete = complete or unauthorized(found)
        aborted_local = False
        if not complete and not found['pending_ids']:
            if aborted_turn_terminal(found['aborted_reason'], events, native_id):
                complete = aborted_local = True
            elif final['denied'] == 1 and tool_stop_without_tools_then_local_retry(
                    events, native_id, found['model']):
                complete = aborted_local = True
        if not complete:
            return None
        closed_gateway = (
            found['gateway'] == 502 and final['denied'] == 0
            and not found['pending_ids'] and closed_gateway_extension(events, native_id)
        )
        return TerminalFailure(found['request'], is_overload, closed_gateway, aborted_local)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def failed_request(directory, state, claims):
    result = terminal_failure(directory, state, claims)
    return result.request if result else None


def unauthorized(found):
    return (found['gateway'] is None and found['aborted_reason'] is None and found['final']['denied'] == 1
            and found['first_error'] in (None, 401)
            and unauthorized_terminal(found['events'], found['native_id']))


def unauthorized_refusal(directory, state, claims):
    """The provider refused this turn for the account's login, and nothing was counted.

    Like a gateway's refusal before any response, this lets the caller's
    identical request be dispatched again, here once the account is in order
    or on another account now: a 401 at the response headers of the single
    attempt, reported by the CLI and, where the dispatch proxy records the
    provider's first answer, by the proxy too; no stream event; zero tokens on
    the turn; CLI totals that still equal the earlier completed turns.
    """
    try:
        found = terminal_evidence(directory, state, claims)
        if found is None or not unauthorized(found):
            return None
        result = next(e for e in found['events'] if e.get('type') == 'result')
        cost = result.get('total_cost_usd')
        first_turn = result.get('modelUsage') == {} and type(cost) in (int, float) and cost == 0
        if first_turn or accounted_usage(directory, claims, found['request'], found['native_id'], result):
            return found['request']
        return None
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return None


def unbilled_gateway_failure(directory, state, claims):
    """The provider's gateway refused this turn before any response, and nothing was counted.

    Only this proof lets the caller's identical request be dispatched again:
    a 502 or 503 at the response headers, no stream event, a single attempt,
    zero tokens on the turn, and CLI totals that still equal the earlier
    completed turns. A 504 stays consumed, because the provider may have run
    the turn after its gateway stopped waiting. The provider's own bill cannot
    be read per request; this is the evidence available on our side.
    """
    try:
        found = terminal_evidence(directory, state, claims)
        if (found is None or found['gateway'] not in (502, 503) or found['final']['denied'] != 0
                or not gateway_terminal(found['events'], found['native_id'])):
            return None
        assistant, result = (e for e in found['events'] if e.get('type') in {'assistant', 'result'})
        tokens = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
        usage = assistant['message'].get('usage')
        if (assistant.get('api_error_status') != 400 or not isinstance(usage, dict)
                or any(type(usage.get(k)) is not int or usage[k] != 0 for k in tokens)):
            return None
        cost = result.get('total_cost_usd')
        first_turn = result.get('modelUsage') == {} and type(cost) in (int, float) and cost == 0
        if first_turn or accounted_usage(directory, claims, found['request'], found['native_id'], result):
            return found['request']
        return None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
