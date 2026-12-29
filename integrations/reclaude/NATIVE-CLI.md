# Experimental native CLI backend

The optional backend accepts a bounded subset of Anthropic Messages and runs the
real Claude Code CLI through `reclaude --org <id> cli`. It keeps one native
conversation per authenticated relay key and caller session. It does not install
itself into existing OAuth slots or change their routing.

```text
Actual Claude Code or an authenticated Messages caller
  → separate vm2api API-backend instance
  → native_http.py
  → per-session native Claude Code, launched by ReClaude
  → the same machine's native ReClaude daemon
  → fixed, guarded egress
```

The implementation is experimental. API/streaming/tool/history tests have passed
in an isolated environment, but continuing authorization remains under
observation after earlier revocations. Do not admit a shared production account
on the strength of a single successful response.

## Boundaries

- Run an independently authorized native device with its own HOME, credential
  store, CA and truthful machine identity. Do not copy another machine's OAuth,
  profile or identity. Use unmodified, integrity-verified official binaries.
- Let the native launcher produce its own policy requests, client headers and
  telemetry. The backend never synthesizes reporting or acknowledgement events.
- Use a dedicated vm2api data directory, API-category key and endpoint with
  `KIN_API_PASSTHROUGH=1`. Limit retries and account switches to zero on this
  dedicated route. Ordinary OAuth slots retain their existing behavior.
- Bind the adapter to loopback by default. An explicitly supplied private address
  is allowed for an isolated container network. Put authentication, TLS and
  request limits at the ingress; keep the adapter and native daemon inaccessible
  from the public network.
- Enforce the fixed exit outside the application, with no direct fallback.
  Missing connectivity is not permission to clear an exit latch or accept a new
  address. Check two independent HTTPS IP sources from the actual namespace.

## Supported contract

`POST /v1/messages` supports JSON or SSE responses, text prompts and system
context, caller-defined tools, adaptive thinking, output effort
and an explicit output-token limit. Unknown or unsupported controls are rejected
before a model dispatch or session creation, rather than silently ignored. The implementation does
not claim byte-for-byte transparent API forwarding.

Every request needs `metadata.user_id` containing a canonical session UUID, an
actual Claude Code JSON user ID with `session_id`, or the native legacy user-ID
format. By default a new session starts with user text. Subsequent requests must contain the
exact prior history and unchanged model/system/tool configuration. Cache-control
annotations and the equivalent text-block representation are normalized for
comparison. Compaction, general media prompts and
changing a session's model, system or tools are currently unsupported. An
explicit `max_tokens`, output `effort` or supported thinking-display change is applied by resuming the
original native conversation at its latest verified assistant checkpoint. These
controls are never dropped merely to make a configuration comparison pass.
Equivalent defaults and system text representations reuse the resident process.

### System text and requests without tools

The caller's system text reaches the CLI through `--system-prompt-file`. The
CLI's options that take several values (`--tools`, `--allowedTools`) end at the
next option, but one written without any value takes the following arguments
as its values. A request without tools therefore gets no `--allowedTools` at
all: written bare, it swallowed `--system-prompt-file` and the path, and the
CLI sent its own default prompt (harness guidance, a memory directory on the
relay) instead of the caller's text, for every request without tools from
2026-10-31 to 2026-12-14. `tests/test_cli_arguments.py` holds the rule for
every such option. With an empty system file the CLI sends only its one-line
identity. Its environment, model, date and session notes are added to every
conversation as before.

### What the CLI says about the relay stays in the request

CLI 2.1.304 adds two statements of its own to a conversation: a reminder that
"The user's email address is ..." (the address of the account it is signed in
to) and an `# Environment` message (its working directory, git state, platform,
shell and OS version). On a relay both describe the relay, not the caller, and
the caller's model sees them beside whatever the caller's own client stated.

Neither can be turned off in the CLI. The address comes from
`oauthAccount.emailAddress` in the CLI's configuration; ReClaude's launcher
writes it back about two seconds after every launch, and the CLI builds the
reminder at its first turn, so clearing it there races with every other channel
of the seat. The environment message has no switch short of `CLAUDE_CODE_SIMPLE`,
which also disables OAuth and hooks.

Do not remove them in transit either. On 2026-12-14 a dispatch proxy that
deleted both statements from each request (nothing else changed, byte for byte)
was released on seat 34059. Four requests went out that way and were answered
normally; two minutes after the release ReClaude answered the daemon's account
sync with `401 device_revoked` and the seat was unbound. The same seat had had
its `emailAddress` cleared for a few seconds twice, half an hour earlier, while
the mechanism above was being measured. Which of the two the provider acted on
is not known; the other three seats, which saw neither, were unaffected. Treat
any edit of what the CLI sends, and any edit of the account in the CLI's
configuration, as something that can cost the seat. The code is kept on the
local branch `archive/context-scrub-20261214` for reference only.

### Web search

Claude Code's WebSearch is a tool the client runs. When the model calls it, the
client sends a request of its own: the system text "You run a web search for
another Claude model, ...", one user message "Perform a web search for the
query: ...", and the provider's search tool as the only tool
(`{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}`). The
relay gives its CLI the caller's tools over MCP and none of the CLI's own, so
this request had no tool the CLI could run and was refused with
`missing_tool_schema`: WebSearch did not work through the relay.

The relay's CLI has the same WebSearch tool, and a search is run by it
(`native_web_search.py`). One CLI is started for the search with
`--tools WebSearch --allowedTools WebSearch --max-turns 1`, the caller's system
text and the caller's message. Two requests reach the provider, both written by
the CLI and neither edited: the turn in which the model calls the tool, and the
request the tool itself sends, which is the same request a signed-in Claude
Code sends for a search. With `--max-turns 1` the CLI stops by itself once the
tool has run, so there is no third request and nothing to interrupt.

Each of the two requests has its own dispatch grant. The second is written when
the first response begins (`message_start`), which is before the tool can run,
and is marked `any_model`: the tool chooses its model, and the proxy's receipt
names the model that was sent. On the seats the tool sends its search with
`claude-haiku-5-5` whatever the conversation's model is (2026-12-14, CLI
2.1.304: receipts `claude-opus-5-5` then `claude-haiku-5-5`, 2.7 s apart); with
an API key and no account the same CLI uses the conversation's model. The proxy
and the worker modules must be deployed together; an older proxy refuses a
search whose tool picks another model.

