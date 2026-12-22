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


def without_foreign_thinking(messages, own, digest=None):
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
    for index, message in enumerate(messages):
        if message['role'] == 'assistant':
            content = message['content']
            if (index if digest is None else digest(message)) not in own:
                content = [b for b in content if b.get('type') not in _THINKING]
            if all(b.get('type') in _THINKING for b in content):
                content = content + [{'type': 'text', 'text': NO_CONTENT}]
            if content != message['content']:
                message = {**message, 'content': content}
        result.append(message)
    return result


# A transcript larger than this is imported from the caller's history instead.
NATIVE_PREFIX_BYTES = 64 * 1024 * 1024


def transcript_path(profile, directory, native_id):
    """Where the CLI keeps the transcript of a session started in `directory`."""
    directory = Path(directory).resolve()
    project_key = re.sub(r'[^a-zA-Z0-9]', '-', str(directory))
    if len(project_key) > 200:
        raise HistoryError('native_history_project_path_too_long')
    uuid.UUID(native_id)
    return Path(profile).resolve() / 'projects' / project_key / (native_id + '.jsonl')


def _readdressed(line, entry, field, old, new):
    """`line` with one top-level string field changed, and nothing else.

    The CLI's lines are copied as written: its request records carry digests of
    their own content. The field is replaced in the text, and the result must
    parse to exactly the entry with that field changed, so a value of the same
    spelling deeper inside a line is never touched.
    """
    expected = {**entry, field: new}
    for old_spelling, new_spelling in {(json.dumps(old, ensure_ascii=ascii), json.dumps(new, ensure_ascii=ascii))
                                       for ascii in (False, True)}:
        for separator in (':', ': '):
            token = json.dumps(field) + separator + old_spelling
            start = line.find(token)
            while start != -1:
                candidate = (line[:start] + json.dumps(field) + separator + new_spelling
                             + line[start + len(token):])
                try:
                    if json.loads(candidate) == expected:
                        return candidate
                except ValueError:
                    pass
                start = line.find(token, start + 1)
    raise HistoryError('native_prefix_line_unsupported')


def answer_message(source, tool_ids):
    """The id of the one answer in a native transcript that issued all of `tool_ids`.

    An answer that is still being written has no checkpoint to name it. The
    CLI writes each block of it as soon as the block is complete, so the calls
    a caller already holds are in the transcript, each under its answer's id.
    """
    source = Path(source)
    if source.is_symlink() or not source.is_file() or source.stat().st_size > NATIVE_PREFIX_BYTES:
        raise HistoryError('native_prefix_unavailable')
    wanted, found = set(tool_ids), {}
    with source.open(encoding='utf-8', newline='\n') as stream:
        for raw in stream:
            if not raw.endswith('\n') or '"tool_use"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            message = entry.get('message') if isinstance(entry, dict) else None
            if entry.get('type') != 'assistant' or not isinstance(message, dict):
                continue
            for block in message.get('content') if isinstance(message.get('content'), list) else ():
                if isinstance(block, dict) and block.get('type') == 'tool_use' and block.get('id') in wanted:
                    found[block['id']] = message.get('id')
    answers = set(found.values())
    if set(found) != wanted or len(answers) != 1 or not isinstance(next(iter(answers)), str):
        raise HistoryError('native_prefix_answer_missing')
    return answers.pop()


