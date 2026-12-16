"""Real unmodified CLI: does a call returned in the caller's words keep the request's cached prefix?

Synthetic loopback responses, no outbound network. NATIVE_CLI selects the binary;
Linux additionally requires NATIVE_NETWORK_ISOLATED=1 and --network=none.

A conversation of two turns ends at a tool call. The caller returns the call with
an input of its own, as Claude Code does for some Bash commands and Edits. What the
provider has cached is the request that asked for the call: tools, system and every
message of it. The next request must begin with exactly that.
"""
import copy, hashlib, http.server, json, os, platform, sys, tempfile, threading, time
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, os.environ.get('NATIVE_BRIDGE_DIR', str(Path(__file__).resolve().parents[1])))
from native_bridge_session import Session
os.umask(0o077)
root = Path(tempfile.mkdtemp(prefix='reclaude-own-continuation-'))
calls, reply = [], ['text']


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
        thinking = ({'type': 'thinking', 'thinking': '', 'signature': ''},
                    [{'type': 'thinking_delta', 'thinking': 'SYNTHETIC_THOUGHT_' + n},
                     {'type': 'signature_delta', 'signature': 'c3ludGhldGlj' + n * 4}])
        blocks = [thinking, ({'type': 'tool_use', 'id': 'toolu_' + n, 'name': 'mcp__caller__Read', 'input': {}},
                             [{'type': 'input_json_delta', 'partial_json': '{"path": "/owned/a"}'}])
                  ] if reply[0] == 'tools' else [
            thinking, ({'type': 'text', 'text': ''}, [{'type': 'text_delta', 'text': 'SYNTHETIC_REPLY_' + n}])]
        events = [{'type': 'message_start', 'message': {
            'id': 'msg_' + n, 'type': 'message', 'role': 'assistant', 'model': body['model'], 'content': [],
            'stop_reason': None, 'usage': {'input_tokens': 1, 'output_tokens': 0}}}]
        for index, (block, deltas) in enumerate(blocks):
            events.append({'type': 'content_block_start', 'index': index, 'content_block': block})
            events += [{'type': 'content_block_delta', 'index': index, 'delta': d} for d in deltas]
            events.append({'type': 'content_block_stop', 'index': index})
        events += [{'type': 'message_delta', 'usage': {'output_tokens': 2},
                    'delta': {'stop_reason': 'tool_use' if reply[0] == 'tools' else 'end_turn'}},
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
    """The content the provider's cache is keyed by: everything but the marks that place it.

    The CLI sends a message's only text as a string, and as a block when it marks it.
    """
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


def conversation(name, kept, restarted):
    """What became of the prefix, with the channel's own lines (`kept`) or the caller's history alone."""
    store = Mock()
    store.own_start.return_value = kept
    base = {'model': 'claude-opus-5-5', 'max_tokens': 2048, 'system': 'SYNTHETIC_SYSTEM',
            'thinking': {'type': 'adaptive'},
            'messages': [{'role': 'user', 'content': 'FIRST'}],
            'tools': [{'name': 'Read', 'input_schema': {
                'type': 'object', 'properties': {'path': {'type': 'string'}, 'limit': {'type': 'integer'}}}}]}

    def start(body, restore=False):
        session = Session(root / name, command, env, body, timeout=60, restore=restore,
                          history_profile=root / 'profile')
        session.channel_store = store
        return session

    def run(session, body):
        n = len(calls)
        assert list(session.request(body))[-1]['type'] == 'message_stop'
        assert len(calls) == n + 1, (n, len(calls))
        return calls[-1]

    session = start(base)
    try:
        reply[0] = 'text'
        run(session, base)
        second = {**base, 'messages': copy.deepcopy(session.history) + [{'role': 'user', 'content': 'SECOND'}]}
        reply[0] = 'tools'
        asked = run(session, second)
        results = []
        # Twice: the second time the channel's transcript is itself a copy with the caller's answer after it.
        for turn in ('once', 'again'):
            time.sleep(0.5)
            history = copy.deepcopy(session.history)
            issued = next(b for b in history[-1]['content'] if b['type'] == 'tool_use')
            issued['input'] = {**issued['input'], 'limit': 5}
            body = {**base, 'messages': history + [{'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': issued['id'], 'content': 'RESULT_' + turn}]}]}
            if restarted:
                session.expire_tool_wait()
                session = start(body, restore=True)
            reply[0] = 'tools'
            answered = run(session, body)
            sent = [b for m in answered['messages'] for b in (m['content'] if isinstance(m['content'], list) else [])]
            assert [b['input'] for b in sent if b.get('type') == 'tool_use'][-1] == {'path': '/owned/a', 'limit': 5}
            assert 'RESULT_' + turn in json.dumps(sent[-3:])
            results.append({'messages_before': len(asked['messages']), 'shared': shared(asked, answered),
                            'reason': session.cold_reason, 'note': session.branch_note,
                            'own_thinking_sent': sum(b.get('type') == 'thinking' for b in sent)})
            asked = answered
        return results
    finally:
        session.close()


try:
    report = {}
    for restarted in (False, True):
        for kept in (False, True):
            name = ('own-lines' if kept else 'callers-history') + ('-after-restart' if restarted else '')
            report[name] = conversation(name, kept, restarted)
    ok = all(turn['shared'] == turn['messages_before'] and turn['reason'] == 'continued'
             for name, turns in report.items() if name.startswith('own') for turn in turns)
    print(json.dumps({'ok': ok, 'fixture_calls': len(calls), 'real_provider_calls': 0, 'report': report,
                      'cli_sha256': hashlib.sha256(cli.read_bytes()).hexdigest()[:16]}, indent=1))
    raise SystemExit(0 if ok else 1)
finally:
    server.shutdown()
    server.server_close()