The caller is answered in the provider's shape for a search, from what the
CLI's tool reports (`tool_use_result` of its `user` line): a `server_tool_use`
and a `web_search_tool_result` block per search, with the title and URL of each
hit, and the tool's summary as text. `encrypted_content` is empty and there are
no citations, because the provider gives neither to a CLI's tool; Claude Code
reads neither. The events are sent together when the search is done, since the
tool's own stream is not visible. Usage is the CLI's own count over both
requests (`modelUsage` of its `result` line, summed over models), with
`server_tool_use.web_search_requests`. A request whose usage the CLI did not
report is failed, never estimated. The caller is told these tokens under the
model it asked for, as it would be had its own request run there; on a seat
nearly all of them were counted by the small model (a search of 9 hits:
conversation model 2 in and 79 out, small model 13,772 in and 790 out).

Two real searches on one seat took 14 and 19 seconds, of which 3 were the
CLI's launch.

A search runs outside the conversation's channels, in `state/searches/<id>/`.
It has no history to continue, and a channel directory with a second grant that
no claim names makes the whole conversation `native_session_evidence_unknown`.
A search therefore has no claim either: the same search sent again is a new
search. `search.safe.json` in its directory keeps the grants, the usage and
counts, no content.

Refused before anything is started, with a 400: a request with other tools
beside the search (`unsupported_search_with_other_tools`; a conversation that
both searches and calls tools would have to carry the search blocks in its
history), `max_uses` below the tool's own 8 or a `user_location`
(`unsupported_search_tool`), both domain lists at once
(`unsupported_search_domains`), and a prompt with history or anything but text
(`unsupported_search_prompt`). `allowed_domains` or `blocked_domains` are told
to the model in one sentence after the prompt, in the words of the tool's own
parameters; if the tool was then called without them, the request fails
(`native_search_domains_not_applied_no_replay`) rather than answer from places
the caller excluded.

A search that fails after its turn was sent answers `400 native_search_failed`
with `details.retry = "same_request"`. It is not
`native_request_consumed_no_replay`: there is no conversation to protect, and
the caller's model may search again. It is not a 5xx or 429 either, which
would have a pool run it on another account.

`--search-capacity` (default 2) bounds the searches running at once; a search
beyond it waits like any turn the relay has no room for, and when memory is
short one idle conversation CLI is stopped first. `--no-web-search` restores the
refusal. In the audit a search has `cold_reason: "search"`, `attempts: 2` and
`search: {calls, failed_calls, searches, hits, models}`; `/healthz` shows
`searches: {capacity, running}`.

### Native cache TTL

By default the CLI rebuilds cache breakpoints and drops caller positions.
For the tested CLI 2.1.304, homogeneous `cache_control.ttl` values select `5m`
or `1h` through the official `CLAUDE_CODE_PROMPT_CACHE_TTL` and
`CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` controls. Missing TTL, including a missing
cache marker, defaults to `1h`. `FORCE_PROMPT_CACHING_5M` is set per invocation
so an inherited override cannot silently defeat the chosen TTL.

The selector reads actual system/tool/message annotations, including structured
tool results, and the optional top-level cache control. It never interprets a
tool input or JSON Schema property named `cache_control` as protocol metadata.
The native API wire omits `ttl` for five-minute markers and emits `ttl: "1h"`
for one-hour markers. This is TTL compatibility, not literal marker forwarding.

A request mixing `5m` and `1h` after defaulting missing TTL cannot be expressed
by this native route: it returns `400 cache_ttl_mixed_unsupported` before a pool
lease, grant or model dispatch. Invalid cache controls return `invalid_cache_control`.
Do not silently unify such requests or rename response usage buckets. Coordinate
route capabilities with the upstream gateway before deploying this change.

TTL is a mutable turn control outside the fixed session fingerprint. The same
TTL reuses its resident CLI; a changed TTL resumes the same native conversation
at a verified assistant checkpoint, using the existing max-token/effort restart
path. No checkpoint version change or failed-session migration is needed.
Per-turn TTL changes can therefore add CLI startup latency. Cancellation and
consumed boundaries remain final. Native usage is always forwarded unchanged.

The experimental `--cache-text-prefix` option requires `--allow-history-import`
and cannot be combined with a per-session budget. Keep it off until the exact
CLI and model configuration pass the isolated acceptance test. The tested
configuration uses three of the four available cache breakpoints. Only on a
fresh, single user message containing exclusively nonempty text blocks, with
no tools, structured output or top-level cache control, the bridge can pass
one additional breakpoint to CLI input. It selects the last explicitly marked
block if it ends an interior prefix of at least 32,768 characters and all marked
user blocks specify exactly one hour. This conservative character threshold
limits the experiment to large prompts. It does not estimate token counts.

The CLI persists that marker. A checkpoint records its presence outside the
history fingerprint. Changing to five minutes, adding tools or structured output,
or turning the option off continues from clean caller history. This can incur
a cold import. A fork containing such an interior marker also uses normal
history import. Existing native transcripts are preserved. Only the new user
turn is dispatched. To roll back, disable the flag on the updated worker and
keep the new checkpoint reader until marked sessions have drained. Do not open
marked checkpoints in an older binary.

