"""A caller's web search, run by this relay's CLI with its own WebSearch tool.

Claude Code searches the web with a small request of its own: one user message
naming the query, and the provider's `web_search` tool as the only tool. This
relay gives its CLI the caller's tools over MCP and none of the CLI's own, so
that request had no tool the CLI could run and was refused
(`missing_tool_schema`).

The relay's CLI has the same WebSearch tool. For a search, one CLI is started
with that tool as its only tool, is given the caller's system text and message,
and stops after the turn in which the tool ran (`--max-turns 1`). Two requests
reach the provider, both written by the CLI itself and neither edited: the turn
that calls the tool, and the tool's own search. Each has a dispatch grant.

The caller is answered in the shape the provider gives a search: what the tool
reports as `server_tool_use` and `web_search_tool_result` blocks, the tool's
summary as text, and the usage the CLI counted over both requests.

A search runs in a directory of its own, outside the conversation's channels:
it has no history to continue, and its second grant must not be read as an
unexplained dispatch of the conversation.
"""

from __future__ import annotations
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import queue
import re
import threading
import uuid

from native_bridge_session import (ContractError, NativeProviderError, NativeRateLimit, PromptTooLong, ProviderRefusal,
                                   RequestRejected, Session, fresh_prompt, native_options,
                                   output_format, stop_sequences)


SEARCH_TYPE = re.compile(r"web_search_[0-9]{8}")
TOOL_FIELDS = {"type", "name", "max_uses", "allowed_domains", "blocked_domains", "cache_control"}
TOOL_CHOICES = (None, {"type": "auto"}, {"type": "any"}, {"type": "tool", "name": "web_search"})
# The CLI's tool lets its search run this many times; a caller that allows fewer is not served.
NATIVE_MAX_USES = 8
DOMAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~%/-]{0,252}")
# The CLI's own descriptions of the two parameters of its tool.
ALLOWED = "Only include search results from these domains: "
BLOCKED = "Never include search results from these domains: "
# How long the reader's report of a failed turn may follow the turn's result.
FAILURE_FOLLOWS_SECONDS = 10


def server_tool(body):
    """The provider's web search tool this request carries, or None when it carries none."""
    tools = body.get("tools") if isinstance(body, dict) else None
    if not isinstance(tools, list):
        return None
    found = [tool for tool in tools if isinstance(tool, dict) and isinstance(tool.get("type"), str)
             and SEARCH_TYPE.fullmatch(tool["type"])]
    if not found:
        return None
    if len(tools) != 1:
        # A conversation that both searches and calls other tools needs the search
        # blocks carried in its history. Only the search request itself is served.
        raise ContractError("unsupported_search_with_other_tools")
    return found[0]


def domains(tool, field):
    value = tool.get(field)
    if value is None:
        return ()
    if (not isinstance(value, list) or not 0 < len(value) <= 32
            or any(not isinstance(item, str) or not DOMAIN.fullmatch(item) for item in value)):
        raise ContractError("unsupported_search_domains")
    return tuple(sorted({item.lower() for item in value}))


@dataclass(frozen=True)
class Plan:
    """One validated search: what the CLI is started with and told."""
    body: dict
    prompt: tuple
    allowed: tuple = ()
    blocked: tuple = ()


