"""No live accounts, provider requests, proxies or CLI processes."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import native_bridge_session as native
from management_server import early_refresh
from native_channel_policy import Channel, Snapshot, logical_key, request_identity, select_channel
from native_http import first_upstream_error
from native_tool_handoff import given_results, accompanying_words
import test_native_health as health
import test_native_configuration_channels as fixtures
from native_channel_store import read_json, write_json


class ImportedResults(unittest.TestCase):
    def setUp(self):
        self.body = {"model": "opus", "max_tokens": 64, "messages": [
            {"role": "user", "content": "begin"},
            {"role": "assistant", "content": "old note"},
            {"role": "user", "content": "clock"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tool_a", "name": "clock", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tool_a", "content": "10"}]}]}
        scope = logical_key("tenant", "test")
        h = native.history_shape(self.body["messages"])
        req = native.signature(h)
        previous = Channel(scope, request_identity(scope, self.body, native),
                           "failed", len(h), req, False)
        given = given_results(h[-1], native.signature)
        words = accompanying_words(h, native.signature)
        self.snapshot = Snapshot(scope, (previous,), frozenset({req}), True, 0,
                                 abandoned=frozenset({scope}), abandoned_requests=frozenset({req}),
                                 taken_results=frozenset({given}), taken_turns=frozenset({(given, words)}))
        self.rewrite = copy.deepcopy(self.body)
        self.rewrite["messages"][1]["content"] = "updated note"

    def choose(self, body):
        return select_channel("tenant", body, self.snapshot, native=native,
                              session_identity=lambda _: "test", allow_history_import=True)

    def test_old_result_survives_earlier_rewrite(self):
        self.assertEqual(self.choose(self.body).code, "native_request_consumed_no_replay")
        self.assertEqual(self.choose(self.rewrite).admission_reason, "imported_tool_turn_taken")
        self.rewrite["messages"][-1]["content"].append({"type": "text", "text": " "})
        self.assertEqual(self.choose(self.rewrite).action, "reject")

    def test_import_claim_survives_a_pool_restart_and_stays_tenant_local(self):
        case = fixtures.ChannelTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        body = {**case.body, **self.body}
        rewrite = {**case.body, **self.rewrite}
        with case.pool.lease("tenant", body) as session:
            session.history = body["messages"]
            session.caller_request_sha = native.signature(native.history_shape(session.history))
            session.dispatch_process = Mock()
            session.dispatch_process.poll.return_value = None
            dispatch = session.directory / "dispatch"
            dispatch.mkdir(exist_ok=True)
            session.authorize_dispatch()
            session.dispatch_process = None
            grant = read_json(dispatch / "grant.json")
            write_json(dispatch / (grant["id"] + ".consumed.json"), grant)
            session.failed = True
            session.checkpoint("failed")
            session.close()
        case.pool.close()
        case.pool = case.new_pool()
        with self.assertRaisesRegex(native.ContractError, "consumed_no_replay"):
            with case.pool.lease("tenant", rewrite):
                self.fail("duplicate imported result")
        with case.pool.lease("other", rewrite) as other:
            self.assertNotEqual(other.directory, session.directory)
        self.assertEqual(len(list(dispatch.glob("*.consumed.json"))), 1)

    def test_real_new_result_and_new_words_still_work(self):
        result = self.rewrite["messages"][-1]["content"][0]
        result["content"] = "11"
        self.assertEqual(self.choose(self.rewrite).action, "create")
        result["content"] = "10"
        self.rewrite["messages"][-1]["content"].append({"type": "text", "text": "also date"})
        self.assertEqual(self.choose(self.rewrite).action, "create")


class ReviewEvent(unittest.TestCase):
    setUp = health.NativeHealthTests.setUp
    tearDown = health.NativeHealthTests.tearDown
    write_state = health.NativeHealthTests.write_state
    review = "2026-10-30 22:41:21.123 reclaude event: account-review-required\n"

    def test_signal_before_sync_and_before_grant(self):
        self.assertFalse(self.health.dispatch_blocked())
        self.log.write_text(self.review)
        self.assertEqual(self.health.failed_health_checks(), ["native_account_needs_review"])
        self.assertFalse(self.health.authorization_revoked())
        proxy = Mock()
        proxy.poll.return_value = None
        session = SimpleNamespace(dispatch_proxy=True, dispatch_process=proxy,
                                  dispatch_blocked=self.health.dispatch_blocked)
        with self.assertRaisesRegex(native.ContractError, "native_account_not_ready_no_dispatch"):
            native.Session.authorize_dispatch(session)
        self.assertFalse(hasattr(session, "last_grant_id"))
        self.log.write_text(self.review + self.review.replace("review-required", "banned"))
        self.assertEqual(self.health.failed_health_checks(), ["native_account_unavailable"])

    def test_explicit_replacement_only_for_own_binding(self):
        switch = "2026-10-30 22:43:21.123 reclaude account sync: the account behind binding #123 changed (a -> b)\n"
        self.log.write_text(self.review + switch.replace("#123", "#124"))
        self.assertTrue(self.health.dispatch_blocked())
        self.log.write_text(self.review + switch)
        self.assertFalse(self.health.dispatch_blocked())
        self.assertEqual(self.health.failed_health_checks(), [])

    def test_previous_lifetime_and_untrusted_text(self):
        self.log.write_text(self.review.replace("22:41", "20:15") +
                            self.review.replace("reclaude event:", "message reclaude event:"))
        self.assertFalse(self.health.dispatch_blocked())
        self.assertEqual(self.health.failed_health_checks(), [])


class SafeEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_first_http_error_is_bound_to_a_spent_grant(self):
        receipt = self.root / "a.consumed.json"
        receipt.write_text(json.dumps(dict(id="a", at_ms=123)))
        mark = self.root / "a.first-error.json"
        for value in ({}, dict(id="b", phase="http", status=403),
                      dict(id="a", phase="http", status=True),
                      dict(id="a", phase="private text", status=503)):
            mark.write_text(json.dumps(value))
            self.assertIsNone(first_upstream_error({receipt}))
        mark.write_text(json.dumps(dict(id="a", phase="http", status=403, message="sensitive")))
        second = self.root / "b.consumed.json"
        second.write_text(json.dumps(dict(id="b", at_ms=140)))
        (self.root / "b.first-error.json").write_text(json.dumps(dict(id="b", phase="transport", status=0)))
        self.assertEqual(first_upstream_error({second, receipt}), {"status": 403, "phase": "http"})
        mark.unlink()
        mark.symlink_to(receipt)
        self.assertIsNone(first_upstream_error({receipt}))

    def test_only_fresh_verified_negative_pair_wakes_authenticated_read(self):
        links = self.root / "links"
        cached = dict(sub={"schedulable": True}, runtime={"http_ready": True}, observed_at=98)
        manager = SimpleNamespace(cached=cached, recovery=SimpleNamespace(
            policy_for_seat=lambda: {"links": links, "sub_account": 1}))
        self.assertFalse(early_refresh(manager, 100))
        for updates, expected in [({}, True), ({"a": 0}, False), ({"verified": False}, False),
                                  ({"b": 200}, False), ({"at": 97}, False), ({"at": 101}, False)]:
            row = dict(a=503, b=503, verified=True, armed=True, at=99)
            links.write_text(json.dumps({"seats": {"1": {**row, **updates}}}))
            self.assertEqual(early_refresh(manager, 100), expected)
            self.assertFalse(early_refresh(manager, 140))
