# Native Relay management in the VM console

This optional integration adds a **native Relay** section to the main VM page.
It does not register the ReClaude container as a kin OAuth slot: kin's reset,
kernel, credential import and device operations do not apply to this runtime.
The existing Pro VM list, pool and lifecycle remain unchanged.

The management server binds **loopback only**. Reverse-proxy
`/api/panel/native-relays` to it on the main console origin. Every request is
authenticated against the main panel's live `/api/panel/me` endpoint and requires
the admin role. Mutations also require the configured Origin, JSON content and a
fresh UUID operation ID. An ambiguous or consumed operation cannot be replayed.
Other deployments may omit this route; the UI hides the optional section on 404.

Seats can also be added from this section: see [ONBOARDING.md](ONBOARDING.md).

Configure administrator-owned JSON with these fields (no client-supplied paths):

| Field | Meaning |
| --- | --- |
| `id`, `name`, `node` | Stable runtime ID and display labels |
| `binding`, `sub_account`, `concurrency`, `models` | Accepted native device and dedicated account policy |
| `guard_file`, `guard_revision`, `expected_ip` | Existing exit guard; read only |
| `guard_source` | Optional `runtime`: validate the NAS agent's live guard snapshot against the same pin/revision; never fall back to a local shadow |
| `state_dir` | Private management intents, audit and authorization latch |
| `panel_me_url`, `origin` | Fixed main-panel authentication URL and public console origin |
| `runtime_command` | Fixed argv invoking `management_agent.py CONFIG` over existing SSH |
| `sub_command` | Fixed argv invoking the scoped Sub2API broker |

Run `management_server.py --config CONFIG --port LOOPBACK_PORT` with restrictive
file permissions and systemd resource limits. The included `management_sub.py`
uses the existing **local** native Sub2API admin helper. A dedicated SSH key can
be limited with `restrict,command="python3 BROKER CONFIG"`; generate the private
key on its owner host and copy only the public key. This broker changes only the
configured account's `schedulable` field, never groups, credentials or other
accounts. Resume verifies the account's base URL, groups, model list and limit.

The NAS agent config names its existing `home`, `binding`, `container`, `unit`,
`expected_ip`, HTTP `state_dir`, `auth_latches` and private `health_url`.

- **Shared-pool scheduling:** `pause_schedule` and `resume_schedule` change only
  the dedicated Sub2API account's native `schedulable` flag. They preserve active
  requests, waiting tool continuations, prewarmed CLI sessions and OAuth. Direct
  Relay API access is unaffected. Resume requires the running worker, original
  authorization and a fresh fixed-exit verification. It cannot restart a stopped
  worker, clear an authorization/exit latch or remove a native quota cooldown.
  Unknown outcomes must be read back, never automatically retried.
- **Stop Relay:** pause its Sub2API account first, close new admission, wait for
  active requests and final usage, then stop only the HTTP worker. If draining
  takes too long, leave it paused and running; do not kill a charged request.
- **Start Relay:** require healthy original native authorization and the unchanged,
  fresh exit guard; verify the container's exit with two HTTPS services, start
  the worker, check readiness, then resume the dedicated Sub account.
- Native container/HOME, OAuth daemon and telemetry remain running and intact.
  Buttons intentionally control the Relay worker, not device enrollment or the
  host VM. Container state is displayed separately.
  Completed turns retain their verified continuation checkpoint. A completed
  tool-use turn can resume after the idle CLI is suspended, with exactly the
  pending caller tool results. Failed/in-flight turns remain blocked.
- A confirmed native revocation or auth latch pauses the dedicated account before
  persisting management evidence. A 30-second read-only watcher performs this
  check without model requests. It never rebinds, rearms an exit guard, accepts a
  new IP or clears an authorization latch. Errors never mean healthy.
- Logs expose only bounded request metadata, terminal usage and management events;
  no request bodies, prompt history, tokens or raw daemon logs.

Use `native_service_control.py` for the worker's systemd prepare/stop hooks. Its
bind check uses the same `SO_REUSEADDR` as the HTTP server, allowing restart after
completed health connections while still refusing an existing live listener.
The stop helper verifies the recorded PID belongs to the configured HTTP worker.
It never targets the ReClaude daemon.

## Compatibility and deployment

