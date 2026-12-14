"""A gateway may send a request body as what differs from one this relay kept.

The body of a long conversation is megabytes, sent whole with every turn over
a link that carries one to two megabytes a second (2026-12-14: 6 seconds at
the median for a 10 MB body before the relay could start on the turn). The
rebuilt body must be, byte for byte, the body the gateway meant: the relay
checks its SHA-256 and answers 409 for anything else, and the gateway then
sends the body whole.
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
from native_body_delta import HEADER, MISMATCH, STORED, UNKNOWN, BodyStore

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

    def test_a_conversation_keeps_its_three_newest_bodies(self):
        handles = [self.handle]
        start = (self.store.root / self.handle).stat().st_mtime - 100
        os.utime(self.store.root / self.handle, (start, start))
        for index in range(4):
            body = self.first + str(index).encode()
            handles.append(self.store.store(SCOPE, body))
            # Each a second after the one before, all before the next one is kept.
            os.utime(self.store.root / handles[-1], (start + index + 1, start + index + 1))
        kept = sorted(p.name for p in (self.store.root / SCOPE).iterdir())
        self.assertEqual(kept, sorted(h.split("/")[1] for h in handles[-3:]))
        self.refused(409, UNKNOWN, delta(self.handle, BLOCK, self.second))
        # Another conversation's bodies are its own.
        other = self.store.store("b" * 64, self.first)
        self.assertEqual(self.store.rebuild(delta(other, BLOCK, self.second), 2**24), self.second)
        self.assertEqual(len(list((self.store.root / SCOPE).iterdir())), 3)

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
            self.assertLess(len(sent["text"]), 2000)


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

    def test_a_base_this_relay_does_not_have_starts_nothing(self):
        second = self.turn("history " * 30000 + "next")
        status, stored, raw = self.post(delta("b" * 64 + "/" + "c" * 64, BLOCK, second), "delta")
        self.assertEqual((status, stored), (409, None))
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
        # No handle on the answer: the gateway sends the body whole.
        self.assertEqual((status, stored), (400, None))
        self.assertEqual(self.post(second, "full")[:2], (200, None))


if __name__ == "__main__":
    unittest.main()
