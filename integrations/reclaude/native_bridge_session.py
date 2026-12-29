"""Experimental native-CLI backend with an explicit supported Messages subset.

Run an actual CLI and carry caller tools over MCP. There is no credential,
identity, telemetry, request-header or native executable rewrite in this module.
Caller history import is opt-in and never dispatches historical turns.
"""

from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
import urllib.request
from native_history import (HistoryError, active_efforts, answer_message, drop_unsent_results, import_plan,
                            native_prefix, results_first, shows_nothing, trailing_system_text, transcript_path,
                            validate_system_messages, without_empty_answers, without_foreign_thinking,
                            write_transcript)
import native_history_boundary as boundary
from native_closed_sessions import CODE as SESSION_CLOSED, details as closed_details, refusal_confirmed, refusal_reason
from native_prompt_limit import CODE as PROMPT_TOO_LONG, prompt_refused, provider_words
from native_terminal_error import unauthorized_refusal


STRUCTURED_RESPONSE_LIMIT = 16 * 1024 * 1024
# ReClaude's launcher syncs account config over the network before the CLI
# exists; a transient timeout exits with zero model dispatches. Relaunch once.
POLICY_LAUNCH_ATTEMPTS = 2
ABORTED_TERMINAL_REASONS = frozenset({
    "native_requested_an_unregistered_tool",
    "native_stop_without_terminal_reason",
    "native_structured_output_incomplete_no_replay",
    "native_structured_output_invalid_no_replay",
    "native_structured_output_too_large",
})


# How long a launch waits for the provider's policy confirmation.
POLICY_WAIT_SECONDS = 30
# A launch that only finds out whether launches may resume waits less.
POLICY_PROBE_SECONDS = 15


# Why a new channel has no branch point: it simply is not a branch of a turn this relay ran.
# A rolling update may briefly have just one of the two modules installed.
SUPPORTS_HANDOFF_PREFIX = True
BRANCH_NOT_APPLICABLE = frozenset({'off', 'unregistered', 'no_answer', 'no_results', 'no_turn'})
# How often a branch reads its parent's transcript for the answer, a tenth of a second apart.
BRANCH_TRANSCRIPT_READS = 10


class ContractError(ValueError):
    pass


class PolicyNotReady(ContractError):
    """The closing dispatch proxy's last observation belongs to this CLI only."""

    def __init__(self, session, exited_early=False):
        super().__init__("native_policy_not_ready_no_dispatch")
        self.cli = session.process
        self.proxy = session.dispatch_process
        self.observation = session.dispatch_close_observation
        self.exited_early = exited_early


class RequestRejected(ContractError):
    """Invalid input rejected before changing a native conversation."""


class NativeProviderError(ContractError):
    """Original API status, with no automatic replay and no private body exposure."""

    def __init__(self, status):
        super().__init__('native_provider_error_no_replay')
        self.details = {'upstream_type': 'api_error', 'upstream_status': status, 'no_replay': True}


class ProviderRefusal(ContractError):
    """The provider answered this turn with a 403. Nothing ran; the conversation is closed."""

    def __init__(self, reason):
        super().__init__(SESSION_CLOSED)
        self.details = closed_details(reason)


UNAUTHORIZED = 'native_account_unauthorized_not_ready'


class ProviderUnauthorized(ContractError):
    """The provider refused the account's login on this turn's one request. Nothing ran.

    This says nothing about the conversation: another account can run the very
    same request now, and so can this seat once its account is in order.
    """

    def __init__(self):
        super().__init__(UNAUTHORIZED)
        self.details = {'upstream_type': 'authentication_error', 'upstream_status': 401, 'unbilled': True}


def grant_token_revoked(session):
    """Check a proven unauthorized turn against the current CLI's provider error.

    Only the current grant's first HTTP failure and a fresh, structured CLI
    error can latch a login. Neither tool text nor a bare 401 is sufficient.
    """
    from datetime import datetime, timezone

    try:
        grant = session.last_grant_id
        base = session.directory / "dispatch"
        first = json.loads((base / (grant + ".first-error.json")).read_bytes())
        receipt = json.loads((base / (grant + ".consumed.json")).read_bytes())
        if (first.get("id") != grant or first.get("phase") != "http"
                or first.get("status") != 401 or receipt.get("id") != grant
                or receipt.get("session_id") != session.native_id
                or type(receipt.get("at_ms")) is not int):
            return False
        with session.policy_log.open("rb") as log:
            end = log.seek(0, 2)
            log.seek(max(session.grant_debug_start, end - 262144))
            lines = log.read(262144).splitlines()
        for line in reversed(lines):
            match = re.fullmatch(
                rb"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) "
                rb"\[ERROR\] API error \(attempt 1/1\): 401 401 (\{.*\})", line)
            if not match:
                continue
            stamp = datetime.strptime(match[1].decode(), "%Y-%m-%dT%H:%M:%S.%fZ")
            at = round(stamp.replace(tzinfo=timezone.utc).timestamp() * 1000)
            if not receipt["at_ms"] <= at <= time.time() * 1000 + 1000:
                continue
            data = json.loads(match[2])
            return (data.get("type") == "error"
                    and data.get("error") == {"type": "authentication_error",
                                              "message": "OAuth access token has been revoked."}
                    and session.grant_issuer == _account_ids(session.history_profile))
    except (OSError, TypeError, AttributeError, ValueError, RecursionError):
        pass
    return False


class PromptTooLong(ContractError):
    """The provider refused this turn's input for its length. Nothing ran."""

    def __init__(self, words):
        super().__init__(PROMPT_TOO_LONG)
        self.words = words