Sub2API's native account test sends `temperature: 1`. The native backend accepts
only that numeric default, normalizes it with omission for session continuity,
and lets the genuine CLI use its default sampler. Non-default/invalid values and
unknown parameters remain pre-dispatch errors. This follows the
[official API migration guidance](https://platform.claude.com/docs/en/api/migration-2026-10-21).
Fable remains allowed on this independent API backend; Pro-slot Fable bans are
unaffected.

Two controls that the CLI cannot be given are handled where the request enters
and the answer leaves the relay. `stop_sequences` (up to 16 non-blank strings):
the model writes on, and the answer is cut before the first stop sequence in
its text, later blocks are dropped, and it ends with `stop_reason:
"stop_sequence"` and the matched `stop_sequence`. Usage stays what the provider
counted. They cannot be combined with a structured `output_config.format`.
`fallbacks` (`"default"` or a list of `{model}` entries): accepted and not
passed on, because the relay only ever runs the requested model, which that
permission covers. claude-cli 2.1.345 sends the first with its permission
classifier and the second on its main loop. A rejected parameter the relay does
not know is named in the audit row (`unknown_parameters`) only when it has the
shape of an API field name; values are never recorded.

A subagent's channel, and any other channel that continues a tool turn this
relay ran, starts from that turn's own transcript so that the provider's cached
prefix is read (`cold_reason: "branch"`); see "Channels that branch off a turn
start from its transcript" in [NATIVE-CLI.md](NATIVE-CLI.md). A row with
`branch_note` is such a channel that was imported from the caller's history
instead, and why. The worker's health snapshot reports
`pool.native_branches` (`enabled`, `started`, `completed`, `failed`,
`failures_in_a_row`); `--no-native-branches` turns the behaviour off.

For a live deployment that cannot reload the main gateway, publish the console
static build in a separate asset namespace and add exact Nginx console-index
locations plus the management route. Run `nginx -t` and gracefully reload only
Nginx. Retain the original assets and all other locations for rollback. This does
not change the main gateway image or implicitly restart its slots/exit helpers.
Persist and document this frontend overlay for the next full gateway upgrade.
Check every local JavaScript/CSS URL referenced by the actual index, including
its module imports, and open the keys page in a real browser. An index returning
200 does not prove its assets exist. When assets use `/assets/`, serve that path
from the same build, with the prior gateway as a fallback for old hashed files.

Before replacing the separate HTTP worker, pause only its Sub account, drain and
back up the exact source/unit hashes. Keep the original native daemon and guard.
Afterwards compare all protected Pro slots, keys, proxies, concurrency and guest
start times. On failure leave the new account paused, repair or roll back only
these independent components; never restore entire databases or OAuth homes.

With history import enabled, callers may return after completing additional
turns elsewhere. Their history must still contain the exact saved prefix and a
complete tool-result graph. The adapter preserves the old native transcript,
imports the extended context into a new segment in the same authenticated
session directory, and dispatches only the final new user input. Changed prefix,
model/system, unfinished paid turns and duplicate requests remain rejected.

Tests use local fixtures and a network-disabled genuine CLI, including Fable,
default sampling, terminal SSE, authorization failure, drain and original-IP
gates. This proves adapter compatibility without buying model calls; it is not a
claim of a fresh paid Fable generation or permanent authorization stability.

### Relay usage and official plan usage

Each Relay management configuration can select a read-only SQLite ledger with
`usage_ledger: {"path": "/private/gateway/data/kin.db", "account_id": "ek_..."}`.
Use the native backend account ID. Rotating an inbound API key retains the
account's usage. The rolling five-hour, seven-day and retained-history totals use
`usage_logs.total_cost` in USD, including metered partial responses. The UI
reports records without pricing separately. A missing ledger displays an
unavailable state.

The card labels these amounts **本 Relay / 近5H / 近7D**. Official percentage
windows are labeled **官方 · 全员** because other members and devices using the
same upstream account also consume them. The rolling local amounts and fixed
official reset windows have different boundaries; do not subtract them to
estimate another member's use. Dollar plan balances and percentage windows have
independent freshness indicators. A passed reset retains the previous reading
with a stale warning until a new official observation arrives.

Quota-aware scheduling belongs to Sub2API's native account/model cooldowns,
not the display. A consumed native rate-limit result may record the model's reset
time for subsequent requests, but must retain `no_replay` for the request already
dispatched. Do not convert that result into a retryable response. Carry full
client history when switching between Relay and Pro; an upstream session ID alone
cannot transfer context. Fable must never fall back to Pro accounts.

For the official quota, configure `official_quota` with a private snapshot
`path`, the ReClaude `org_id` and the provider's numeric `account_id`. The
snapshot is also scoped to the configured native device `binding`.
`quota_sync_mac.py CONFIG` uses a selected, logged-in Chrome profile through
the installed TMWD stdio bridge. It reads the first-party billing and device
APIs inside the browser. Only the matching organization, account, device,
amounts and timestamps leave Chrome. Its trusted local config names the
`profile`, `binding`, `org_id`, `account_id` and fixed argv
`publish_command`. Use an existing private operator transport to run
`python3 publish_official_quota.py MANAGEMENT_CONFIG` with the observation
on stdin. The publisher checks scope, recency and order before atomic replacement.

A reader interval of five minutes fits the ten-minute freshness indicator.
When Chrome is offline, its login expires, or the reported window resets,
the card dates the last observation. The organization window can also include
activity from other devices. Both views are admin-only. The percentage windows
are independent of Relay admission and lifecycle.

The seat's dollar quota does affect scheduling. With 1% of the quota or less
left, the manager pauses the Relay's Sub2API account, leaves in-flight turns and
the worker alone, and records `seat_quota_paused` with a marker in the state
directory. It resumes only a pause it made itself: the marker is still there, the
account is still paused, at least 5% of the quota is available, the Relay passes
the same readiness checks as a manual resume, and the exit check succeeds. A
manual pause or stop removes the marker, so a reset never undoes an operator's
pause. Manual resume and start answer `seat_quota_exhausted` while the seat has
no quota.

The reader is often away, so the decision does not need a fresh reading. A stale
reading is carried forward with the cost the Relay metered itself since that
observation, plus a 5% margin; ten minutes after the official reset time, only
cost metered in the new cycle counts. The management API returns this figure as
`seat_quota` with `source` `official` or `estimated`. The estimate cannot see
other devices on the same seat, and a reset time more than a week old gives no
figure and no automatic action. Without a configured `official_quota` and
`usage_ledger` nothing is paused or resumed automatically.

### Plan usage from the relay's own CLI

The worker keeps the account's usage windows itself, so the percentage windows no
longer depend on a browser reader. Every turn's `rate_limit_event` is recorded, and
a CLI of its own runs `/usage` when nothing was observed for `--usage-sync-seconds`
(default 1800) or some window was last read twice that long ago, so a relay with
traffic rarely starts one (`0` reads only on request, `--no-usage-sync` turns the
reader off). While a window stands at 90% or more it reads three times as often,
because other members of the account can use up the rest unseen, and it reads
again right after a window's reset time. That CLI gets a dispatch
proxy that never holds a grant: a model request cannot leave it, and a report for
which the proxy counted an attempt is discarded. A reading takes about eight
seconds, costs no quota and leaves no transcript.

`/healthz` reports `plan_usage` (windows `seven_day`, optional `five_hour` and model-scoped
weekly windows such as `seven_day_fable`, each with its own time and source
`cli_usage` or `turn`, plus the reader's `sync` state) and `performance` (rolling
figures of the relay's own requests: time to the first event, cache-read share,
warm reuse, top error codes). The NAS agent passes both on in `runtime`, with
`pool`, `execution_slots` and `launch_backoff`. The console action `sync_usage`
writes `usage-sync.request` into the worker's state directory and waits for the
reading; it changes no scheduling.

A recent reading at or over its limit, with the reset ahead and extra usage known
to be off, closes admission for the models it covers: the worker answers 429
`native_rate_limit` with `unbilled` and `reset_seconds` before it leases a session
or starts a CLI. The seat gateway turns that into `model_cooldown`, a pool cools
the model on this account until the reset and gives the same request to another
account, and the conversation's channel on this relay stays as it was. A reading
is acted on for two sync intervals and at least twenty minutes, the same span
after which `plan_usage.stale` turns true; an older one closes nothing and the
provider answers instead. `official_windows` from a browser reader
stays supported for deployments that still run one.

### When the provider replaces the account behind a seat

ReClaude takes a seat's underlying account out of service and replaces it itself;
its account sync then answers 403 `account_needs_review` or `account_banned`
("当前绑定账号暂不可用，系统将自动处理"). The device and login stay valid, so this is
not a revocation and no latch is set.

- The worker's readiness check names it `native_account_needs_review` or
  `native_account_unavailable`. While it holds, every request is answered 503
  `native_not_ready` before a session is leased or a CLI started. Nothing is
  dispatched, so a pool gives the same request to another account, which imports
  the caller's history.
- The manager pauses the seat's Sub2API account and keeps `account-review.json`.
  Status reports `upstream_swap` (`active`, `since_ms`, `last_seen_ms`, `count`,
  and after it ends `cleared_ms` and `replaced`, from a digest of the
  organization the NAS agent reports in `runtime.account`). The digest and the
  plan tier are the only account facts that leave the seat.
- Scheduling stays paused until an operator resumes it. With
  `auto_resume_after_swap: true` in the management configuration the manager
  resumes its own pause once the refusal has ended, the worker has no launch
  pause, a `/usage` reading through the relay's own CLI succeeded after the
  refusal ended, the usual readiness checks pass and the exit check succeeds. An
  operator's pause, a quota pause and a revocation are never undone by it.
- A conversation that returns to the seat after the replacement is imported from
  the caller's history without the thinking the previous account signed, tool
  calls and results intact. The worker records a digest of the organization with
  each completed turn (`organization.safe.json` beside the checkpoint) to know.
  This is the relay's form of the genuine client's notice "Claude can't use
  thinking from another organization": that notice is raised by a signed-in
  client whose own login moved to another organization; a caller using an API key
  through the relay never receives it.

### When a seat cannot serve

The manager reads a seat every half minute. A seat that shows one of these faults in
four readings in a row (a minute and a half) stops being scheduled, and
`seat-fault-pause.json` keeps the reason. Turns already running are not touched.

| Fault | What the reading says | What brings the seat back |
| --- | --- | --- |
| `http_stopped` | systemd reports the worker's unit inactive | an operator (`start` or `resume_schedule`) |
| `daemon_stale` | the check `native_daemon_stale` | a heartbeat written after the pause |
| `upgrade_required` | the provider answers the account sync with 426 | a later sync it answers |
| `launch_failures` | three or more launches refused in a row | a launch count of 0 and a `/usage` reading begun after the pause |

- A reading that fails, a worker that does not answer or a state that cannot be read is
  neither a fault nor health. It pauses nothing and brings nothing back; the audit
  event `seat_state_unknown` reports it once. A broken line to the machine therefore
  never stops a seat.
- Only this pause is undone by itself: four readings without a fault, the evidence in the
  table for every fault recorded, the checks of a manual resume and a fresh exit check.
  Time alone brings nothing back, and a restarted manager counts anew.
- It is opt-in by the seat's `verified-swap.json`. A seat without that file, one kept for
  its owner among them, stays paused until an operator resumes it.
- A seat that was not scheduled when the fault appeared gets no record and is never
  started. An operator's pause, stop or resume during the pause ends the record and
  stands. So does an account the provider refuses meanwhile. A change made directly in
  Sub2API is noticed when the seat is found scheduled; one that is taken back between
  two readings is not.

Status reports `seat_fault_pause` (`at`, `faults`) while it lasts. Audit events are
`seat_fault_paused`, `seat_fault_resumed` and `seat_fault_pause_superseded`.

A launch waits at most 30 seconds for the provider's policy confirmation, and 15
when it only probes whether launches may resume (800 launches confirmed in 2 s at
the median and 13 s at the most). A caller used to wait 90.

### Multiple native accounts

Repeat `--config` for each enrolled account on the same loopback management server. Give each configuration its own Relay ID, device binding, Sub2API account, state directory and fixed broker commands. All entries use the same panel authentication URL and browser origin. Each monitor refreshes its own account. A controller outage or device revocation is reported on that account's card. Start, stop and log requests carry the Relay ID in the path. Keep one native HOME, worker port, session directory, API key and usage ledger per account.

Use the account's own verified model allowlist in Sub2API. During enrollment, test through a temporary group containing only that account and reconcile each terminal response with the native and Sub2API ledgers before admitting shared traffic. The per-Relay concurrency limit applies independently.

The default native worker still waits for the organizational policy confirmation. For a personal Max binding, the worker supports `--recognize-personal-max`. It requires the genuine CLI initialization to report first-party Claude Max, the same current binding and matching native OAuth profile. Managed or ambiguous accounts retain the organizational policy check. A profile that holds `policy-limits.json` or `remote-settings.json` is managed, unless the file was issued to another organization than the one logged in now: the provider can replace a Team account behind a seat with a personal one, and the CLI leaves the Team's policy files where they were. The organization is read from the `aud` the CLI records beside each file (`<file>.signature-iat.json`); a file without that record counts as the current account's. Never share a policy cache or OAuth directory across devices.

For account-window billing, set `quota_kind` to `account_windows` in the Chrome reader and set `account_windows` in the NAS agent config with its `path`, `org` and `account_id`. Use a separate installed reader and snapshot for each account. The existing `carpool` reader keeps the USD format. The optional `app_url` selects an allowlisted official portal with the login for that account. Percentage windows and dollar balances are displayed separately. When multiple devices use the same subscription, they share its official allowance.

Install `official_windows.py` alongside the management agent and
`publish_official_windows.py`. The reader's publisher command runs
`python3 publish_official_windows.py MANAGEMENT_CONFIG` with the observation on
stdin. The publisher verifies the configured organization, account and current
native device, then atomically replaces only a newer observation. It never
changes authorization, scheduling, cooldowns or exit guards.

An official zero-percent window with a null reset is valid: no new session
window is active. A nonzero window requires a reset time. Expired observations
remain visible as stale; they never become synthetic zeroes. Keep each account's
browser login available for its own reader. A missing login preserves the last
observation and marks it stale instead of reading another account's quota.

Accounts that share a Sub2API pool can reference one operator-owned JSON file using `shared_routing_profile` in each forced-command broker config. Start from `shared-routing.example.json`, fill in the intended shared group IDs, and apply its model mapping, priority, concurrency and cooldown rules through the native account API. Status reports `shared_policy_matches`. Resume checks the shared policy before changing scheduling. Pausing a revoked account remains possible during configuration drift.

Sub2API's native scheduler can keep a healthy session on its selected account and choose another available account when a failure precedes dispatch. A temporary-unschedulable rule matching HTTP 400 `native_request_consumed_no_replay` makes Sub2API treat the error as a failover signal. Leave that rule out. A consumed request or an already-streaming response must keep its original outcome. Preserve the native runtime's no-replay response and its evidence.

## Verified recovery of a replaced upstream account

Install the matching management agent, schedule broker, manager and
`verified_swap.py` before opting in. The old boolean option should remain off.
Place a mode 0600 `verified-swap.json` in the manager's private state directory
with the configured `binding`, `sub_account`, expected `tier` and `subscription`
and a `links` path to the trusted local same-seat observer snapshot.
The observer must verify both routes against their configured worker and
publish timestamps per seat plus armed, verified, idle and primary status.
A missing or stale observer blocks all automatic returns.

The existing background manager owns the check under its per-seat lock.
Only a provider refusal that causes a confirmed pause (or overlaps a
manager-owned seat limit) creates a recovery ticket. An unrelated disabled
account stays disabled. For a pre-existing outage an operator must first
confirm its pause provenance, unchanged binding and absence of subsequent
manual holds before importing that exact incident. An operator pause/stop
cancels pending recovery. Removing the opt-in file freezes pending verification.
Never copy a ticket between seats or clear an authorization latch.

After a different organization appears on the original binding, only the
HTTP worker may be started, with scheduling still off. The CLI must read
fresh quota after clearance. A weekly-only report is valid. A separate seat
quota, if configured, also needs current official evidence. Two distinct
recent readings must see both paths healthy and the worker idle. Exit,
native state, policy, report and links are checked again before the broker
rechecks holds and changes the single scheduling flag. Failures delay the
next attempt. No customer prompt or synthetic model request is replayed.

Audit events `verified_swap` and `cli_health` record transitions. The
optional `relay_metrics.py` reader accepts the existing local read-helper
directory and numeric account IDs. Run it on the accounting host every five
minutes. It returns aggregates only, with positive first-token samples,
nearest-rank P95 and token-weighted hit rate over read, created and ordinary
input. Large follow-ups are at least 60,000 tokens within one hour on the
same seat, key, session and model. A large creation is a diagnostic indicator,
not proof of a duplicate. Error counts use the last hour in every row.

For the native host, run `stream_metrics.py` with a local JSON map from
numeric seat IDs to their audit paths. It samples up to 4 MiB per seat from
the past hour. Check the truncation flag and sample counts. The first SSE
event can be metadata. The first nonblank delta can contain text, a tool
argument fragment or a thinking delta. First text excludes tool-only turns.
These clocks start at the worker and do not include downstream client delivery.
Thinking-token distributions include positive reported values only.
