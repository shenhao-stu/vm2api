import http.client
import json
from dataclasses import replace
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from adapter import Limits
from native_bridge_session import ContractError, NativeRateLimit, RequestRejected
from native_http import NativeServer


class Health:
    def __init__(self):
        self.revoked = False

    def failed_health_checks(self):
        return ["native_device_revoked"] if self.revoked else []

    def authorization_revoked(self):
        return self.revoked


class FixtureSession:
    def __init__(self, path, body):
        self.directory = path
        path.mkdir(mode=0o700)
        (path / "dispatch").mkdir()
        self.failed = False
        self.closed = False
        self.wait = None
        self.incomplete = False
        self.reject = False
        self.refusal = False
        self.fail_before_event = False
        self.prepares = 0
        self.prepared = False

    def close(self, **kwargs):
        self.closed = True

    def prepare_request(self, body):
        reused = self.prepares > 0
        self.prepares += 1
        self.prepared = True
        return {"ready": True, "reused": reused, "model_dispatches": 0}

    def request(self, body):
        if self.reject:
            raise RequestRejected("history_prefix_mismatch")
        (
            self.directory / "dispatch" / (str(uuid.uuid4()) + ".consumed.json")
        ).write_text("{}")
        if self.fail_before_event:
            raise ContractError("native_stream_incomplete")
        yield {
            "type": "message_start",
            "message": {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 2, "output_tokens": 0},
            },
        }
        if self.wait:
            self.wait.wait(3)
        if self.refusal:
            yield {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "refusal",
                    "stop_details": {"type": "refusal", "category": "cyber"},
                },
                "usage": {"input_tokens": 2, "output_tokens": 0},
            }
            yield {"type": "message_stop"}
            return
        yield {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": body["messages"][0]["content"]},
        }
        if self.incomplete:
            raise ContractError("native_stream_incomplete")
        yield {"type": "content_block_stop", "index": 0}
        yield {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5},
        }
        yield {"type": "message_stop"}


class NativeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.health = Health()
        self.created = []
        self.release = None
        self.incomplete = False
        self.refusal = False
        self.fail_before_event = False

        def factory(path, body):
            s = FixtureSession(path, body)
            s.wait = self.release
            s.incomplete = self.incomplete
            s.refusal = self.refusal
            s.fail_before_event = self.fail_before_event
            self.created.append(s)
            return s

        self.server = NativeServer(
            ("127.0.0.1", 0),
            self.health,
            "k" * 40,
            self.root,
            factory,
            limits=Limits(models=("claude-sonnet-5-5", "claude-fable-5-1"), concurrency=2),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.identity = str(uuid.uuid4())

    def tearDown(self):
        if self.release:
            self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def body(self, **changes):
        return {
            "model": "claude-sonnet-5-5",
            "max_tokens": 1024,
            "stream": False,
            "metadata": {"user_id": self.identity},
            "messages": [{"role": "user", "content": "fixture"}],
            **changes,
        }

    def request(self, body=None, key=None, path="/v1/messages", headers=None):
        c = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        c.request(
            "POST",
            path,
            json.dumps(body or self.body()),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + (key or "k" * 40),
                **(headers or {}),
            },
        )
        r = c.getresponse()
        result = (r.status, r.read())
        c.close()
        return result

    def test_private_api_relay_requires_server_principal(self):
        self.server.require_principal = True
        for value in ('', 'spoof', 'a' * 63, 'a' * 65, 'A' * 64):
            status, raw = self.request(headers={'X-Native-Relay-Principal': value})
            self.assertEqual(status, 400)
            self.assertIn(b'authenticated_relay_principal_required', raw)
        self.assertEqual(self.created, [])

    def test_same_caller_session_is_separate_across_private_principals(self):
        self.server.require_principal = True
        for principal in ('a' * 64, 'b' * 64):
            status, _ = self.request(headers={'X-Native-Relay-Principal': principal})
            self.assertEqual(status, 200)
        self.assertEqual(len(self.created), 2)
        self.assertNotEqual(self.created[0].directory, self.created[1].directory)
        self.assertEqual(self.request(headers={'X-Native-Relay-Principal': 'a' * 64})[0], 200)
        self.assertEqual(len(self.created), 2)

    def test_failure_audit_links_scoped_pool_without_storing_caller_metadata(self):
        from native_session_pool import session_key
        body = self.body()
        with patch.object(self.health, "failed_health_checks", return_value=["native_unavailable"]):
            status, _ = self.request(body)
        self.assertEqual(status, 503)
        row = self.audit()[0]
        self.assertEqual(row["session_pool_key"], session_key(self.server.tenant, body))
        self.assertNotEqual(row["session_pool_key"], session_key("other-tenant", body))
        self.assertNotIn(self.identity, json.dumps(row))

    def test_only_canonical_uuid_request_id_is_added_to_audit(self):
        for index, value in enumerate([str(uuid.uuid4()), "sk-not-a-request-id", "x" * 200], 1):
            c = http.client.HTTPConnection(*self.server.server_address, timeout=5)
            with patch.object(self.health, "failed_health_checks", return_value=["native_unavailable"]):
                c.request("POST", "/v1/messages", json.dumps(self.body()), {
                    "Authorization": "Bearer " + "k" * 40, "Content-Type": "application/json",
                    "X-Request-ID": value})
                response = c.getresponse()
                self.assertEqual(response.status, 503)
                response.read()
            c.close()
            row = self.audit(index)[-1]
            self.assertEqual(row.get("gateway_request_id"), value if index == 1 else None)

    def test_readiness_failure_is_audited_without_dispatch_or_losing_reason(self):
        for i, failed in enumerate([["native_unavailable"], ["native_state_unavailable"]], 1):
            with patch.object(self.health, "failed_health_checks", return_value=failed):
                status, data = self.request()
            self.assertEqual(status, 503)
            self.assertIn("native_not_ready", data.decode())
            row = self.audit(i)[-1]
            self.assertEqual(row["readiness_failures"], failed)
            self.assertEqual(row["attempts"], 0)
            self.assertEqual(self.created, [])

    def test_official_proof_failure_has_distinct_audit_reason(self):
        self.server.proof = lambda: False
        status, data = self.request()
        self.assertEqual(status, 503)
        self.assertEqual(self.audit()[0]["readiness_failures"], ["official_proof_unavailable"])
        self.assertEqual(self.created, [])

    def test_mixed_cache_ttl_returns_400_before_admission_or_consumption(self):
        status, data = self.request(self.body(
            cache_control={'type': 'ephemeral'},
            system=[{'type': 'text', 'text': 'fixture',
                     'cache_control': {'type': 'ephemeral', 'ttl': '5m'}}]))
        self.assertEqual(status, 400)
        self.assertIn('cache_ttl_mixed_unsupported', data.decode())
        self.assertEqual(self.created, [])
        row = self.audit()[0]
        self.assertEqual(row['attempts'], 0)
        self.assertFalse(row['complete'])
        self.assertEqual(list(self.root.rglob('*.consumed.json')), [])

    def test_explicit_sixteen_mib_budget_accepts_large_synthetic_context_once(self):
        self.server.limits = replace(self.server.limits, body_bytes=16 * 1024 * 1024)
        body = self.body(system='x' * 8596819)
        self.assertGreater(len(json.dumps(body).encode()), 8 * 1024 * 1024)
        status, raw = self.request(body)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['content'][0]['text'], 'fixture')
        self.assertEqual(self.server.accepted, 1)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(list(self.created[0].directory.glob('dispatch/*.consumed.json'))), 1)

    def test_oversize_content_length_rejects_without_reading_body_or_creating_session(self):
        for limit in [8 * 1024 * 1024, 16 * 1024 * 1024]:
            self.server.limits = replace(self.server.limits, body_bytes=limit)
            connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
            connection.putrequest('POST', '/v1/messages')
            connection.putheader('Authorization', 'Bearer ' + 'k' * 40)
            connection.putheader('Content-Type', 'application/json')
            connection.putheader('Content-Length', str(limit + 1))
            connection.endheaders()
            response = connection.getresponse()
            self.assertEqual(response.status, 413)
            self.assertEqual(json.loads(response.read())['error']['code'], 'request_body_too_large')
            connection.close()
        self.assertEqual(self.server.accepted, 0)
        self.assertEqual(self.created, [])

    def test_optional_prewarm_is_authenticated_and_never_dispatches(self):
        path = "/v1/messages/prepare"
        self.assertEqual(self.request(path=path)[0], 404)
        self.server.allow_prewarm = True
        self.assertEqual(self.request(path=path, key="incorrect")[0], 401)
        self.assertFalse(self.created)
        status, raw = self.request(path=path)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["model_dispatches"], 0)
        self.assertEqual(self.server.accepted, 0)
        first = self.created[0]
        status, raw = self.request(path=path)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["reused"])
        self.assertEqual(len(self.created), 1)
        self.assertEqual(list(first.directory.glob("dispatch/*.consumed.json")), [])
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.created, [first])
        self.assertEqual(self.server.accepted, 1)

    def test_unowned_imported_history_is_client_error_without_dispatch(self):
        status, raw = self.request(self.body(messages=[
            {"role": "user", "content": "external request"},
            {"role": "assistant", "content": "external answer"},
            {"role": "user", "content": "new turn"},
        ]))
        self.assertEqual(status, 400)
        self.assertIn(b"native_session_history_not_imported", raw)
        self.assertFalse(self.created)
        self.assertEqual(self.server.accepted, 0)

    def test_unhealthy_or_paused_prewarm_never_starts_a_cli(self):
        self.server.allow_prewarm = True
        path = "/v1/messages/prepare"
        self.server.management_pause.touch()
        self.assertEqual(self.request(path=path)[0], 503)
        self.server.management_pause.unlink()
        self.health.revoked = True
        self.assertEqual(self.request(path=path)[0], 503)
        self.assertTrue(self.server.latched)
        self.assertFalse(self.created)

    def test_memory_pressure_and_missing_reading_never_dispatch(self):
        # Pressure that persists through the admission wait still ends in 429.
        self.server.admission_wait_seconds = 0.2
        self.server.pool.under_pressure = lambda: True
        self.assertEqual(self.request()[0], 429)
        def unavailable():
            raise ContractError("native_memory_not_ready")
        self.server.pool.under_pressure = unavailable
        self.assertEqual(self.request()[0], 503)
        self.assertFalse(self.created)
        self.assertEqual(self.server.accepted, 0)
        self.assertTrue(all(r['attempts'] == 0 for r in self.audit(2)))

    def test_reaper_reports_memory_read_failure_and_can_recover(self):
        def unavailable():
            raise ContractError("native_memory_not_ready")
        self.server.pool.under_pressure = unavailable
        self.server.maintain_pool()
        self.server.maintain_pool()
        self.assertEqual(self.server.maintenance_error, "native_memory_not_ready")
        self.assertEqual(len(self.audit()), 1)
        self.server.pool.under_pressure = lambda: False
        self.server.maintain_pool()
        self.assertIsNone(self.server.maintenance_error)
        self.assertEqual(len(self.audit(2)), 2)
        self.assertFalse(self.created)

    def test_json_completion_waits_for_usage_audit_and_lease_release(self):
        entered, release, completed = (threading.Event() for _ in range(3))
        original = self.server.audit
        def slow_audit(record):
            entered.set()
            release.wait(2)
            original(record)
        self.server.audit = slow_audit
        result = []
        def request():
            result.append(self.request())
            completed.set()
        worker = threading.Thread(target=request)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(completed.wait(.1), "JSON completed before accounting and lease release")
        finally:
            release.set()
            worker.join(3)
            self.server.audit = original
        self.assertEqual(result[0][0], 200)
        self.assertEqual(self.server.active_requests, 0)
        self.created[0].reject = True
        self.assertEqual(self.request()[0], 400)

    def audit(self, expected=1):
        deadline = time.monotonic() + 1
        while True:
            rows = [
                json.loads(line)
                for line in (self.root / "audit.jsonl").read_text().splitlines()
            ]
            if len(rows) >= expected or time.monotonic() >= deadline:
                return rows
            time.sleep(0.01)

    def test_first_delta_matches_content_and_does_not_log_its_value(self):
        from native_http import delta_field
        for field in ('thinking', 'partial_json', 'text'):
            for value in ('  ', '', None, 123):
                self.assertIsNone(delta_field({'type': 'content_block_delta', 'delta': {field: value}}))
            self.assertEqual(delta_field({'type': 'content_block_delta', 'delta': {field: 'PRIVATE'}}), field)
        self.assertIsNone(delta_field({'type': 'message_start', 'delta': {'text': 'PRIVATE'}}))
        self.assertIsNone(delta_field({'type': 'content_block_delta', 'delta': {'signature': 'PRIVATE'}}))
        self.assertIsNone(delta_field({'type': 'content_block_delta', 'delta': None}))
        body = self.body(stream=True)
        body['messages'][0]['content'] = 'PRIVATE_TEST_STREAM'
        self.assertEqual(self.request(body)[0], 200)
        row = self.audit()[0]
        self.assertEqual(row['first_delta_field'], 'text')
        self.assertGreaterEqual(row['first_delta_ms'], row['first_event_ms'])
        self.assertLessEqual(row['first_delta_ms'], row['first_content_ms'])
        self.assertNotIn('PRIVATE_TEST_STREAM', json.dumps(row))

    def test_foreign_turn_is_rejected_before_lease_even_when_not_the_last_answer(self):
        req = '352cea28-a46e-4fef-b630-a322095fedcf'
        for answer in [
            {'content': 'x', 'tool_calls': [{'type': 'function', 'function': {'name': 'PRIVATE'}}]},
            {'content': [{'type': 'reasoning', 'encrypted_content': 'PRIVATE'}]},
            {'content': [{'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'PRIVATE'}]}]},
            {'content': [{'type': 'function_call', 'call_id': 'PRIVATE'}]},
            {'content': [{'type': 'custom_tool_call', 'call_id': 'PRIVATE'}]},
            {'content': [{'functionCall': {'name': 'PRIVATE', 'args': {}}}]},
            {'content': [{'type': 'text', 'text': 'x', 'thoughtSignature': 'PRIVATE'}]},
            {'content': [{'thought': True, 'text': 'PRIVATE'}]},
            {'content': 'reply', 'reasoning_content': 'PRIVATE'},
        ]:
            msgs = [{'role': 'user', 'content': 'begin'}, {'role': 'assistant', **answer},
                    {'role': 'user', 'content': 'next'}, {'role': 'assistant', 'content': 'later'},
                    {'role': 'user', 'content': 'end'}]
            status, data = self.request(self.body(messages=msgs), headers={'X-Request-ID': req})
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(data)['error']['type'], 'foreign_turn')
            self.assertIn(req.encode(), data)
            self.assertNotIn(b'PRIVATE', data)
            self.assertFalse(self.created)
        self.assertTrue(all(row['attempts'] == 0 for row in self.audit()))
        self.assertEqual(self.request()[0], 200)

    def test_rejections_have_zero_dispatch(self):
        self.assertEqual(self.request(key="wrong")[0], 401)
        self.assertEqual(self.request(self.body(model="unknown"))[0], 400)
        self.assertEqual(self.request(self.body(metadata={}))[0], 400)
        self.assertEqual(self.request(self.body(temperature=0.5))[0], 400)
        self.assertFalse(self.created)
        self.assertTrue(all(row["attempts"] == 0 for row in self.audit()))

    def test_parameter_diagnostic_does_not_log_private_names_or_values(self):
        self.assertEqual(self.request(self.body(service_tier='PRIVATE_VALUE', PRIVATE_NAME='PRIVATE_VALUE'))[0], 400)
        row = self.audit()[0]
        self.assertIn('service_tier', row['parameter_keys'])
        self.assertEqual(row['unknown_parameter_count'], 1)
        self.assertNotIn('PRIVATE', json.dumps(row))
        self.assertEqual(row['attempts'], 0)
        self.assertFalse(self.created)

    def test_parameter_diagnostic_names_an_unknown_field_only_by_a_field_shaped_name(self):
        self.assertEqual(self.request(self.body(
            new_control={'PRIVATE_KEY': 'PRIVATE_VALUE'}, PRIVATE_NAME=1,
            **{'private name': 2, 'x' * 41: 3, '9lives': 4}))[0], 400)
        row = self.audit()[0]
        self.assertEqual(row['unknown_parameter_count'], 5)
        self.assertEqual(row['unknown_parameters'], ['new_control'])
        self.assertNotIn('PRIVATE', json.dumps(row))
        self.assertNotIn('private name', json.dumps(row))
        self.assertFalse(self.created)

    def test_a_refused_field_is_named_to_the_caller_in_the_apis_words(self):
        # Claude Code leaves `safeguards` out as soon as a refusal names it. Told only
        # the code, it sent the request three times more (2026-12-15).
        status, raw = self.request(self.body(safeguards=[{
            'type': 'dangerous_tool_use', 'classifier_context': {'PRIVATE_KEY': 'PRIVATE_VALUE'}}]))
        error = json.loads(raw)['error']
        self.assertEqual(status, 400)
        self.assertEqual(error['code'], 'unsupported_request_parameter')
        self.assertEqual(error['message'], 'safeguards: Extra inputs are not permitted')
        self.assertNotIn(b'PRIVATE', raw)
        self.assertEqual(self.audit()[0]['unknown_parameters'], ['safeguards'])
        self.assertEqual(self.audit()[0]['attempts'], 0)
        self.assertFalse(self.created)

    def test_every_refused_field_is_named_and_no_other_name_is_repeated(self):
        status, raw = self.request(self.body(
            service_tier='PRIVATE_VALUE', safeguards=[], PRIVATE_NAME=1, **{'private name': 2, 'x' * 41: 3}))
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)['error']['message'],
                         'safeguards: Extra inputs are not permitted; service_tier: Extra inputs are not permitted')
        self.assertNotIn(b'PRIVATE', raw)
        self.assertNotIn(b'private name', raw)
        self.assertNotIn(b'xxxx', raw)

    def test_a_refusal_with_no_field_to_name_keeps_its_code_as_the_message(self):
        for changes in ({'PRIVATE_NAME': 1}, {'temperature': 0.5}, {'model': 'unknown'}):
            status, raw = self.request(self.body(**changes))
            error = json.loads(raw)['error']
            self.assertEqual(status, 400, changes)
            self.assertEqual(error['message'], error['code'], changes)
            self.assertNotIn(b'PRIVATE', raw)
        self.assertFalse(self.created)

    def test_unsupported_thinking_audit_contains_only_safe_shape_enums(self):
        secret_values = ['PRIVATE_MODE', 'PRIVATE_DISPLAY', 'PRIVATE_KEY',
                         'PRIVATE_VALUE', 'PRIVATE_BUDGET', 'PRIVATE_BODY']
        invalid = [
            ({'type': secret_values[0], 'display': secret_values[1],
              secret_values[2]: secret_values[3], 'budget_tokens': secret_values[4]},
             {'shape': 'object', 'mode': 'other', 'display': 'other',
              'keys': ['budget_tokens', 'display', 'type'], 'unknown_key_count': 1}),
            ({'type': 'enabled', 'budget_tokens': secret_values[4]},
             {'shape': 'object', 'mode': 'enabled', 'display': 'absent',
              'keys': ['budget_tokens', 'type'], 'unknown_key_count': 0}),
            ({'type': [], 'display': {'PRIVATE_KEY': 'PRIVATE_VALUE'}},
             {'shape': 'object', 'mode': 'other', 'display': 'other',
              'keys': ['display', 'type'], 'unknown_key_count': 0}),
            ('PRIVATE_VALUE', {'shape': 'other'}),
        ]
        for index, (thinking, expected) in enumerate(invalid, 1):
            with self.subTest(index=index):
                status, raw = self.request(self.body(
                    thinking=thinking, messages=[{'role': 'user', 'content': secret_values[5]}]))
                self.assertEqual(status, 400)
                self.assertIn(b'unsupported_thinking_configuration', raw)
                record = self.audit(index)[-1]
                self.assertEqual(record['thinking'], expected)
                self.assertEqual(record['attempts'], 0)
                for value in secret_values:
                    self.assertNotIn(value, json.dumps(record) + raw.decode())
        self.assertFalse(self.created)
        self.assertEqual(self.server.accepted, 0)

    def test_invalid_initial_shapes_do_not_poison_the_session(self):
        invalid = [
            {"metadata": []},
            {"tools": {}},
            {"tools": [None]},
            {"tools": [{"name": "Read", "input_schema": {}, "description": 1}]},
            {"system": 7},
            {"system": [{"type": "text", "text": None}]},
            {"messages": ["invalid"]},
            {"messages": [{"role": "user", "content": [{"type": "text"}]}]},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assertEqual(self.request(self.body(**changes))[0], 400)
                self.assertEqual(self.created, [])
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(len(self.created), 1)

    def test_rejected_followup_preserves_healthy_session(self):
        self.assertEqual(self.request()[0], 200)
        session = self.created[0]
        session.reject = True
        self.assertEqual(self.request()[0], 400)
        self.assertFalse(session.failed)
        self.assertFalse(session.closed)
        session.reject = False
        self.assertEqual(self.request()[0], 200)
        self.assertEqual([r["attempts"] for r in self.audit(3)], [1, 0, 1])

    def test_json_terminal_usage_and_fresh_session_isolation(self):
        status, data = self.request()
        self.assertEqual(status, 200)
        reply = json.loads(data)
        self.assertEqual(reply["content"][0]["text"], "fixture")
        self.assertEqual(reply["usage"], {"input_tokens": 2, "output_tokens": 5})
        self.identity = str(uuid.uuid4())
        status, data = self.request(
            self.body(messages=[{"role": "user", "content": "other"}])
        )
        self.assertEqual(json.loads(data)["content"][0]["text"], "other")
        self.assertEqual(len(self.created), 2)
        self.assertNotEqual(self.created[0].directory, self.created[1].directory)
        self.assertEqual([r["attempts"] for r in self.audit(2)], [1, 1])

    def test_structured_failure_audits_observed_usage_without_success(self):
        def failure(session, body):
            (session.directory / "dispatch" / (str(uuid.uuid4()) + ".consumed.json")).write_text("{}")
            yield {"type": "message_start", "message": {
                "id": "schema-fixture", "type": "message", "role": "assistant",
                "model": body["model"], "content": [], "stop_reason": None,
                "usage": {"input_tokens": 7, "output_tokens": 0},
            }}
            yield {"type": "message_delta", "delta": {}, "usage": {"input_tokens": 7, "output_tokens": 11}}
            raise ContractError("native_structured_output_invalid_no_replay")
        for index, stream in enumerate((False, True), 1):
            self.identity = str(uuid.uuid4())
            with patch.object(FixtureSession, "request", failure):
                status, raw = self.request(self.body(stream=stream, output_config={"format": {"type": "json_schema", "schema": {"type": "object"}}}))
            self.assertEqual(status, 200 if stream else 400)
            expected = b"native_structured_output_invalid_no_replay" if stream else b"native_request_consumed_no_replay"
            self.assertIn(expected, raw)
            self.assertNotIn(b"message_stop", raw)
            record = self.audit(index)[-1]
            self.assertEqual(record["usage"], {"input_tokens": 7, "output_tokens": 11})
            self.assertEqual(record["attempts"], 1)
            self.assertFalse(record["complete"])
            self.assertNotEqual(record["status"], 200)

    def test_sse_has_one_terminal(self):
        status, data = self.request(self.body(stream=True))
        self.assertEqual(status, 200)
        self.assertEqual(data.count(b"event: message_stop"), 1)
        self.assertEqual(self.audit()[0]["usage"]["output_tokens"], 5)

    def test_fable_admin_test_default_temperature_json_and_sse(self):
        for stream in (False, True):
            self.identity = str(uuid.uuid4())
            status, data = self.request(self.body(
                model="claude-fable-5-1", temperature=1, stream=stream,
                system=[{"type": "text", "text": "Offline fixture.",
                         "cache_control": {"type": "ephemeral"}}],
            ))
            self.assertEqual(status, 200)
            if stream:
                self.assertEqual(data.count(b"event: message_stop"), 1)
            else:
                self.assertEqual(json.loads(data)["model"], "claude-fable-5-1")
        self.assertEqual([r["attempts"] for r in self.audit(2)], [1, 1])

    def test_management_pause_blocks_new_calls_but_preserves_inflight(self):
        self.release = threading.Event()
        result = []
        thread = threading.Thread(target=lambda: result.append(self.request()))
        thread.start()
        deadline = time.monotonic() + 2
        while not self.created and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.server.active_requests, 1)
        self.server.management_pause.touch()
        self.assertEqual(self.request()[0], 503)
        self.assertEqual(len(self.created), 1)
        self.release.set()
        thread.join(3)
        self.assertEqual(result[0][0], 200)
        self.assertEqual(self.audit()[0]["usage"]["output_tokens"], 5)
        deadline = time.monotonic() + 1
        while self.server.active_requests and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.server.active_requests, 0)

    def test_provider_refusal_is_terminal_without_retry_or_auth_latch(self):
        self.refusal = True
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.identity = str(uuid.uuid4())
                status, data = self.request(self.body(stream=stream))
                self.assertEqual(status, 200)
                if stream:
                    events = [
                        json.loads(line[5:])
                        for line in data.decode().splitlines()
                        if line.startswith("data:")
                    ]
                    self.assertEqual(events[-1], {"type": "message_stop"})
                    terminal = next(e for e in events if e["type"] == "message_delta")
                    self.assertEqual(terminal["delta"]["stop_reason"], "refusal")
                else:
                    reply = json.loads(data)
                    self.assertEqual(reply["stop_reason"], "refusal")
                    self.assertEqual(reply["content"], [])
                    self.assertEqual(reply["stop_details"]["category"], "cyber")
        rows = self.audit(2)
        self.assertTrue(all(r["complete"] and r["attempts"] == 1 for r in rows))
        self.assertTrue(all(r["usage"]["output_tokens"] == 0 for r in rows))
        self.assertFalse(self.server.latched)

    def test_incomplete_stream_is_never_success_or_retried(self):
        self.incomplete = True
        status, data = self.request(self.body(stream=True))
        self.assertEqual(status, 200)
        self.assertIn(b"event: error", data)
        self.assertNotIn(b"event: message_stop", data)
        row = self.audit()[0]
        self.assertEqual(row["attempts"], 1)
        self.assertFalse(row["complete"])
        self.assertEqual(row["status"], 502)
        self.assertEqual(self.request()[0], 400)
        self.assertEqual(len(self.created), 1)

    def test_incomplete_json_is_a_json_error_with_non_success_status(self):
        self.incomplete = True
        status, data = self.request()
        self.assertEqual(status, 400)
        self.assertIn(b"native_request_consumed_no_replay", data)
        self.assertEqual(self.audit()[0]["attempts"], 1)

    def test_consumed_preheader_failure_cannot_trigger_5xx_failover(self):
        self.fail_before_event = True
        for stream in (False, True):
            self.identity = str(uuid.uuid4())
            status, data = self.request(self.body(stream=stream))
            self.assertEqual(status, 400)
            self.assertIn(b"native_request_consumed_no_replay", data)
            self.assertEqual(self.request(self.body(stream=stream))[0], 400)
        rows = self.audit(4)
        self.assertEqual([row["attempts"] for row in rows], [1, 0, 1, 0])
        self.assertFalse(any(row["complete"] for row in rows))

    def test_rate_limit_retains_reset_without_replay_or_global_pause(self):
        self.server.pool.capacity = 10
        original = FixtureSession.request

        def rate_limited(session, body):
            iterator = original(session, body)
            next(iterator)  # Dispatch consumed, no downstream event committed.
            iterator.close()
            raise NativeRateLimit(body['model'], {
                'status':'rejected', 'rateLimitType':'seven_day', 'resetsAt':1793815200})
            yield

        for stream in (False, True):
            self.identity = str(uuid.uuid4())
            with patch.object(FixtureSession, 'request', rate_limited):
                status, data = self.request(self.body(stream=stream))
            self.assertEqual(status, 400)
            error = json.loads(data)['error']
            self.assertEqual(error['code'], 'native_request_consumed_no_replay')
            self.assertEqual(error['details'], {
                'upstream_type':'rate_limit_error', 'model':self.body()['model'],
                'rate_limit_type':'seven_day', 'reset_at':1793815200, 'no_replay':True})
            self.assertEqual(self.request(self.body(stream=stream))[0], 400)
        rows = self.audit(4)
        self.assertEqual([row['attempts'] for row in rows], [1, 0, 1, 0])
        self.assertEqual(rows[0]['native_error'], 'native_rate_limit')
        self.assertEqual(rows[0]['upstream_error']['reset_at'], 1793815200)
        self.assertFalse(self.server.latched)
        self.identity = str(uuid.uuid4())
        self.assertEqual(self.request(self.body(model='claude-fable-5-1'))[0], 200)

    def test_gateway_status_uses_this_consumed_grant_even_if_cli_reports_quota(self):
        def rejected(session, body):
            stream = original(session, body)
            next(stream)
            stream.close()
            receipt, = (session.directory / "dispatch").glob("*.consumed.json")
            grant = receipt.name.split(".")[0]
            receipt.write_text(json.dumps({"id": grant}))
            receipt.with_name(grant + ".gateway-error.json").write_text(
                json.dumps({"id": grant, "status": 502}))
            raise NativeRateLimit(body["model"])
            yield

        original = FixtureSession.request
        with patch.object(FixtureSession, "request", rejected):
            status, data = self.request()
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)["error"]["details"], {
            "upstream_type": "gateway_error", "upstream_status": 502, "no_replay": True})
        row, = self.audit(1)
        self.assertEqual((row["attempts"], row["native_error"]), (1, "native_upstream_gateway_error"))

    def test_unbilled_gateway_refusal_invites_the_same_request_but_a_timeout_does_not(self):
        def refused(status):
            def request(session, body):
                stream = original(session, body)
                next(stream)
                stream.close()
                receipt, = (session.directory / "dispatch").glob("*.consumed.json")
                grant = receipt.name.split(".")[0]
                receipt.write_text(json.dumps({"id": grant}))
                receipt.with_name(grant + ".gateway-error.json").write_text(
                    json.dumps({"id": grant, "status": status}))
                raise ContractError("native_turn_failed")
                yield
            return request

        original = FixtureSession.request
        self.server.pool.capacity = 10
        for turn, (status, proved, code, details) in enumerate((
                (503, True, "native_upstream_gateway_error", {"retry": "same_request"}),
                (503, False, "native_request_consumed_no_replay", {"no_replay": True}),
                (504, True, "native_request_consumed_no_replay", {"no_replay": True})), 1):
            self.identity = str(uuid.uuid4())
            with patch.object(FixtureSession, "request", refused(status)), \
                    patch("native_http.refused_unbilled", return_value=proved):
                http_status, data = self.request()
            error = json.loads(data)["error"]
            with self.subTest(status=status, proved=proved):
                self.assertEqual((http_status, error["code"]), (400, code))
                self.assertEqual(error["details"], {
                    "upstream_type": "gateway_error", "upstream_status": status, **details})
                self.assertTrue(error["message"].startswith(code + "："))
                row = self.audit(turn)[-1]
                self.assertEqual(row["native_error"], "native_upstream_gateway_error")
                self.assertEqual((row.get("retry_same_request"), row.get("no_replay")),
                                 (True, None) if "retry" in details else (None, True))

    def test_a_proved_gateway_refusal_goes_to_another_account_only_where_that_is_switched_on(self):
        original = FixtureSession.request
        self.server.pool.capacity = 10
        self.server.gateway_failover = True

        def refused(status, streamed=False):
            def request(session, body):
                stream = original(session, body)
                first = next(stream)
                stream.close()
                receipt, = (session.directory / "dispatch").glob("*.consumed.json")
                grant = receipt.name.split(".")[0]
                receipt.write_text(json.dumps({"id": grant}))
                receipt.with_name(grant + ".gateway-error.json").write_text(
                    json.dumps({"id": grant, "status": status}))
                if streamed:
                    yield first
                raise ContractError("native_turn_failed")
                yield
            return request

        for status, proved, expected, code in (
                (502, True, 503, "native_upstream_gateway_error"),
                (503, True, 503, "native_upstream_gateway_error"),
                (502, False, 400, "native_request_consumed_no_replay"),
                (504, True, 400, "native_request_consumed_no_replay")):
            self.identity = str(uuid.uuid4())
            with self.subTest(status=status, proved=proved), \
                    patch.object(FixtureSession, "request", refused(status)), \
                    patch("native_http.refused_unbilled", return_value=proved):
                http_status, data = self.request()
                error = json.loads(data)["error"]
                self.assertEqual((http_status, error["code"]), (expected, code))
                self.assertEqual(error["details"], {
                    "upstream_type": "gateway_error", "upstream_status": status,
                    **({"unbilled": True, "retry": "same_request"} if expected == 503 else {"no_replay": True})})
                row = self.audit(1)[-1]
                self.assertEqual((row["status"], row["attempts"], row.get("gateway_failover")),
                                 (expected, 1, True if expected == 503 else None))
                self.assertNotIn("refusal_hold_seconds", row)  # it says nothing about the account
        # Once the caller has any of the answer, nothing is said after the 200.
        self.identity = str(uuid.uuid4())
        with patch.object(FixtureSession, "request", refused(502, streamed=True)), \
                patch("native_http.refused_unbilled", return_value=True):
            http_status, data = self.request({**self.body(), "stream": True})
        self.assertEqual(http_status, 200)
        self.assertNotIn(b"same_request", data)

    def test_refusal_messages_keep_the_code_and_say_what_to_do(self):
        def consumed(session, body):
            raise RequestRejected("request_already_consumed")
            yield

        with patch.object(FixtureSession, "request", consumed):
            error = json.loads(self.request()[1])["error"]
        self.assertEqual(error["code"], "request_already_consumed")
        self.assertRegex(error["message"], "^request_already_consumed：.*新会话")
        self.identity = str(uuid.uuid4())

        def busy(session, body):
            raise RequestRejected("session_busy")
            yield

        with patch.object(FixtureSession, "request", busy):
            error = json.loads(self.request()[1])["error"]
        self.assertEqual(error["message"], error["code"])

    def test_previously_claimed_request_stops_sub_failover_without_a_second_attempt(self):
        def duplicate(session, body):
            raise RequestRejected("native_request_consumed_no_replay")
            yield

        with patch.object(FixtureSession, "request", duplicate):
            status, data = self.request()
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)["error"]["details"], {"no_replay": True})
        self.assertEqual(self.audit(1)[0]["attempts"], 0)

    def test_native_limit_without_dispatch_does_not_claim_a_consumed_request(self):
        def rejected(session, body):
            raise NativeRateLimit(body['model'])
            yield

        with patch.object(FixtureSession, 'request', rejected):
            status, data = self.request()
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(data)['error']['code'], 'native_rate_limit')
        self.assertEqual(self.audit()[0]['attempts'], 0)
        self.assertNotIn(b'no_replay', data)

    def test_exhausted_canary_does_not_count_previous_dispatches(self):
        self.server.max_requests = 1
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request()[0], 429)
        rows = self.audit(2)
        self.assertEqual([row["attempts"] for row in rows], [1, 0])

    def test_revocation_after_dispatch_keeps_the_cause_and_no_replay(self):
        self.fail_before_event = True
        original = FixtureSession.request

        def revoked(session, body):
            try:
                yield from original(session, body)
            except ContractError:
                self.health.revoked = True
                raise

        with patch.object(FixtureSession, 'request', revoked):
            status, data = self.request()
        self.assertEqual(status, 400)
        self.assertIn(b'device_revoked', data)
        row = self.audit()[0]
        self.assertEqual(row['attempts'], 1)
        self.assertEqual(row['native_error'], 'native_stream_incomplete')
        self.assertTrue(row['no_replay'])
        self.assertTrue(self.server.latched)
        self.health.revoked = False
        self.assertEqual(self.request()[0], 503)
        self.assertEqual(len(self.created), 1)

    def test_revocation_persists_and_does_not_auto_recover(self):
        self.health.revoked = True
        self.assertEqual(self.request()[0], 503)
        self.health.revoked = False
        self.assertEqual(self.request()[0], 503)
        self.assertTrue((self.root / "auth-latch.json").exists())
        self.assertFalse(self.created)

    def test_session_guard_errors_are_terminal_without_account_failover(self):
        codes = ('native_pending_tools_no_branch', 'native_session_evidence_unknown',
                 'native_channel_evidence_unknown', 'native_channel_ambiguous',
                 'native_channel_collision', 'native_session_failed_no_replay')
        for code in codes:
            with self.subTest(code=code), patch.object(self.server.pool, 'lease',
                                                      side_effect=ContractError(code)):
                status, raw = self.request()
                self.assertEqual(status, 400)
                self.assertIn(code.encode(), raw)
                self.assertFalse(self.created)
                self.assertEqual(self.audit()[-1]['attempts'], 0)

    def test_disconnect_drains_terminal_and_keeps_one_lease(self):
        # The busy check below must answer at once rather than wait for this turn.
        self.server.admission_wait_seconds = 0
        self.release = threading.Event()
        raw = json.dumps(self.body(stream=True)).encode()
        sock = socket.create_connection(self.server.server_address, timeout=3)
        sock.sendall(
            b"POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer "
            + b"k" * 40
            + b"\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(raw)).encode()
            + b"\r\n\r\n"
            + raw
        )
        received = b""
        while b"event: message_start" not in received:
            chunk = sock.recv(4096)
            self.assertTrue(chunk, "connection ended before the fixture stream began")
            received += chunk
        self.assertEqual(self.request()[0], 429)
        self.assertEqual(len(self.created), 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        self.release.set()
        deadline = time.monotonic() + 2
        while len(self.audit()) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        row = next(r for r in self.audit() if r["attempts"] == 1)
        self.assertTrue(row["complete"])
        self.assertEqual(row["status"], 499)
        self.assertEqual(row["usage"]["output_tokens"], 5)
        self.assertFalse(self.created[0].failed, "a drained terminal must retain its checkpoint")
        self.assertTrue(self.created[0].closed)


if __name__ == "__main__":
    unittest.main()
