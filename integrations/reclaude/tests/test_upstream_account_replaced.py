"""The provider replaces the account behind a seat; conversations must move on without it.

ReClaude takes a seat's underlying account out of service and replaces it itself
("当前绑定账号暂不可用，系统将自动处理"). The device and login stay valid, so nothing
is revoked. Two things follow. While the account is out, the seat must refuse
before it starts anything, so a pool continues each conversation on another
seat, and scheduling must stop. And once another account is in place, thinking
the old account signed is as foreign as another seat's: the genuine client says
so itself ("Claude can't use thinking from another organization").
"""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import management_agent as agent
from management import ManagementError
from native_bridge_session import account_organization, signature, history_shape
import native_bridge_session as bridge
import test_management as management_fixtures
import test_native_configuration_channels as fixtures
import test_native_health as health_fixtures


def write_profile(profile, organization):
    profile.mkdir(parents=True, exist_ok=True)
    (profile / '.claude.json').write_text(json.dumps(
        {'oauthAccount': {'accountUuid': 'synthetic-user', 'organizationUuid': organization, 'emailAddress': 'never-kept@example.invalid'},
         'padding': str(uuid.uuid4())}))


THINKING = [{'type': 'thinking', 'thinking': 'mine', 'signature': 'signed-here'},
            {'type': 'text', 'text': 'the answer'}]


