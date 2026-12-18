"""A gateway may send a request body as what differs from one this relay kept.

The body of a long conversation is megabytes, sent whole with every turn over
a link that carries one to two megabytes a second (2026-12-14: 6 seconds at
the median for a 10 MB body before the relay could start on the turn). The
rebuilt body must be, byte for byte, the body the gateway meant: the relay
checks its SHA-256 and answers 409 for anything else, and the gateway then
sends the body whole.

A body is kept for half an hour, which every answer says. While a conversation
kept only its three newest (until 2026-12-15), one that ran several subagents
at once lost the base of nearly every body: the gateway learns a handle with
the first event of the answer, and three more bodies had arrived by then.
"""
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import test_native_http as fixtures
from adapter import Rejection
from native_body_delta import FIELDS, HEADER, KEPT, MISMATCH, STORED, UNKNOWN, BodyStore
from native_bridge_session import REQUEST_FIELDS, unknown_field_message

SCOPE = "a" * 64
BLOCK = 64 * 1024
REPO = Path(__file__).resolve().parents[3]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def delta(handle, keep, whole, **changes):
    return json.dumps({"base": handle, "keep": keep, "sha256": sha(whole), "length": len(whole),
                       "tail": whole[keep:].decode(), **changes}).encode()


class Store(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1_000_000.0
        self.store = BodyStore(Path(self.temp.name) / "bodies", clock=lambda: self.now)
        self.first = ("history " * 40000 + "|one").encode()
        self.second = ("history " * 40000 + "|two, with more: 汉字 😀").encode()
        self.handle = self.store.store(SCOPE, self.first)

    def tearDown(self):
        self.temp.cleanup()

    def refused(self, status, code, envelope, limit=32 * 2**20):
        with self.assertRaises(Rejection) as caught:
            self.store.rebuild(envelope, limit)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def test_untrusted_attachment_references_are_bounded_before_reading(self):
        raw = b"(" + self.first[:BLOCK] + b")"
        good = ["(", [0, BLOCK], ")"]

        def message(parts, **changes):
            return json.dumps(dict(dict(base=self.handle, length=len(raw), sha256=sha(raw), parts=parts), **changes)).encode()

        for bad in [None, [], good[:-1], [None, [0, BLOCK], ""], good * 65,
                    ["", [0, BLOCK], "", [BLOCK - 1, BLOCK], ""]]:
            self.refused(400, "invalid_body_delta", message(bad))
        for ref in ([True, BLOCK], [0, True], [0, 0], [-1, BLOCK], [2**40, BLOCK], [0, 1], [0], {}, 1):
            self.refused(400, "invalid_body_delta", message(["", ref, ""]))
        self.refused(400, "invalid_body_delta", message(good, tail=""))
        self.refused(413, "request_body_too_large", message(good), BLOCK)
        self.refused(409, MISMATCH, message(good, length=len(raw) + 1))
        self.refused(409, MISMATCH, message(good, sha256="0"*64))
        self.refused(409, MISMATCH, message(["(", [len(self.first), BLOCK], ")"]))
        self.refused(409, UNKNOWN, message(good, base=SCOPE + "/" + "0"*64))
        self.refused(400, "invalid_body_delta", message(good))
        self.assertEqual(self.store.rebuild_scoped(message(good), len(raw)), (raw, SCOPE))

    @unittest.skipUnless(shutil.which("node") and (REPO / "src/lib/pool/api-protocol.mjs").exists(), "needs node")
    def test_gateway_changes_tools_and_updates_one_of_many_images(self):
        js = """
import { encodeNativeBody, rememberNativeBody, nativeBodyText } from './src/lib/pool/api-protocol.mjs'
const key='seat'+String.fromCharCode(0)+'conversation'
const turn = n => nativeBodyText({tools:[{name:n}],messages:Array.from({length:18},(_,i)=>({
  role:'user', content:[{text:'新图🎵'+n+i},{source:{data:(i===5?n:String.fromCharCode(65+i)).repeat(390000)}}]
}))})
const first=turn('X'), second=turn('Y')
const {record}=encodeNativeBody(key,first)
rememberNativeBody(key,record,{'x-native-relay-body-stored':'a'.repeat(64)+'/'+record.sha256,
'x-native-relay-body-kept':'1800','x-native-relay-body-parts':'1'})
const wire=encodeNativeBody(key,second)
console.log(JSON.stringify([first,second,wire.text]))
"""
        first, second, sent = [t.encode() for t in json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", js], cwd=REPO, timeout=30))]
        self.store.store(SCOPE, first)
        self.assertLess(len(sent), len(second) // 10)
        self.assertEqual(self.store.rebuild_scoped(sent, len(second)), (second, SCOPE))

    @unittest.skipUnless(shutil.which("node") and (REPO / "src/lib/pool/api-protocol.mjs").exists(), "needs node")
    def test_shifted_text_history_preserves_the_new_tool_list_and_tool_result(self):
        js = """
import { encodeNativeBody, rememberNativeBody, nativeBodyText } from './src/lib/pool/api-protocol.mjs'
const key = 'endpoint' + String.fromCharCode(0) + 'thread'
const read = {name: 'read', input_schema: {type:'object'}}
const edit = {name: 'edit', input_schema: {type:'object'}, description:'新的工具'}
const turn = (tools, result) => nativeBodyText({tools, messages:[
  {role:'user', content:'多字节🌿'.repeat(90000)},
  {role:'assistant', content:[{type:'tool_use', id:'first', name:'read', input:{}}]},
  {role:'user', content:[{type:'tool_result', tool_use_id:'first', content:result}]}
]})
const old = turn([read], 'before'), next = turn([edit, read], 'after')
const {record} = encodeNativeBody(key, old)
rememberNativeBody(key, record, {'x-native-relay-body-stored':'a'.repeat(64)+'/'+record.sha256,
  'x-native-relay-body-kept':'1800', 'x-native-relay-body-parts':'1'})
console.log(JSON.stringify([old,next,encodeNativeBody(key,next).text]))
"""
        old, new, wire = [s.encode() for s in json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", js], cwd=REPO, timeout=30))]
        self.store.store(SCOPE, old)
        self.assertLess(len(wire), len(new) // 8)
        self.assertEqual(self.store.rebuild_scoped(wire, len(new)), (new, SCOPE))
        altered = json.loads(wire)
        altered["parts"][-1] = altered["parts"][-1].replace("after", "other")
        with self.assertRaises(Rejection) as exc:
            self.store.rebuild_scoped(json.dumps(altered).encode(), len(new))
        self.assertEqual(exc.exception.code, MISMATCH)

    def test_a_body_is_rebuilt_from_the_first_bytes_of_one_kept_and_the_rest(self):
        self.assertEqual(self.handle, SCOPE + "/" + sha(self.first))
        keep = 4 * BLOCK
        self.assertEqual(self.store.rebuild(delta(self.handle, keep, self.second), 2**24), self.second)
        # All of it, when the same body is sent again.
        self.assertEqual(self.store.rebuild(delta(self.handle, len(self.first), self.first), 2**24), self.first)

    def test_a_body_that_is_not_the_one_meant_is_refused_for_the_gateway_to_send_whole(self):
        keep = 4 * BLOCK
        self.refused(409, UNKNOWN, delta(SCOPE + "/" + "0" * 64, keep, self.second))
        self.refused(409, UNKNOWN, delta("b" * 64 + "/" + sha(self.first), keep, self.second))
        self.refused(409, MISMATCH, delta(self.handle, keep, self.second, sha256="0" * 64))
        self.refused(409, MISMATCH, delta(self.handle, keep, self.second, length=len(self.second) + 1))
        # More of the base than the base has.
        longer = self.first + b"x" * 100 + self.second
        self.refused(409, MISMATCH, delta(self.handle, len(self.first) + 50, longer))
        # The first bytes differ from the base's: the hash of the whole says so.
        other = b"HISTORY " + self.second[8:]
        self.refused(409, MISMATCH, delta(self.handle, keep, other))

    def test_what_is_not_a_delta_is_a_bad_request_and_the_size_limit_holds(self):
        good = json.loads(delta(self.handle, BLOCK, self.second))
        for change in ({"base": "../" + "a" * 61 + "/" + "b" * 64}, {"base": 5}, {"keep": 0}, {"keep": -1},
                       {"keep": "1"}, {"keep": len(self.second) + 1}, {"tail": 5}, {"sha256": "xyz"}, {"extra": 1}):
            self.refused(400, "invalid_body_delta", json.dumps({**good, **change}).encode())
        for raw in (b"", b"[]", b"{not json", json.dumps({k: v for k, v in good.items() if k != "tail"}).encode()):
            self.refused(400, "invalid_body_delta", raw)
        self.refused(413, "request_body_too_large", delta(self.handle, BLOCK, self.second), limit=len(self.second) - 1)

    def test_a_conversation_that_runs_many_subagents_keeps_the_base_of_each(self):
        # Eight subagents, each sending its next body after the seven others sent theirs,
        # for five rounds: every body is rebuilt from the one before it of the same subagent.
        last = {}
        for turn in range(5):
            for agent in range(8):
                self.now += 1
                body = (f"agent {agent} " + "history " * 9000 + "".join(f"|turn {n}" for n in range(turn + 1))).encode()
                if agent in last:
                    handle, before = last[agent]
                    keep = len(before) - 8
                    self.assertEqual(self.store.rebuild(delta(handle, keep, body), 2**24), body)
                last[agent] = self.store.store(SCOPE, body), body
        self.assertEqual(len(list((self.store.root / SCOPE).iterdir())), 41)
        # Another conversation's bodies are its own.
        other = self.store.store("b" * 64, self.first)
        self.assertEqual(self.store.rebuild(delta(other, BLOCK, self.second), 2**24), self.second)
        self.refused(409, UNKNOWN, delta("b" * 64 + "/" + self.handle.split("/")[1][::-1], BLOCK, self.second))

    def test_a_body_is_kept_for_half_an_hour_from_when_it_last_arrived(self):
        self.now += 1700
        late = self.store.store(SCOPE, self.second)
        self.assertEqual(self.store.rebuild(delta(self.handle, BLOCK, self.second), 2**24), self.second)
        # The same body again: its half hour starts over.
        self.now += 60
        self.assertEqual(self.store.store(SCOPE, self.first), self.handle)
        self.now += 1750
        third = self.store.store(SCOPE, self.first + b"|three")
        self.assertEqual(sorted(p.name for p in (self.store.root / SCOPE).iterdir()),
                         sorted(h.split("/")[1] for h in (self.handle, third)))
        self.refused(409, UNKNOWN, delta(late, BLOCK, self.second))

    def test_the_oldest_bodies_go_first_when_a_conversation_holds_too_much(self):
        size = len(self.first) + 1
        store = BodyStore(Path(self.temp.name) / "small", scope_bytes=3 * size, clock=lambda: self.now)
        handles = []
        for index in range(5):
            self.now += 1
            handles.append(store.store(SCOPE, self.first + str(index).encode()))
        kept = sorted(p.name for p in (store.root / SCOPE).iterdir())
        self.assertEqual(kept, sorted(h.split("/")[1] for h in handles[-3:]))
        # One body larger than the room is still kept, alone: the next turn leans on it.
        self.now += 1
        large = store.store(SCOPE, self.first * 4)
        self.assertEqual([p.name for p in (store.root / SCOPE).iterdir()], [large.split("/")[1]])

    def test_the_oldest_bodies_of_all_conversations_go_first_when_the_relay_holds_too_much(self):
        size = len(self.first) + 1
        store = BodyStore(Path(self.temp.name) / "small", total_bytes=3 * size, clock=lambda: self.now)
        handles = []
        for index, scope in enumerate(("a" * 64, "b" * 64, "a" * 64, "c" * 64, "b" * 64)):
            self.now += 1
            handles.append(store.store(scope, self.first + str(index).encode()))
        self.assertEqual(store.sweep(), 0)
        self.assertEqual(sorted(str(p.relative_to(store.root)) for p in store.root.glob("*/*")), sorted(handles[-3:]))

    def test_what_an_interrupted_write_left_behind_goes_with_the_old_bodies(self):
        directory = self.store.root / SCOPE
        fresh, stale = directory / ("d" * 64 + ".1.2.tmp"), directory / ("e" * 64 + ".1.2.tmp")
        fresh.write_bytes(b"x")
        stale.write_bytes(b"x")
        os.utime(fresh, (self.now, self.now))
        os.utime(stale, (self.now - 2000, self.now - 2000))
        self.store.store(SCOPE, self.second)
        self.assertEqual((fresh.exists(), stale.exists()), (True, False))
        self.assertEqual([p.name for p in directory.iterdir() if p.name.endswith(".tmp")], [fresh.name])

    def test_the_same_body_arriving_twice_at_once_is_kept_whole(self):
        import threading
        body = b"same " * 400000
        results = []
        workers = [threading.Thread(target=lambda: results.append(self.store.store(SCOPE, body))) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(set(results), {SCOPE + "/" + sha(body)})
        self.assertEqual((self.store.root / results[0]).read_bytes(), body)
        self.assertEqual([p.name for p in (self.store.root / SCOPE).iterdir() if p.name.endswith(".tmp")], [])

    def test_a_conversation_that_stopped_sending_is_forgotten(self):
        quiet = self.store.root / SCOPE
        os.utime(quiet, (self.now - 1700, self.now - 1700))
        self.assertEqual(self.store.sweep(), 0)
        os.utime(quiet, (self.now - 1900, self.now - 1900))
        self.assertEqual(self.store.sweep(), 1)
        self.assertFalse(quiet.exists())
        self.refused(409, UNKNOWN, delta(self.handle, BLOCK, self.second))

    def test_only_a_conversations_own_key_names_a_place_and_a_link_is_not_followed(self):
        for scope in ("", "short", "../" + "a" * 61, "A" * 64):
            self.assertIsNone(self.store.store(scope, self.first))
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / sha(self.first)).write_bytes(self.first)
        os.symlink(outside, self.store.root / ("c" * 64))
        self.assertIsNone(self.store.store("c" * 64, self.second))
        self.assertEqual(sorted(p.name for p in outside.iterdir()), [sha(self.first)])

    @unittest.skipUnless(shutil.which("node") and (REPO / "src/lib/pool/api-protocol.mjs").exists(), "needs the gateway's source and node")
    def test_what_the_gateway_itself_sends_is_rebuilt_to_the_body_it_meant(self):
        script = r"""
import { encodeNativeBody, rememberNativeBody } from './src/lib/pool/api-protocol.mjs'
import crypto from 'node:crypto'
const [first, second] = JSON.parse(await new Promise((resolve) => { let s = ''; process.stdin.on('data', (c) => (s += c)); process.stdin.on('end', () => resolve(s)) }))
const key = 'endpoint\0session'
const one = encodeNativeBody(key, first)
const handle = process.argv.at(-1) + '/' + crypto.createHash('sha256').update(Buffer.from(first)).digest('hex')
rememberNativeBody(key, one.record, { 'x-native-relay-body-stored': handle })
const two = encodeNativeBody(key, second)
process.stdout.write(JSON.stringify({ headers: two.headers, text: two.text }))
"""
        for lead in ("a", "ab", "abc"):
            # A block boundary inside a three-byte character, and characters outside the basic plane.
            history = lead + "汉" * (5 * BLOCK) + '"quoted" \\ back\nslash 😀'
            first, second = history + "|one", history + "|two 😀 and   more"
            done = subprocess.run(["node", "--input-type=module", "-e", script, SCOPE], cwd=REPO,
                                  input=json.dumps([first, second]), capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr[-400:])
            sent = json.loads(done.stdout)
            self.assertEqual(sent["headers"], {"x-native-relay-body": "delta"})
            self.assertEqual(self.store.store(SCOPE, first.encode()), SCOPE + "/" + sha(first.encode()))
            rebuilt = self.store.rebuild(sent["text"].encode(), 2**25)
            self.assertEqual(rebuilt, second.encode())
            self.assertLess(len(sent["text"]), 8000)


    @unittest.skipUnless(shutil.which("node") and (REPO / "src/lib/pool/api-protocol.mjs").exists(), "needs the gateway's source and node")
    def test_a_conversation_of_eight_subagents_as_the_gateway_sends_it_is_never_refused(self):
        # The gateway's own code decides what to send. It learns a body's handle two to eleven
        # seconds after sending it, as it does with the first event of an answer; each thread
        # sends its next body some seconds after that. This relay takes the bodies in that order.
        script = r"""
import { encodeNativeBody, rememberNativeBody } from './src/lib/pool/api-protocol.mjs'
import crypto from 'node:crypto'
const sha = (v) => crypto.createHash('sha256').update(v).digest('hex')
const scope = process.argv.at(-1), key = 'endpoint\0busy'
const filler = (seed, bytes) => { let out = ''; for (let i = 0; out.length < bytes; i++) out += `${seed}-${i}-${sha(seed + i)} `; return out.slice(0, bytes) }
const tools = filler('tools', 200000)
let seed = 11
const random = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648
const history = Array.from({ length: 8 }, (_, n) => tools + filler('thread-' + n, 60000))
const events = history.map((_, thread) => ({ at: random() * 4000, kind: 'send', thread, turn: 0 }))
while (events.length) {
  events.sort((a, b) => a.at - b.at)
  const event = events.shift()
  if (event.kind === 'learn') {
    rememberNativeBody(key, event.record, { 'x-native-relay-body-stored': scope + '/' + event.record.sha256, 'x-native-relay-body-kept': '1800' }, event.at)
    continue
  }
  if (event.turn) history[event.thread] += filler(`thread-${event.thread}-turn-${event.turn}`, 40000)
  const wire = encodeNativeBody(key, history[event.thread], event.at)
  console.log(JSON.stringify({ mode: wire.headers['x-native-relay-body'], text: wire.text, sha256: wire.record.sha256, thread: event.thread }))
  const first = 2000 + random() * 9000
  events.push({ at: event.at + first, kind: 'learn', record: wire.record })
  if (event.turn < 5) events.push({ at: event.at + first + 3000 + random() * 20000, kind: 'send', thread: event.thread, turn: event.turn + 1 })
}
"""
        done = subprocess.run(["node", "--input-type=module", "-e", script, SCOPE], cwd=REPO,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        sent = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual(len(sent), 48)
        whole = crossed = 0
        for index, item in enumerate(sent):
            self.now += 3
            wire = item["text"].encode()
            raw = self.store.rebuild(wire, 2**25) if item["mode"] == "delta" else wire
            self.assertEqual(sha(raw), item["sha256"], index)
            self.assertEqual(self.store.store(SCOPE, raw), SCOPE + "/" + item["sha256"])
            whole += len(raw)
            crossed += len(wire)
        # Every thread after its first two bodies sends little more than what it added.
        self.assertEqual([item["mode"] for item in sent[8:]], ["delta"] * 40)
        # Half of what crossed is the eight first bodies, whole.
        self.assertLess(crossed, whole / 3)
        self.assertLess(sum(len(item["text"]) for item in sent[16:]), sum(len(item["text"]) for item in sent[:8]))


class OverHTTP(unittest.TestCase):
    setUp = fixtures.NativeHTTPTests.setUp
    tearDown = fixtures.NativeHTTPTests.tearDown
    body = fixtures.NativeHTTPTests.body
    audit = fixtures.NativeHTTPTests.audit

    def post(self, raw, mode=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40}
        if mode:
            headers[HEADER] = mode
        connection.request("POST", "/v1/messages", raw, headers)
        response = connection.getresponse()
        result = response.status, response.getheader(STORED), response.read()
        self.kept = response.getheader(KEPT)
        self.fields = response.getheader(FIELDS)
        self.parts = response.getheader("X-Native-Relay-Body-Parts")
        connection.close()
        return result

    def turn(self, *texts):
        messages = [{"role": "user", "content": texts[0]}]
        for text in texts[1:]:
            messages += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": text}]
        return json.dumps(self.body(messages=messages)).encode()

    def test_a_gateway_that_asks_has_its_body_kept_and_may_send_the_next_as_what_differs(self):
        first = self.turn("history " * 30000)
        status, handle, _ = self.post(first, "full")
        self.assertEqual(status, 200)
        self.assertEqual(handle.split("/")[1], sha(first))
        self.assertEqual(self.kept, "1800")
        self.assertTrue((self.root / "bodies" / handle).is_file())
        second = self.turn("history " * 30000, "next")
        keep = 2 * BLOCK
        self.assertEqual(first[:keep], second[:keep])
        status, stored, raw = self.post(delta(handle, keep, second), "delta")
        self.assertEqual(status, 200)
        self.assertEqual(stored, handle.split("/")[0] + "/" + sha(second))
        rows = self.audit(2)
        # The relay worked on the whole body; the audit says how little of it crossed the link.
        self.assertEqual(rows[1]["input_bytes"], len(second))
        self.assertEqual(rows[1]["request_sha256"], sha(second))
        self.assertLess(rows[1]["body_sent_bytes"], len(second) // 2)
        self.assertNotIn("body_sent_bytes", rows[0])
        self.assertTrue(all(type(r["body_read_ms"]) is int for r in rows))
        self.assertEqual(len(self.created), 1)

    def test_attachment_gate_checks_the_reconstructed_conversation_before_dispatch(self):
        first = self.turn("history " * 30000)
        status, handle, _ = self.post(first, "full")
        self.assertEqual((status, self.parts), (200, "1"))
        second = self.turn("history " * 30000, "next")
        offset = first.index(b"history")
        parts = [second[:offset].decode(), [offset, BLOCK], second[offset+BLOCK:].decode()]
        def request(base):
            return self.post(json.dumps(dict(base=base, parts=parts, length=len(second),
                                             sha256=sha(second))).encode(), "delta")
        wrong = self.server.bodies.store("b" * 64, first)
        self.assertNotEqual(wrong, handle)
        status, stored, raw = request(wrong)
        self.assertEqual((status, stored, json.loads(raw)["error"]["code"]), (409, None, MISMATCH))
        self.assertEqual(self.parts, None)
        self.assertEqual(request(handle)[0], 200)
        rows = self.audit(3)
        self.assertFalse(rows[1].get("attempts"))
        self.assertTrue(rows[2]["body_ranges_reused"])
        self.assertEqual(rows[2]["request_sha256"], sha(second))
        self.assertEqual(len(self.created), 1)

    def test_a_base_this_relay_does_not_have_starts_nothing(self):
        second = self.turn("history " * 30000 + "next")
        status, stored, raw = self.post(delta("b" * 64 + "/" + "c" * 64, BLOCK, second), "delta")
        self.assertEqual((status, stored), (409, None))
        # The refusal says how this relay keeps bodies: the gateway then drops that base, not all of them.
        self.assertEqual(self.kept, "1800")
        self.assertEqual(json.loads(raw)["error"]["code"], UNKNOWN)
        self.assertEqual(self.created, [])
        row = self.audit(1)[0]
        self.assertEqual((row["status"], row["error"], row["attempts"]), (409, UNKNOWN, 0))
        # The gateway's answer to that: the same body, whole.
        self.assertEqual(self.post(second, "full")[0], 200)

    def test_a_gateway_that_does_not_ask_has_nothing_kept(self):
        status, stored, _ = self.post(self.turn("plain"))
        self.assertEqual((status, stored), (200, None))
        self.assertEqual(list((self.root / "bodies").iterdir()), [])
        self.assertEqual(self.post(self.turn("other"), "compressed")[0], 400)

    def test_every_answer_says_which_request_fields_are_taken(self):
        refused = json.dumps(self.body(safeguards=[])).encode()
        for raw, status in ((self.turn("hi"), 200), (refused, 400), (b"{}", 400)):
            self.assertEqual(self.post(raw, "full")[0], status)
            self.assertEqual(set(self.fields.split(",")), set(REQUEST_FIELDS))

    @unittest.skipUnless(shutil.which("node") and (REPO / "src/lib/pool/api-protocol.mjs").exists(), "needs the gateway's source and node")
    def test_the_gateway_refuses_a_field_in_this_relays_words(self):
        self.post(self.turn("hi"))
        script = r"""
import { nativeFieldRefusal, rememberNativeFields } from './src/lib/pool/api-protocol.mjs'
const [fields, bodies] = JSON.parse(await new Promise((resolve) => { let s = ''; process.stdin.on('data', (c) => (s += c)); process.stdin.on('end', () => resolve(s)) }))
rememberNativeFields('relay', { 'x-native-relay-body-kept': '1800', 'x-native-relay-fields': fields })
process.stdout.write(JSON.stringify(bodies.map((body) => nativeFieldRefusal('relay', body))))
"""
        taken = {name: 1 for name in REQUEST_FIELDS}
        bodies = [taken, {**taken, "safeguards": []}, {**taken, "top_k": 1, "safeguards": [], "Not a field": 1},
                  {**taken, "Not a field": 1}, {**taken, **{"extra_%d" % n: 1 for n in range(12)}}]
        done = subprocess.run(["node", "--input-type=module", "-e", script], cwd=REPO, capture_output=True, text=True,
                              input=json.dumps([self.fields, bodies]), timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        self.assertEqual(json.loads(done.stdout), [unknown_field_message(body) for body in bodies])
        self.assertEqual(json.loads(done.stdout)[:2], [None, "safeguards: Extra inputs are not permitted"])

    def test_a_kept_body_is_named_even_when_the_turn_is_then_refused(self):
        self.health.revoked = False
        first = self.turn("history " * 30000)
        with unittest.mock.patch.object(self.health, "failed_health_checks", return_value=["native_unavailable"]):
            status, handle, _ = self.post(first, "full")
        # The body arrived whole and is kept: a retry need not send it again.
        self.assertEqual(status, 503)
        self.assertEqual(handle.split("/")[1], sha(first))
        status, _, _ = self.post(delta(handle, len(first), first), "delta")
        self.assertEqual(status, 200)

    def test_a_relay_told_not_to_keep_bodies_reads_a_delta_as_a_request_and_refuses_it(self):
        self.server.bodies = None
        second = self.turn("history " * 30000 + "next")
        status, stored, _ = self.post(delta("b" * 64 + "/" + "c" * 64, BLOCK, second), "delta")
        # No handle on the answer, and no word on keeping: the gateway sends the body whole.
        self.assertEqual((status, stored, self.kept), (400, None, None))
        self.assertEqual(self.post(second, "full")[:2], (200, None))


if __name__ == "__main__":
    unittest.main()
