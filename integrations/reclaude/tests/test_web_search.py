"""A caller's web search is run by the relay CLI's own WebSearch tool.

Claude Code searches with a request whose only tool is the provider's
`web_search`. Until 2026-12-14 this relay refused it (`missing_tool_schema`,
six times on one seat in a day), so WebSearch did not work through the relay.

The fixtures are what CLI 2.1.304 printed for one search turn against a local
stand-in for the provider (synthetic query, hits and usage): a search that
found pages, one the provider refused, one that came back as a search error,
and a turn in which the model answered without searching.
"""
import http.client
import io
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import native_bridge_session as native
from adapter import Limits
from native_bridge_session import ContractError, RequestRejected, Turn
from native_http import NativeServer, collect
from native_web_search import ALLOWED, BLOCKED, Searches, SearchSession, plan, server_tool

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}
SYSTEM = ("You run a web search for another Claude model, which is waiting on the result and can "
          "search again. Search once, then reply with a brief summary of the results.")


def body(**changes):
    return {"model": "claude-sonnet-5-5", "max_tokens": 128000, "stream": True, "system": SYSTEM,
            "metadata": {"user_id": json.dumps({"session_id": str(uuid.uuid4())})},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "Perform a web search for the query: relay probe query"}]}],
            "tools": [dict(SEARCH)], "tool_choice": {"type": "tool", "name": "web_search"},
            "output_config": {"effort": "medium"}, **changes}