def native_prefix(source, session_id, cwd, message_id, new_session_id, new_cwd, running=False):
    """The lines a native transcript holds before one answer, addressed to a new session.

    A channel that starts where another channel of the same conversation has
    been cannot get that context from the caller's history alone: the CLI puts
    its own environment, model and date notes after the first user turn, keeps
    the thinking it received, and records each request so that it can send the
    same prefix again. A transcript rebuilt from the caller's history differs
    from the first turn on, and the provider's prompt cache is missed for the
    whole conversation (37,141 tokens written, none read, 34060, 2026-12-14).

    Returns the lines and the UUID the answer `message_id` followed. Only the
    session id and working directory at the top of each line are changed.

    The CLI writes an answer's lines when the answer has ended, all at once
    (measured on 34059, 2026-12-14: 0.25 s after the last stream event). While a
    turn is `running`, its transcript therefore ends exactly where its answer
    will begin: at the turn's input and the record of the request sent for it.
    Then the whole file is the prefix, and `message_id` may be None.
    """
    source = Path(source)
    if source.is_symlink() or not source.is_file() or source.stat().st_size > NATIVE_PREFIX_BYTES:
        raise HistoryError('native_prefix_unavailable')
    uuid.UUID(session_id)
    uuid.UUID(new_session_id)
    lines, seen = [], set()
    # The last line of the conversation itself, and whether a request was recorded after it.
    leaf, requested = None, False
    with source.open(encoding='utf-8', newline='\n') as stream:
        for raw in stream:
            if not raw.endswith('\n'):
                break
            line = raw[:-1]
            try:
                entry = json.loads(line)
            except ValueError:
                raise HistoryError('native_prefix_line_unsupported') from None
            if not isinstance(entry, dict):
                raise HistoryError('native_prefix_line_unsupported')
            message = entry.get('message')
            # A caller-selected breakpoint would outlive its original TTL and slot
            # budget in a fork. Fall back to the ordinary clean history import.
            if entry.get('type') == 'user' and isinstance(message, dict):
                content = message.get('content')
                if isinstance(content, list) and any(
                        isinstance(b, dict) and b.get('type') == 'text'
                        and b.get('cache_control') == {'type': 'ephemeral', 'ttl': '1h'}
                        for b in content[:-1]):
                    raise HistoryError('native_prefix_cache_control')
            if (message_id is not None and entry.get('type') == 'assistant' and isinstance(message, dict)
                    and message.get('id') == message_id):
                parent = entry.get('parentUuid')
                if not isinstance(parent, str) or parent not in seen:
                    raise HistoryError('native_prefix_answer_detached')
                return lines, parent
            if 'sessionId' in entry:
                if entry['sessionId'] != session_id:
                    raise HistoryError('native_prefix_line_unsupported')
                line = _readdressed(line, entry, 'sessionId', session_id, new_session_id)
                entry = {**entry, 'sessionId': new_session_id}
            if entry.get('cwd') == cwd:
                line = _readdressed(line, entry, 'cwd', cwd, new_cwd)
            if isinstance(entry.get('uuid'), str):
                seen.add(entry['uuid'])
                leaf, requested = entry, False
            elif entry.get('type') == 'api-request':
                requested = True
            lines.append(line)
    if running and leaf is not None and leaf.get('type') in ('user', 'attachment') and requested:
        return lines, leaf['uuid']
    raise HistoryError('native_prefix_answer_missing')


# How much of a transcript's end is read for what a stopped CLI wrote after its last answer.
UNSENT_TAIL_BYTES = 4 * 1024 * 1024


