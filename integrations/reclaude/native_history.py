"""Import caller-supplied context into a new native transcript, without inference."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid


class HistoryError(ValueError):
    pass


_MAX_DOWNGRADED_BLOCK_CHARS = 4000
_THINKING = frozenset({'thinking', 'redacted_thinking'})
# What the native CLI itself writes for an assistant turn with nothing to show.
NO_CONTENT = '(no content)'


def results_first(blocks):
    """A user turn with its tool results ahead of everything else, each group in order.

    The provider requires that order. Some clients put a note or a reminder in
    front of the results; moving it behind them loses nothing.
    """
    results = [b for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_result']
    if not results or blocks[:len(results)] == results:
        return blocks
    return results + [b for b in blocks if not (isinstance(b, dict) and b.get('type') == 'tool_result')]


def _downgrade_history_block(block):
    """Render a past block the native transcript cannot carry as plain, bounded text.

    Server-run tools and their results, MCP calls, search results and compaction
    summaries belong to the account that produced them. Their content still is
    context for the next turn, so it is kept as text rather than refused.
    """
    kind = block.get('type', 'unknown') if isinstance(block, dict) else 'unknown'
    parts = []
    name = block.get('name') if isinstance(block, dict) else None
    header = f"[{kind}: {name}]" if isinstance(name, str) and name else f"[{kind}]"
    parts.append(header)
    if isinstance(block, dict):
        for field in ('text', 'title', 'url', 'summary'):
            val = block.get(field)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        content = block.get('content')
        if isinstance(content, str) and content.strip():
            parts.append(content.strip())
        elif isinstance(content, list):
            snippets = []
            for item in content:
                if isinstance(item, dict):
                    txt = item.get('text') or item.get('title') or item.get('url') or item.get('content')
                    if isinstance(txt, str) and txt.strip():
                        snippets.append(txt.strip())
                elif isinstance(item, str) and item.strip():
                    snippets.append(item.strip())
            if snippets:
                parts.append('\n'.join(snippets))
        inp = block.get('input')
        if isinstance(inp, dict) and inp:
            try:
                parts.append(json.dumps(inp, ensure_ascii=False, separators=(',', ':')))
            except (TypeError, ValueError):
                pass
    rendered = '\n'.join(parts)
    if len(rendered) > _MAX_DOWNGRADED_BLOCK_CHARS:
        rendered = rendered[:_MAX_DOWNGRADED_BLOCK_CHARS] + '…'
    return {'type': 'text', 'text': rendered}


def active_efforts(messages, initial_effort):
    """Effort controls activate at new user input, not a tool-result-only turn."""
    active = pending = initial_effort
    new_input = False
    for message in messages:
        role = message['role']
        if role == 'user':
            content = message['content']
            new_input = bool(content) if isinstance(content, str) else any(
                b['type'] != 'tool_result' and (b['type'] != 'text' or b['text'])
                for b in content)
            if new_input:
                active = pending
        elif role == 'system':
            pending = message.get('output_config', {}).get('effort', pending)
            if new_input:
                active = pending
        else:
            new_input = False
        yield active


def validate_system_messages(messages):
    """Content-bearing system turns follow user input, before the next assistant."""
    previous, index = None, 0
    while index < len(messages):
        message = messages[index]
        if message['role'] != 'system':
            previous = message['role']
            index += 1
            continue
        has_text = False
        while index < len(messages) and messages[index]['role'] == 'system':
            message = messages[index]
            if set(message) - {'role', 'content', 'output_config'}:
                raise HistoryError('unsupported_system_message_control')
            if any(b['type'] != 'text' for b in message['content']):
                raise HistoryError('unsupported_system_message_content')
            output = message.get('output_config', {})
            if (not isinstance(output, dict) or set(output) - {'effort'}
                    or output and (not isinstance(output.get('effort'), str)
                    or output['effort'] not in {'low', 'medium', 'high', 'xhigh', 'max'})):
                raise HistoryError('unsupported_system_message_control')
            has_text |= any(b['text'] for b in message['content'])
            index += 1
        # Leading system messages retain the existing top-level compatibility.
        following = messages[index]['role'] if index < len(messages) else None
        if has_text and previous is not None and (previous != 'user' or following not in {None, 'assistant'}):
            raise HistoryError('invalid_system_message_position')


def trailing_system_text(messages):
    """Only the new tail's system content; history is carried by the transcript."""
    tail = []
    for message in reversed(messages):
        if message['role'] != 'system':
            break
        text = '\n'.join(b['text'] for b in message['content'])
        if text:
            tail.append(text)
    return list(reversed(tail))