class NativeRateLimit(ContractError):
    """The native CLI rejected this model; other model windows may remain usable."""

    def __init__(self, model, info=None, api_error=None):
        super().__init__("native_rate_limit")
        self.details = {"upstream_type": "rate_limit_error", "model": model}
        if not isinstance(info, dict) or info.get("status") != "rejected":
            return
        window, reset = info.get("rateLimitType"), info.get("resetsAt")
        if isinstance(window, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", window):
            self.details["rate_limit_type"] = window
        if type(reset) is int and 0 < reset <= 253402300799:
            self.details["reset_at"] = reset
        if api_error in {"usage_limit_reached", "model_requires_usage_credits"}:
            self.details["api_error"] = api_error
        if window == "seven_day_overage_included" and model.startswith("claude-fable-"):
            self.details.update(quota_scope="model", quota_family="fable")
        elif api_error == "model_requires_usage_credits":
            self.details["quota_scope"] = "model"
        windows = info.get("unifiedWindows")
        weekly = windows.get("seven_day") if isinstance(windows, dict) else None
        if window == "seven_day" and isinstance(weekly, dict):
            utilization = weekly.get("utilization")
            if (type(utilization) in (int, float) and 1 <= utilization <= 1000000
                    and type(reset) is int and weekly.get("resetsAt") == reset
                    and api_error == "usage_limit_reached"):
                self.details.update(quota_scope="account", weekly_utilization=utilization)


def thinking_configuration(body):
    """Keep legacy native defaults; carry only explicitly representable displays."""
    thinking = body.get("thinking")
    if thinking in [None, {"type": "adaptive"}, {"type": "adaptive", "display": "updates"}]:
        # `updates` was already accepted as the native default. It is not a
        # --thinking-display choice and must not be mapped to another display.
        return None
    if thinking not in [
        {"type": "adaptive", "display": "summarized"},
        {"type": "adaptive", "display": "omitted"},
    ]:
        raise ContractError("unsupported_thinking_configuration")
    return copy.deepcopy(thinking)


def schema_resources(value, depth=0):
    """Bound local validation; schemas must not fetch external references."""
    if depth > 64:
        raise ContractError("unsupported_output_configuration")
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                not isinstance(item, str) or not item.startswith("#")
            ):
                raise ContractError("unsupported_output_configuration")
            schema_resources(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            schema_resources(item, depth + 1)


def output_format(body):
    output = body.get("output_config", {})
    if not isinstance(output, dict) or "format" not in output:
        return None
    fmt = output["format"]
    if (not isinstance(fmt, dict) or set(fmt) != {"type", "schema"}
            or fmt["type"] != "json_schema" or not isinstance(fmt["schema"], dict)):
        raise ContractError("unsupported_output_configuration")
    schema_resources(fmt["schema"])
    try:
        encoded = json.dumps(fmt["schema"], allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise ContractError("unsupported_output_configuration") from None
    if len(encoded) > 65536:
        raise ContractError("unsupported_output_configuration")
    return copy.deepcopy(fmt)


def stop_sequences(body):
    """The caller's stop sequences. The CLI has no such control; see StopSequences."""
    value = body.get("stop_sequences")
    if value is None:
        return ()
    if (not isinstance(value, list) or len(value) > 16
            or any(not isinstance(item, str) or not item.strip() or len(item) > 256 for item in value)):
        raise ContractError("unsupported_stop_sequences")
    return tuple(value)


def native_cache_ttl(body):
    """The CLI owns breakpoints and can express only one TTL per invocation."""
    def controls(blocks):
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            if 'cache_control' in block:
                yield block['cache_control']
            if block.get('type') in {'tool_result', 'search_result'}:
                yield from controls(block.get('content'))
            tool = block.get('tool')
            if (block.get('type') == 'tool_addition' and isinstance(tool, dict)
                    and tool.get('type') == 'tool_definition'):
                yield from controls([tool.get('definition')])

    values = list(controls(body.get('tools'))) + list(controls(body.get('system')))
    for message in body.get('messages', []):
        if isinstance(message, dict):
            values.extend(controls(message.get('content')))
    if 'cache_control' in body:
        values.append(body['cache_control'])
    ttls = set()
    for control in values:
        if (not isinstance(control, dict) or control.get('type') != 'ephemeral'
                or control.get('ttl', '1h') not in ('5m', '1h')):
            raise ContractError('invalid_cache_control')
        ttls.add(control.get('ttl', '1h'))
    if len(ttls) > 1:
        raise ContractError('cache_ttl_mixed_unsupported')
    return next(iter(ttls), '1h')


# The request fields this relay can carry out through the native CLI.
REQUEST_FIELDS = frozenset({
    "model",
    "messages",
    "system",
    "tools",
    "metadata",
    "max_tokens",
    "stream",
    "thinking",
    "output_config",
    "context_management",
    "tool_choice",
    "temperature",
    "cache_control",
    "stop_sequences",
    "fallbacks",
})


def unknown_field_message(body):
    """The refusal of request fields this relay cannot carry out, in the API's words.

    Claude Code's auto mode sends `safeguards` to have the server check actions,
    and gives that up for its own check as soon as a refusal names the field.
    This relay answered with a code that named nothing, and the client sent the
    whole request three times more before it left the field out: 22
    conversations in two days, half of them more than 22 seconds late
    (2026-12-15). Only a name with the shape of an API field name is repeated
    to the caller.
    """
    if not isinstance(body, dict):
        return None
    names = sorted(key for key in body if isinstance(key, str) and key not in REQUEST_FIELDS
                   and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key))[:8]
    return "; ".join(name + ": Extra inputs are not permitted" for name in names) or None


def native_options(body):
    """Accept only the tested native CLI contract; never silently ignore controls."""
    if not isinstance(body, dict) or set(body) - REQUEST_FIELDS:
        raise ContractError("unsupported_request_parameter")
    # The caller allows the provider to answer with another model when the
    # requested one cannot (claude-cli 2.1.345 sends this on its main loop).
    # This relay only ever runs the requested model, which that permission
    # covers, so nothing is passed on.
    fallbacks = body.get("fallbacks")
    if fallbacks is not None and fallbacks != "default" and not (
            isinstance(fallbacks, list) and 0 < len(fallbacks) <= 8
            and all(isinstance(f, dict) and isinstance(f.get("model"), str) and f["model"]
                    for f in fallbacks)):
        raise ContractError("unsupported_fallbacks")
    # Legacy Messages clients (including Sub2API's account test) send the
    # default explicitly. Native CC omits this retired control; both mean 1.
    # Never pretend a non-default sampler can be represented by the CLI.
    temperature = body.get("temperature", 1)
    if type(temperature) not in (int, float) or temperature != 1:
        raise ContractError("unsupported_temperature")
    maximum = body.get("max_tokens")
    if type(maximum) is not int or not 1 <= maximum <= 128000:
        raise ContractError("unsupported_max_tokens")
    thinking = thinking_configuration(body)
    context = {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}
    if body.get("context_management") not in [None, context]:
        raise ContractError("unsupported_context_management")
    if body.get("tool_choice") not in [None, {"type": "auto"}]:
        raise ContractError("unsupported_tool_choice")
    output = body.get("output_config", {})
    if (
        not isinstance(output, dict)
        or set(output) - {"effort", "format"}
        or not isinstance(output.get("effort", "medium"), str)
        or output.get("effort", "medium")
        not in {"low", "medium", "high", "xhigh", "max"}
    ):
        raise ContractError("unsupported_output_configuration")
    fmt = output_format(body)
    if stop_sequences(body) and fmt is not None:
        # A validated structured result is not text that can be cut short.
        raise ContractError("unsupported_stop_sequences")
    if type(body.get("stream", False)) is not bool:
        raise ContractError("invalid_stream")
    if not isinstance(body.get("metadata", {}), dict):
        raise ContractError("invalid_metadata")
    names = {t['name'] for t in tool_schema(body.get("tools", []))}
    systems = text_blocks(body.get("system", ""))
    if any(block["type"] != "text" for block in systems):
        raise ContractError("unsupported_system_content")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ContractError("messages_required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "user",
            "assistant",
            "system",
        }:
            raise ContractError("invalid_message")
        blocks = text_blocks(message.get("content"))
        for block in blocks:
            if block['type'] == 'tool_result':
                for child in text_blocks(block.get('content', '')):
                    if child['type'] == 'tool_reference' and child['tool_name'] not in names:
                        raise ContractError('unknown_tool_reference')
    try:
        validate_system_messages(history_shape(messages))
    except HistoryError as exc:
        raise ContractError(str(exc)) from None
    ttl = native_cache_ttl(body)
    environment = {
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(maximum),
        "CLAUDE_CODE_PROMPT_CACHE_TTL": ttl,
        "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": ttl,
        "FORCE_PROMPT_CACHING_5M": '1' if ttl == '5m' else '0',
    }
    if thinking and thinking["display"] == "omitted":
        # Native CC otherwise upgrades an explicit omitted display to updates.
        environment["CLAUDE_CODE_THINKING_DISPLAY_UPDATES"] = "0"
    return environment, [
        "--effort",
        effective_effort(body),
    ] + (["--thinking", "adaptive", "--thinking-display", thinking["display"]]
         if thinking else []) + (["--json-schema", json.dumps(fmt["schema"])] if fmt else [])


def effective_effort(body, leading_only=False):
    effort = body.get('output_config', {}).get('effort', 'medium')
    if not leading_only:
        for effort in active_efforts(body.get('messages', []), effort):
            pass
        return effort
    for message in body.get('messages', []):
        if message['role'] != 'system':
            break
        effort = message.get('output_config', {}).get('effort', effort)
    return effort


def legacy_configuration(body):
    """Version-one checkpoints can migrate only after their exact hash matches."""
    result = copy.deepcopy(
        {k: v for k, v in body.items()
         if k not in {"messages", "metadata", "stream", "temperature"}}
    )
    for tool in result.get("tools", []):
        tool.pop("cache_control", None)
    if isinstance(result.get("system"), list):
        for block in result["system"]:
            block.pop("cache_control", None)
    return result


def configuration(body):
    """The validated subset's effective native configuration, not JSON spelling."""
    thinking = thinking_configuration(body)
    fmt = output_format(body)
    ttl = native_cache_ttl(body)
    return {
        "model": body.get("model"),
        "system": caller_system(body.get("system", "")),
        "tools": tool_schema(body.get("tools", [])),
        "max_tokens": body.get("max_tokens"),
        "output_config": {"effort": effective_effort(body),
                          **({"format": fmt} if fmt else {})},
        **({"thinking": thinking} if thinking else {}),
        # Keep old default configuration hashes; only 5m adds a mutable control.
        **({"cache_ttl": ttl} if ttl != '1h' else {}),
    }


def fixed_configuration(body):
    return {k: v for k, v in configuration(body).items()
            if k not in {"max_tokens", "output_config", "thinking", "cache_ttl"}}


def canonical(value):
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [canonical(x) for x in value]
    return value


def signature(value):
    return hashlib.sha256(
        json.dumps(canonical(value), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def difference_path(a, b, path="$"):
    a, b = canonical(a), canonical(b)
    if type(a) is not type(b):
        return path + ":type"
    if isinstance(a, dict):
        if set(a) != set(b):
            return path + ":keys:" + ",".join(sorted(set(a) ^ set(b)))
        return next(
            (difference_path(a[k], b[k], path + "." + k) for k in a if a[k] != b[k]),
            None,
        )
    if isinstance(a, list):
        if len(a) != len(b):
            return path + ":length"
        return next(
            (
                difference_path(x, y, path + "[" + str(i) + "]")
                for i, (x, y) in enumerate(zip(a, b))
                if x != y
            ),
            None,
        )
    return path + ":value" if a != b else None


def text_blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        raise ContractError("invalid_content")
    # Tool results lead a user turn; a client's note in front of them moves behind.
    content = results_first(content)
    non_result_seen = False
    for block in content:
        if (
            not isinstance(block, dict)
            or not isinstance(block.get("type"), str)
            or block["type"] == "text" and not isinstance(block.get("text"), str)
        ):
            raise ContractError("invalid_content_block")
        if block["type"] in {"image", "document"}:
            validate_tool_content(block)
        if block["type"] == "tool_result":
            if non_result_seen:
                raise ContractError("tool_results_must_precede_text")
            inner = block.get("content", "")
            if (
                not isinstance(block.get("tool_use_id"), str)
                or type(block.get("is_error", False)) is not bool
                or not isinstance(inner, (str, list))
            ):
                raise ContractError("invalid_text_tool_result")
            children = text_blocks(inner)
            kinds = {child['type'] for child in children}
            if 'search_result' in kinds and kinds != {'search_result'}:
                raise ContractError('search_results_must_not_mix_content_types')
            for child in children:
                validate_tool_content(child)
        else:
            non_result_seen = True
    return copy.deepcopy(content)


def validate_tool_content(block):
    """Validate data shapes without fetching URLs or converting data to prose."""
    kind = block['type']
    if kind == 'text':
        return
    if kind == 'tool_reference':
        name = block.get('tool_name')
        if isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
            return
    if kind in {'image', 'document'}:
        source = block.get('source')
        if isinstance(source, dict):
            source_type = source.get('type')
            url = source.get('url')
            if source_type == 'url' and isinstance(url, str) and url.startswith('https://'):
                return
            media = source.get('media_type')
            image = (kind == 'image' and source_type == 'base64'
                     and media in ['image/png', 'image/jpeg', 'image/gif', 'image/webp'])
            document = (kind == 'document' and (source_type, media) in
                        [('text', 'text/plain'), ('base64', 'application/pdf')])
            if isinstance(source.get('data'), str) and (image or document):
                return
    if kind == 'search_result' and all(isinstance(block.get(k), str) for k in ['source', 'title']):
        content = block.get('content')
        if isinstance(content, list) and all(b['type'] == 'text' for b in text_blocks(content)):
            return
    raise ContractError('unsupported_or_invalid_tool_content')


def text_cache_index(body):
    """One spare breakpoint on the tested CLI. Select only an explicit long text prefix."""
    if (body.get('tools') or 'cache_control' in body or 'format' in body.get('output_config', {})
            or len(body['messages']) != 1 or body['messages'][0]['role'] != 'user'):
        return None
    blocks = body['messages'][0]['content']
    if not isinstance(blocks, list):
        return None
    point = None
    length = 0
    for index, block in enumerate(blocks):
        if block['type'] != 'text' or not block['text']:
            return None
        length += len(block['text'])
        if 'cache_control' in block:
            if block['cache_control'] != {'type': 'ephemeral', 'ttl': '1h'}:
                return None
            point = index if length >= 32768 else None
    return point if point != len(blocks) - 1 else None


def fresh_prompt(messages):
    if not messages or any(m.get("role") not in {"user", "system"} for m in messages):
        raise ContractError("native_session_history_not_imported")
    blocks = [
        b
        for m in messages
        if m["role"] == "user"
        for b in native_blocks(m.get("content"))
    ]
    if any(b.get("type") not in {"text", "image", "document"} for b in blocks):
        raise ContractError("unsupported_initial_user_content")
    return blocks


def native_blocks(content):
    """CLI owns cache placement; caller annotations are not conversation data."""
    blocks = text_blocks(content)
    for block in blocks:
        block.pop("cache_control", None)
        if block["type"] == "tool_result":
            block["content"] = native_blocks(block.get("content", ""))
    return blocks


def message_shape(message):
    result = copy.deepcopy(message)
    result["content"] = native_blocks(result.get("content"))
    for block in result["content"]:
        if block.get("type") == "tool_use" and block.get("caller") == {
            "type": "direct"
        }:
            block.pop("caller")
    return canonical(result)


def history_shape(messages):
    return [message_shape(message) for message in messages]


def frozen_history_prefix(messages, length, history_sha, controls=None, pending=None):
    try:
        shaped = history_shape(messages)
        history, prefix = boundary.frozen_prefix(shaped, length, history_sha,
                                                signature, controls, pending)
        if prefix == length and history == shaped[:length]:
            history = messages[:length]
        return history, prefix
    except boundary.BoundaryError as error:
        raise ContractError(str(error)) from None


def checkpoint_controls(directory, state):
    try:
        return boundary.read_controls(directory, state)
    except boundary.BoundaryError as error:
        raise ContractError(str(error)) from None


def checkpoint_pending(directory, state):
    try:
        return boundary.read_pending(directory, state)
    except boundary.BoundaryError as error:
        raise ContractError(str(error)) from None


def caller_system(content):
    """The native CLI must generate its own runtime header, not inherit a caller's."""
    blocks = text_blocks(content)
    if any(block['type'] != 'text' for block in blocks):
        raise ContractError('unsupported_system_content')
    text = '\n'.join(block['text'] for block in blocks)
    first, separator, rest = text.partition('\n')
    if re.fullmatch(r'x-anthropic-billing-header: cc_version=[^;\r\n]+;[^\r\n]*', first):
        return rest if separator else ''
    return text


def initial_system(body):
    systems = [{'type': 'text', 'text': caller_system(body.get('system', ''))}]
    for message in body["messages"]:
        if message.get("role") != "system":
            break
        systems.extend(text_blocks(message.get("content")))
    if any(block.get("type") != "text" for block in systems):
        raise ContractError("prototype_only_accepts_text_system")
    return "\n".join(block["text"] for block in systems)


def stored_system(directory):
    """The system prompt a session directory was started with, as the caller sent it.

    Read as text, a CRLF comes back as LF, and a prompt written on Windows never
    equals itself: the first turn of every such conversation was refused as
    session_configuration_changed (2026-12-14 and 15).
    """
    with (directory / "system.txt").open(newline="") as stream:
        return stream.read()


def system_signatures(text):
    """The digests a prepared checkpoint may hold for this system prompt.

    Checkpoints written before 2026-12-15 hold the digest of the prompt as it was
    read back then, with CRLF and CR as LF.
    """
    return {signature(text), signature(text.replace("\r\n", "\n").replace("\r", "\n"))}


def tool_schema(tools):
    if not isinstance(tools, list):
        raise ContractError("invalid_tools")
    names = set()
    result = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(
            tool.get("description", ""), str
        ):
            raise ContractError("invalid_tool")
        name = tool.get("name", "")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
            or name in names
        ):
            raise ContractError("invalid_or_duplicate_tool_name")
        if not isinstance(tool.get("input_schema"), dict):
            raise ContractError("missing_tool_schema")
        names.add(name)
        result.append(
            {
                "name": name,
                "description": tool.get("description", ""),
                "inputSchema": tool["input_schema"],
            }
        )
    return result


TOOL_CHANGES = ('tool_addition', 'tool_removal')


def with_inline_tools(body):
    """The request with the tool changes its system content carries applied to `tools`.

    A caller may offer a tool from some point of a conversation on, or stop
    offering one, with `tool_addition` and `tool_removal` blocks in system
    content instead of resending `tools` (Claude Code does so for the tools its
    tool search loads). What the model may call in this request is `tools`
    after every such change in order, and that is all the native CLI can be
    given: a tool list for the turn. The blocks are taken out of the system
    content, so what remains is the text this relay already carries.

    Refused with the code that names system content, as before: a change this
    relay cannot represent (a connector's tools), and one that is malformed.
    A body without such blocks is returned as it is.
    """
    def changes(content):
        return [b for b in content if isinstance(b, dict) and b.get('type') in TOOL_CHANGES
                ] if isinstance(content, list) else []

    messages = body.get('messages') if isinstance(body, dict) else None
    if not isinstance(messages, list):
        return body
    systems = [m for m in messages if isinstance(m, dict) and m.get('role') == 'system']
    if not changes(body.get('system')) and not any(changes(m.get('content')) for m in systems):
        return body
    tools = body.get('tools', [])
    if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
        raise ContractError('invalid_tools')
    tools = list(tools)

    def position(name):
        return next((i for i, t in enumerate(tools) if t.get('name') == name), None)

    def apply(content):
        kept = []
        for block in content:
            if not isinstance(block, dict) or block.get('type') not in TOOL_CHANGES:
                kept.append(block)
                continue
            tool = block.get('tool')
            kind = tool.get('type') if isinstance(tool, dict) else None
            name = tool.get('name') if kind == 'tool_reference' else None
            if kind == 'tool_definition' and block['type'] == 'tool_addition':
                definition = tool.get('definition')
                if not isinstance(definition, dict) or not isinstance(definition.get('name'), str):
                    raise ContractError('unsupported_system_message_content')
                definition = dict(definition)
                if 'cache_control' in block:
                    # The breakpoint the caller put on the change is one on the tool it adds.
                    definition['cache_control'] = block['cache_control']
                at = position(definition['name'])
                if at is None:
                    tools.append(definition)
                else:
                    tools[at] = definition
            elif isinstance(name, str) and block['type'] == 'tool_addition':
                if position(name) is None:
                    raise ContractError('unknown_tool_reference')
            elif isinstance(name, str):
                at = position(name)
                if at is not None:
                    del tools[at]
            else:
                raise ContractError('unsupported_system_message_content')
        return kept

    result = dict(body)
    if changes(body.get('system')):
        result['system'] = apply(body['system'])
    result['messages'] = [
        {**m, 'content': apply(m['content'])}
        if isinstance(m, dict) and m.get('role') == 'system' and changes(m.get('content')) else m
        for m in messages]
    result['tools'] = tools
    return result


def dispatch_blocks(content):
    """Only protocol tool names cross the MCP namespace, never tool arguments."""
    result = native_blocks(content)
    for block in result:
        if block['type'] == 'tool_use':
            block['name'] = 'mcp__caller__' + block['name']
        elif block['type'] == 'tool_reference':
            block['tool_name'] = 'mcp__caller__' + block['tool_name']
        elif block['type'] == 'tool_result' and isinstance(block.get('content'), list):
            block['content'] = dispatch_blocks(block['content'])
    return result


def allowed_tools(tools, native=()):
    """The CLI's permission for the caller's tools; no argument at all when there are none.

    `--allowedTools` takes one or more values. Given none, the CLI takes the
    arguments that follow as its values: `--system-prompt-file` and the file's
    path. The caller's system text was then never read, and the CLI sent its
    own default prompt (harness guidance and a memory directory on this relay)
    for every request without tools, since 2026-10-31.

    `native` names tools of the CLI itself that this launch runs.
    """
    names = [*("mcp__caller__" + tool["name"] for tool in tools), *native]
    return ["--allowedTools", *names] if names else []


def initial_request(body, allow_history_import=False):
    if not allow_history_import or not any(m.get('role') == 'assistant' for m in body['messages']):
        return [], fresh_prompt(body['messages'])
    try:
        return import_plan([message_shape(m) for m in body['messages']])
    except HistoryError as exc:
        raise ContractError(str(exc)) from None


def visible_output(content):
    """Whether an assistant message shows its reader anything besides thinking."""
    return any(
        isinstance(block, dict)
        and block.get("type") not in {"thinking", "redacted_thinking"}
        and (block.get("type") != "text" or str(block.get("text", "")).strip())
        for block in content
    )


def unregistered_tool_name(name, registered):
    """The caller's name for a call to a tool the caller did not register, or None.

    The provider does not hold a model to the tools of a request: its answer may
    call any name, and the API delivers that call as the model wrote it. A Claude
    Code caller names tools it has not loaded yet in its prompt, and the model
    sometimes calls one of them directly (`TaskStop`, `SendMessage`; 2026-12-15).
    The caller answers such a call itself, with the tool or with an error the
    model then reads.

    Here the model sees the caller's tools under this relay's MCP namespace, so
    it writes `mcp__caller__TaskStop`. The namespace is this relay's and is taken
    off, as it is for a registered tool. A call that garbles the namespace itself
    (`mcp__caller:Bash`) can only mean the caller's tool of that name, and is
    that tool's call only when the caller registered it. Any other name without
    the namespace is delivered as written. A name the API would not take back in
    the caller's history has no faithful form and is not delivered.
    """
    prefix = "mcp__caller"
    if name.startswith(prefix + "__"):
        bare = name[len(prefix) + 2:]
    elif name.startswith(prefix):
        garbled = re.fullmatch(r"[^A-Za-z0-9]{1,3}(.+)", name[len(prefix):])
        bare = garbled.group(1) if garbled and garbled.group(1) in registered else None
    else:
        bare = name
    return bare if bare and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", bare) else None


class Turn:
    """Collect genuine native API events, changing only this relay's MCP namespace on tool names."""

    def __init__(self, tools, structured=False, deliver_unregistered=False):
        self.structured_indices = set()
        self.structured = structured
        # Whether the turn after a call to an unregistered tool can continue from
        # the caller's history; where it cannot, such a call ends the turn in an error.
        self.deliver_unregistered = deliver_unregistered
        self.registered = frozenset(tools)
        self.names = {"mcp__caller__" + name: name for name in tools}
        if structured:
            self.names["StructuredOutput"] = "StructuredOutput"
        self.message = None
        self.inputs = {}
        # The answer calls a tool this CLI does not have. Only the caller can answer it.
        self.unregistered = False

    def event(self, source):
        event = copy.deepcopy(source)
        kind = event.get("type")
        if kind == "message_start":
            self.message = copy.deepcopy(event["message"])
        elif kind == "content_block_start":
            block = event["content_block"]
            if block["type"] == "tool_use":
                if self.structured and block["name"] == "StructuredOutput":
                    self.structured_indices.add(event["index"])
                if block["name"] in self.names:
                    block["name"] = self.names[block["name"]]
                else:
                    # A structured answer is one private call and nothing else.
                    name = (unregistered_tool_name(block["name"], self.registered)
                            if self.deliver_unregistered and not self.structured else None)
                    if name is None:
                        raise ContractError("native_requested_an_unregistered_tool")
                    block["name"] = name
                    self.unregistered = True
                self.inputs[event["index"]] = []
            elif block["type"] == "server_tool_use":
                # A tool the provider ran itself; its input arrives the same way.
                self.inputs[event["index"]] = []
            self.message["content"].append(copy.deepcopy(block))
        elif kind == "content_block_delta":
            block = self.message["content"][event["index"]]
            delta = event["delta"]
            if delta["type"] == "input_json_delta":
                # Keep forwarding each fragment immediately. Join once, without
                # copying the entire prefix for every chunk of a large tool call.
                self.inputs[event["index"]].append(delta["partial_json"])
            elif delta["type"] in {"text_delta", "thinking_delta", "signature_delta"}:
                field = delta["type"].removesuffix("_delta")
                block[field] = block.get(field, "") + delta[field]
            else:
                raise ContractError("unsupported_stream_delta")
        elif kind == "content_block_stop" and event["index"] in self.inputs:
            self.message["content"][event["index"]]["input"] = json.loads(
                "".join(self.inputs.pop(event["index"])) or "{}"
            )
        elif kind == "message_delta":
            self.message.update(event.get("delta", {}))
            self.message.setdefault("usage", {}).update(event.get("usage", {}))
        return event


class StopSequences:
    """End an answer at the caller's stop sequence, where it leaves this relay.

    The native CLI cannot ask the provider for stop sequences, so the model
    writes on. Nothing from the first stop sequence onward is delivered: the
    text block closes there, later blocks are dropped, and the answer ends with
    stop_reason "stop_sequence" as the API ends it. Its usage stays what the
    provider counted for everything the model wrote.
    """

    def __init__(self, sequences):
        self.sequences = sequences
        self.matched = None
        self.block = None  # index of the open text block
        self.held = ""     # its last characters, while they may still begin a stop sequence

    def text(self, value):
        return {"type": "content_block_delta", "index": self.block,
                "delta": {"type": "text_delta", "text": value}}

    def events(self, event):
        kind = event.get("type")
        if self.matched is not None:
            if kind == "message_delta":
                return [{**event, "delta": {**event.get("delta", {}), "stop_reason": "stop_sequence",
                                            "stop_sequence": self.matched}}]
            return [] if kind.startswith("content_block_") else [event]
        if kind == "content_block_start":
            self.held = ""
            self.block = event["index"] if event["content_block"].get("type") == "text" else None
        elif (kind == "content_block_delta" and event["index"] == self.block
                and event["delta"].get("type") == "text_delta"):
            text = self.held + event["delta"]["text"]
            found = [(at, order) for order, item in enumerate(self.sequences)
                     if (at := text.find(item)) >= 0]
            if found:
                at, order = min(found)
                self.matched, self.held = self.sequences[order], ""
                return ([self.text(text[:at])] if at else []) + [
                    {"type": "content_block_stop", "index": self.block}]
            keep = max((size for item in self.sequences
                        for size in range(min(len(item) - 1, len(text)), 0, -1)
                        if text.endswith(item[:size])), default=0)
            self.held = text[len(text) - keep:]
            return [self.text(text[:len(text) - keep])] if len(text) > keep else []
        elif kind == "content_block_stop" and event["index"] == self.block:
            flushed, self.held, self.block = ([self.text(self.held)] if self.held else []), "", None
            return flushed + [event]
        return [event]


_ORGANIZATIONS = {}


def _account_ids(profile):
    """Read both identity digests from a single snapshot. Never cache the profile."""
    if profile is None:
        return None, None
    path = Path(profile) / ".claude.json"
    def stamp():
        stat = path.stat()
        return str(path), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

    for attempt in range(2):
        try:
            key = stamp()
            cached = _ORGANIZATIONS.get("entry")
            if cached and cached[0] == key:
                return cached[1]
            account = json.loads(path.read_bytes())["oauthAccount"]
            value, user = account["organizationUuid"], account.get("accountUuid")
            if not isinstance(value, str) or not value.strip() or stamp() != key:
                raise ValueError()
            org = hashlib.sha256(value.lower().encode()).hexdigest()[:16]
            if not isinstance(user, str) or not user.strip():
                if attempt:
                    return org, None
                raise ValueError()
            ids = org, signature([org, user.lower()])
            _ORGANIZATIONS["entry"] = (key, ids)
            return ids
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # An atomic replacement can briefly hide the file as well.
            if not attempt:
                time.sleep(0.02)
    return None, None


def account_organization(profile):
    """The organization digest used by existing policy and seat records."""
    return _account_ids(profile)[0]


def thinking_account(profile):
    """Include the individual account when available, even inside one organization."""
    return _account_ids(profile)[1]


def _branch_thinking_matches(witness, reply):
    """Only whole, unique tool calls may be omitted, in their original order, and never all."""
    selected_ids = set()
    for msg in (witness, reply):
        if (not isinstance(msg, dict) or msg.get('role') != 'assistant'
                or not isinstance(msg.get('content'), list)):
            return False
        ids = set()
        for block in msg['content']:
            if not isinstance(block, dict):
                return False
            if block.get('type') == 'tool_use':
                key = block.get('id')
                if (not isinstance(key, str) or not key or key in ids
                        or not isinstance(block.get('input'), dict)
                        or not isinstance(block.get('name'), str) or not block['name']):
                    return False
                ids.add(key)
        if msg is reply:
            selected_ids = ids
    if not selected_ids:
        # A text answer is returned whole. One that omits every call it made is not that answer.
        return signature(witness) == signature(reply)
    selected = [b for b in witness['content'] if b.get('type') != 'tool_use' or b['id'] in selected_ids]
    # JSON equality distinguishes true from 1, unlike Python dict equality.
    return signature({**witness, 'content': selected}) == signature(reply)


def visible_replies(messages):
    # History import skips empty answers and can withdraw system hints. Neither
    # operation changes the ordinal of a visible assistant reply.
    return [m for m in messages if m['role'] == 'assistant' and not shows_nothing(m['content'])]


def has_thinking(reply):
    return any(b['type'] in ('thinking', 'redacted_thinking') for b in reply['content'])


POLICY_FILES = ("policy-limits.json", "remote-settings.json")


def holds_organization_policy(profile):
    """Whether the profile holds organization policy for the account logged in now.

    The provider replaces the account behind a seat and keeps its device and
    profile. Seat 34050 went from a Team organization to a personal Max account
    with the Team's policy files still in the profile (2026-12-15): the CLI does
    not read them for a personal account, and does not remove them. Beside each
    file the CLI records the organization it was issued to. A file issued to
    another organization is what the previous account left behind. One whose
    organization cannot be read counts as this account's.
    """
    for name in POLICY_FILES:
        if not (profile / name).exists():
            continue
        try:
            issued_to = json.loads((profile / (name + ".signature-iat.json")).read_bytes())["aud"]
            issued_to = hashlib.sha256(issued_to.lower().encode()).hexdigest()[:16] if issued_to else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return True
        current = account_organization(profile)
        if issued_to is None or current is None or issued_to == current:
            return True
    return False


def confirmed_personal_max(profile, initialized):
    """Personal plans do not receive the Team/Enterprise server-settings marker."""
    response = initialized.get("response") or {}
    account = response.get("account") or {}
    if (initialized.get("subtype") != "success" or account.get("apiProvider") != "firstParty"
            or account.get("subscriptionType") not in {"Claude Max", "Claude Ultra"}):
        return False
    try:
        if (profile.parents[2] / "current").read_text().strip() != profile.parent.name:
            return False
        if holds_organization_policy(profile):
            return False
        oauth = json.loads((profile / ".credentials.json").read_text())["claudeAiOauth"]
        return (oauth.get("subscriptionType") in {"max", "ultra"}
                and set(("user:inference", "user:profile")).issubset(oauth.get("scopes") or []))
    except (OSError, ValueError, KeyError, TypeError):
        return False


class Session:
    # Tools of the CLI itself that this session runs. None: the caller runs its own tools.
    native_tools = ()

    def __init__(
        self,
        directory,
        command,
        environment,
        body,
        timeout=45,
        require_policy=False,
        tool_wait_seconds=300,
        dispatch_proxy=None,
        session_budget_usd=None,
        restore=False,
        history_profile=None,
        personal_max_profile=None,
        api_base=None,
        cache_text_prefix=False,
    ):
        native_env, self.options = native_options(body)
        self.budget_options = []
        # Why the last turn needed a CLI launch, and how long the launch took.
        self.cold_reason = self.launch_ms = None
        # Why a channel that could have started from another channel's transcript did not.
        self.branch_note = None
        # Set by the pool for a client's question on the side (native_channel_policy.background_prompt).
        self.background = False
        # How many results a stopped CLI had recorded for calls still out were removed, or why none could be.
        self.unsent_results = None
        self.usage_observer = None
        self.policy_wait_seconds = POLICY_WAIT_SECONDS
        # The organization that produced this conversation's turns here.
        self.organization = None
        self.admitted_issuer = None
        self.thinking_account = None
        self.issued_thinking = set()
        # The transcript's turns were produced with another tool list than this request's.
        self.stale_tools = False
        self.directory = Path(directory)
        existed = self.directory.exists()
        self.directory.mkdir(mode=0o700, exist_ok=restore)
        if session_budget_usd is not None:
            if (
                not isinstance(session_budget_usd, (int, float))
                or session_budget_usd <= 0
            ):
                raise ContractError("invalid_session_budget")
            self.budget_options = ["--max-budget-usd", str(session_budget_usd)]
            self.options += self.budget_options
        self.command, self.environment = list(command), dict(environment)
        self.inherited_thinking_display_updates = self.environment.get(
            "CLAUDE_CODE_THINKING_DISPLAY_UPDATES"
        )
        self.environment.pop("CLAUDE_CODE_RETRY_WATCHDOG", None)
        self.environment.update(native_env)
        self.environment.update(
            {
                "CLAUDE_CODE_MAX_RETRIES": "0",
                "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
                "CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES": "0",
                # Expired provider threads trigger a second POST; each relay grant
                # permits one dispatch, so send the complete caller history.
                "CLAUDE_CODE_TETHER_LIVE": "0",
                "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
                "CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS": "0",
                "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": "360000",
                "MCP_TOOL_TIMEOUT": "360000",
            }
        )
        if not 0 < tool_wait_seconds <= 300:
            raise ContractError("invalid_tool_wait_deadline")
        self.tool_wait_seconds = tool_wait_seconds
        self.tool_timer = None
        self.timeout = timeout
        self.require_policy = require_policy
        self.personal_max_profile = personal_max_profile
        self.personal_max_confirmed = False
        self.dispatch_proxy = dispatch_proxy
        self.api_base = api_base
        if api_base and not dispatch_proxy:
            raise ContractError("api_provider_requires_dispatch_guard")
        self.history_profile = Path(history_profile) if history_profile else None
        self.cache_text_prefix = bool(cache_text_prefix and self.history_profile and session_budget_usd is None)
        self.has_text_prefix = False
        self.dispatch_process = None
        self.dispatch_address = None
        self.dispatch_close_observation = None
        self.last_grant_id = None
        self.channel_store = None
        self.caller_request_sha = None
        self.model = body["model"]
        self.tools = tool_schema(body.get("tools", []))
        self.history = []
        self.body_signature = signature(configuration(body))
        self.fixed_signature = signature(fixed_configuration(body))
        self.checkpoint_configuration = None
        self.seen = set()
        self.pending_ids = set()
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.close_lock = threading.RLock()
        self.process = None
        self.process_has_turn = False
        self.reader = None
        self.native_id = str(uuid.uuid4())
        self.failed = False
        self.abort_terminal_reason = None
        self.result = None
        self.result_message_id = None
        self.last_native_message_id = None
        self.native_cli_argv = None
        self.resume_uuid = None
        self.resume_message_id = None
        self.suspended = False
        self.assistants = {}
        self.assistant_ready = threading.Condition()
        self.ended_reader = None
        self.stop_sequence = None
        # Calls the answer being written has issued so far; empty once it has ended.
        self.streaming_tools = frozenset()
        self.prepared = False
        self.initialize_id = None
        self.initialize_response = None
        self.structured_checkpoint = False
        self.control_ready = threading.Condition()
        if existed:
            self.restore(body)
        (self.directory / "tools.json").write_text(json.dumps(self.tools))
        if not existed:
            self.write_system(body)

    def restore(self, body):
        try:
            state = json.loads((self.directory / "continuation.json").read_text())
        except (OSError, ValueError):
            raise ContractError("native_session_recovery_unavailable") from None
        version = state.get("version")
        self.structured_checkpoint = version == 3 and state.get("structured_output") is True
        if version in (2, 3) and state.get("fixed_configuration") != self.fixed_signature:
            try:
                old_tools = json.loads((self.directory / "tools.json").read_text())
            except (OSError, ValueError):
                raise ContractError("native_session_recovery_unavailable") from None
            expected = signature({**fixed_configuration(body), "tools": old_tools})
        else:
            expected = self.fixed_signature
        matching = (state.get("configuration") == signature(legacy_configuration(body))
                    if version == 1 else (version == 2 or self.structured_checkpoint)
                    and state.get("fixed_configuration") in {expected, self.fixed_signature})
        if state["status"] == "prepared":
            if (
                not matching
                or state.get("system_sha256") not in system_signatures(initial_system(body))
                or list((self.directory / "dispatch").glob("*.consumed.json"))
            ):
                raise ContractError("native_session_incomplete_no_replay")
            # No user input or grant existed. Start a new empty native process;
            # never resume an old paid conversation through this branch.
            self.prepared = True
            self.adopt_checkpoint_configuration(state)
            return
        if state["status"] not in {"idle", "awaiting_tools"}:
            raise ContractError("native_session_incomplete_no_replay")
        if not matching:
            raise ContractError("session_configuration_changed")
        history, prefix = frozen_history_prefix(
            body['messages'], state['history_length'], state['history_sha256'],
            checkpoint_controls(self.directory, state), checkpoint_pending(self.directory, state))
        self.native_id = str(uuid.UUID(state["native_id"]))
        self.has_text_prefix = state.get('text_cache_prefix') is True
        self.resume_uuid = str(uuid.UUID(state["assistant_uuid"]))
        self.resume_message_id = state.get("message_id")
        self.checkpoint_configuration = state["configuration"]
        try:
            recorded = json.loads((self.directory / "organization.safe.json").read_text())["organization"]
            self.organization = recorded if isinstance(recorded, str) else None
        except (OSError, ValueError, KeyError, TypeError):
            self.organization = None
        self.history = copy.deepcopy(history)
        # frozen_history_prefix verified the entire checkpoint, including the
        # original pending answer. Older files prove only their last reply.
        restored = history_shape(history)
        replies = visible_replies(restored)
        self.thinking_account = state.get("thinking_account")
        issued = state.get("issued_thinking")
        if (issued is None and replies and restored[-1] is replies[-1]
                and self.organization and has_thinking(replies[-1])):
            self.issued_thinking = {len(replies) - 1}
        elif isinstance(issued, list) and all(type(i) is int and 0 <= i < len(replies) for i in issued):
            self.issued_thinking = set(issued)
        self.stale_tools = (version in (2, 3) and bool(history)
                            and state.get("fixed_configuration") != self.fixed_signature)
        self.seen = {state["request_sha256"]}
        if state["status"] == "awaiting_tools":
            blocks = history[-1].get("content", []) if history else []
            ids = [b.get("id") for b in blocks if isinstance(b, dict)
                   and b.get("type") == "tool_use"]
            tail = [m for m in body["messages"][prefix:] if m.get("role") != "system"]
            results = [b.get("tool_use_id") for b in native_blocks(tail[0]["content"])
                       if b.get("type") == "tool_result"] if tail else []
            if (not ids or not tail or tail[0].get("role") != "user"
                    or history[-1].get("role") != "assistant"
                    or len(set(ids)) != len(ids) or set(results) != set(ids)
                    or len(results) != len(ids)):
                raise ContractError("native_session_incomplete_no_replay")
            self.pending_ids = set(ids)
            self.suspended = True
        self.continuation_import(body)
        self.adopt_checkpoint_configuration(state)

    def adopt_checkpoint_configuration(self, state):
        # Commit the verified boundary before tools.json changes. Ordinary
        # sessions retain v2; projected schema turns require v3-aware resume.
        updated = {**state, "version": 3 if self.structured_checkpoint else 2, "configuration": self.body_signature,
                   "fixed_configuration": self.fixed_signature}
        if updated != state:
            self.write_checkpoint(updated)
        self.checkpoint_configuration = self.body_signature

    def checkpoint(self, status, request_sha256=None, message_id=None):
        state = {"version": 3 if self.structured_checkpoint else 2,
                 "status": status, "native_id": self.native_id}
        if self.structured_checkpoint:
            state["structured_output"] = True
        if self.has_text_prefix:
            state['text_cache_prefix'] = True
        if status == "prepared":
            state.update({
                "configuration": self.body_signature,
                "fixed_configuration": self.fixed_signature,
                "system_sha256": signature(stored_system(self.directory)),
            })
        elif status in {"idle", "awaiting_tools"}:
            assistant_uuid = self.resume_point(message_id)
            if not assistant_uuid:
                status = state["status"] = "native_resume_point_missing"
            else:
                self.resume_uuid = str(uuid.UUID(assistant_uuid))
                self.resume_message_id = message_id
                shaped = history_shape(self.history)
                replies = visible_replies(shaped)
                if replies and replies[-1] is shaped[-1] and has_thinking(replies[-1]):
                    self.issued_thinking.add(len(replies) - 1)
                state['issued_thinking'] = sorted(self.issued_thinking)
                # Completion may outlive a login. Attribute this turn to its
                # verified issuer even if the profile has since been replaced.
                self.thinking_account = (self.admitted_issuer[1] if self.admitted_issuer
                                         else thinking_account(self.history_profile))
                if self.thinking_account:
                    state['thinking_account'] = self.thinking_account
                state.update(
                    {
                        "assistant_uuid": assistant_uuid,
                        "message_id": message_id,
                        "configuration": self.body_signature,
                        "fixed_configuration": self.fixed_signature,
                        "history_length": len(self.history),
                        "history_sha256": signature(shaped),
                        "request_sha256": request_sha256,
                    }
                )
                try:
                    controls_sha = boundary.write_controls(
                        self.directory, shaped, state['history_sha256'])
                    if status == 'awaiting_tools':
                        state['history_pending_sha256'] = boundary.write_pending(
                            self.directory, shaped, state['history_sha256'])
                except boundary.BoundaryError as error:
                    raise ContractError(str(error)) from None
                if controls_sha is not None:
                    state['history_controls_sha256'] = controls_sha
        self.write_checkpoint(state)
        self.checkpoint_configuration = state.get("configuration")
        if status in {"idle", "awaiting_tools"}:
            self.record_organization()

    def resume_point(self, message_id):
        """The UUID the CLI's transcript gave this answer, or None when it keeps none.

        The CLI reports a message's blocks before its last stream event, so the
        UUID is normally here already. Waiting helps only while this CLI's
        reader can still deliver that line.
        """
        def settled():
            reader = self.reader
            return (message_id in self.assistants or reader is None
                    or reader is self.ended_reader or not reader.is_alive())

        with self.assistant_ready:
            self.assistant_ready.wait_for(settled, timeout=5)
            return self.assistants.get(message_id)

    def record_organization(self):
        """Kept beside the checkpoint, whose own fields are verified exactly."""
        current = (self.admitted_issuer[0] if self.admitted_issuer
                   else account_organization(self.history_profile))
        if current is None or current == self.organization:
            return
        self.organization = current
        try:
            (self.directory / "organization.safe.json").write_text(json.dumps({"organization": current}))
        except OSError:
            pass

    def organization_changed(self):
        """The account behind this relay was replaced since this conversation's last turn here."""
        current, account = _account_ids(self.history_profile)
        if self.thinking_account is None and self.organization is None:
            return False
        if account is None:
            # Unknown is neither a verified continuation nor a confirmed replacement.
            raise RequestRejected("native_identity_not_ready")
        if self.thinking_account is not None:
            return self.thinking_account != account
        return current != self.organization or bool(self.issued_thinking)

    def tools_replaced(self, body):
        """This request's tool list is not the one this conversation's turns were produced with.

        The provider ties a thinking block to everything sent before it: the
        system text, the tool list and each earlier message. A caller's client
        loads tools as it needs them (WebSearch, WebFetch, Monitor, TaskStop, an
        MCP server's), so its list grows in the middle of a conversation. Sent
        with the new list, every thinking block the transcript holds is dropped
        by the provider, on that request and on each one after it
        (`thinking_dropped`, `prefix_binding_mismatch`: 13 of the 14
        conversations that lost thinking on seat 33871, 2026-12-16 to 12-21).
        """
        return self.stale_tools or tool_schema(body.get("tools", [])) != self.tools

    def write_checkpoint(self, state):
        path = self.directory / "continuation.json"
        temp = path.with_suffix(".tmp")
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w"
        ) as out:
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def write_system(self, body):
        temp = self.directory / "system.tmp"
        with temp.open("w", newline="") as stream:
            stream.write(initial_system(body))
        os.replace(temp, self.directory / "system.txt")

    def validate_configuration(self, body):
        native_options(body)
        fixed = {**fixed_configuration(body), "tools": self.tools}
        if signature(fixed) != self.fixed_signature or (
            not self.history
            and initial_system(body) != stored_system(self.directory)
        ):
            raise RequestRejected("session_configuration_changed")
        return signature(configuration(body)) != self.body_signature

    def continuation_import(self, body):
        """Validate context completed elsewhere after our exact paid boundary."""
        if not self.history:
            return None
        identity_changed = self.history_profile is not None and self.organization_changed()
        messages = body['messages']
        prefix = self.history_prefix(messages)
        tail = [m for m in messages[prefix:] if m['role'] != 'system']
        normalized = (bool(self.pending_ids) and history_shape(self.history)[-1]
                      != history_shape(messages)[prefix - 1])
        # Whatever is imported below is sent with this request's tools; request()
        # reads this to leave out the thinking produced with the earlier ones.
        replaced, self.stale_tools = self.history_profile is not None and self.tools_replaced(body), False
        # The CLI persists an input breakpoint in its own transcript. Re-import the
        # verified caller history without it before a shorter TTL, tools, structured
        # output or an operator opt-out. Never redispatch a completed turn.
        if (tail and self.has_text_prefix and
                (not self.cache_text_prefix or body.get('tools') or output_format(body)
                 or native_cache_ttl(body) != '1h')):
            if self.history_profile is None:
                raise ContractError('native_session_recovery_unavailable')
            plan = initial_request(body, allow_history_import=True)
            self.stale_tools = replaced
            return plan
        if len(tail) <= 1 and not self.structured_checkpoint and not normalized:
            last = self.history[-1]
            if tail and identity_changed:
                # The native transcript holds thinking signed for the account this
                # relay had before. Resuming it would send that thinking to an
                # organization that cannot verify it; the caller's history can be
                # imported without it, with the tool graph intact.
                plan = initial_request(body, allow_history_import=True)
                self.stale_tools = replaced
                return plan
            if tail and replaced:
                # The same for thinking produced with another tool list: resumed
                # with this request's tools, the provider drops all of it, every
                # turn. The whole prompt is written to the cache again either way,
                # the tools being its first part. A history the import cannot
                # carry keeps the old way: resumed where it stands.
                try:
                    plan = initial_request(body, allow_history_import=True)
                except ContractError as error:
                    self.branch_note = 'tools_replaced_' + str(error)
                else:
                    self.stale_tools = True
                    return plan
            if (tail and self.history_profile is not None and not self.pending_ids
                    and last.get('role') == 'assistant' and isinstance(last.get('content'), list)
                    and not visible_output(last['content'])):
                # The CLI keeps no resume point at an answer that shows nothing but
                # thinking (it drops such a message when it loads a transcript:
                # "No message found with message.uuid", 34059, 2026-12-13). The
                # caller's history holds that answer, so continue from it instead.
                return initial_request(body, allow_history_import=True)
            return None
        if self.history_profile is None:
            raise ContractError('unsupported_history_tail')
        plan = initial_request(body, allow_history_import=True)
        self.stale_tools = replaced
        return plan

    def native_branch(self, body, count):
        """The transcript this new channel starts from, when this relay ran the turn its history ends at.

        A subagent forked at a tool call, or the parent's own results arriving
        after a fork took the parent's channel, continue a conversation this
        relay already holds natively. Starting from a copy of that transcript
        keeps the provider's cached prefix; a transcript rebuilt from the
        caller's history misses it from the first turn on. Anything unexpected
        leaves the ordinary import in place: this never refuses a request.
        """
        store = self.channel_store
        if store is None or self.history_profile is None or not hasattr(store, 'branch_point'):
            return None
        try:
            point, why = store.branch_point(self, body)
            if point is None:
                if why not in BRANCH_NOT_APPLICABLE:
                    self.branch_note = why
                return None
            if getattr(point, 'rewrite_tail', 0):
                # Both answers carry tool calls, so neither can be removed by
                # import normalization. Rebuild both and everything in between.
                count -= point.rewrite_tail
                if count < 1:
                    return None
            source = transcript_path(self.history_profile, point.directory, point.native_id)
            for attempt in range(BRANCH_TRANSCRIPT_READS):
                try:
                    answer = point.message_id
                    if answer is None:
                        # The turn is running. Its answer is in the transcript only once it
                        # has ended; until then the transcript ends where the answer begins.
                        try:
                            answer = answer_message(source, point.tool_ids)
                        except HistoryError as error:
                            if str(error) != 'native_prefix_answer_missing':
                                raise
                    lines, parent = native_prefix(
                        source, point.native_id, str(point.directory.resolve()), answer,
                        self.native_id, str(self.directory.resolve()), running=answer is None)
                    break
                except HistoryError as error:
                    # The CLI writes an answer's lines a moment after it reports the answer's
                    # end; a request can arrive in between, or while they are being written.
                    if str(error) != 'native_prefix_answer_missing' or attempt == BRANCH_TRANSCRIPT_READS - 1:
                        raise
                    time.sleep(0.1)
            store.branch_started(self, point, len(lines), answer)
        except (ContractError, HistoryError, OSError, ValueError, KeyError, TypeError) as error:
            self.branch_note = (str(error) if isinstance(error, (ContractError, HistoryError))
                                else type(error).__name__)
            return None
        return point, (lines, parent, count)

    def own_prefix(self, body, imported, native_id):
        """What this channel's own transcript holds before the answer its caller returned.

        The caller runs the tools, and returns a call the way it ran it: Claude
        Code rewrites some Bash commands and adds an option to an Edit. The CLI
        waits for the call as it was issued, so the turn needs a new transcript.
        One rebuilt from the caller's history differs from the first turn on from
        what the provider last saw (see native_prefix), and the whole conversation
        was written to its cache again: 328k tokens for one turn, 2026-12-16. Only
        that answer and what follows it are the caller's; the lines before it are
        copied as the CLI wrote them.

        Returns what write_transcript() takes as `prefix`, or None for the
        ordinary import. This never refuses a request.
        """
        store = self.channel_store
        if store is None or self.history_profile is None or not hasattr(store, 'own_start'):
            return None
        try:
            if (not store.own_start(self) or not self.resume_message_id
                    or self.organization_changed() or self.stale_tools):
                return None
            messages = history_shape(body['messages'])
            position = self.history_prefix(body['messages']) - 1
            first = next(i for i, m in enumerate(messages) if m['role'] != 'system')
            # Where the import holds that answer: answers that show nothing are left out of it.
            count = len(without_empty_answers(messages[first:position]))
            if messages[position]['role'] != 'assistant' or imported[count:count + 1] != [messages[position]]:
                self.branch_note = 'own_answer_not_imported'
                return None
            cwd = str(self.directory.resolve())
            lines, parent = native_prefix(
                transcript_path(self.history_profile, self.directory, self.native_id), self.native_id, cwd,
                self.resume_message_id, native_id, cwd, running=True)
            store.branch_counted()
        except (ContractError, HistoryError, OSError, ValueError, KeyError, TypeError, StopIteration) as error:
            self.branch_note = (str(error) if isinstance(error, (ContractError, HistoryError))
                                else type(error).__name__)
            return None
        return lines, parent, count

    def import_thinking(self, imported, branch, kept):
        """A replayed caller prefix proves continuity, not authorship of its replies."""
        changed = self.stale_tools or self.organization_changed()
        previous = visible_replies(history_shape(self.history)) if self.issued_thinking else []
        allowed = set() if changed else self.issued_thinking
        trusted_branch = False
        if branch is not None and not changed:
            earlier = visible_replies(imported[:branch[1][2]])
            trusted_branch = (tuple(signature(m) for m in earlier) == branch[0].prefix_replies)
        # A verified branch attests the pending reply and any earlier turns its
        # own channel issued under the same account; copies elsewhere have none.
        issued, positions = set(), set()
        ordinal = -1
        for index, reply in enumerate(imported):
            if reply['role'] != 'assistant':
                continue
            ordinal += 1
            if not has_thinking(reply):
                continue
            # Only the original channel can normalize its own pending inputs.
            # Never extend that exception to a branch or a different answer.
            own = ordinal in allowed and ordinal < len(previous) and (
                signature(reply) == signature(previous[ordinal]) or (
                    kept is not None and index == kept[2]
                    and boundary.pending_inputs_match(previous[ordinal], reply)))
            in_branch = trusted_branch and (
                (index < branch[1][2] and ordinal in branch[0].issued_thinking)
                or (index == branch[1][2] and ordinal == len(branch[0].prefix_replies)
                    and _branch_thinking_matches(branch[0].answer, reply))
            )
            if own or in_branch:
                issued.add(ordinal)
                positions.add(index)
        return without_foreign_thinking(imported, positions), issued

    def history_prefix(self, messages):
        try:
            return boundary.prefix_boundary(history_shape(self.history), history_shape(messages),
                                            allow_pending=bool(self.pending_ids))
        except boundary.BoundaryError as error:
            raise ContractError(str(error)) from None

    def record_pending_adoption(self, body):
        if not self.pending_ids:
            return
        prefix = self.history_prefix(body['messages'])
        previous = history_shape(self.history)[-1]
        current = history_shape(body['messages'])[prefix - 1]
        if previous == current:
            return
        record = {'version': 1, 'channel': self.directory.name,
                  'request_sha256': self.caller_request_sha,
                  'history_length': len(self.history),
                  'history_sha256': signature(history_shape(self.history)),
                  'original_assistant_sha256': signature(previous),
                  'caller_assistant_sha256': signature(current)}
        try:
            record['history_pending_sha256'] = boundary.write_pending(
                self.directory, history_shape(self.history), record['history_sha256'])
            boundary.write_witness(self.directory, self.caller_request_sha, record, 'adoptions')
        except boundary.BoundaryError as error:
            raise ContractError(str(error)) from None

    def restart_for_request(self, body):
        """Resume at a verified assistant boundary; never replay a model turn."""
        if self.history:
            try:
                state = json.loads((self.directory / "continuation.json").read_text())
            except (OSError, ValueError):
                raise ContractError("native_resume_point_missing") from None
            if (
                state.get("status") != ("awaiting_tools" if self.pending_ids else "idle")
                or state.get("native_id") != self.native_id
                or state.get("assistant_uuid") != self.resume_uuid
                or state.get("history_sha256") != signature(history_shape(self.history))
                or state.get("configuration") != self.checkpoint_configuration
            ):
                raise ContractError("native_resume_point_missing")
            if (not self.pending_ids and self.process_has_turn
                    and self.process and self.process.poll() is None):
                with self.control_ready:
                    ready = self.control_ready.wait_for(
                        lambda: self.result_message_id == self.resume_message_id,
                        timeout=min(self.timeout, 5),
                    )
                if not ready or not self.result or self.result.get("is_error"):
                    raise ContractError("native_turn_not_idle")
        self.close()
        if self.reader and self.reader.is_alive():
            raise ContractError("native_reader_not_stopped")
        # No old reader may write an EOF or terminal event into the next turn.
        self.process = self.reader = self.dispatch_process = None
        self.process_has_turn = False
        self.dispatch_address = None
        self.events = queue.Queue()
        self.initialize_id = self.initialize_response = None
        self.result = self.result_message_id = self.last_native_message_id = None
        self.suspended = False
        native_env, options = native_options(body)
        # A turn's omitted-display override must never become the next turn's
        # native default. Restore the constructor's inherited value or absence.
        self.environment.pop("CLAUDE_CODE_THINKING_DISPLAY_UPDATES", None)
        if self.inherited_thinking_display_updates is not None:
            self.environment["CLAUDE_CODE_THINKING_DISPLAY_UPDATES"] = self.inherited_thinking_display_updates
        self.environment.update(native_env)
        self.options = options + self.budget_options
        self.tools = tool_schema(body.get("tools", []))
        self.body_signature = signature(configuration(body))
        self.fixed_signature = signature(fixed_configuration(body))
        if self.history:
            self.adopt_checkpoint_configuration(state)
        elif self.prepared:
            self.checkpoint("prepared")
        (self.directory / "tools.json").write_text(json.dumps(self.tools))

    def prepare_request(self, body):
        """Prepare one caller's CLI without a prompt or model dispatch grant."""
        if not self.lock.acquire(blocking=False):
            raise RequestRejected("session_busy")
        initialization_boundary = None
        try:
            changed = self.validate_configuration(body)
            if not self.history:
                try:
                    initial_request(body, self.history_profile is not None)
                except ContractError as exc:
                    raise RequestRejected(str(exc)) from None
            if self.failed:
                raise ContractError("session_failed_no_replay")
            if changed or self.stale_tools:
                if self.history:
                    # Also a conversation restored with another tool list: its next
                    # turn starts from a new transcript, not from this launch.
                    raise RequestRejected("prepare_configuration_change_requires_turn")
                self.restart_for_request(body)
            if not self.history:
                self.prepared = True
                self.checkpoint("prepared")
            initialization_boundary = self.initialization_boundary()
            reused = self.process is not None
            self.prepare()
            if not self.history:
                self.initialize_native()
            return {"ready": True, "reused": reused, "model_dispatches": 0}
        except RequestRejected:
            raise
        except Exception as exc:
            if self.preserve_initialization_boundary(exc, initialization_boundary):
                raise RequestRejected(str(exc)) from None
            self.failed = True
            self.close()
            raise
        finally:
            self.lock.release()

    def initialize_native(self):
        if self.initialize_response is None:
            self.initialize_id = str(uuid.uuid4())
            self.process.stdin.write(json.dumps({
                "type": "control_request",
                "request_id": self.initialize_id,
                "request": {"subtype": "initialize", "hooks": None},
            }) + "\n")
            self.process.stdin.flush()
            with self.control_ready:
                self.control_ready.wait_for(
                    lambda: self.initialize_response is not None
                    or self.process.poll() is not None,
                    timeout=min(self.timeout, 90),
                )
        if not self.initialize_response or self.initialize_response.get("subtype") != "success":
            raise ContractError("native_initialize_not_ready_no_dispatch")

    def prepare(self):
        if self.process is not None:
            if self.process.poll() is not None or self.failed:
                raise ContractError("native_process_not_reusable")
            if self.personal_max_confirmed and not confirmed_personal_max(
                self.personal_max_profile, self.initialize_response or {}
            ):
                raise ContractError("native_account_scope_changed")
            return
        launch_started = time.monotonic()
        for attempt in range(1, POLICY_LAUNCH_ATTEMPTS + 1):
            try:
                self.launch()
                self.launch_ms = round((time.monotonic() - launch_started) * 1000)
                if self.cold_reason is None:
                    self.cold_reason = "resume_idle"
                return
            except PolicyNotReady as exc:
                if attempt == POLICY_LAUNCH_ATTEMPTS or not self.zero_dispatch_exit(exc):
                    raise
            self.process = self.reader = self.dispatch_process = None
            self.dispatch_address = None
            self.events = queue.Queue()
            self.initialize_id = self.initialize_response = None
            time.sleep(1)

    def zero_dispatch_exit(self, exc):
        """The launcher left on its own and the closed proxy saw no model request."""
        stats = exc.observation
        return (exc.exited_early and not self.failed and not self.process_has_turn
                and exc.cli is self.process and exc.proxy is self.dispatch_process
                and not (self.reader and self.reader.is_alive())
                and isinstance(stats, dict)
                and all(type(stats.get(k)) is int and stats[k] == 0
                        for k in ("upstream_attempts", "denied")))

    def forget_unsent_results(self):
        """Before a CLI takes over calls that are out, remove what the stopped one recorded as their results.

        See drop_unsent_results(). This never refuses a request: a transcript
        that cannot be read, or is not as expected, is left as it is.
        """
        if not (self.resume_uuid and self.pending_ids and self.history_profile is not None):
            return
        try:
            removed = drop_unsent_results(
                transcript_path(self.history_profile, self.directory, self.native_id),
                self.resume_uuid, self.pending_ids)
        except (HistoryError, OSError, ValueError) as error:
            self.unsent_results = str(error) if isinstance(error, HistoryError) else type(error).__name__
            return
        if removed:
            self.unsent_results = removed

    def launch(self):
        self.forget_unsent_results()
        config = {
            "mcpServers": {
                "caller": {
                    "command": sys.executable,
                    "args": [
                        str(Path(__file__).resolve()),
                        "--mcp",
                        str(self.directory),
                    ],
                }
            }
        }
        hook_command = shlex.join(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--context-hook",
                str(self.directory),
            ]
        )
        settings = {
            "hooks": {
                event: [{"hooks": [{"type": "command", "command": hook_command}]}]
                for event in ["PostToolBatch", "UserPromptSubmit"]
            }
        }
        if self.dispatch_proxy:
            self.start_dispatch_proxy()
            settings["env"] = {"ANTHROPIC_BASE_URL": self.dispatch_address} if self.api_base else {
                key: self.dispatch_address
                for key in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"]
            }
        argv = [
            *self.command,
            "--settings",
            json.dumps(settings),
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps(config),
            "--tools",
            ",".join(self.native_tools),
            *allowed_tools(self.tools, self.native_tools),
            "--system-prompt-file",
            str(self.directory / "system.txt"),
            "--system-prompt-snapshot",
            "off",
            "--model",
            self.model,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--verbose",
            *(
                ["--resume", self.native_id, "--resume-session-at", self.resume_uuid]
                if self.resume_uuid
                else ["--session-id", self.native_id]
            ),
            *self.options,
            "-p",
        ]
        if self.require_policy:
            self.policy_log = self.directory / (
                "native.debug." + str(uuid.uuid4()) + ".private.log"
            )
            argv.extend(["--debug-file", str(self.policy_log)])
        self.native_cli_argv = argv
        with (self.directory / "stderr.private.log").open("ab") as stderr:
            self.process = subprocess.Popen(
                argv,
                cwd=self.directory,
                env=self.environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                start_new_session=True,
            )
        self.reader = threading.Thread(target=self.read_output, daemon=True)
        self.reader.start()
        self.personal_max_confirmed = False
        if self.require_policy:
            if self.personal_max_profile is not None:
                self.initialize_native()
                self.personal_max_confirmed = confirmed_personal_max(
                    self.personal_max_profile, self.initialize_response or {}
                )
            if not self.personal_max_confirmed:
                self.await_native_policy()

    def start(self, blocks):
        self.prepare()
        self.dispatch_user_input(blocks)

    def dispatch_user_input(self, blocks):
        self.process_has_turn = True
        self.authorize_dispatch()
        self.process.stdin.write(
            json.dumps({"type": "user", "message": {"role": "user", "content": blocks}})
            + "\n"
        )
        self.process.stdin.flush()

    def start_dispatch_proxy(self):
        directory = self.directory / "dispatch"
        directory.mkdir(mode=0o700, exist_ok=True)
        command = [
            str(self.dispatch_proxy),
            "--listen",
            "127.0.0.1:0",
            "--directory",
            str(directory),
            "--session",
            self.native_id,
        ]
        if self.api_base:
            command += ["--api-base", self.api_base]
        else:
            home = Path(self.environment["HOME"]) / ".rec"
            state = json.loads((home / "state.json").read_text())
            port = state["daemon"]["port"]
            if type(port) is not int or not 0 < port < 65536:
                raise ContractError("native_proxy_port_invalid")
            command += ["--upstream", "127.0.0.1:" + str(port),
                        "--ca", str(home / "ca.pem"), "--ca-key", str(home / "ca.key")]
        with (directory / "stderr.private.log").open("ab") as log:
            self.dispatch_process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                start_new_session=True,
            )
        if not select.select([self.dispatch_process.stdout], [], [], 5)[0]:
            self.close()
            raise ContractError("native_dispatch_proxy_not_ready")
        ready = json.loads(self.dispatch_process.stdout.readline())
        if (
            not re.fullmatch(r"127\.0\.0\.1:[0-9]+", ready.get("listen", ""))
            or ready.get("session_id") != self.native_id
        ):
            self.close()
            raise ContractError("native_dispatch_proxy_invalid")
        self.dispatch_address = "http://" + ready["listen"]
        (directory / "ready.safe.json").write_text(json.dumps(ready))

    def authorize_dispatch(self, any_model=False):
        """Permit the CLI one model request.

        `any_model` is for a request the CLI makes on its own account, with a
        model it chooses (its web search); the receipt records which it was.
        """
        if not self.dispatch_proxy:
            return
        if self.dispatch_process.poll() is not None:
            raise ContractError("native_dispatch_proxy_stopped")
        if getattr(self, 'admitted_issuer', None) and self.admitted_issuer != _account_ids(self.history_profile):
            raise ContractError("native_identity_not_ready")
        blocked = getattr(self, 'dispatch_blocked', None)
        if blocked is not None and blocked():
            raise ContractError("native_account_not_ready_no_dispatch")
        # The CLI may serve multiple grants. Never use an earlier log entry.
        self.grant_issuer = _account_ids(getattr(self, "history_profile", None))
        try:
            self.grant_debug_start = self.policy_log.stat().st_size
        except (AttributeError, OSError):
            self.grant_debug_start = 0
        self.last_grant_id = str(uuid.uuid4())
        if self.channel_store is not None:
            self.channel_store.bind(self, self.caller_request_sha, self.last_grant_id)
        directory = self.directory / "dispatch"
        temp = directory / (self.last_grant_id + ".tmp")
        grant = {
            "id": self.last_grant_id,
            "session_id": self.native_id,
            "model": self.model,
            "expires_at_ms": int(time.time() * 1000) + 90000,
        }
        if any_model:
            grant["any_model"] = True
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as f:
            json.dump(grant, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, directory / "grant.json")

    def await_native_policy(self):
        """Wait for this native process to confirm the real organizational policy."""
        path = self.policy_log
        # 800 launches on two seats confirmed in 2 s at the median and 13 s at the
        # most (2026-12-13); a caller no longer waits 90 s for one that will not.
        deadline = time.monotonic() + min(self.timeout, self.policy_wait_seconds)
        ready = (
            "Policy limits: Applied new restrictions successfully",
            "Policy limits: Cache still valid (304 Not Modified)",
        )
        # The CLI finished its own retries without a confirmation. It will not
        # produce one for this launch, so the remaining wait cannot succeed.
        unconfirmed = "Policy limits: Using stale cache after fetch failure"
        while self.process.poll() is None and time.monotonic() < deadline:
            if path.exists():
                with path.open() as log:
                    text = log.read(2 * 1024 * 1024)
                if any(marker in text for marker in ready):
                    return
                if unconfirmed in text:
                    break
            time.sleep(0.05)
        exited_early = self.process.poll() is not None
        self.close()
        raise PolicyNotReady(self, exited_early)

    def read_output(self):
        rate_limit_info = None
        rate_limit_error = None
        api_error = None
        refusal = None
        too_long = False
        try:
            with self.process.stdout as stream, (
                self.directory / "stdout.private.jsonl"
            ).open("a") as log:
                for line in stream:
                    log.write(line)
                    log.flush()
                    event = json.loads(line)
                    self.native_event(event)
                    if event.get("type") == "control_response":
                        response = event.get("response", {})
                        if response.get("request_id") == self.initialize_id:
                            with self.control_ready:
                                self.initialize_response = response
                                self.control_ready.notify_all()
                    elif event.get("type") == "stream_event":
                        if not (api_error and event['event'].get('type') == 'message_stop'):
                            self.events.put(event["event"])
                    elif event.get("type") == "rate_limit_event":
                        rate_limit_info = event.get("rate_limit_info")
                        observer = getattr(self, "usage_observer", None)
                        if observer is not None:
                            observer(self.model, rate_limit_info)
                    elif event.get("type") == "assistant" and (
                        event.get("error") or event.get("is_api_error_message")
                    ):
                        error = (NativeRateLimit(self.model, rate_limit_info, event.get("api_error"))
                                 if event.get("error") == "rate_limit"
                                 else ContractError("native_api_error"))
                        if isinstance(error, NativeRateLimit):
                            rate_limit_error = error
                        else:
                            # The CLI reports this before the real usage delta and
                            # result. Drain that terminal instead of killing it early.
                            api_error = error
                            refusal = refusal_reason(event)
                            too_long = prompt_refused(event)
                    elif event.get("type") == "assistant" and event.get("uuid"):
                        with self.assistant_ready:
                            self.last_native_message_id = event["message"]["id"]
                            self.assistants[event["message"]["id"]] = event["uuid"]
                            if len(self.assistants) > 16:
                                self.assistants.pop(next(iter(self.assistants)))
                            self.assistant_ready.notify_all()
                    elif event.get("type") == "result":
                        rate_limit_info = None
                        with self.control_ready:
                            self.result = event
                            self.result_message_id = self.last_native_message_id
                            self.control_ready.notify_all()
                        if rate_limit_error is not None:
                            self.events.put(rate_limit_error)
                            rate_limit_error = None
                        elif api_error is not None:
                            # A 403 that the result repeats is the provider refusing outright.
                            if refusal and refusal_confirmed(event):
                                api_error = ProviderRefusal(refusal)
                            elif too_long and event.get("is_error") is True:
                                api_error = PromptTooLong(provider_words(getattr(self, "policy_log", None)))
                            self.events.put(api_error)
                            api_error = refusal = None
                        elif event.get("is_error"):
                            self.events.put(ContractError("native_cli_error"))
                        # Keep native stream input open for the next genuine user turn.
        except Exception as exc:
            self.events.put(ContractError(type(exc).__name__))
        finally:
            if rate_limit_error is not None:
                self.events.put(rate_limit_error)
            if api_error is not None:
                self.events.put(api_error)
            self.events.put(None)
            with self.control_ready:
                self.control_ready.notify_all()
            with self.assistant_ready:
                self.ended_reader = threading.current_thread()
                self.assistant_ready.notify_all()

    def native_event(self, event):
        """Every line the CLI prints, before this session acts on it. Runs on the reader."""

    def initialization_boundary(self):
        if not self.dispatch_proxy or self.failed:
            return None
        try:
            if not self.history:
                if (self.seen or self.pending_ids or self.resume_uuid
                        or self.process_has_turn or self.last_grant_id is not None):
                    return None
                self.checkpoint("prepared")
            raw = (self.directory / "continuation.json").read_bytes()
            state = json.loads(raw)
            if self.history:
                if (state.get("status") != ("awaiting_tools" if self.pending_ids else "idle")
                        or state.get("native_id") != self.native_id
                        or state.get("assistant_uuid") != self.resume_uuid
                        or state.get("message_id") != self.resume_message_id
                        or state.get("configuration") != self.checkpoint_configuration
                        or state.get("history_length") != len(self.history)
                        or state.get("history_sha256") != signature(history_shape(self.history))):
                    return None
            elif state.get("status") != "prepared":
                return None
            directory = self.directory / "dispatch"
            consumed = {p.name: p.read_bytes() for p in directory.glob("*.consumed.json")}
            grant = (directory / "grant.json").read_bytes() if (directory / "grant.json").exists() else None
            if not self.history and (consumed or grant is not None):
                return None
            return {"checkpoint": raw, "consumed": consumed, "grant": grant,
                    "last_grant": self.last_grant_id, "tools": (self.directory / "tools.json").read_bytes(),
                    "native_id": self.native_id, "resume_uuid": self.resume_uuid,
                    "resume_message_id": self.resume_message_id, "pending_ids": self.pending_ids.copy(),
                    "structured_checkpoint": self.structured_checkpoint}
        except (OSError, ValueError, TypeError):
            return None

    def preserve_initialization_boundary(self, exc, boundary):
        if (boundary is None or str(exc) not in {"native_initialize_not_ready_no_dispatch",
                                                   "native_policy_not_ready_no_dispatch"}
                or self.failed or self.process_has_turn
                or self.last_grant_id != boundary["last_grant"]):
            return False
        # Stop both producers, then require a fresh observation from this proxy.
        if isinstance(exc, PolicyNotReady):
            if exc.cli is not self.process or exc.proxy is not self.dispatch_process:
                return False
            stats = exc.observation
        else:
            self.close()
            stats = self.dispatch_close_observation
        if (self.failed or not self.process or self.process.poll() is None
                or not self.dispatch_process or self.dispatch_process.poll() is None
                or self.reader and self.reader.is_alive()
                or not isinstance(stats, dict)
                or any(type(stats.get(k)) is not int or stats[k] != 0
                       for k in ("upstream_attempts", "denied"))):
            return False
        directory = self.directory / "dispatch"
        try:
            ready = json.loads((directory / "ready.safe.json").read_text())
            consumed = {p.name: p.read_bytes() for p in directory.glob("*.consumed.json")}
            grant = (directory / "grant.json").read_bytes() if (directory / "grant.json").exists() else None
            if (ready.get("session_id") != self.native_id
                    or self.dispatch_address != "http://" + ready.get("listen", "")
                    or consumed != boundary["consumed"] or grant != boundary["grant"]
                    or any(directory.glob("*.tmp"))
                    or (self.directory / "continuation.json").read_bytes() != boundary["checkpoint"]
                    or (self.directory / "tools.json").read_bytes() != boundary["tools"]):
                return False
        except (OSError, ValueError, TypeError):
            return False
        # The verified checkpoint was never replaced with in_flight. Retire this
        # CLI; only the next customer request may resume that same safe boundary.
        for name in ("native_id", "resume_uuid", "resume_message_id", "pending_ids", "structured_checkpoint"):
            setattr(self, name, boundary[name])
        self.prepared = not self.history
        self.suspended = True
        return True

    def tool_results_need_restart(self, blocks, results):
        # What the caller put beside its results (text, an image, a document) has no place in
        # the answer to an MCP call. Text alone was taken until 2026-12-29: an image stopped six
        # conversations on four seats, some until the user went back a few messages.
        return any(b.get("type") != "tool_result" for b in blocks) or any(
            c["type"] != "text" for result in results.values() for c in result["content"]
        )

    def request(self, body):
        if not self.lock.acquire(blocking=False):
            raise RequestRejected("session_busy")
        mutation_started = False
        initialization_boundary = None
        self.abort_terminal_reason = None
        self.cold_reason = self.launch_ms = self.branch_note = self.unsent_results = None
        self.streaming_tools = frozenset()
        # Set when this turn is the first of a channel started from another's transcript.
        branch, branch_outcome = None, 'failed'
        # What a turn that starts from a new transcript of its own channel keeps of the old one.
        kept = None
        try:
            if self.failed:
                raise ContractError("session_failed_no_replay")
            changed = self.validate_configuration(body)
            request_signature = signature(history_shape(body["messages"]))
            self.caller_request_sha = request_signature
            if request_signature in self.seen:
                raise ContractError("request_already_consumed")
            advanced = self.continuation_import(body)
            if advanced is not None:
                self.record_pending_adoption(body)
            if not self.history or advanced is not None:
                imported, blocks = advanced or initial_request(body, self.history_profile is not None)
                mutation_started = True
                self.cold_reason = ("tools_change" if advanced is not None and self.stale_tools
                                    else "continuation" if advanced is not None
                                    else "import" if imported else "new")
                if changed or advanced is not None:
                    self.restart_for_request(body)
                initialization_boundary = self.initialization_boundary()
                if advanced is not None:
                    # Preserve the old transcript. Import only caller-owned,
                    # completed context; the sole new dispatch is the final user.
                    native_id = str(uuid.uuid4())
                    if imported and not self.has_text_prefix:
                        kept = self.own_prefix(body, imported, native_id)
                    self.has_text_prefix = False
                    self.native_id = native_id
                    self.resume_uuid = self.resume_message_id = None
                    self.pending_ids = set()
                    self.structured_checkpoint = False
                if imported:
                    if advanced is None:
                        branch = self.native_branch(body, len(imported) - 1)
                    imported, issued = self.import_thinking(imported, branch, kept)
                    # A new caller-owned transcript. Another native session is read only
                    # as a branch point: the paid turn this very history ends at.
                    self.close()
                    self.process = self.reader = self.dispatch_process = None
                    self.dispatch_address = None
                    self.events = queue.Queue()
                    self.initialize_id = self.initialize_response = None
                    self.process_has_turn = False
                    self.resume_uuid = write_transcript(
                        self.history_profile, self.directory, self.native_id,
                        [{**m, 'content': dispatch_blocks(m['content'])} for m in imported],
                        initial_effort=effective_effort(body, leading_only=True),
                        **({'prefix': branch[1]} if branch is not None
                           else {'prefix': kept} if kept is not None else {}),
                    )
                    self.stale_tools = False
                    if branch is not None:
                        self.cold_reason = "branch"
                    elif kept is not None:
                        self.cold_reason = "continued"
                (self.directory / 'context.pending.json').write_text(
                    json.dumps(trailing_system_text(history_shape(body['messages'])))
                )
                self.prepare()
                self.prepared = False
                self.seen.add(request_signature)
                self.issued_thinking = issued if imported else set()
                self.history = copy.deepcopy(body["messages"])
                outgoing = dispatch_blocks(blocks)
                if self.cache_text_prefix and advanced is None and not imported:
                    point = text_cache_index(body)
                    if point is not None:
                        outgoing[point]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
                        self.has_text_prefix = True
                self.checkpoint("in_flight")
                self.dispatch_user_input(outgoing)
            else:
                messages = body["messages"]
                tail = messages[self.history_prefix(messages):]
                user_tail = [m for m in tail if m.get('role') != 'system']
                if (
                    not user_tail
                    or user_tail[0].get("role") != "user"
                ):
                    raise ContractError('history_prefix_mismatch')
                if len(user_tail) != 1:
                    raise ContractError("unsupported_history_tail")
                blocks = native_blocks(user_tail[0]["content"])
                ids = [
                    b.get("tool_use_id")
                    for b in blocks
                    if b.get("type") == "tool_result"
                ]
                results = {}
                if self.pending_ids:
                    if (
                        any(b.get("type") not in {"text", "image", "document", "tool_result"} for b in blocks)
                        or len(set(ids)) != len(ids)
                        or set(ids) != self.pending_ids
                    ):
                        raise ContractError("tool_result_set_mismatch")
                    for block in blocks:
                        if block.get("type") != "tool_result":
                            continue
                        content = text_blocks(block.get("content", ""))
                        results[block["tool_use_id"]] = {
                            "content": content,
                            "isError": bool(block.get("is_error", False)),
                        }
                elif any(b.get("type") not in {"text", "image", "document"} for b in blocks):
                    raise ContractError("unexpected_tool_result_or_nontext_followup")
                context_blocks = [
                    b for m in tail if m.get('role') == 'system' for b in text_blocks(m["content"])
                ]
                if any(
                    b.get("type") != "text" or not isinstance(b.get("text"), str)
                    for b in context_blocks
                ):
                    raise ContractError("prototype_only_accepts_text_system")
                contexts = [b["text"] for b in context_blocks]
                mutation_started = True
                # Native stdin treats text arriving during an MCP call as a
                # mid-turn system attachment. Resume at the actual tool-use
                # assistant instead, preserving the caller's whole user message.
                resume_tools = bool(results) and (
                    changed or self.suspended or self.tool_results_need_restart(blocks, results)
                )
                if changed or resume_tools or self.suspended:
                    self.cold_reason = ("config_change" if changed
                                        else "suspended" if self.suspended else "tool_restart")
                    self.restart_for_request(body)
                initialization_boundary = self.initialization_boundary()
                self.prepare()
                self.seen.add(request_signature)
                self.history = copy.deepcopy(messages)
                self.checkpoint("in_flight")
                if self.tool_timer:
                    self.tool_timer.cancel()
                    self.tool_timer = None
                (self.directory / "context.pending.json").write_text(
                    json.dumps(contexts)
                )
                self.authorize_dispatch()
                self.process_has_turn = True
                if results and not resume_tools:
                    for tool_id, result in results.items():
                        pending = self.directory / (tool_id + ".result.tmp")
                        pending.write_text(json.dumps(result))
                        os.replace(pending, self.directory / (tool_id + ".result.json"))
                else:
                    self.process.stdin.write(
                        json.dumps(
                            {
                                "type": "user",
                                "message": {"role": "user", "content": dispatch_blocks(blocks)},
                                "client_composed": True,
                            }
                        )
                        + "\n"
                    )
                    self.process.stdin.flush()
                self.pending_ids = set()
            structured = output_format(body) is not None
            turn = Turn([t["name"] for t in self.tools], structured=structured,
                        deliver_unregistered=(self.channel_store is not None
                                              and self.history_profile is not None))
            stops = StopSequences(stop_sequences(body)) if stop_sequences(body) else None
            buffered, buffer_bytes = [], 0
            terminal_usage = None
            try:
                while True:
                    event = self.events.get(timeout=self.timeout)
                    if event is None or isinstance(event, Exception):
                        self.failed = True
                        self.close()
                        if isinstance(event, NativeRateLimit) and self.guard_denied_retry(event):
                            if self.unauthorized_upstream():
                                raise ProviderUnauthorized()
                            raise ContractError('native_dispatch_retry_denied_no_replay')
                        if isinstance(event, (NativeRateLimit, NativeProviderError, ProviderRefusal, PromptTooLong)):
                            raise event
                        if isinstance(event, ContractError) and str(event) == 'native_api_error':
                            raise ContractError('native_upstream_error_no_replay')
                        raise ContractError("native_stream_incomplete")
                    if structured and event.get("type") != "message_start":
                        buffer_bytes += len(json.dumps(event).encode())
                        # Keep collecting real terminal usage after overflow, but
                        # never accumulate more tool JSON or response text.
                        if buffer_bytes > STRUCTURED_RESPONSE_LIMIT and event.get("type", "").startswith("content_block_"):
                            continue
                    converted = turn.event(event)
                    if event.get("type") == "message_stop":
                        # From here the caller can hold the whole answer and send its real results.
                        self.streaming_tools = frozenset()
                    elif (event.get("type") == "content_block_stop" and not structured and stops is None
                            and not turn.unregistered
                            and turn.message["content"][event["index"]].get("type") == "tool_use"):
                        # A complete call: the caller may start a subagent at it while the
                        # answer goes on. Set before the event leaves this relay.
                        self.streaming_tools |= {turn.message["content"][event["index"]]["id"]}
                    if structured and event.get("type") == "message_delta":
                        terminal_usage = copy.deepcopy(turn.message.get("usage", {}))
                    if structured and event.get("type") != "message_start":
                        if buffer_bytes <= STRUCTURED_RESPONSE_LIMIT:
                            buffered.append(converted)
                        if event.get("type") != "message_stop":
                            continue
                        converted_events = (buffered if turn.message.get('stop_reason') == 'refusal'
                                            else self.structured_events(turn, buffered, buffer_bytes))
                    else:
                        converted_events = stops.events(converted) if stops else [converted]
                    if event.get("type") == "message_stop":
                        if not turn.message or not turn.message.get("stop_reason"):
                            raise ContractError("native_stop_without_terminal_reason")
                        if turn.message['stop_reason'] == 'refusal':
                            # A refusal may have no assistant UUID. Preserve its
                            # terminal usage, but never create a resume point.
                            self.failed = True
                            self.close()
                            if self.channel_store is not None:
                                self.channel_store.refuse(self, request_signature,
                                                          copy.deepcopy(turn.message.get('usage', {})))
                            branch_outcome = 'ok'
                            yield from converted_events
                            return
                        self.history.append(
                            {"role": "assistant", "content": turn.message["content"]}
                        )
                        # An answer cut at a stop sequence ends there: what the model
                        # wrote after it, tool calls included, was never delivered.
                        cut = stops is not None and stops.matched is not None
                        # An answer that calls a tool the caller did not register is the
                        # caller's to answer, for every call in it. The CLI answers that
                        # call itself ("No such tool available") and asks the provider
                        # again, so this process can wait for none of the results: the
                        # answer is delivered, and the next turn continues from the
                        # caller's history in a channel of its own. Ending the turn in
                        # an error instead left the caller a request it could neither
                        # repeat nor continue (three turns, two seats, 2026-12-15).
                        foreign = turn.unregistered and not cut
                        self.pending_ids = set() if cut or foreign else {
                            b["id"]
                            for b in turn.message["content"]
                            if b.get("type") == "tool_use"
                        }
                        if self.pending_ids:
                            self.tool_timer = threading.Timer(
                                self.tool_wait_seconds, self.expire_tool_wait
                            )
                            self.tool_timer.daemon = True
                            self.tool_timer.start()
                        else:
                            unresumable = cut or foreign or (self.channel_store is not None
                                                             and not turn.message["content"])
                            if not unresumable and self.dispatch_proxy and (
                                turn.message["stop_reason"] != "end_turn"
                                or not visible_output(turn.message["content"])
                            ):
                                # The CLI may autonomously recover from max_tokens, or from
                                # an answer that shows nothing but thinking, with a request
                                # of its own. The consumed network grant blocks it, and its
                                # late error would fail the next turn; do not reuse this process.
                                self.suspended = True
                                self.close(graceful=True)
                            if unresumable or (self.channel_store is not None
                                             and not self.resume_point(turn.message["id"])):
                                # The CLI writes an answer into its transcript block by block.
                                # An answer with no block (max_tokens=1, or a turn that ended
                                # with nothing) leaves no line to resume at, and the transcript
                                # of an answer cut at a stop sequence holds text the caller never
                                # received. Either is still a complete, paid answer: deliver it,
                                # keep its request consumed, and retire this channel so that the
                                # next turn continues from the caller's history. Failing here
                                # made a pool run the same request on every other account
                                # (2026-12-13, four seats).
                                self.suspended = True
                                self.failed = True
                                self.stop_sequence = cut or None
                                self.close()
                                if self.channel_store is not None:
                                    self.channel_store.complete_without_resume(
                                        self, request_signature, copy.deepcopy(turn.message.get("usage", {})))
                                branch_outcome = 'ok'
                                yield from converted_events
                                return
                        self.checkpoint(
                            "awaiting_tools" if self.pending_ids else "idle",
                            request_signature, turn.message["id"],
                        )
                        if self.channel_store is not None:
                            self.channel_store.complete(self, request_signature,
                                                        copy.deepcopy(turn.message.get("usage", {})))
                        branch_outcome = 'ok'
                    yield from converted_events
                    if event.get("type") == "message_stop":
                        return
            except Exception:
                if structured and terminal_usage is not None:
                    # An observed provider delta survives CLI validation errors,
                    # truncated streams and timeouts. This is not a success or a
                    # fabricated final receipt; the request still fails below.
                    yield {"type": "message_delta", "delta": {}, "usage": terminal_usage}
                raise
        except ContractError as exc:
            if isinstance(exc, NativeRateLimit):
                # The account's window, not the way this channel started.
                branch_outcome = 'unrelated'
            if self.preserve_initialization_boundary(exc, initialization_boundary):
                raise RequestRejected(str(exc)) from None
            if not mutation_started:
                raise RequestRejected(str(exc)) from None
            if str(exc) in ABORTED_TERMINAL_REASONS:
                self.abort_terminal_reason = str(exc)
            self.failed = True
            self.close()
            raise
        except (queue.Empty, BrokenPipeError):
            self.failed = True
            self.close()
            raise ContractError("native_timed_out_no_replay")
        except GeneratorExit:
            if branch_outcome != 'ok':
                # The caller went away mid-turn; that says nothing about the branch.
                branch_outcome = 'unrelated'
            self.failed = True
            self.close()
            raise
        except Exception as exc:
            self.failed = True
            self.close()
            raise ContractError("native_session_" + type(exc).__name__) from None
        finally:
            self.streaming_tools = frozenset()
            try:
                if (branch is not None or kept is not None) and branch_outcome != 'unrelated':
                    self.channel_store.branch_settled(self, branch_outcome == 'ok')
            finally:
                self.lock.release()

    def structured_events(self, turn, events, buffer_bytes):
        """Expose only a native-validated structured result, not its private tool."""
        if buffer_bytes > STRUCTURED_RESPONSE_LIMIT:
            raise ContractError("native_structured_output_too_large")
        blocks = turn.message.get("content", [])
        external = [b for i, b in enumerate(blocks)
                    if b.get("type") == "tool_use" and i not in turn.structured_indices]
        if not turn.structured_indices and external:
            return events
        if (len(turn.structured_indices) != 1 or external
                or turn.message.get("stop_reason") != "tool_use"):
            raise ContractError("native_structured_output_incomplete_no_replay")
        with self.control_ready:
            ready = self.control_ready.wait_for(
                lambda: self.result_message_id == turn.message["id"]
                or (self.process and self.process.poll() is not None),
                timeout=min(self.timeout, 15),
            )
        result = self.result
        value = blocks[next(iter(turn.structured_indices))].get("input")
        if (not ready or self.result_message_id != turn.message["id"]
                or not isinstance(result, dict) or result.get("is_error")
                or "structured_output" not in result
                or signature(result["structured_output"]) != signature(value)):
            raise ContractError("native_structured_output_invalid_no_replay")
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        turn.message["content"] = [{"type": "text", "text": text}]
        turn.message["stop_reason"] = "end_turn"
        self.structured_checkpoint = True
        delta = next(e for e in reversed(events) if e.get("type") == "message_delta")
        return [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {**delta, "delta": {**delta.get("delta", {}), "stop_reason": "end_turn"},
             "usage": copy.deepcopy(turn.message.get("usage", {}))},
            {"type": "message_stop"},
        ]

    def guard_denied_retry(self, error):
        """Our one-dispatch guard, not the provider, answered the CLI's retry.

        Claude Code retries some upstream 4xx (e.g. a foreign thinking signature)
        after the single permitted POST. The guard's 429 is then reported as a
        rate limit without any provider window; it must not cool the model down.
        """
        stats = self.dispatch_close_observation
        return ('reset_at' not in error.details and 'api_error' not in error.details
                and 'rate_limit_type' not in error.details and isinstance(stats, dict)
                and type(stats.get('denied')) is int and stats['denied'] >= 1)

    def unauthorized_upstream(self):
        """The retry our guard denied followed the provider's 401 for the account's login.

        Read from what this closed channel left on disk, the same proof that
        later lets the caller's identical request be dispatched again.
        """
        try:
            state = json.loads((self.directory / "continuation.json").read_bytes())
            claims = {path.stem: json.loads(path.read_bytes())
                      for path in (self.directory / "caller-grants").glob("*.json")}
            request = unauthorized_refusal(self.directory, state, claims)
            return request is not None and request == self.caller_request_sha
        except (OSError, ValueError, AttributeError):
            return False

    def expire_tool_wait(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.pending_ids:
                # The paid turn already ended at a verified tool-use boundary.
                # Stop the idle CLI before its autonomous tool timeout, keeping
                # the checkpoint so only a new caller result can resume it.
                self.suspended = True
                self.close()
        finally:
            self.lock.release()

    def close(self, graceful=False):
        with self.close_lock:
            self._close(graceful)

    def _close(self, graceful=False):
        self.dispatch_close_observation = None
        if self.tool_timer:
            self.tool_timer.cancel()
            self.tool_timer = None
        if self.process and self.process.stdin and not self.process.stdin.closed:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
        if graceful and self.process and self.process.poll() is None:
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait(timeout=5)
        if self.reader and self.reader is not threading.current_thread():
            self.reader.join(timeout=1)
        if self.dispatch_process:
            if self.dispatch_address:
                try:
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler({})
                    )
                    with opener.open(
                        self.dispatch_address + "/healthz", timeout=2
                    ) as response:
                        raw = response.read(4096)
                        (self.directory / "dispatch/final.safe.json").write_bytes(raw)
                        self.dispatch_close_observation = json.loads(raw)
                except (OSError, ValueError):
                    pass
            if self.dispatch_process.poll() is None:
                self.dispatch_process.terminate()
                try:
                    self.dispatch_process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.dispatch_process.kill()
                    self.dispatch_process.wait(timeout=3)
            if self.dispatch_process.stdout:
                self.dispatch_process.stdout.close()
        if self.failed:
            self._write_aborted_terminal()
            self.checkpoint("failed")
            self._write_local_closure()

    def _write_local_closure(self):
        """Witness that this failed channel's CLI, proxy and reader have all stopped.

        Nothing of this channel can still reach the provider or the caller. Its
        claimed requests stay consumed. The witness only lets a different caller
        turn continue in a new channel now, instead of after the quiet period
        kept for a turn that may still be running.
        """
        if ((self.process is not None and self.process.poll() is None)
                or (self.dispatch_process is not None and self.dispatch_process.poll() is None)
                or (self.reader is not None and self.reader is not threading.current_thread()
                    and self.reader.is_alive())):
            return
        target = self.directory / "local-closure.json"
        temp = target.with_suffix(".tmp")
        try:
            with os.fdopen(
                os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w"
            ) as out:
                json.dump({"native_id": self.native_id, "grant_id": self.last_grant_id},
                          out, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, target)
            descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            temp.unlink(missing_ok=True)

    def _write_aborted_terminal(self):
        if (self.abort_terminal_reason not in ABORTED_TERMINAL_REASONS
                or not self.last_grant_id
                or (self.process is not None and self.process.poll() is None)
                or (self.dispatch_process is not None and self.dispatch_process.poll() is None)
                or (self.reader is not None and self.reader is not threading.current_thread()
                    and self.reader.is_alive())):
            return
        dispatch_dir = self.directory / "dispatch"
        consumed = dispatch_dir / (self.last_grant_id + ".consumed.json")
        target = dispatch_dir / (self.last_grant_id + ".aborted-terminal.json")
        if not consumed.is_file() or consumed.is_symlink() or target.exists():
            return
        temp = target.with_suffix(".tmp")
        try:
            with os.fdopen(
                os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w"
            ) as out:
                json.dump(
                    {
                        "id": self.last_grant_id,
                        "session_id": self.native_id,
                        "reason": self.abort_terminal_reason,
                    },
                    out,
                    sort_keys=True,
                )
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, target)
            descriptor = os.open(dispatch_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            temp.unlink(missing_ok=True)


def mcp(directory):
    root = Path(directory)
    tools = json.loads((root / "tools.json").read_text())
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("id") is None:
            continue
        method = request["method"]
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "vm2api-native-caller-tools-experiment",
                    "version": "0.0.1",
                },
            }
        elif method == "tools/list":
            result = {"tools": tools}
            ready = root / 'interactive-mcp-ready.json'
            if (root / 'interactive-mcp-required').exists():
                ready.write_text(json.dumps({'names': sorted(t['name'] for t in tools)}))
        elif method == "tools/call":
            params = request["params"]
            tool_id = params.get("_meta", {}).get("claudecode/toolUseId", "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", tool_id):
                raise ContractError("missing_native_tool_use_id")
            if params["name"] not in {t["name"] for t in tools}:
                raise ContractError("unknown_tool")
            with (root / (tool_id + ".pending.json")).open("x") as f:
                json.dump(params, f)
            path = root / (tool_id + ".result.json")
            # The owner kills the entire CLI before its native tool timeout.
            # Returning a synthetic tool error here would cause an unrequested
            # autonomous continuation, without a corresponding caller request.
            while not path.exists():
                time.sleep(0.02)
            result = json.loads(path.read_text())
        else:
            result = {}
        print(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}),
            flush=True,
        )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--context-hook":
        event = json.load(sys.stdin)["hook_event_name"]
        if event not in ["PostToolBatch", "UserPromptSubmit"]:
            raise ContractError("unknown_context_hook")
        path = Path(sys.argv[2]) / "context.pending.json"
        contexts = json.loads(path.read_text()) if path.exists() else []
        if path.exists():
            path.unlink()
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event,
                        "additionalContext": "\n".join(contexts),
                    }
                }
            )
        )
    elif len(sys.argv) == 3 and sys.argv[1] == "--mcp":
        mcp(sys.argv[2])
    else:
        raise SystemExit(
            "Research library only; no production listener or live credentials."
        )