class Conversation(unittest.TestCase):
    setUp = fixtures.ChannelTests.setUp
    tearDown = fixtures.ChannelTests.tearDown
    new_pool = fixtures.ChannelTests.new_pool
    completed = fixtures.ChannelTests.completed

    def first_turn(self, organization='AAAA-1111'):
        write_profile(self.root / 'profile', organization)
        with self.pool.lease('tenant', self.body) as session:
            history = self.completed(session, self.body, content=THINKING)
            directory = session.directory
        return directory, {**self.body, 'messages': history + [{'role': 'user', 'content': 'next'}]}

    def test_only_a_digest_of_the_organization_is_kept_and_it_follows_the_profile(self):
        profile = self.root / 'profile'
        self.assertIsNone(account_organization(profile))
        self.assertIsNone(account_organization(None))
        write_profile(profile, 'AAAA-1111')
        first = account_organization(profile)
        self.assertRegex(first, r'^[0-9a-f]{16}$')
        self.assertEqual(first, account_organization(profile))
        write_profile(profile, 'aaaa-1111')  # the same organization, written differently
        self.assertEqual(account_organization(profile), first)
        write_profile(profile, 'BBBB-2222')
        self.assertNotEqual(account_organization(profile), first)

    def test_a_turn_records_its_organization_beside_the_checkpoint(self):
        directory, _ = self.first_turn()
        recorded = json.loads((directory / 'organization.safe.json').read_text())
        self.assertEqual(recorded, {'organization': account_organization(self.root / 'profile')})
        self.assertNotIn('AAAA', json.dumps(recorded))
        self.assertNotIn('organization', json.loads((directory / 'continuation.json').read_text()))

    def test_the_same_account_resumes_its_own_transcript(self):
        _, follow = self.first_turn()
        with self.pool.lease('tenant', follow) as session:
            self.assertFalse(session.organization_changed())
            self.assertIsNone(session.continuation_import(follow))

    def test_transient_half_written_profile_recovers_on_retry_without_false_account_change(self):
        _, follow = self.first_turn()
        cfg = self.root / 'profile' / '.claude.json'
        saved = cfg.read_bytes()
        cfg.write_bytes(b'{half-written')
        calls = {'n': 0}
        real_sleep = bridge.time.sleep

        def restore_on_retry(seconds):
            calls['n'] += 1
            cfg.write_bytes(saved)
            real_sleep(0)

        with patch.object(bridge.time, 'sleep', side_effect=restore_on_retry):
            with self.pool.lease('tenant', follow) as session:
                self.assertFalse(session.organization_changed())
                self.assertIsNone(session.continuation_import(follow))
        self.assertGreaterEqual(calls['n'], 1)

    def test_unknown_account_keeps_checkpoint_until_identity_recovers(self):
        directory, follow = self.first_turn()
        checkpoint = directory / 'continuation.json'
        before = checkpoint.read_bytes()
        cfg = self.root / 'profile' / '.claude.json'
        saved = cfg.read_bytes()
        for broken in (b'{half-written', b'{"oauthAccount":{"organizationUuid":"AAAA-1111"}}', None):
            if broken is None:
                cfg.unlink()
            else:
                cfg.write_bytes(broken)
            with self.pool.lease('tenant', follow) as session:
                with self.assertRaisesRegex(bridge.RequestRejected, "native_identity_not_ready"):
                    session.continuation_import(follow)
                self.assertEqual(checkpoint.read_bytes(), before)
        cfg.write_bytes(saved)
        with self.pool.lease('tenant', follow) as session:
            self.assertIsNone(session.continuation_import(follow))
            cfg.unlink()
            with patch.object(bridge.time, 'sleep', side_effect=lambda _: cfg.write_bytes(saved)) as retry:
                self.assertFalse(session.organization_changed())
                retry.assert_called_once()

    def test_a_replaced_account_continues_from_the_callers_history_without_old_thinking(self):
        _, follow = self.first_turn()
        write_profile(self.root / 'profile', 'BBBB-2222')
        for restart in (False, True):
            if restart:  # the same holds for a conversation restored after a worker restart
                self.pool.close()
                self.pool = self.new_pool()
            with self.subTest(restart=restart), self.pool.lease('tenant', follow) as session:
                self.assertTrue(session.organization_changed())
                prefix, tail = session.continuation_import(follow)
                self.assertEqual(tail, [{'type': 'text', 'text': 'next'}])
                own = set() if session.organization_changed() else {
                    signature(m) for m in history_shape(session.history) if m['role'] == 'assistant'}
                imported = bridge.without_foreign_thinking(prefix, own, signature)
                self.assertEqual([b['type'] for b in imported[-1]['content']], ['text'])

    def test_a_tool_loop_also_moves_to_the_new_account_with_its_tool_graph(self):
        write_profile(self.root / 'profile', 'AAAA-1111')
        call = [{'type': 'thinking', 'thinking': 'mine', 'signature': 'signed-here'},
                {'type': 'tool_use', 'id': 'toolu_1', 'name': 'Read', 'input': {}}]
        body = {**self.body, 'tools': [{'name': 'Read', 'description': 'read', 'input_schema': {'type': 'object'}}]}
        with self.pool.lease('tenant', body) as session:
            history = self.completed(session, body, content=call, pending={'toolu_1'})
        follow = {**body, 'messages': history + [{'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': 'done'}]}]}
        write_profile(self.root / 'profile', 'BBBB-2222')
        with self.pool.lease('tenant', follow) as session:
            prefix, tail = session.continuation_import(follow)
            self.assertEqual([b['type'] for b in tail], ['tool_result'])
            imported = bridge.without_foreign_thinking(prefix, set(), signature)
            self.assertEqual([b['type'] for b in imported[-1]['content']], ['tool_use'])

    def test_a_conversation_from_before_this_record_is_left_as_it_was(self):
        directory, follow = self.first_turn()
        (directory / 'organization.safe.json').unlink()
        checkpoint = directory / 'continuation.json'
        state = json.loads(checkpoint.read_bytes())
        state.pop('thinking_account', None)
        state.pop('issued_thinking', None)
        checkpoint.write_text(json.dumps(state))
        write_profile(self.root / 'profile', 'BBBB-2222')
        self.pool.close()
        self.pool = self.new_pool()
        with self.pool.lease('tenant', follow) as session:
            self.assertFalse(session.organization_changed())
            self.assertIsNone(session.continuation_import(follow))