def shows_nothing(blocks):
    """An assistant turn with nothing for its reader.

    Only thinking, blank text, or the placeholder a Claude Code caller puts in
    an answer that came back empty: the native CLI drops a message that holds
    nothing else when it loads a transcript (34059, 2026-12-14: the turn after
    an empty answer could not start, "No message found with message.uuid").
    """
    return not any(b.get('type') not in _THINKING
                   and (b.get('type') != 'text' or str(b.get('text', '')).strip() not in ('', NO_CONTENT))
                   for b in blocks)


def without_empty_answers(conversation):
    """Leave out answers that show nothing; the user turns around one become a single turn.

    The native CLI drops such a message when it loads a transcript, also when a
    placeholder text is added to it. It can therefore be neither the point a
    conversation resumes at ("No message found with message.uuid", 34059,
    2026-12-13) nor what separates two user turns. An empty answer has no tool
    call, so the tool graph is unchanged: the results before it and the caller's
    next words reach the provider as one turn, which is what the caller meant.
    """
    result = []
    for message in conversation:
        if message['role'] == 'assistant' and shows_nothing(message['content']):
            continue
        previous = next((i for i in range(len(result) - 1, -1, -1) if result[i]['role'] != 'system'), None)
        if message['role'] == 'user' and previous is not None and result[previous]['role'] == 'user':
            result[previous] = {**result[previous],
                                'content': result[previous]['content'] + message['content']}
            continue
        result.append(message)
    return result


