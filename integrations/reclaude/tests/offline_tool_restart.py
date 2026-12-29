"""Real unmodified CLI: do a caller's tool results stay what the caller sent, restart after restart?

Synthetic loopback responses, no outbound network. NATIVE_CLI selects the binary;
Linux additionally requires NATIVE_NETWORK_ISOLATED=1 and --network=none.

A turn's tool results reach a new CLI process whenever the caller adds text or an
image to them, or the process that issued the calls was retired while the caller ran
them. The process that issued the calls is stopped first. On a seat it takes
about two seconds to leave and records the calls it was waiting for as failed;
here, with nothing to flush, it is gone before it writes that, so the record is
written for it, field for field as a seat's CLI wrote it (2026-12-16). The
conversation returns its results that way several times over. Each request
must begin with exactly the request before it, and carry every result the
caller sent. Each conversation is run twice: without removing those records, to
show what the CLI then sends, and as the relay does it.
"""
import copy, hashlib, http.server, json, os, platform, sys, tempfile, threading, time, uuid
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, os.environ.get('NATIVE_BRIDGE_DIR', str(Path(__file__).resolve().parents[1])))
from native_bridge_session import Session
from native_history import transcript_path
os.umask(0o077)
root = Path(tempfile.mkdtemp(prefix='reclaude-tool-restart-'))
calls, tools_asked = [], [1]
# One white pixel.
PIXEL = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg==')