class Health(unittest.TestCase):
    def setUp(self):
        self.f = health_fixtures.NativeHealthTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)

    def refuse(self, code, status=403):
        state = self.f.state
        state["identities"]["claude"]["last_error"] = {
            "kind": "account_sync_failed", "at_ms": state["daemon"]["started_at_ms"] + 1000,
            "detail": f"sync current account: unexpected status {status}: " + json.dumps(
                {"error": {"code": code, "status": status, "message": "当前绑定账号暂不可用，系统将自动处理，请稍后重试"}})}
        self.f.write_state()
        return self.f.health.failed_health_checks()

    def test_an_account_taken_out_of_service_is_named_and_is_not_a_revocation(self):
        self.assertEqual(self.refuse("account_banned"), ["native_account_unavailable"])
        self.assertEqual(self.refuse("account_needs_review"), ["native_account_needs_review"])
        self.assertFalse(self.f.health.authorization_revoked())

    def test_any_other_refusal_stays_a_plain_identity_error(self):
        self.assertEqual(self.refuse("permission_denied"), ["native_identity_error"])
        self.assertEqual(self.refuse("account_banned", status=429), ["native_identity_error"])


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.f = management_fixtures.ManagementTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.manager = self.f.manager

    def healthy(self, reading_ms=None):
        self.f.r.update(failed_checks=[], http_ready=True, launch_backoff={"failures": 0},
                        plan_usage={"sync": {"last_success_at_ms": reading_ms}})

    def test_a_banned_account_stops_scheduling_like_one_under_review(self):
        self.f.r.update(failed_checks=["native_account_unavailable"], http_ready=False, account={"org": "a" * 16})
        result = self.manager.refresh()
        self.assertFalse(result["sub"]["schedulable"])
        evidence = json.loads((self.manager.root / "account-review.json").read_text())
        self.assertEqual(evidence["reason"], "account_unavailable")
        swap = result["upstream_swap"]
        self.assertEqual((swap["active"], swap["count"]), (True, 1))
        self.assertIsInstance(swap["since_ms"], int)
        since = swap["since_ms"]
        again = self.manager.refresh()["upstream_swap"]
        self.assertEqual((again["since_ms"], again["count"]), (since, 1))  # one event, not one per look

    def test_an_unanswered_sync_cannot_end_an_account_hold(self):
        self.f.config["auto_resume_after_swap"] = True
        self.f.r.update(failed_checks=["native_account_unavailable"], http_ready=False)
        first = self.manager.refresh()["upstream_swap"]
        self.healthy(reading_ms=int(time.time() * 1000) + 60000)
        self.f.r.update(failed_checks=["native_unavailable", "native_identity_error"], account_sync="retrying")
        fresh = management_fixtures.Manager(self.f.config, self.f.call)
        self.assertEqual(fresh.refresh()["upstream_swap"], first)
        self.f.r.pop("account_sync")  # Some agents report only the failed checks.
        self.assertEqual(fresh.refresh()["upstream_swap"], first)
        self.f.r.update(failed_checks=["native_account_unavailable"], http_ready=False)
        again = fresh.refresh()["upstream_swap"]
        self.assertEqual(again["since_ms"], first["since_ms"])
        self.assertEqual(again["count"], 1)
        self.assertNotIn(("sub", "resume"), self.f.calls)
        self.assertNotIn("upstream_account_available", (self.manager.root / "audit.jsonl").read_text())

    def test_uncertain_or_inactive_runtime_does_not_report_recovery(self):
        self.f.r.update(failed_checks=["native_account_needs_review"], http_ready=False)
        first = self.manager.refresh()["upstream_swap"]
        original = dict(self.f.r, failed_checks=[], http_ready=True)
        for change in (dict(http_ready=False), dict(failed_checks=None), dict(ok=False),
                       dict(revoked=True), dict(auth_latched=True), dict(container_running=False),
                       dict(http_active=False), dict(account_sync="unanswered")):
            with self.subTest(change=change):
                self.f.r.update(original, **change)
                self.assertEqual(self.manager.refresh()["upstream_swap"], first)
        self.f.r.pop("account_sync")
        self.f.r.update(original)
        self.assertFalse(self.manager.refresh()["upstream_swap"]["active"])

    def test_the_end_of_a_replacement_is_recorded_and_scheduling_stays_paused_by_default(self):
        self.f.r.update(failed_checks=["native_account_needs_review"], http_ready=False, account={"org": "a" * 16})
        self.manager.refresh()
        self.healthy(reading_ms=int(time.time() * 1000) + 60000)
        self.f.r["account"] = {"org": "b" * 16}
        self.manager.cached = None
        result = self.manager.refresh()
        swap = result["upstream_swap"]
        self.assertEqual((swap["active"], swap["replaced"], swap["count"]), (False, True, 1))
        self.assertIs(result["sub"]["schedulable"], False)
        self.assertNotIn(("sub", "resume"), self.f.calls)
        self.assertTrue((self.manager.root / "account-review.json").exists())
        # A manager started later still knows what happened.
        fresh = management_fixtures.Manager(self.f.config, self.f.call).refresh()["upstream_swap"]
        self.assertEqual((fresh["active"], fresh["count"]), (False, 1))

    def resume_case(self, **changes):
        self.f.config["auto_resume_after_swap"] = True
        self.f.r.update(failed_checks=["native_account_unavailable"], http_ready=False)
        self.manager.refresh()
        self.healthy(reading_ms=int(time.time() * 1000) + 60000)
        self.f.r.update(changes)
        self.manager.cached = None
        self.f.calls.clear()
        return self.manager.refresh()

    def test_opted_in_scheduling_returns_after_a_reading_with_the_new_account_and_an_exit_check(self):
        result = self.resume_case()
        self.assertTrue(result["sub"]["schedulable"])
        actions = [c for c in self.f.calls if c[1] != "status"]
        self.assertEqual(actions, [("runtime", "verify_exit"), ("sub", "resume")])
        self.assertFalse((self.manager.root / "account-review.json").exists())
        self.assertEqual(len(list(self.manager.root.glob("account-review.*.json"))), 1)

    def test_no_reading_since_the_replacement_a_launch_pause_or_a_failed_exit_keeps_it_paused(self):
        for changes in ({"plan_usage": {"sync": {"last_success_at_ms": 5}}},
                        {"plan_usage": None},
                        {"launch_backoff": {"failures": 2}},
                        {"http_ready": False}):
            with self.subTest(changes=changes):
                self.setUp()
                self.assertIs(self.resume_case(**changes)["sub"]["schedulable"], False)
                self.assertNotIn(("sub", "resume"), self.f.calls)
        self.setUp()
        self.f.fail = ("runtime", "verify_exit")
        self.assertIs(self.resume_case()["sub"]["schedulable"], False)

    def test_an_operators_own_pause_is_never_resumed(self):
        self.f.config["auto_resume_after_swap"] = True
        self.f.action("pause_schedule")
        self.healthy(reading_ms=int(time.time() * 1000) + 60000)
        self.manager.cached = None
        self.assertIs(self.manager.refresh()["sub"]["schedulable"], False)


class AgentAccount(unittest.TestCase):
    def test_status_names_the_plan_and_a_digest_never_the_address_or_a_token(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / '.rec/claude/accounts/7/config'
            write_profile(profile, 'AAAA-1111')
            (profile / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {
                'accessToken': 'secret-token', 'subscriptionType': 'max', 'rateLimitTier': 'default_claude_max_20x'}}))
            found = agent.account({'home': directory, 'binding': 7})
            self.assertEqual((found['subscription'], found['tier']), ('max', 'default_claude_max_20x'))
            self.assertRegex(found['org'], r'^[0-9a-f]{16}$')
            self.assertNotIn('secret', json.dumps(found))
            self.assertNotIn('example.invalid', json.dumps(found))
            self.assertIsNone(agent.account({'home': directory, 'binding': 8}))


if __name__ == '__main__':
    unittest.main()