Set `NATIVE_TEST_TEXT_PREFIX=1` when running the offline TTL test to include
the extra ten synthetic turns. Confirm the marker budget, TTL changes, opt-out,
the new tool and its result. A passing wire check cannot predict provider hits.
[Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
describes the breakpoint budget and lookback.

`tests/offline_cache_ttl.py` exercises the actual unmodified CLI against a
loopback synthetic provider, with OS-enforced outbound isolation and fresh
synthetic credentials/profile. It verifies wire TTLs, concurrency, reuse,
checkpoint and tool-result resume, usage, rejection and cancellation. It does
not prove live ReClaude billing or upstream cache availability. Official
controls require [CLI v2.1.242 or later](https://code.claude.com/docs/en/prompt-caching#choose-the-ttl-yourself);
cache disable settings and provider-side eligibility still apply.

`output_config.format={"type":"json_schema","schema":{...}}` is supported
through the unmodified CLI's `--json-schema` validator. The native CLI generates
its own `StructuredOutput` tool; only that bare internal tool, followed by the
matching native validated result, becomes the caller's JSON text response.
Caller tools with the same name remain MCP namespaced and return normally.
Schema mode buffers response content (up to 16 MiB) until validation; the initial
message event is delivered immediately. A schema failure, plain-text answer,
missing final result or overflow fails the request without a second dispatch
grant. Observed usage is retained even when validation or the stream fails;
missing usage remains unknown. The server's usual disconnect handling continues
to drain the native turn and persist its usage audit.

Schemas are passed unchanged to the native validator. The accepted envelope is
an object schema of at most 64 KiB serialized JSON and depth 64; references must
be local fragment references. External references, non-finite numbers and extra
format-envelope fields are rejected before native dispatch. These resource
checks do not claim to implement JSON Schema; the installed native CLI decides
supported schema keywords and validates the result.

A successfully projected structured turn writes a version-three checkpoint.
Its next turn imports the verified caller-owned history into a new native
segment and dispatches only the last new user message, because the caller's JSON
text differs from the native internal tool transcript. Schema changes/removal
are per-turn controls; model, system and exact history ownership stay protected.
Ordinary sessions retain version-two checkpoints. A rollback to older code
safely rejects version-three sessions rather than replaying or mis-resuming them;
keep this compatibility change when rolling back active structured sessions.

Adaptive thinking supports explicit `display: "summarized"` and `"omitted"`
through the unmodified CLI's `--thinking adaptive --thinking-display` options.
For `"omitted"`, the CLI's `CLAUDE_CODE_THINKING_DISPLAY_UPDATES=0` control
also prevents its automatic conversion to updates. The original inherited
environment value or absence is restored when that display is removed or changed.
Changing or removing that display resumes the same verified conversation;
previous display flags do not carry into the next process. Missing thinking,
plain adaptive thinking and the previously accepted `adaptive` + `"updates"`
retain their existing native-default behavior. The legacy `"updates"` value does
not force an updates response and is not translated into another display.
`enabled` with a token budget, `disabled`, `"highlights"` and unknown thinking
fields remain unsupported: native model-specific conversion or effort clamping
must not silently change those controls.

When the caller is itself Claude Code, its leading
`x-anthropic-billing-header: cc_version=...` system line is runtime metadata,
not a server instruction. The adapter removes only that recognized prefix;
following instructions remain intact. The unmodified native CLI generates its
own runtime header. Configuration comparisons use the same normalization, so
a caller runtime-header change does not replace its conversation or discard
other system changes.

Tools execute on the caller. The backend exports only the requested tool schemas
through MCP and has no server Read/Bash tool enabled. A tool result must match
the exact pending tool-call set. The tool wait is bounded; an abandoned request
does not authorize another model call.

A user message may contain the complete pending tool-result set together
with ordinary text. The backend stops the waiting native process and resumes at
that tool-use assistant's genuine UUID, then submits the complete user message.
The text stays in the user role; it is not moved to a system-context hook. This
also permits output-limit or effort changes on a tool continuation. Text-only tool
results with unchanged controls keep the resident MCP path. Wrong, missing or
duplicate tool IDs are rejected before changing the live conversation.

Tool results may contain text, image, document, search-result and declared
tool-reference blocks. Structured results use native resume with the complete
user message; they are not flattened into prose or put into a system prompt.
Protocol tool names are translated to the registered MCP namespace; tool inputs
and text are unchanged. The CLI resolves tool references using its own catalogue.
Invalid results, undeclared references and results after ordinary user text are
rejected before a model grant. Server-side toolsets remain outside this subset.
If a tool result contains `search_result`, every block in that result must be a
`search_result`; mixed blocks are rejected locally, as required by the provider.

### Optional caller history import

`--allow-history-import` permits a new caller session to supply prior user and
assistant messages. The adapter validates their tool-result graph, writes a new
private transcript under this native binding's configuration directory, and
uses native `--resume` at the last supplied assistant. Only the new user tail
gets a dispatch grant. Historical turns are context, never regenerated calls;
the new request still incurs the provider's normal context-token cost.

This uses the JSONL resume format verified with the deployed CLI 2.1.304. Its
schema is version-dependent: rerun `tests/offline_tool_history.py` with the real
binary, a synthetic loopback provider and networking disabled before upgrading.
No machine, telemetry, version or usage records are reconstructed. Transcript
UUIDs and paths are generated locally, never accepted from a caller. Files are
exclusive-create and 0600. Existing failed, in-flight or awaiting-tools state
cannot be overwritten by an import. Changing an existing session's history or
immutable configuration still fails, even with this option enabled.

One narrowly proved legacy exception is a first request explicitly rejected for
quota before any model usage. With configuration channels and history import
enabled, an unindexed failed directory may be retired only after its recorded
reset: one consumed grant, one upstream attempt, no denied extra dispatch, no
stream events, and matching native assistant/result HTTP 429 records with zero
tokens, empty model usage and zero cost. Indexed channels, missing evidence,
multiple attempts and any generated usage remain blocked.

Under the existing pool lock, the original directory is atomically retained in
`.rejected-legacy/<scope>/<proof-sha>/session`, with a digest manifest beside it.
Native `latest` log symlinks are recorded without following their targets; receipt
symlinks are rejected. Only a subsequent authenticated caller request can create
the replacement CLI through the normal history-import path. There is no automatic
request retry, credential change, paid receipt deletion or account failover. Keep
the archive with the pool during backups; it records an uncharged rejection,
not a successful model turn or an assertion that the current quota is available.

Text-only mid-conversation system messages keep their system role and position.
They follow a user turn (including tool results) and precede an assistant or end
the input. Historical system turns use the CLI's persisted system attachment;
new tail instructions use the existing single-use context hook. They are never
promoted to the initial system prompt or converted into user text. Consecutive
system turns retain their order. Per-message `output_config.effort` is represented
by the CLI's per-turn effort records and the current turn's native effort option;
empty effort-only messages do not become user text or trigger a turn themselves.
Changes after tool-result-only input wait for the next user turn with new input,
using the same active/pending effort calculation for imported and current turns.
Other per-message controls, `clear_at` and tool additions/removals are rejected
until their native representation is verified. Existing paid sessions retain
their original transcript and hashes.

The health response exposes `history_import_enabled`. Leave the flag off for
deployments that require callers to begin fresh. Ordinary Pro slots do not use
this backend or option.

Idle CLI processes can be reclaimed and restored through native `--resume` and
`--resume-session-at`, using the original native conversation and a verified
history hash. Failed or unfinished turns are never replayed. Invalid new input
does not destroy an otherwise healthy conversation. Configuration and histories
are not interchangeable across sessions.

Callers may withdraw historical per-turn `system` controls while retaining every
user, assistant and tool-result message exactly. New tail controls are still
delivered once. Terminal checkpoints bind a private, immutable
`history-controls/<history-sha>.json` witness containing only system controls;
keep it with the session state during backup, migration and rollback. Recovery
reconstructs and verifies the original full history hash before resuming. A
missing or altered witness fails closed. Legacy checkpoints can recover one
withdrawn hint before the last assistant only when the current caller supplies
that hint and the original full hash matches; unknown histories remain blocked.

Version-two continuation checkpoints distinguish idle, prepared and
awaiting-tools states. Restart recovery accepts only idle or unconsumed prepared
checkpoints. Resuming a pending tool turn requires the current process owner's
verified history and exact result set; process loss does not silently convert an
unfinished paid turn into an empty session. Version-one checkpoints migrate only
when their original configuration hash matches exactly. Version-two hashes
separate immutable configuration from the two supported per-turn controls.
An older adapter cannot restore these new hashes: rolling code back preserves
the no-replay refusal, but does not promise continuation of version-two sessions.

Pool health reports `pending_tools_sessions` separately from active HTTP leases.
A completed tool-use response can leave no active HTTP request while its native
conversation still awaits tool results. Deployment must drain both counts before
stopping the adapter; a zero HTTP count alone is insufficient.

The key scopes a caller session namespace; a shared key is not a downstream user
identity. Trusted ingress must authenticate people and keep their session IDs
separate. UUIDs and history equality prevent accidental reuse, but are not a
substitute for an authenticated per-user security boundary. Native conversation
files contain private context: retain them only in a restricted encrypted or
otherwise protected state directory, with an explicit retention policy.

### Thinking follows the tool list it was produced with

The provider ties each thinking block to the account that produced it and to
everything sent before it: the system text, the tool list and every earlier
message. A block that no longer fits is dropped, the model answers without that
reasoning, and the answer lists it in `input_transformations`
(`thinking_dropped`, with `prefix_binding_mismatch` when what precedes it
changed). The prompt cache is lost from the first dropped block on.

A caller's Claude Code loads tools as it needs them (WebSearch, WebFetch,
Monitor, TaskStop, an MCP server's tools), so the list it sends grows inside a
conversation. The relay applied the new list at the next verified turn boundary
and resumed its transcript. Every thinking block of that transcript was then
dropped on that request and on each later one: seat 33871, 2026-12-16 to 12-21,
5,216 blocks in 374 answers, 13 of the 14 conversations concerned after such a
change. (The other cause, a stopped CLI's own "Connection closed" result taking
the place of the caller's, is what `drop_unsent_results` removes.)

A turn that brings another tool list now starts from the caller's history
without the thinking produced before, exactly as a turn does after the account
behind the seat is replaced (`cold_reason: tools_change`). The whole prompt is
written to the cache once either way, the tools being its first part. A
history the import cannot carry is resumed where it stands, as before
(`branch_note: tools_replaced_...`). Other controls (`max_tokens`, effort,
thinking display, cache lifetime) do not change what precedes a block and are
still applied in place.

Each request's audit record counts what the provider dropped, by its reason
(`thinking_dropped: {"prefix_binding_mismatch": 3}`), so that a path of this
relay that changes what precedes a block shows next to its `cold_reason`.

## One dispatch per accepted turn

The small Go transport uses the native device's own CA locally and forwards to
the native loopback proxy. Before `/v1/messages`, it atomically consumes an
expiring grant bound to that native session and model. Repeated CLI retries,
output-limit recovery or tool-timeout follow-ups cannot spend a second grant.
No non-streaming fallback is used. A consumed or uncertain dispatch is not safe
to repeat.

If a grant was consumed before an HTTP response could start, an incomplete turn
returns `400 native_request_consumed_no_replay`, retaining its original cause in
the audit. If native health confirms authorization was revoked, the response is
instead `400 device_revoked`, with the original error and `no_replay` recorded
and the authentication latch set. A consumed turn remains non-replayable in
either case. Other inadmissible session continuations also return 400. Returning a
5xx would allow an upstream account pool to send the same paid turn elsewhere;
409 is also retried by some SDKs and remapped by some gateways. A missing final
usage record stays unknown and must be reconciled, never guessed or replayed.

The transport also corrects invalid no-body response framing (for example,
`304` plus a chunk terminator) observed in the native proxy. It does not modify
policy contents, request identity, authorization, telemetry or model data.

SSE is complete only after a genuine terminal event. JSON is returned only after
the complete native message. On caller disconnect the adapter drains the bounded
in-flight response and audits its final usage; it does not replay the request.
The dedicated passthrough gateway also drains that response, records cancellation as
499 and charges the observed terminal usage once. A deadline or missing terminal
is recorded as cancelled_incomplete, without inventing final usage. Ordinary API
routes retain their existing cancellation policy. Reconcile caller, adapter,
vm2api and provider records before asserting downstream billing correctness.

### A request refused for the account's login

A provider-side seat keeps its device while the account behind it is taken out
of service. The first sign is on the model request itself: the provider answers
`401 authentication_error` ("OAuth access token has been revoked"). The
platform's own account event and the next account sync come later (34064,
2026-12-21: 401 at 15:23:33, `account-review-required` at 15:24:06, sync at
15:25:02, scheduling stopped at 15:25:36; the same 401 was the first sign on
five other seats on 12-17 and 12-18).

The CLI answers a 401 by asking once more, and that second request meets the
one-dispatch gate. The turn used to end as `400
native_request_consumed_no_replay`, for the request that met the 401 and for
the caller's next attempts, while the seat went on accepting turns for two
minutes.

Nothing ran and nothing was counted for such a request. When the closed channel
proves it (`native_terminal_error.unauthorized_refusal`: the CLI's `api_retry`
with status 401 before the gate's denial, a single dispatch, no stream event,
zero tokens, CLI totals equal to the earlier completed turns, and the dispatch
proxy's `first-error.json` agreeing where it exists), the caller gets `503
native_account_unauthorized_not_ready` with `retry: same_request`. A pool
continues the same request on another account. The seat takes nothing new for
the refusal hold: 180 s at least, doubling while refusals follow each other, and
then until its own CLI has read a whole `/usage` report that it asked for after
the last refusal. The reading that falls due next is taken at the end of that
time, and the interval runs from there; while it fails, the next follows after
7.5, 15 and then every 30 minutes. `sync_usage` in the console asks for one at
once. With `--no-usage-sync`, or an interval of 0, nothing is read by itself. The conversation is not closed, and
the same request is admitted here again, at most twice, once the account is in
order. Any other denied retry is reported as before.

A verified 401 has one exception. When the consumed grant, the dispatch
proxy's first HTTP error and the current CLI's structured provider error
agree that the same login's OAuth access token was revoked, the worker
persists an empty marker keyed by a hash of the account UUID under
`retired-accounts/` in this seat's state directory. It omits the retry hint.
The marker survives restarts and later swaps. The worker checks it at
admission and dispatch, the service checks before starting and the
management agent reports the matching account as unavailable. A different
login must pass normal verified swap recovery before scheduling resumes.
A missing identity cannot pass the check. Failure to identify or persist a
revoked login falls back to the device latch. Device revocations and existing
latches still require operator recovery. No caller conversation is closed.

## Native authorization health

The account credentials, `claude/current` and daemon binding set must agree with
the configured device. The daemon and account gateway must be healthy with
native reporting enabled. Health also detects global `intercept sync`
authorization errors, which can otherwise be hidden by a healthy account gateway.
Log timestamps assume this native runtime is launched with `TZ=UTC`.

A confirmed revocation creates a persistent authentication latch. Restarting the
HTTP server does not remove it. Readiness errors such as a temporarily missing
state file stop dispatch but do not invent a revocation. There is no automatic
login, rebind or latch clearing.

For an explicitly authorized recovery, preserve evidence, stop the independent
native service, complete official authorization and start it again. Verify the
new daemon and global control state, original egress and official device status
before manually retiring the superseded authentication latch. Never apply this
procedure to an unrelated active device. This fixes a demonstrated stale-daemon
condition; it does not reveal the provider's private revocation rules.

## Build and run

Use Python 3.11+ and Go 1.23+; runtime Python modules use the standard library.
Build on the target architecture, or set Go's normal cross-compilation variables:

```sh
cd integrations/reclaude/native-dispatch-proxy
go build -trimpath -o /private/bin/native-dispatch-proxy .
```

After official native authorization and fixed-egress validation:

```sh
python3 integrations/reclaude/native_http.py \
  --home /private/native-home --root /private/relay-state \
  --key-file /private/relay.key --dispatch-proxy /private/bin/native-dispatch-proxy \
  --reclaude /private/bin/reclaude --binding DEVICE_ID --org ORGANIZATION_ID \
  --concurrency 1 --model claude-sonnet-5-5
```

The relay key must be a private file (0600 or stricter), at least 32 ASCII
characters. The runtime must make the official Claude Code binary available to
the native launcher. Model availability comes from the actual subscription;
listing a model is not proof that the device can use it.

Concurrency is bounded at 1–64 native sessions. Begin at one; measure the real
runtime and tools before raising it. A CLI that has run turns of live
conversations is a process of about a quarter of a gigabyte (264 MiB at the
median and 292 at most, over the CLIs of eight relays on one day), and holds
some twenty threads. An isolated ten-CLI fixture measured about 1.12 GiB and
154 processes; that is not a live-workload memory guarantee. Give the container
memory, PID and CPU limits for the count you set, and retain host headroom for
other accounts.

### Bounded residency

For longer reuse on an always-on host, configure the existing session pool:

```sh
--concurrency 10 --idle-seconds 7200 --prepared-idle-seconds 1800 \
  --memory-high-bytes 3221225472
```

These settings retain a used conversation for two idle hours and an unused
prepared CLI for 30 minutes. Both count against the same process limit.
They do not launch speculative sessions or send model requests to keep
processes alive. Keep the host awake and connected; sleeping or restarting it
discards the warm processes.

Relays that share one machine may be given limits that together exceed it: not
all of them are busy at once, and a caller that fans out into many threads
needs its relay to hold many CLIs for a while. `--host-memory-low-bytes` keeps
the last of the machine's memory from being handed out. While `MemAvailable`
in `/proc/meminfo` (or `--host-memory-file`) is below it, a relay starts no new
CLI: it first stops its own idle ones, longest idle first, and when it has none
refuses with the `native_memory_pressure` it uses for its own limit, which the
caller waits out for a bounded time. A turn for a CLI that is already running
is not held by this. The default is zero (disabled). A value that cannot be
read refuses new CLIs and shows in the health report.

On Linux, the memory guard reads cgroup v2 `memory.current` and discounts valid
`inactive_file` cache, matching vm2api's node working-set measurement. Its default
path is `/sys/fs/cgroup/memory.current`; `--memory-current-file` may point at the
actual containing cgroup. The default threshold is zero (disabled). An enabled
guard refuses admission if the measurement is unavailable. This soft threshold
is separate from the container's required hard limit: deploy the above profile
with a 4 GiB memory limit and no additional swap allowance. On macOS, run this
backend in the existing bounded Linux VM/container; it is not a macOS RSS limit.
Verify actual `memory.max` and `memory.swap.max` as well as Docker configuration:
an observed runtime retained `memory.swap.max=max` until its existing Docker
limits were reapplied with `docker update`, without restarting the container.

Before admission and during the existing 30-second maintenance pass, pressure
reclaims the oldest idle CLI until usage falls below the threshold. Capacity
pressure uses the same policy. Active requests and conversations waiting for
caller tool results are protected. If no eligible process can be reclaimed,
new work receives `429 native_memory_pressure`; unavailable measurements return
`503 native_memory_not_ready` before any model grant. A running inference may
still grow after admission, so the hard cap and host headroom remain necessary.
Reclaimed conversations retain native history for verified resume; a worker
is never reassigned to another conversation. `/healthz` exposes aggregate pool
limits and occupancy, without session identities or context.

For a finite canary, additionally use `--max-requests`,
`--session-budget-usd` and `--proof-file`. The optional proof is a fresh operator
observation with `observed_at_ms`, successful official `quota`/`devices` responses,
an active matching binding and at least 0.60 remaining quota. It expires after
120 seconds and is not polled by the backend. Do not use paid requests as health
checks. A CLI budget is an additional guard, not an exact purchase-price quote.

### How long a conversation is kept

For every conversation a relay keeps one directory per channel (checkpoint,
grants and receipts, the CLI's output), the registry of the conversation's
channels, and the CLI's own transcripts under the account profile
(`projects/<working directory>/`). Until 2026-12-14 nothing removed them.

`--session-retention-days` (default 7; 0 keeps everything) removes a
conversation once every one of its channels has been quiet for that long and
none has a CLI (`native_retention.py`). A conversation goes whole or not at
all:

- its channel directories are moved to `sessions/.retired/` under the pool's
  lock, after looking at them once more there, so no request can be given one;
- the registry and its `.no-branch` marker are removed last;
- the moved directories and their transcripts are then deleted. What a stopped
  relay left in `.retired/` is finished at the next pass.

Searches are removed alone, as are transcripts whose directory is already gone
and `.prepare-channel-*` directories left by a relay that stopped while
preparing a channel. A registry or marker that cannot be read keeps its whole
conversation. A link is neither followed nor removed.

A caller who returns after the period is served as a conversation the relay
has not seen, from the history in the request. An exact repeat of a request
older than the period is no longer refused as a repeat.

The first pass runs ten minutes after the relay starts, then once an hour; a
backlog is removed twenty conversations at a pass, thirty seconds apart. Each
pass that removed something is an audit record (`operation: "retention"`, with
counts). Nothing is removed while a release holds the relay
(`management-paused`): the release compares grants and receipts before and
after its restart.

### Request bodies sent as what differs

A conversation sends its whole history with every turn, and between a seat
gateway and its relay that body crosses a link that carries one to two
megabytes a second. Over two days on three seats (685 turns, 2026-12-14) the
first event of an answer came after 5.2 s at the median: 2.7 s before the
request left the relay and 2.8 s for the provider's first byte. Before it
left, a warm turn spent 0.2 s with a body under 100 KB, 2.1 s under 4 MB, and
6.5 s (27 s for the worst tenth) with 8 MB and more. The relay's own work on an
8 MB body is 0.2 to 0.4 s; the rest is the body arriving, and while a large
body arrives the other requests on the link wait.

Consecutive bodies of a conversation begin with the same bytes. A gateway that
marks its bodies (`X-Native-Relay-Body: full`) has each one kept by the relay
(`state/bodies/<conversation>/<sha256>`, for thirty minutes from its arrival,
which every answer says: `X-Native-Relay-Body-Kept: 1800`) and is told its
handle (`X-Native-Relay-Body-Stored`). Its next body may come as
`X-Native-Relay-Body: delta`: the handle, how many of that body's first bytes
to keep, the rest, and the length and SHA-256 of the whole body
(`native_body_delta.py`; the gateway's side is in `src/lib/pool/api-protocol.mjs`).

For a body of at least 512 KiB, a gateway can also reuse unchanged message
history or large attachments after a tool list or earlier message changes.
The gateway records the byte offset of the messages and reuses the standard
block hashes to find matching history after a shift. It hashes at most one
extra body's worth of bytes per request, across all candidates. The attachment
index stores offsets, sizes and SHA-256 digests of at most 64 large data fields.
Neither index retains the message text or attachment contents. A stored handle
with `X-Native-Relay-Body-Parts: 1` and sufficient advertised lifetime enables
this form for that endpoint and session. When it saves more than 64 KiB over
the ordinary prefix or full body, the delta carries alternating literal strings
and ordered non-overlapping byte ranges from one base. The receiver checks
bounds before reading, verifies the full length and SHA-256, and checks the
reconstructed tenant and session against the base before storing or dispatching.
The audit marks successful reconstruction with `body_ranges_reused`.
The original bytes, cache annotations and tool order remain unchanged.
This saves transport bytes only. Changes to tool definitions may still require
the model provider to rebuild its prompt cache. The gateway never changes the
tools offered to a turn to obtain a cache hit.
An older gateway continues to use the prefix form. An older worker advertises
no range capability. If rolled back after advertising it, the old decoder
rejects the unfamiliar envelope before dispatch.

Every answer also says which request fields the relay takes
(`X-Native-Relay-Fields`). A gateway that has read it refuses a request with
any other field where it is, in the relay's own words, without sending the body
over. Claude Code's auto mode starts every conversation with such a field
(`safeguards`) and leaves it out once it is refused: told at once, it asks one
time too many; told 45 seconds later, inside a stream the gateway had already
started, it did not understand and asked up to five times.

The relay interprets nothing and trusts nothing: the rebuilt bytes must have
that length and that SHA-256. A handle it no longer has is
`409 native_body_base_unknown`, any other body than the one meant is
`409 native_body_delta_mismatch`, and the gateway then sends the body whole.
A 400 from a legacy receiver with `invalid_body_delta` or `model_not_supported`
and no stored handle also permits one full send. A missing handle alone does
not establish that the request was refused. A lost response or a reset after
acceptance never permits replay.

A conversation that runs subagents is several threads at once under one
name, each sending its own growing history. Until 2026-12-15 the relay kept a
conversation's three newest bodies and the gateway remembered three. A gateway
learns a handle with the first event of the answer, seconds after the body
arrived, and by then three more bodies of the other threads had arrived: on
the busiest seat that day 301 of 1246 requests named a base already gone, and
each of them crossed the link twice, the second time whole (341 of 440 MB of
its bodies were sent, against 44 of 271 MB on a seat without such a
conversation). A relay now keeps every body for its thirty minutes, the oldest
going first only when a conversation holds more than 1 GiB or the relay more
than 3 GiB. For a relay that says so, the gateway remembers the newest body of
each of a conversation's threads, sixteen at most, for twenty minutes: a body
that begins with three quarters of an older one continues that thread and takes
its place. When such a relay refuses a base, the gateway forgets that base and
the ones it learned before it, and nothing newer. A relay that does not say how
it keeps bodies is treated as before, three per conversation and all of them
forgotten on a refusal, so the two sides can be released in either order.

The gateway sends the fields with what stays the same in front: the tool
definitions, the system text, the other fields, and the messages last. In the
order they arrive the tools follow the messages, and a conversation of 3 MB
sent 214 KB of every turn again, 202 KB of it Claude Code's tool definitions;
in this order the same turns send 4 KB. A relay reads the fields by name, so
their order is free. The tool definitions are also the same in every
conversation of a client, so the first body of a new conversation is shortened
against the newest body of another recent conversation with the same relay
(the last six). Only bytes the two bodies have in common are taken from the
other one, and the SHA-256 of the whole is checked as always.

Bodies under 64 KB are neither marked nor kept. A relay that does not know the
header returns no handle and always receives whole bodies, so the gateway and
the relays can be released in either order. `--no-body-delta` turns keeping
off. What the caller's request is, and what the CLI sends the provider, do not
change by a byte.

On real traffic (seat 34053, 2026-12-14, a 3 MB conversation, before the
fields were reordered): the first body arrived whole in 12.1 s, the next five
in 0.7 s at the median, 8% of their bytes.

The audit has `body_read_ms` for every request, and `body_sent_bytes` beside
`input_bytes` when the body arrived shortened. The larger share of a very large
turn is not on this link: the CLI then uploads the same megabytes to the
provider through the seat's own exit (first byte after 23 s at the median for
8 MB and more), which a relay cannot shorten.

## Regression checks

```sh
PYTHONPATH=integrations/reclaude python3 -m unittest discover \
  -s integrations/reclaude/tests -v
cd integrations/reclaude/native-dispatch-proxy
go test -race ./...
```

Set `NATIVE_CLI` to an unmodified executable to include the real-CLI output-limit
test. Run actual-CLI fixture suites in a network-disabled lab with synthetic
credentials. Live acceptance is separate: fresh intent, valid official quota,
fixed exit, real client tool/history/isolation, cancellation/terminal usage,
four-way accounting and a meaningful authorization observation window. A provider
`stop_reason: "refusal"` is a terminal response, not a missing stream or a device
revocation: preserve it and its usage without automatic fallback. Record transport
completion separately from a normal-output acceptance assertion. Keep the
production account paused until the applicable gates pass.

## Cold-start latency

Keep native authorization and policy readiness checks in the request path. An
optional [private DNS cache](dns-cache/README.md) can reduce repeated DNS round
trips using the existing guarded helper, without changing the model backend or
sharing CLI context between conversations. Its deployment requires no relay or
OAuth-slot restart. DNS readiness timings alone do not establish end-to-end
first-token improvement.

### Explicit session preparation

The private native backend can opt in to `--allow-prewarm`. It then accepts an
authenticated `POST /v1/messages/prepare` with the same validated Messages body
and caller session ID as the intended first request. It launches that session's
native CLI, waits for the real policy and native `initialize` acknowledgement,
and returns JSON such as:

```json
{"ready":true,"reused":false,"model_dispatches":0,"idle_ttl_seconds":120}
```

The preparation request does not submit its user messages, create a model grant,
append conversation history, or consume the operator's model-request budget.
Send the actual prompt separately to `/v1/messages`. Model, system context,
tools, output limit and other launch configuration must remain identical; user
text can change before the first real turn. Each process belongs to exactly one
authenticated key and caller session. Existing conversations still require
their verified history. No prepared process is reassigned to a different
conversation, and no native authorization or telemetry is synthesized.

Preparation uses the same concurrency gate and bounded session pool as inference.
An unused prepared CLI expires after `--prepared-idle-seconds` (default 120,
bounded by the normal idle limit), checked by the existing 30-second reaper.
Both idle limits must be positive and at most 24 hours. Actual conversations
retain the configured normal idle limit. Closing CLIs remain counted until exit, while
unrelated sessions can continue without waiting under the pool lock. Only a
checkpoint explicitly recorded as never dispatched may restart empty after
expiration; consumed, failed or uncertain turns retain no-replay protections.

The native control handshake follows the official SDK's
[streaming-input initialization](https://github.com/anthropics/claude-agent-sdk-python/blob/main/src/claude_agent_sdk/_internal/query.py).
Normal multi-turn reuse follows the native
[persistent streaming-input session](https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode).
The preparation endpoint is a backend extension, not part of Anthropic Messages:
the ordinary vm2api/Sub2API route does not automatically call or forward it.
Keep it private behind the same authentication and network restrictions. A
trusted caller integration must prepare the actual session while the user is
still composing input; adding preparation immediately before an awaited request
only moves the same cold-start delay. A new Sub2API account test intentionally
creates a new UUID and therefore remains a cold-session measurement.

Audit records distinguish `operation=prepare` from `messages`, report native
CLI reuse and pool lease time, and timestamp the first non-empty text delta.
Handshake bytes and readiness responses are never reported as model first tokens.


When the ReClaude gateway returns HTTP 502, 503 or 504 on a dispatched model
request, the per-CLI proxy records its first status against the consumed grant.
The client receives a non-retryable error. A second SDK attempt cannot supply
a quota window or replace the first status. The public error retains
`native_request_consumed_no_replay`. An exact retry of an indexed claim
without a terminal receipt also returns a non-retryable 400.
This receipt records dispatch, not upstream billing.

A 502 or 503 with the full proof of `unbilled_gateway_failure` (a single
attempt refused at the response headers, no stream event, zero tokens on the
turn, CLI totals equal to the earlier completed turns) is `400
native_upstream_gateway_error` with `details.retry = "same_request"`: the
caller may send it again, at most twice per conversation on this seat. With
`--gateway-failover` it is a 503 with `unbilled: true` as well, and a pool
continues the same request on another account. The option is off by default.
The proof is what this side can see. It cannot show whether the provider had
begun on the turn before its gateway gave up: of 105 such refusals half came
36 seconds or more after the dispatch (2026-12). The audit files of all seats
hold 320 with the full proof (2026-11-20 to 12-19). In 93 the same request was
answered later on the same seat, and each of those answers wrote prompt cache. A 504, or anything less than
the full proof, stays consumed. This seat cannot count the accounts a request
has been to; the pool in front must limit that.

For a fresh instruction, retain the local conversation and let the shared pool
choose an available account. If the original session remains held, Claude Code
supports `claude --resume <session-id> --fork-session` to carry the local
history into a new session. Inspect any pending tool's actual outcome first.

### Background requests and completed conversation branches

Claude Code may send an auxiliary request (for example an away summary) using
the main conversation ID, model and system prompt. Its result is not necessarily
part of the next caller transcript. A completed auxiliary turn must not make the
main conversation permanently fail `history_prefix_mismatch`.

When an idle channel diverges, the selector checks at most eight recent completed
end-turn receipts. Only an exact, hash-verified shared prefix with new caller input
can create an independent native transcript. The original checkpoint and consumed
grants stay immutable; only the new final turn is dispatched. Tool graphs still
require complete result sets, and pending, unknown, failed or cross-tenant scopes
cannot escape their existing guards. This does not use prompt wording to identify
background work and does not treat a retry as a new request.

### Answers without a resume point

The CLI writes an answer into its transcript block by block. An answer with no
block (a `max_tokens: 1` probe, a turn that ended with nothing) leaves no line a
later turn could resume at, and the transcript of an answer cut at a stop
sequence holds text the caller never received. Such an answer is still complete
and paid for. It is delivered; its claim records `state: complete` with the
terminal usage and no history boundary; its CLI and proxy are stopped and the
channel is retired like a locally closed failed one. The request stays consumed
(an identical repeat is answered from the reply cache while it lasts), and the
next turn imports the caller's history into a new channel. A Claude Code caller
sends an empty answer back as the text `(no content)`; the import leaves that
message out, as it does an answer that shows only thinking, because the CLI
drops both when it loads a transcript.

### Calls to a tool the caller did not register

The API does not hold a model to the tools of a request: an answer may call any
name, and the API delivers the call as the model wrote it. A Claude Code caller
lists tools it has not loaded yet by name in its prompt, and the model sometimes
calls one directly; the caller then runs the tool or answers with an error the
model reads. The CLI of this relay has only the caller's registered tools, under
the `mcp__caller__` namespace. It would answer any other call itself ("No such
tool available") and ask the provider again, which the one-dispatch guard
refuses.

Such an answer is delivered whole, like any answer that ends in tool calls. The
call is shown under the caller's name: the namespace is taken off
(`mcp__caller__TaskStop` is `TaskStop`); a call that garbles the namespace
itself (`mcp__caller:Bash`) is the caller's tool of that name when the caller
registered it; a name without the namespace is left as written. The CLI and its
proxy are then stopped and the channel is retired as for an answer without a
resume point, so every result of that answer, for registered tools as well,
comes back through the caller's history into a new channel. The request stays
consumed and its repeat is answered from the reply cache.

A name that the API would not accept in the caller's history (other characters,
more than 64) has no form the caller could send back. That turn, a structured
answer that calls anything but its one private tool, and a relay that may not
import history still end with `native_requested_an_unregistered_tool`. Until
2026-12-15 every call to an unregistered tool ended that way, after the provider
had answered: the caller's own retries of the request were refused as repeats,
and the conversation went on only once its user typed something new.

### Tool calls answered by more than one turn

A subagent forked at a tool call sends the parent's history, the call (alone, or
with the answer's other blocks) and a placeholder result, then its own task. The
parent later sends the real result for the same call. Both are turns the caller
composed. Every claim records `tool_results`: for its final user turn, a digest
of what each tool call was answered with (normalized content and `is_error`; no
content is stored). A request whose results are all for calls this caller
session was issued, and whose set of results no consumed request has been given,
may run in a channel of its own from the caller's history
(`verified_other_tool_results`) when the calls' own channel cannot take it. The
same results in another shape are the turn that already ran and stay refused,
also on the calls' own channel and on a handoff. The rule is off for calls
issued before a claim that recorded no results (workers before 2026-12-14), so
those sessions keep the earlier refusal. Results that an idle channel waits for
do not wait behind a busy channel of the same configuration: forks of one answer
run side by side.

### Channels that branch off a turn start from its transcript

A channel created for a turn that continues one this relay ran (a subagent
forked at a tool call, or the parent's real results after a fork took the
parent's channel) is not rebuilt from the caller's history. A rebuilt transcript
has the CLI's environment, model and date notes after the last turn instead of
the first, carries no thinking, and lacks the CLI's own request records, so the
provider's cached prefix is missed for the whole conversation. Three forks of a
26k-token parent each wrote 26k tokens and read none (34059, 2026-12-14).

The new channel copies the lines the parent's transcript holds before the
answer, changing only the session id and working directory at the top of each
line; every changed line must parse to the original with exactly those fields
replaced. The answer, as the caller composed it, and the new user turn come
from the caller's history as before. The answer's thinking is kept only when
the caller sent the whole answer this account issued.

It applies when all of these hold, and otherwise the channel is imported as
before (`cold_reason: "import"`, with `branch_note` naming what did not hold):

- the caller's history up to the answer is exactly the request a paid tool turn
  of this conversation was asked (the claim of that request is found by its
  digest), and the results are for calls of that turn;
- the turn ran with the same model, system text and tools;
- the account that produced it is the one this relay still has;
- the transcript is a regular file of at most 64 MiB in which the answer, or the
  point where a running turn's answer will begin, is found.

A turn that is still running is a branch point too. The CLI writes an answer's
lines when the answer has ended, so until then its transcript ends at the
turn's input and the record of the request sent for it, and the whole file is
copied. The calls its answer has issued so far are known from their last stream
event until the answer ends; results for them are admitted beside the busy
channel instead of waiting for it (a subagent's first answer after 4.9 s
instead of 15.5 s, 34059). Results for a call that is not complete yet, and
results arriving once the answer has ended, wait as before: the latter may be
the parent's own next turn.

The first turn of a branched channel reports `cold_reason: "branch"`. If it
fails, branching is off for that conversation (`<session>.no-branch` beside the
channel registry); after three failures in a row it is off for the worker until
restart (`pool.native_branches.enabled` in the health snapshot, with counts). A
start that never dispatched is imported when the caller asks again. Start the
worker with `--no-native-branches` to import every such channel. The rule about
which results may run is unchanged: this only decides what a new channel's
transcript is made of.

### Durable session failure boundaries

A completed native terminal and an HTTP delivery failure are different states.
The HTTP worker drains the native terminal for accounting after a client disconnect,
then retires the transport without invalidating the committed conversation. Partial
or unknown outcomes still fail closed; the same paid input is never dispatched again.
Conversation evidence errors and pending-tool channel conflicts return 400 rather
than a retryable upstream 502. Capacity and readiness retain their existing 429/503.

New channels use the same prepare-then-publish operation as paid history branches.
A factory error leaves no registered conversation. An unpublished prepared directory
can finish registration after restart only when it contains no grant or consumed record.

Every new caller grant records its native session ID and stdout boundary before
publication. A failed indexed channel is eligible for a new generation only when the
bounded output after that boundary, the matching consumed grant and the native
terminal prove a quota rejection with all four token counters and cost equal to zero,
and its official reset has passed. The old channel and receipts remain immutable;
all earlier paid hashes remain in the logical session's deduplication set. The next
authenticated caller supplies the history to import; no background retry is scheduled.
Missing offsets, incomplete terminals, unknown dispatches and nonzero usage never
qualify. Pending tool results remain bound to their verified channel/configuration.

### Pending tool handoff and terminal errors

A completed native tool response owns a unique set of tool results within the
trusted account/session scope; it does not own every later caller configuration.
If a caller changes model, system text or earlier history while returning those
results, validate its complete tool graph and the original paid tool IDs/names,
then import the caller's history into a separate native channel. Persist the
handoff before admission, so one pending boundary cannot be consumed again via
another model, edited result or worker restart. The original transcript and grant
remain unchanged. Unchanged compatible history keeps the resident CLI path.

A native `server_error` can precede its usage delta and terminal result. Drain
those events without emitting a success stop, and retain the actual delta usage;
assistant/result placeholders are not accounting values. A read-only, single-grant
proof of the complete native error terminal permits a subsequent new request to
use a fresh channel. The old request stays consumed. Missing or mixed terminal
proof and official policy refusals remain blocked. A live in-flight claim is
reported separately from crashed/unknown evidence; an identical in-flight request
cannot be retried on another account.

A completed native turn with `stop_reason: refusal` closes the logical session
for that tenant on the first refusal. Preserve the terminal frame and its usage.
The worker records the consumed claim as `policy_refused` and leaves a durable
`.policy-closed` marker for that logical key. A changed model, edited message,
new channel or later restart must still return `upstream_policy_refused_no_replay`.
Recheck the marker before granting a dispatch to a channel that was already
leased. Other tenants and other sessions remain independent.
Never turn a provider refusal into a history mismatch, an implicit retry, or a
new resume point; historical uncertain claims still remain blocked.

### Official quota after a verified replacement

The default quota reader is pinned to a billing account. For a seat with
verified swap recovery and a carpool quota, an administrator can opt in by
setting `follow_verified_swap: true` in both the Mac carpool reader and
the manager's `official_quota` configuration. Set the reader's
`scope_command` and `publish_command` to run the trusted command
`publish_verified_quota.py CONFIG scope` and `... CONFIG publish` respectively
over the existing SSH transport. The reader and publisher check the native
organization before and after the browser read. The active account in the
official organization, enabled billing account and original device must
agree. A change during the read discards the observation. The manager
checks the native organization again on every refresh. A stale or missing
sample cannot release a verified swap. The publisher only reads status
and writes the scoped quota file. It cannot start or resume a seat.