class Fixture(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def deny(self):
        self.send_response(403)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
    do_CONNECT = do_GET = do_HEAD = deny

    def do_POST(self):
        if self.path.split('?')[0] != '/v1/messages':
            return self.deny()
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        calls.append(body)
        n = str(len(calls))
        blocks = [({'type': 'thinking', 'thinking': '', 'signature': ''},
                   [{'type': 'thinking_delta', 'thinking': 'SYNTHETIC_THOUGHT_' + n},
                    {'type': 'signature_delta', 'signature': 'c3ludGhldGlj' + n * 4}])]
        blocks += [({'type': 'tool_use', 'id': 'toolu_%s_%d' % (n, i), 'name': 'mcp__caller__Read', 'input': {}},
                    [{'type': 'input_json_delta', 'partial_json': '{"path": "/owned/%s/%d"}' % (n, i)}])
                   for i in range(tools_asked[0])]
        events = [{'type': 'message_start', 'message': {
            'id': 'msg_' + n, 'type': 'message', 'role': 'assistant', 'model': body['model'], 'content': [],
            'stop_reason': None, 'usage': {'input_tokens': 1, 'output_tokens': 0}}}]
        for index, (block, deltas) in enumerate(blocks):
            events.append({'type': 'content_block_start', 'index': index, 'content_block': block})
            events += [{'type': 'content_block_delta', 'index': index, 'delta': d} for d in deltas]
            events.append({'type': 'content_block_stop', 'index': index})
        events += [{'type': 'message_delta', 'usage': {'output_tokens': 2}, 'delta': {'stop_reason': 'tool_use'}},
                   {'type': 'message_stop'}]
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        for e in events:
            self.wfile.write(('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n').encode())
            self.wfile.flush()


server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = 'http://127.0.0.1:' + str(server.server_port)
env = {'PATH': os.environ['PATH'], 'HOME': str(root / 'home'), 'CLAUDE_CONFIG_DIR': str(root / 'profile'),
       'ANTHROPIC_BASE_URL': url, 'ANTHROPIC_AUTH_TOKEN': 'offline-fixture-only', 'HTTP_PROXY': url,
       'HTTPS_PROXY': url, 'NO_PROXY': '127.0.0.1,localhost,::1', 'LANG': 'C.UTF-8',
       'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'CLAUDE_CODE_MAX_RETRIES': '0',
       'CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK': '1', 'CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES': '0'}
cli = Path(os.environ['NATIVE_CLI']).resolve(strict=True)
if platform.system() == 'Darwin':
    policy = '(version 1)(allow default)(deny network-outbound)(allow network-outbound (remote ip "localhost:*"))'
    command = ['/usr/bin/sandbox-exec', '-p', policy, str(cli), '--setting-sources', '']
else:
    assert (os.environ.get('NATIVE_NETWORK_ISOLATED') == '1'
            and {p.name for p in Path('/sys/class/net').iterdir()} == {'lo'}), 'Run with --network=none'
    command = [str(cli), '--setting-sources', '']


def uncached(value):
    """The content the provider's cache is keyed by: everything but the marks that place it."""
    if isinstance(value, dict):
        value = {k: uncached(v) for k, v in value.items() if k != 'cache_control'}
        if 'role' in value and isinstance(value.get('content'), str):
            value['content'] = [{'type': 'text', 'text': value['content']}]
        return value
    return [uncached(v) for v in value] if isinstance(value, list) else value


def shared(before, after):
    """How many messages of the earlier request the later one begins with; -1 if tools or system moved."""
    if uncached([before.get('tools'), before.get('system')]) != uncached([after.get('tools'), after.get('system')]):
        return -1
    same = 0
    for a, b in zip(uncached(before['messages']), uncached(after['messages'])):
        if a != b:
            break
        same += 1
    return same


def stopped_as_on_a_seat(session):
    """Have this session's CLI leave what a seat's CLI leaves when it is stopped while its calls are out."""
    close = session._close

    def record_failed_calls(graceful=False):
        waiting = bool(session.process and session.process.poll() is None and session.pending_ids)
        close(graceful)
        if not waiting:
            return
        path = transcript_path(root / 'profile', session.directory, session.native_id)
        issued = {}
        for line in path.read_text().splitlines():
            entry = json.loads(line)
            if entry.get('type') == 'assistant':
                issued.update({b['id']: entry for b in entry['message']['content']
                               if b.get('type') == 'tool_use' and b['id'] in session.pending_ids})
        with path.open('a') as out:
            for tool_id, entry in issued.items():
                out.write(json.dumps({
                    'parentUuid': entry['uuid'], 'isSidechain': False, 'type': 'user',
                    'message': {'role': 'user', 'content': [{
                        'type': 'tool_result', 'content': 'Connection closed', 'is_error': True,
                        'tool_use_id': tool_id}]},
                    'uuid': str(uuid.uuid4()),
                    'timestamp': datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
                    'toolUseResult': 'Error: Connection closed', 'sourceToolAssistantUUID': entry['uuid'],
                    'permissionDecision': {'decision': 'accept', 'source': 'config', 'reasonType': 'rule'},
                    'userType': 'external', 'entrypoint': entry.get('entrypoint', 'sdk-cli'), 'cwd': entry['cwd'],
                    'sessionId': entry['sessionId'], 'version': entry['version'],
                    'gitBranch': entry.get('gitBranch', 'HEAD')}) + '\n')
    session._close = record_failed_calls


def conversation(name, how, parallel, removed):
    """Three rounds of results, each reaching a CLI process other than the one that issued the calls.

    `how` is why: the caller added text ('text') or an image ('image') to its results, or the process
    was retired while the caller ran the tools ('retired'). `removed` is whether
    the relay removes what the stopped process recorded, as it does.
    """
    tools_asked[0] = parallel
    base = {'model': 'claude-opus-5-5', 'max_tokens': 2048, 'system': 'SYNTHETIC_SYSTEM',
            'thinking': {'type': 'adaptive'},
            'messages': [{'role': 'user', 'content': 'FIRST'}],
            'tools': [{'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}]}

    def run(session, body):
        n = len(calls)
        assert list(session.request(body))[-1]['type'] == 'message_stop'
        assert len(calls) == n + 1, (n, len(calls))
        return calls[-1]

    session = Session(root / name, command, env, base, timeout=60, history_profile=root / 'profile')
    if not removed:
        session.forget_unsent_results = lambda: None
    stopped_as_on_a_seat(session)
    try:
        asked = run(session, base)
        results, returned = [], []
        for turn in ('one', 'two', 'three'):
            time.sleep(0.5)
            history = copy.deepcopy(session.history)
            issued = [b for b in history[-1]['content'] if b['type'] == 'tool_use']
            assert len(issued) == parallel, issued
            content = [{'type': 'tool_result', 'tool_use_id': b['id'], 'content': 'RESULT_%s_%d' % (turn, i)}
                       for i, b in enumerate(issued)]
            returned += [c['content'] for c in content]
            if how == 'text':
                content.append({'type': 'text', 'text': 'NOTE_' + turn})
            elif how == 'image':
                content.append({'type': 'image', 'source': {
                    'type': 'base64', 'media_type': 'image/png', 'data': PIXEL}})
            else:
                session.expire_tool_wait()
            answered = run(session, {**base, 'messages': history + [{'role': 'user', 'content': content}]})
            sent = [b for m in answered['messages'] for b in (m['content'] if isinstance(m['content'], list) else [])]
            got = [json.dumps(b.get('content')) for b in sent if b.get('type') == 'tool_result']
            results.append({'messages_before': len(asked['messages']), 'shared': shared(asked, answered),
                            'reason': session.cold_reason, 'removed': session.unsent_results,
                            'results_missing': sum(not any(r in g for g in got) for r in returned),
                            'results_not_the_callers': sum(not any(r in g for r in returned) for g in got),
                            'image_sent_once': sum(PIXEL in json.dumps(b) for b in uncached(
                                answered['messages'][-1]['content'])) == (how == 'image'),
                            'own_thinking_sent': sum(b.get('type') == 'thinking' for b in sent)})
            asked = answered
        # What the processes that were stopped left on record for the calls they were waiting for.
        left = 0
        for path in (root / 'profile' / 'projects').glob('*/' + session.native_id + '.jsonl'):
            for line in path.read_text().splitlines():
                entry = json.loads(line)
                content = (entry.get('message') or {}).get('content') if entry.get('type') == 'user' else None
                left += sum(b.get('type') == 'tool_result'
                            and not any(r in json.dumps(b.get('content')) for r in returned)
                            for b in content if isinstance(b, dict)) if isinstance(content, list) else 0
        results.append({'results_on_record_that_no_caller_sent': left})
        return results
    finally:
        session.close()


try:
    report = {how + ('-parallel' if parallel > 1 else '') + ('' if removed else '-records-left'):
              conversation(how + str(parallel) + str(removed), how, parallel, removed)
              for removed in (False, True) for how in ('text', 'image', 'retired') for parallel in (1, 3)}

    def whole(turns):
        return all(turn['shared'] == turn['messages_before'] and not turn['results_missing']
                   and not turn['results_not_the_callers'] and turn['image_sent_once'] for turn in turns[:-1])
    # With the records left, the fault this guards against must show: otherwise the run proves nothing.
    ok = (all(whole(turns) for name, turns in report.items() if not name.endswith('-records-left'))
          and not any(whole(turns) for name, turns in report.items() if name.endswith('-records-left')))
    print(json.dumps({'ok': ok, 'fixture_calls': len(calls), 'real_provider_calls': 0, 'report': report,
                      'cli_sha256': hashlib.sha256(cli.read_bytes()).hexdigest()[:16]}, indent=1))
    raise SystemExit(0 if ok else 1)
finally:
    server.shutdown()
    server.server_close()