def plan(body):
    tool = server_tool(body)
    if tool is None:
        raise ContractError("not_a_search_request")
    uses = tool.get("max_uses")
    if (tool.get("name") != "web_search" or set(tool) - TOOL_FIELDS
            or (uses is not None and (type(uses) is not int or uses < NATIVE_MAX_USES))):
        raise ContractError("unsupported_search_tool")
    allowed, blocked = domains(tool, "allowed_domains"), domains(tool, "blocked_domains")
    if allowed and blocked:
        raise ContractError("unsupported_search_domains")
    if body.get("tool_choice") not in TOOL_CHOICES:
        raise ContractError("unsupported_tool_choice")
    plain = {key: value for key, value in body.items() if key not in ("tools", "tool_choice")}
    if plain.get("thinking") == {"type": "disabled"}:
        del plain["thinking"]
    native_options(plain)
    if output_format(plain) is not None:
        raise ContractError("unsupported_output_configuration")
    if stop_sequences(plain):
        raise ContractError("unsupported_stop_sequences")
    if any(message.get("role") != "user" for message in plain["messages"]):
        raise ContractError("unsupported_search_prompt")
    prompt = fresh_prompt(plain["messages"])
    if not prompt or any(block.get("type") != "text" for block in prompt):
        raise ContractError("unsupported_search_prompt")
    for sentence, names in ((ALLOWED, allowed), (BLOCKED, blocked)):
        if names:
            prompt.append({"type": "text", "text": sentence + ", ".join(names)})
    return Plan(plain, tuple(prompt), allowed, blocked)


def counted(usage):
    """Usage in the provider's fields, from the CLI's count of every request of the turn."""
    if not isinstance(usage, dict) or not usage:
        raise ContractError("native_search_usage_unknown_no_replay")
    fields = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
              "cache_creation_input_tokens": "cacheCreationInputTokens",
              "cache_read_input_tokens": "cacheReadInputTokens"}
    total = dict.fromkeys(fields, 0)
    searches = 0
    for model, count in usage.items():
        if not isinstance(model, str) or not isinstance(count, dict):
            raise ContractError("native_search_usage_unknown_no_replay")
        for field, native in fields.items():
            value = count.get(native, 0)
            if type(value) is not int or value < 0:
                raise ContractError("native_search_usage_unknown_no_replay")
            total[field] += value
        value = count.get("webSearchRequests", 0)
        if type(value) is not int or value < 0:
            raise ContractError("native_search_usage_unknown_no_replay")
        searches += value
    return {**total, "server_tool_use": {"web_search_requests": searches}}