def import_plan(messages):
    """Require a complete tool graph and one new user tail; never fetch history."""
    validate_system_messages(messages)
    first_user = next((i for i, m in enumerate(messages) if m['role'] != 'system'), len(messages))
    conversation = without_empty_answers(list(messages[first_user:]))
    turns = [m for m in conversation if m['role'] != 'system']
    if (not conversation or conversation[0]['role'] != 'user'
            or not turns or turns[-1]['role'] != 'user'):
        raise HistoryError('invalid_imported_history_roles')
    last_assistant_pos = None
    for idx, msg in enumerate(conversation):
        if msg['role'] == 'assistant':
            last_assistant_pos = idx
    if last_assistant_pos is None:
        # Every answer so far showed nothing: this is still the conversation's first turn.
        blocks = [block for message in turns for block in message['content']]
        if any(block['type'] not in {'text', 'image', 'document'} for block in blocks):
            raise HistoryError('imported_history_requires_assistant')
        return [], blocks

    pending, seen = set(), set()
    normalized = []
    for index, message in enumerate(conversation):
        role, blocks = message['role'], message['content']
        if role == 'system':
            normalized.append(message)
            continue
        if role not in {'user', 'assistant'}:
            raise HistoryError('unsupported_imported_history_role')

        in_history = index <= last_assistant_pos
        if role == 'user':
            blocks = results_first(blocks)

        ids, text_started = [], False
        out_blocks = []
        for block in blocks:
            kind = block['type']
            if role == 'assistant' and kind == 'tool_use':
                tool_id = block.get('id')
                if (not isinstance(tool_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', tool_id)
                        or tool_id in seen or not isinstance(block.get('input'), dict)
                        or not isinstance(block.get('name'), str)
                        or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', block['name'])):
                    raise HistoryError('invalid_imported_tool_use')
                seen.add(tool_id)
                ids.append(tool_id)
                out_blocks.append(block)
            elif role == 'user' and kind == 'tool_result':
                if text_started:
                    raise HistoryError('tool_results_must_precede_text')
                ids.append(block['tool_use_id'])
                out_blocks.append(block)
            elif kind == 'text' or role == 'assistant' and kind in {'thinking', 'redacted_thinking'}:
                text_started = True
                out_blocks.append(block)
            elif role == 'user' and kind in {'image', 'document'}:
                text_started = True
                out_blocks.append(block)
            elif in_history:
                # Only completed history is rewritten; the new turn stays exact.
                text_started = True
                out_blocks.append(_downgrade_history_block(block))
            else:
                raise HistoryError('unsupported_imported_history_content')
        if role == 'user':
            if len(set(ids)) != len(ids) or set(ids) != pending:
                raise HistoryError('imported_tool_result_set_mismatch')
            pending = set()
        else:
            if pending:
                raise HistoryError('imported_tool_result_missing')
            pending = set(ids)
        normalized.append({**message, 'content': out_blocks})

    tail = [block for message in normalized[last_assistant_pos + 1:]
            if message['role'] == 'user' for block in message['content']]
    return normalized[:last_assistant_pos + 1], tail


def without_foreign_thinking(messages, own, digest):
    """Drop thinking blocks this relay did not itself produce.

    A thinking signature is verified by the provider for the organization that
    produced it. History completed on another account can carry signatures the
    native CLI then fails to replay ("Invalid `signature` in `thinking` block");
    its built-in strip-and-retry would need a second paid dispatch. That holds
    for the last assistant message too, when a caller changes account in the
    middle of a tool loop: the provider accepts a tool_use turn without its
    thinking (checked on a live seat, 2026-12-13), not a signature it cannot
    verify. The tool_use and tool_result graph is never touched.

    An assistant message left with nothing but thinking, or with nothing at
    all, gets the CLI's own placeholder text: the provider refuses a message
    that ends in thinking.
    """
    result = []
    for message in messages:
        if message['role'] == 'assistant':
            content = message['content']
            if digest(message) not in own:
                content = [b for b in content if b.get('type') not in _THINKING]
            if all(b.get('type') in _THINKING for b in content):
                content = content + [{'type': 'text', 'text': NO_CONTENT}]
            if content != message['content']:
                message = {**message, 'content': content}
        result.append(message)
    return result


def write_transcript(profile, directory, native_id, messages, initial_effort=None):
    """Use CLI 2.1.304's native JSONL resume format, with our own UUIDs and cwd."""
    directory = Path(directory).resolve()
    project_key = re.sub(r'[^a-zA-Z0-9]', '-', str(directory))
    if len(project_key) > 200:
        raise HistoryError('native_history_project_path_too_long')
    uuid.UUID(native_id)
    target = Path(profile).resolve() / 'projects' / project_key
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = target / (native_id + '.jsonl')
    parent = None
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as out:
        for message, effort in zip(messages, active_efforts(messages, initial_effort)):
            if message['role'] == 'system':
                text = '\n'.join(b['text'] for b in message['content'])
                if not text:
                    continue
            entry = {'parentUuid': parent, 'isSidechain': False, 'userType': 'external',
                     'cwd': str(directory), 'sessionId': native_id, 'type': message['role'],
                     'message': message, 'uuid': str(uuid.uuid4()),
                     'timestamp': datetime.now(timezone.utc).isoformat()}
            if message['role'] == 'system':
                entry.pop('message')
                entry.update({
                    'type': 'attachment',
                    'attachment': {'type': 'hook_additional_context', 'content': [text],
                                   'hookName': 'UserPromptSubmit', 'hookEvent': 'UserPromptSubmit'},
                    'rendered': [{'content': text}], 'renderedRole': 'system',
                })
            elif message['role'] == 'assistant' and effort is not None:
                entry['perTurnEffort'] = effort
            parent = entry['uuid']
            out.write(json.dumps(entry) + '\n')
        out.flush()
        os.fsync(out.fileno())
    return parent
