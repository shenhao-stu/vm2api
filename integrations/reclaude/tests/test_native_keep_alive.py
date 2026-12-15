"""A streamed answer may leave its connection open for the gateway's next request.

A gateway reaches the relay through a forwarded port. Every answer closed its
connection, so every request opened a new one, and a new one costs a round trip
of the link before the request can leave. The answer still ends only after the
turn's accounting and the release of its lease: its last chunk is written then.
"""
import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

import test_native_http as fixtures
from adapter import Limits
from native_http import NativeServer


class KeepAlive(unittest.TestCase):
    keep_alive_seconds = 150

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.created = []
        self.incomplete = False

        def factory(path, body):
            session = fixtures.FixtureSession(path, body)
            session.incomplete = self.incomplete
            self.created.append(session)
            return session

        self.server = NativeServer(("127.0.0.1", 0), fixtures.Health(), "k" * 40, self.root, factory,
                                   limits=Limits(models=("claude-sonnet-5-5",), concurrency=2),
                                   recover=factory, keep_alive_seconds=self.keep_alive_seconds)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def body(self, **changes):
        return {"model": "claude-sonnet-5-5", "max_tokens": 64, "stream": True,
                "metadata": {"user_id": str(uuid.uuid4())},
                "messages": [{"role": "user", "content": "fixture"}], **changes}

    def send(self, connection, body=None, headers=None, method="POST", path="/v1/messages"):
        connection.request(method, path, json.dumps(body or self.body()) if method == "POST" else None,
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40,
                            **(headers or {})})
        response = connection.getresponse()
        return response, response.read()

    def audit(self):
        return [json.loads(line) for line in (self.root / "audit.jsonl").read_text().splitlines()]

    def test_streamed_answers_follow_each_other_on_one_connection(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        sockets = set()
        for _ in range(3):
            response, raw = self.send(connection)
            sockets.add(connection.sock)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
            self.assertIsNone(response.getheader("Connection"))
            self.assertTrue(raw.startswith(b"event: message_start\n"))
            self.assertTrue(raw.endswith(b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"))
            self.assertFalse(response.will_close)
        self.assertEqual(len(sockets), 1)
        self.assertNotIn(None, sockets)
        self.assertEqual([(row["status"], row.get("connection_reuse")) for row in self.audit()],
                         [(200, None), (200, 1), (200, 2)])

    def test_the_answer_ends_after_its_accounting_and_the_release_of_its_lease(self):
        seen = {}
        audit = self.server.audit

        def recording(record):
            audit(record)
            time.sleep(0.2)
            seen["audited"] = time.monotonic()

        self.server.audit = recording
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        body = self.body()
        response, _ = self.send(connection, body)
        ended = time.monotonic()
        self.assertGreater(ended, seen["audited"])
        with self.server.counter_lock:
            self.assertEqual(self.server.active_requests, 0)
        # The same conversation's next turn finds its session free at once.
        follow = {**body, "messages": body["messages"] + [
            {"role": "assistant", "content": [{"type": "text", "text": "fixture"}]},
            {"role": "user", "content": "again"}]}
        self.assertEqual(self.send(connection, follow)[0].status, 200)
        self.assertEqual(len(self.created), 1)

    def test_a_caller_that_asks_to_close_or_speaks_http_1_0_is_answered_as_before(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        response, raw = self.send(connection, headers={"Connection": "close"})
        self.assertEqual((response.status, response.getheader("Connection"), response.getheader("Transfer-Encoding")),
                         (200, "close", None))
        self.assertTrue(raw.endswith(b"\n\n"))
        self.assertTrue(response.will_close)
        connection.close()
        # An HTTP/1.0 caller cannot read chunks, also when it asks for the connection to be kept.
        for asked in (b"", b"Connection: keep-alive\r\n"):
            payload = json.dumps(self.body()).encode()
            with socket.create_connection(self.server.server_address, timeout=5) as raw_socket:
                raw_socket.sendall(b"POST /v1/messages HTTP/1.0\r\nContent-Type: application/json\r\n" + asked
                                   + b"Authorization: Bearer " + b"k" * 40 + b"\r\nContent-Length: "
                                   + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                received = b""
                while chunk := raw_socket.recv(65536):
                    received += chunk
            head, _, rest = received.partition(b"\r\n\r\n")
            self.assertIn(b"Connection: close", head)
            self.assertNotIn(b"chunked", head)
            self.assertTrue(rest.startswith(b"event: message_start\n"))
            self.assertTrue(rest.endswith(b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"))

    def test_an_answer_that_is_not_streamed_closes_its_connection(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        response, raw = self.send(connection, self.body(stream=False))
        self.assertEqual((response.status, response.getheader("Connection")), (200, "close"))
        self.assertEqual(json.loads(raw)["type"], "message")
        connection.close()

    def test_a_refusal_closes_its_connection(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        response, raw = self.send(connection, self.body(model="claude-unknown"))
        self.assertEqual((response.status, response.getheader("Connection")), (400, "close"))
        connection.close()

    def test_a_cut_answer_is_a_cut_stream_on_a_closed_connection(self):
        self.incomplete = True
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/messages", json.dumps(self.body()),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40})
        response = connection.getresponse()
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        with self.assertRaises(http.client.IncompleteRead) as cut:
            response.read()
        self.assertIn(b"event: error\n", cut.exception.partial)
        self.assertNotIn(b"message_stop", cut.exception.partial)
        self.assertFalse(self.audit()[0]["complete"])

    def test_a_health_check_between_answers_is_served_and_closes(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.assertEqual(self.send(connection)[0].status, 200)
        response, raw = self.send(connection, method="GET", path="/healthz")
        self.assertEqual((response.status, response.getheader("Connection")), (200, "close"))
        self.assertIsNone(response.getheader("X-Native-Relay-Body-Stored"))
        self.assertTrue(json.loads(raw)["ok"])
        connection.close()

    def test_waiting_connections_do_not_take_the_places_of_answering_ones(self):
        waiting = []
        # Two answer at a time; more connections than that wait for their next request.
        for _ in range(11):
            connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
            self.addCleanup(connection.close)
            self.assertEqual(self.send(connection)[0].status, 200)
            waiting.append(connection)
        fresh = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(fresh.close)
        self.assertEqual(self.send(fresh)[0].status, 200)
        self.assertEqual(self.send(waiting[0])[0].status, 200)

    def test_a_kept_connection_is_given_up_after_its_wait(self):
        self.server.keep_alive_seconds = 0.3
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        self.assertEqual(self.send(connection)[0].status, 200)
        kept = connection.sock
        time.sleep(0.8)
        self.assertEqual(kept.recv(1), b"", "the relay closed the idle connection")


class Closing(KeepAlive):
    """Without the option every answer closes its connection, as before."""
    keep_alive_seconds = 0
    for name in [n for n in dir(KeepAlive) if n.startswith("test_")]:
        locals()[name] = None
    del name

    def test_every_answer_closes_its_connection(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        response, raw = self.send(connection)
        self.assertEqual((response.status, response.getheader("Connection"), response.getheader("Transfer-Encoding")),
                         (200, "close", None))
        self.assertTrue(raw.endswith(b"\n\n"))
        connection.close()


if __name__ == "__main__":
    unittest.main()