def answer_blocks(items, query):
    """What the tool reported, as the provider's content blocks."""
    blocks = []
    for item in items:
        if isinstance(item, str):
            if item.strip():
                blocks.append({"type": "text", "text": item})
            continue
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            raise ContractError("native_search_result_unknown_no_replay")
        hits = []
        for hit in item["content"]:
            if (not isinstance(hit, dict) or not isinstance(hit.get("title"), str)
                    or not isinstance(hit.get("url"), str)):
                raise ContractError("native_search_result_unknown_no_replay")
            # The page text the provider attaches for its own later turns is not
            # given to a CLI's tool, so there is none to pass on.
            hits.append({"type": "web_search_result", "title": hit["title"], "url": hit["url"],
                         "encrypted_content": "", "page_age": None})
        identifier = item.get("tool_use_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"srvtoolu_[A-Za-z0-9_-]{1,128}", identifier):
            identifier = "srvtoolu_" + uuid.uuid4().hex[:24]
        blocks.append({"type": "server_tool_use", "id": identifier, "name": "web_search",
                       "input": {"query": query}})
        blocks.append({"type": "web_search_tool_result", "tool_use_id": identifier, "content": hits})
    return blocks


def answer_events(message_id, model, blocks, usage):
    """The events of one complete answer, as the provider streams a search."""
    yield {"type": "message_start", "message": {
        "id": message_id, "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {**{k: v for k, v in usage.items() if k != "server_tool_use"}, "output_tokens": 0}}}
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            yield {"type": "content_block_start", "index": index,
                   "content_block": {"type": "text", "text": ""}}
            yield {"type": "content_block_delta", "index": index,
                   "delta": {"type": "text_delta", "text": block["text"]}}
        elif block["type"] == "server_tool_use":
            yield {"type": "content_block_start", "index": index,
                   "content_block": {**block, "input": {}}}
            yield {"type": "content_block_delta", "index": index,
                   "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}
        else:
            yield {"type": "content_block_start", "index": index, "content_block": block}
        yield {"type": "content_block_stop", "index": index}
    yield {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
           "usage": usage}
    yield {"type": "message_stop"}


class SearchSession(Session):
    """One search in one CLI. It answers a single request and is never resumed."""

    native_tools = ("WebSearch",)

    def __init__(self, directory, command, environment, body, **options):
        self.plan = plan(body)
        # What this search did, for the request's audit record. Counts only.
        self.search = None
        self.grants = []
        options.pop("restore", None)
        options.pop("history_profile", None)
        super().__init__(directory, command, environment, self.plan.body, **options)
        # One turn: the CLI stops once its tool has run, before asking the model again.
        self.options += ["--max-turns", "1"]

    def native_event(self, event):
        kind = event.get("type")
        if kind in ("assistant", "user", "result") or (kind == "system" and event.get("subtype") == "init"):
            self.events.put((kind, event))

    def authorize_dispatch(self, any_model=False):
        super().authorize_dispatch(any_model)
        if self.last_grant_id:
            self.grants.append(self.last_grant_id)

    def prepare_request(self, body):
        raise RequestRejected("prepare_not_supported_for_search")

    def failure(self, item):
        """The error for a turn the CLI could not finish. Stops the CLI first."""
        self.failed = True
        self.close()
        if isinstance(item, NativeRateLimit) and self.guard_denied_retry(item):
            return ContractError("native_dispatch_retry_denied_no_replay")
        if isinstance(item, (NativeRateLimit, NativeProviderError, ProviderRefusal, PromptTooLong)):
            return item
        if isinstance(item, ContractError) and str(item) == "native_api_error":
            return ContractError("native_upstream_error_no_replay")
        return ContractError("native_stream_incomplete")

    def run(self):
        """Wait for the CLI's one turn. Returns the answer's message id, blocks and usage."""
        message_id, calls, reports, said = None, {}, [], []
        failed_calls, api_failed, available = 0, False, None
        while True:
            item = self.events.get(timeout=self.timeout)
            if item is None or isinstance(item, Exception):
                raise self.failure(item)
            if not isinstance(item, tuple):
                if item.get("type") == "message_start" and message_id is None:
                    message_id = item["message"]["id"]
                    # The turn has reached the provider. The one request left is the
                    # search the CLI's tool sends, with a model the CLI chooses.
                    self.authorize_dispatch(any_model=True)
                continue
            kind, event = item
            if kind == "system":
                available = "WebSearch" in (event.get("tools") or ())
            elif kind == "assistant":
                if event.get("error") or event.get("is_api_error_message"):
                    api_failed = True
                    continue
                for block in event["message"]["content"]:
                    if block.get("type") == "tool_use" and block.get("name") == "WebSearch":
                        calls[block["id"]] = block.get("input") or {}
                    elif block.get("type") == "text" and block.get("text", "").strip():
                        said.append(block["text"])
            elif kind == "user":
                content = event.get("message", {}).get("content")
                for block in content if isinstance(content, list) else ():
                    if (not isinstance(block, dict) or block.get("type") != "tool_result"
                            or block.get("tool_use_id") not in calls):
                        continue
                    report = event.get("tool_use_result")
                    if (block.get("is_error") or not isinstance(report, dict)
                            or not isinstance(report.get("results"), list)
                            or not isinstance(report.get("query"), str)):
                        failed_calls += 1
                    else:
                        reports.append((calls[block["tool_use_id"]], report))
            else:
                break
        if api_failed or (event.get("is_error") and event.get("subtype") != "error_max_turns"):
            # The reader reports what failed right after the result.
            try:
                raise self.failure(self.events.get(timeout=FAILURE_FOLLOWS_SECONDS))
            except queue.Empty:
                raise self.failure(None) from None
        if available is False:
            raise ContractError("native_search_tool_unavailable_no_replay")
        if not reports and (calls or not said):
            raise ContractError("native_search_failed_no_replay")
        for asked, _ in reports:
            if (tuple(sorted(str(d).lower() for d in asked.get("allowed_domains") or ())) != self.plan.allowed
                    or tuple(sorted(str(d).lower() for d in asked.get("blocked_domains") or ())) != self.plan.blocked):
                # The search ran without the caller's limits on where to look.
                raise ContractError("native_search_domains_not_applied_no_replay")
        usage = counted(event.get("modelUsage"))
        blocks = []
        for _, report in reports:
            blocks.extend(answer_blocks(report["results"], report["query"]))
        if not reports:
            # The model answered without searching; that is still the turn's answer.
            blocks = [{"type": "text", "text": "\n".join(said)}]
        if not blocks:
            raise ContractError("native_search_failed_no_replay")
        models = {model: [count.get("inputTokens", 0), count.get("outputTokens", 0)]
                  for model, count in event["modelUsage"].items()}
        self.search = {"calls": len(calls), "failed_calls": failed_calls,
                       "searches": usage["server_tool_use"]["web_search_requests"],
                       "hits": sum(len(b["content"]) for b in blocks if b["type"] == "web_search_tool_result"),
                       "models": models}
        return message_id or "msg_" + uuid.uuid4().hex[:24], blocks, usage

    def request(self, body):
        if not self.lock.acquire(blocking=False):
            raise RequestRejected("session_busy")
        try:
            if self.failed or self.process_has_turn:
                raise RequestRejected("session_failed_no_replay")
            self.cold_reason = "search"
            self.prepare()
            self.dispatch_user_input([dict(block) for block in self.plan.prompt])
            message_id, blocks, usage = self.run()
            (self.directory / "search.safe.json").write_text(json.dumps(
                {"native_id": self.native_id, "message_id": message_id, "grants": self.grants,
                 "usage": usage, **self.search}))
            yield from answer_events(message_id, self.model, blocks, usage)
        except ContractError:
            self.failed = True
            self.close()
            raise
        except (queue.Empty, BrokenPipeError):
            self.failed = True
            self.close()
            raise ContractError("native_timed_out_no_replay") from None
        except GeneratorExit:
            self.failed = True
            self.close()
            raise
        except Exception as exc:
            self.failed = True
            self.close()
            raise ContractError("native_session_" + type(exc).__name__) from None
        finally:
            self.lock.release()


class Searches:
    """Starts searches and bounds how many run at once.

    A search is a short-lived CLI beside the conversations' own. `make_room`
    stops one idle conversation CLI when memory is short and says whether it did.
    """

    def __init__(self, root, factory, capacity=2, under_pressure=lambda: False,
                 make_room=lambda: False):
        if type(capacity) is not int or not 1 <= capacity <= 8:
            raise ValueError("invalid_search_capacity")
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.factory, self.capacity = factory, capacity
        self.under_pressure, self.make_room = under_pressure, make_room
        self.lock = threading.Lock()
        self.running = set()
        self.reserved = 0
        self.stopped = False

    def snapshot(self):
        with self.lock:
            return {"capacity": self.capacity, "running": self.reserved}

    def directories(self):
        """Where the searches running now keep their files."""
        with self.lock:
            return [session.directory for session in self.running]

    @contextmanager
    def lease(self, body):
        plan(body)
        with self.lock:
            if self.stopped:
                raise ContractError("native_pool_stopped")
            if self.reserved >= self.capacity:
                raise ContractError("native_session_capacity")
            self.reserved += 1
        session = None
        try:
            if self.under_pressure() and not self.make_room():
                raise ContractError("native_memory_pressure")
            session = self.factory(self.root / uuid.uuid4().hex, body)
            with self.lock:
                self.running.add(session)
            yield session
        finally:
            try:
                if session is not None:
                    # A CLI whose turn ended is left to exit by itself, as it does
                    # for its own user; one that failed is stopped.
                    session.close(graceful=not session.failed)
            finally:
                with self.lock:
                    self.running.discard(session)
                    self.reserved -= 1

    def close(self):
        with self.lock:
            self.stopped = True
            sessions = list(self.running)
        for session in sessions:
            session.close()