def drop_unsent_results(path, assistant_uuid, tool_ids):
    """Remove from a native transcript the results recorded for calls no caller has answered yet.

    A CLI that is stopped while its tool calls are out records them as failed on
    its way out: a result of its own, "Connection closed". The process that
    takes the conversation over is given the caller's results and sends those.
    The process after that one reads the transcript, finds two results for the
    call, and sends the first. The provider is shown a failed call where it had
    been shown the caller's result, drops every thinking block issued since as
    no longer following what it followed, and the conversation is written to
    its cache again from that message on: seven of eight restarts of one
    conversation, 314k tokens for one of them (2026-12-16).

    `assistant_uuid` is the line the calls end at. Nothing written before it is
    looked at, and of what follows only results for `tool_ids` alone and the
    lines hanging from them go: when this is called no caller's result for
    those calls has been given to a CLI. Returns how many lines went.

    Such a record is the last thing a stopped CLI writes, so the file is
    usually only cut there. When other lines follow, it is replaced in one
    step. Only the end of the file is read: transcripts run to tens of
    megabytes and this is done before every such restart.
    """
    wanted = set(tool_ids)
    if not wanted:
        return 0
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise HistoryError('native_transcript_unavailable')
    original = path.stat()
    start = max(0, original.st_size - UNSENT_TAIL_BYTES)
    with path.open('rb') as stream:
        stream.seek(start)
        data = stream.read(UNSENT_TAIL_BYTES)
    # What was read may begin inside a line; that piece does not parse, and is passed over as such.
    spans, at = [], start
    for raw in data.split(b'\n'):
        spans.append((at, raw))
        at += len(raw) + 1
    tail = []
    for at, raw in reversed(spans):
        try:
            entry = json.loads(raw)
        except ValueError:
            entry = None
        if isinstance(entry, dict) and entry.get('uuid') == assistant_uuid:
            break
        tail.append((at, raw, entry))
    else:
        raise HistoryError('native_transcript_answer_missing')
    session = entry.get('sessionId')
    if entry.get('type') != 'assistant' or not isinstance(session, str) or not session:
        raise HistoryError('native_unsent_result_ambiguous')
    tail.reverse()
    removed, gone = [], set()
    for position, (at, raw, entry) in enumerate(tail):
        if not isinstance(entry, dict):
            continue
        message = entry.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        parent, leaf = entry.get('parentUuid'), entry.get('leafUuid')
        if any(ref is not None and not isinstance(ref, str) for ref in (parent, leaf)):
            raise HistoryError('native_unsent_result_ambiguous')
        # An ID alone is not evidence that the old process wrote the result.
        # Require the CLI shutdown marker and its matching error payload.
        unsent = (entry.get('type') == 'user' and entry.get('isSidechain') is False
                  and entry.get('sessionId') == session and entry.get('toolUseResult') == 'Error: Connection closed'
                  and isinstance(parent, str) and entry.get('sourceToolAssistantUUID') == parent
                  and isinstance(content, list) and bool(content) and all(
                      isinstance(b, dict) and b.get('type') == 'tool_result'
                      and b.get('is_error') is True and b.get('content') == 'Connection closed'
                      and isinstance(b.get('tool_use_id'), str) and b['tool_use_id'] in wanted
                      for b in content))
        if not unsent:
            if parent not in gone and leaf not in gone:
                continue
            if entry.get('type') == 'assistant':
                raise HistoryError('native_unsent_result_answered')
            if (entry.get('type') not in ('attachment', 'last-prompt') or 'message' in entry
                    or entry.get('sessionId') != session):
                raise HistoryError('native_unsent_result_ambiguous')
        removed.append(position)
        if isinstance(entry.get('uuid'), str):
            gone.add(entry['uuid'])
    if not removed:
        return 0

    def unchanged(current):
        if (not os.path.samestat(original, current) or original.st_size != current.st_size
                or original.st_mtime_ns != current.st_mtime_ns):
            raise HistoryError('native_transcript_changed')

    cut = tail[removed[0]][0]
    rest = b'\n'.join(raw for position, (at, raw, entry) in enumerate(tail)
                      if position > removed[0] and position not in removed)
    if not rest:
        with path.open('r+b') as out:
            unchanged(os.fstat(out.fileno()))
            out.truncate(cut)
            os.fsync(out.fileno())
        return len(removed)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with path.open('rb') as source, os.fdopen(
                os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as out:
            os.fchmod(out.fileno(), path.stat().st_mode & 0o777)
            left = cut
            while left:
                block = source.read(min(left, 1024 * 1024))
                if not block:
                    raise HistoryError('native_transcript_unavailable')
                out.write(block)
                left -= len(block)
            out.write(rest)
            out.flush()
            os.fsync(out.fileno())
        unchanged(path.lstat())
        os.replace(temporary, path)
    except (OSError, HistoryError):
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return len(removed)


def write_transcript(profile, directory, native_id, messages, initial_effort=None, prefix=None):
    """Use CLI 2.1.304's native JSONL resume format, with our own UUIDs and cwd.

    `prefix` is (lines, parent UUID, count) from native_prefix(): the first
    `count` messages are already in those lines, as the CLI itself wrote them,
    and only the rest are written from the caller's history.
    """
    directory = Path(directory).resolve()
    path = transcript_path(profile, directory, native_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines, parent, count = prefix or ((), None, 0)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w',
                   encoding='utf-8', newline='\n') as out:
        for line in lines:
            out.write(line + '\n')
        for index, (message, effort) in enumerate(zip(messages, active_efforts(messages, initial_effort))):
            if index < count:
                continue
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