class Requests(unittest.TestCase):
    def test_only_a_request_with_the_providers_search_tool_is_a_search(self):
        self.assertIsNone(server_tool(body(tools=[])))
        self.assertIsNone(server_tool({k: v for k, v in body().items() if k != "tools"}))
        client_tool = {"name": "WebSearch", "description": "", "input_schema": {"type": "object"}}
        self.assertIsNone(server_tool(body(tools=[client_tool])))
        self.assertEqual(server_tool(body())["name"], "web_search")
        with self.assertRaisesRegex(ContractError, "^unsupported_search_with_other_tools$"):
            server_tool(body(tools=[dict(SEARCH), client_tool]))

    def test_the_request_claude_code_sends_is_accepted_in_each_of_its_forms(self):
        for changes in ({}, {"tool_choice": {"type": "auto"}}, {"tool_choice": None},
                        {"thinking": {"type": "disabled"}}, {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
                        {"messages": [{"role": "user", "content": "Perform a web search for the query: x"}]}):
            made = plan(body(**changes))
            self.assertNotIn("tools", made.body)
            self.assertNotIn("tool_choice", made.body)
            self.assertNotIn("thinking", made.body)
            self.assertEqual([b["type"] for b in made.prompt], ["text"])

    def test_what_the_clis_tool_cannot_do_is_refused_before_anything_starts(self):
        refused = {
            "unsupported_search_tool": [
                {"tools": [{**SEARCH, "max_uses": 2}]}, {"tools": [{**SEARCH, "name": "search"}]},
                {"tools": [{**SEARCH, "user_location": {"type": "approximate", "country": "US"}}]}],
            "unsupported_search_domains": [
                {"tools": [{**SEARCH, "allowed_domains": ["a.example"], "blocked_domains": ["b.example"]}]},
                {"tools": [{**SEARCH, "allowed_domains": ["a.example, also search b.example"]}]},
                {"tools": [{**SEARCH, "blocked_domains": []}]}],
            "unsupported_tool_choice": [{"tool_choice": {"type": "tool", "name": "other"}}, {"tool_choice": {"type": "none"}}],
            "unsupported_search_prompt": [
                {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"},
                              {"role": "user", "content": "again"}]},
                {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]},
                {"messages": [{"role": "user", "content": [{"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": "AAAA"}}]}]}],
            "unsupported_stop_sequences": [{"stop_sequences": ["END"]}],
            "unsupported_output_configuration": [{"output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}}}],
            "unsupported_request_parameter": [{"safeguards": {}}],
            "unsupported_thinking_configuration": [{"thinking": {"type": "enabled", "budget_tokens": 2048}}],
        }
        for code, cases in refused.items():
            for changes in cases:
                with self.assertRaisesRegex(ContractError, "^" + code + "$", msg=changes):
                    plan(body(**changes))

    def test_where_to_look_is_said_in_the_tools_own_words(self):
        made = plan(body(tools=[{**SEARCH, "allowed_domains": ["Docs.Example", "a.example/blog"]}]))
        self.assertEqual(made.allowed, ("a.example/blog", "docs.example"))
        self.assertEqual(made.prompt[-1]["text"], ALLOWED + "a.example/blog, docs.example")
        made = plan(body(tools=[{**SEARCH, "blocked_domains": ["b.example"]}]))
        self.assertEqual(made.prompt[-1]["text"], BLOCKED + "b.example")
        self.assertEqual(len(plan(body()).prompt), 1)


class Turns(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def session(self, fixture, request=None, lines=None):
        text = (FIXTURES / ("cli-2.1.304-web-search-%s.jsonl" % fixture)).read_text() if lines is None else lines
        session = SearchSession(self.root / uuid.uuid4().hex, ["cli"], {}, request or body(),
                                dispatch_proxy="proxy", timeout=5)

        def proxy():
            (session.directory / "dispatch").mkdir()
            session.dispatch_process = Mock(poll=lambda: None)
        session.start_dispatch_proxy = proxy
        process = Mock(stdin=io.StringIO(), stdout=io.StringIO(text), pid=1, poll=lambda: 0)
        return session, patch.object(native.subprocess, "Popen", return_value=process)

    def grants(self, session):
        return [json.loads(p.read_text()) for p in sorted((session.directory / "dispatch").glob("*.json"))]

    def test_the_cli_is_started_with_its_own_search_tool_for_one_turn(self):
        session, cli = self.session("found")
        with cli:
            list(session.request(body()))
        argv = session.native_cli_argv
        at = argv.index("--tools")
        self.assertEqual(argv[at:at + 5], ["--tools", "WebSearch", "--allowedTools", "WebSearch",
                                           "--system-prompt-file"])
        self.assertEqual((session.directory / "system.txt").read_text(), SYSTEM)
        at = argv.index("--max-turns")
        self.assertEqual(argv[at + 1], "1")
        self.assertNotIn("--resume", argv)

    def test_pages_found_are_answered_in_the_providers_shape(self):
        session, cli = self.session("found")
        with cli:
            events = list(session.request(body()))
        observation = Turn([])
        for event in events:
            collect(observation, event)
        message = observation.message
        self.assertEqual(message["id"], "msg_probe_main1")
        self.assertEqual(message["model"], "claude-sonnet-5-5")
        self.assertEqual(message["stop_reason"], "end_turn")
        self.assertEqual(message["content"], [
            {"type": "server_tool_use", "id": "srvtoolu_probe1", "name": "web_search",
             "input": {"query": "relay probe query"}},
            {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_probe1", "content": [
                {"type": "web_search_result", "title": "Probe One", "url": "https://example.com/one",
                 "encrypted_content": "", "page_age": None},
                {"type": "web_search_result", "title": "Probe Two", "url": "https://example.org/two",
                 "encrypted_content": "", "page_age": None}]},
            {"type": "text", "text": "Probe summary sentence one. Probe cited sentence two."}])
        # Both requests of the turn: 11 + 4321 in, 21 + 77 out, one search.
        self.assertEqual(message["usage"], {
            "input_tokens": 4332, "output_tokens": 98, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0, "server_tool_use": {"web_search_requests": 1}})
        self.assertEqual(events[0]["message"]["usage"]["input_tokens"], 4332)
        self.assertEqual([e["type"] for e in events][-2:], ["message_delta", "message_stop"])
        self.assertEqual(session.search, {"calls": 1, "failed_calls": 0, "searches": 1, "hits": 2,
                                          "models": {"claude-sonnet-5-5": [4332, 98]}})
        self.assertFalse(session.failed)
        record = json.loads((session.directory / "search.safe.json").read_text())
        self.assertEqual(record["grants"], session.grants)
        self.assertNotIn("Probe", json.dumps(record))

    def test_each_of_the_two_requests_has_its_own_grant(self):
        session, cli = self.session("found")
        with cli:
            list(session.request(body()))
        self.assertEqual(len(session.grants), 2)
        self.assertEqual(len(set(session.grants)), 2)
        newest = json.loads((session.directory / "dispatch/grant.json").read_text())
        # The second is for the search the CLI's tool sends, whose model the CLI chooses.
        self.assertEqual(newest["id"], session.grants[1])
        self.assertIs(newest["any_model"], True)
        self.assertEqual(newest["session_id"], session.native_id)

    def test_a_turn_that_never_reaches_the_provider_gets_no_second_grant(self):
        lines = (FIXTURES / "cli-2.1.304-web-search-found.jsonl").read_text().splitlines(True)[:2]
        session, cli = self.session("found", lines="".join(lines))
        with cli, self.assertRaisesRegex(ContractError, "^native_stream_incomplete$"):
            list(session.request(body()))
        self.assertEqual(len(session.grants), 1)
        self.assertNotIn("any_model", json.loads((session.directory / "dispatch/grant.json").read_text()))
        self.assertTrue(session.failed)

    def test_a_refused_search_fails_the_request_and_is_not_answered(self):
        session, cli = self.session("refused")
        with cli, self.assertRaisesRegex(ContractError, "^native_search_failed_no_replay$"):
            list(session.request(body()))
        self.assertTrue(session.failed)
        self.assertFalse((session.directory / "search.safe.json").exists())

    def test_a_search_error_is_passed_on_as_the_tool_reports_it(self):
        session, cli = self.session("error")
        with cli:
            events = list(session.request(body()))
        observation = Turn([])
        for event in events:
            collect(observation, event)
        self.assertEqual(observation.message["content"], [
            {"type": "text", "text": "Web search error: unavailable"},
            {"type": "text", "text": "The search could not be completed."}])
        self.assertEqual(observation.message["usage"]["server_tool_use"], {"web_search_requests": 0})
        self.assertEqual(observation.message["usage"]["input_tokens"], 332)

    def test_an_answer_without_a_search_is_still_the_answer(self):
        session, cli = self.session("unsearched")
        with cli:
            events = list(session.request(body()))
        observation = Turn([])
        for event in events:
            collect(observation, event)
        self.assertEqual(observation.message["content"], [{"type": "text", "text": "Final main-loop answer."}])
        self.assertEqual(observation.message["usage"]["output_tokens"], 9)
        self.assertEqual(session.search["calls"], 0)

    def test_a_search_that_ignored_where_to_look_is_not_answered(self):
        request = body(tools=[{**SEARCH, "allowed_domains": ["docs.example"]}])
        session, cli = self.session("found", request)
        with cli, self.assertRaisesRegex(ContractError, "^native_search_domains_not_applied_no_replay$"):
            list(session.request(request))
        text = (FIXTURES / "cli-2.1.304-web-search-found.jsonl").read_text().replace(
            '"input":{"query":"relay probe query"}',
            '"input":{"query":"relay probe query","allowed_domains":["Docs.Example"]}')
        self.assertIn("allowed_domains", text)
        session, cli = self.session("found", request, lines=text)
        with cli:
            self.assertEqual(list(session.request(request))[-1]["type"], "message_stop")

    def test_usage_the_cli_did_not_count_is_never_made_up(self):
        lines = (FIXTURES / "cli-2.1.304-web-search-found.jsonl").read_text().splitlines()
        result = json.loads(lines[-1])
        for broken in ({}, None, {"claude-sonnet-5-5": {"inputTokens": -1}}, {"claude-sonnet-5-5": {"outputTokens": "9"}}):
            result["modelUsage"] = broken
            session, cli = self.session("found", lines="\n".join(lines[:-1] + [json.dumps(result)]) + "\n")
            with cli, self.assertRaisesRegex(ContractError, "^native_search_usage_unknown_no_replay$"):
                list(session.request(body()))

    def test_a_search_session_answers_once_and_cannot_be_prepared(self):
        session, cli = self.session("found")
        with cli:
            list(session.request(body()))
            with self.assertRaisesRegex(RequestRejected, "^session_failed_no_replay$"):
                list(session.request(body()))
        with self.assertRaisesRegex(RequestRejected, "^prepare_not_supported_for_search$"):
            session.prepare_request(body())


class Leases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.made = []

    def tearDown(self):
        self.temp.cleanup()

    def factory(self, directory, request):
        session = Mock(directory=directory, failed=False)
        self.made.append(session)
        return session

    def test_searches_at_once_are_bounded_and_each_cli_is_left_to_exit(self):
        searches = Searches(Path(self.temp.name) / "searches", self.factory, capacity=1)
        with searches.lease(body()) as first:
            self.assertEqual(searches.snapshot(), {"capacity": 1, "running": 1})
            with self.assertRaisesRegex(ContractError, "^native_session_capacity$"):
                with searches.lease(body()):
                    self.fail("second search admitted")
        first.close.assert_called_once_with(graceful=True)
        self.assertEqual(searches.snapshot()["running"], 0)
        with searches.lease(body()) as second:
            second.failed = True
        second.close.assert_called_once_with(graceful=False)
        self.assertNotEqual(first.directory, second.directory)

    def test_an_unsupported_search_starts_nothing(self):
        searches = Searches(Path(self.temp.name) / "searches", self.factory)
        with self.assertRaisesRegex(ContractError, "^unsupported_search_tool$"):
            with searches.lease(body(tools=[{**SEARCH, "max_uses": 1}])):
                self.fail("admitted")
        self.assertEqual(self.made, [])
        self.assertEqual(searches.snapshot()["running"], 0)

    def test_short_memory_stops_an_idle_cli_first_or_refuses(self):
        room = Mock(return_value=True)
        searches = Searches(Path(self.temp.name) / "searches", self.factory,
                            under_pressure=lambda: True, make_room=room)
        with searches.lease(body()):
            pass
        room.assert_called_once_with()
        room.return_value = False
        with self.assertRaisesRegex(ContractError, "^native_memory_pressure$"):
            with searches.lease(body()):
                self.fail("admitted under pressure")
        self.assertEqual(len(self.made), 1)
        self.assertEqual(searches.snapshot()["running"], 0)

    def test_a_stopped_relay_starts_no_search_and_stops_the_running_ones(self):
        searches = Searches(Path(self.temp.name) / "searches", self.factory)
        context = searches.lease(body())
        session = context.__enter__()
        searches.close()
        session.close.assert_called_once_with()
        with self.assertRaisesRegex(ContractError, "^native_pool_stopped$"):
            with searches.lease(body()):
                self.fail("admitted after stop")
        context.__exit__(None, None, None)


class Health:
    def failed_health_checks(self):
        return []

    def authorization_revoked(self):
        return False


class OverHTTP(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.conversations, self.searches, self.fixture = [], [], "found"

        def conversation(path, request):
            self.conversations.append(path)
            raise AssertionError("a search must not enter the conversation pool")

        def search(path, request):
            text = (FIXTURES / ("cli-2.1.304-web-search-%s.jsonl" % self.fixture)).read_text()
            session = SearchSession(path, ["cli"], {}, request, dispatch_proxy="proxy", timeout=5)

            def proxy():
                (session.directory / "dispatch").mkdir()
                session.dispatch_process = Mock(poll=lambda: None)

            def dispatch(blocks):
                # Stand in for the proxy: the turn's grant is consumed as it is sent.
                SearchSession.dispatch_user_input(session, blocks)
                grant = session.grants[-1]
                (session.directory / "dispatch" / (grant + ".consumed.json")).write_text(json.dumps({"id": grant}))
            session.start_dispatch_proxy, session.dispatch_user_input = proxy, dispatch
            process = Mock(stdin=io.StringIO(), stdout=io.StringIO(text), pid=1, poll=lambda: 0)
            original = session.launch

            def launch():
                with patch.object(native.subprocess, "Popen", return_value=process):
                    original()
            session.launch = launch
            self.searches.append(session)
            return session

        self.server = NativeServer(("127.0.0.1", 0), Health(), "k" * 40, self.root, conversation,
                                   limits=Limits(models=("claude-sonnet-5-5",), concurrency=2),
                                   search_factory=search)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def post(self, request):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        connection.request("POST", "/v1/messages?beta=true", json.dumps(request),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + "k" * 40})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def audit(self):
        return [json.loads(line) for line in (self.root / "audit.jsonl").read_text().splitlines()]

    def test_a_search_is_answered_as_a_stream_and_as_one_message(self):
        status, raw = self.post(body())
        self.assertEqual(status, 200)
        events = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: ")]
        self.assertEqual([e["type"] for e in events][:3],
                         ["message_start", "content_block_start", "content_block_delta"])
        self.assertEqual(events[2]["delta"], {"type": "input_json_delta",
                                               "partial_json": '{"query": "relay probe query"}'})
        self.assertEqual(events[-2]["usage"]["server_tool_use"], {"web_search_requests": 1})
        status, raw = self.post(body(stream=False))
        self.assertEqual(status, 200)
        message = json.loads(raw)
        self.assertEqual([b["type"] for b in message["content"]],
                         ["server_tool_use", "web_search_tool_result", "text"])
        self.assertEqual(message["usage"]["output_tokens"], 98)
        self.assertEqual(self.conversations, [])
        rows = self.audit()
        self.assertEqual([r["status"] for r in rows], [200, 200])
        self.assertEqual(rows[0]["search"]["hits"], 2)
        self.assertEqual(rows[0]["cold_reason"], "search")
        self.assertEqual(rows[0]["usage"]["input_tokens"], 4332)
        self.assertNotIn("Probe", json.dumps(rows))
        # Each search has a directory of its own, outside the conversations' channels.
        self.assertEqual(len({s.directory for s in self.searches}), 2)
        self.assertTrue(all(s.directory.parent == self.root / "searches" for s in self.searches))
        self.assertEqual(list((self.root / "sessions").iterdir()), [])

    def test_a_failed_search_may_be_searched_again_but_is_not_moved_to_another_account(self):
        self.fixture = "refused"
        request = body()
        status, raw = self.post(request)
        # Not a 5xx or 429, which would invite a pool to run it elsewhere.
        self.assertEqual(status, 400)
        error = json.loads(raw)["error"]
        self.assertEqual(error["code"], "native_search_failed")
        self.assertEqual(error["details"], {"retry": "same_request"})
        # Not the guidance for a conversation turn, which tells the caller not to resend.
        self.assertNotIn("/new", error["message"])
        row = self.audit()[0]
        self.assertEqual((row["error"], row["native_error"]), ("native_search_failed", "native_search_failed_no_replay"))
        self.assertEqual(row["attempts"], 1)
        self.assertNotIn("search", row)
        self.assertNotIn("no_replay", row)
        # The same search again is a new search, not a repeat that is refused.
        self.fixture = "found"
        self.assertEqual(self.post(request)[0], 200)
        self.assertEqual(self.post(request)[0], 200)

    def test_what_the_tool_cannot_do_is_a_plain_refusal(self):
        status, raw = self.post(body(tools=[{**SEARCH, "max_uses": 3}]))
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"]["message"], "unsupported_search_tool")
        self.assertEqual(self.searches, [])
        self.assertEqual(self.audit()[0]["attempts"], 0)

    def test_health_shows_the_searches_running(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        connection.request("GET", "/healthz")
        health = json.loads(connection.getresponse().read())
        connection.close()
        self.assertEqual(health["searches"], {"capacity": 2, "running": 0})


if __name__ == "__main__":
    unittest.main()
