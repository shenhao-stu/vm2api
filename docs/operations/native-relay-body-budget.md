# Native Relay request body budget

The native HTTP process defaults to 8 MiB. An explicit `--max-body-mib 16`
permits at most 16 MiB; accepted values are integer MiB from 1 to 32.
`server.ready.safe.json.max_body_bytes` records the effective limit.
This controls serialized HTTP bytes, not model context size, account quota or
session concurrency. It does not change any existing instance by default.

Keep all three ingress limits consistent when enabling a larger budget:

1. The two exact ReClaude messages locations in nginx: `client_max_body_size 16m`.
2. Each isolated API gateway: `KIN_MAX_BODY=16777216`. Confirm the native
   routing limit does not impose a smaller ceiling; preserve every other field.
3. Each native HTTP service: `--max-body-mib 16`.

Retain nginx request buffering, existing private ingress ACLs and API
authentication. The native reader requires one Content-Length, rejects values
above the configured limit before reading, and verifies the actual read length.
Chunked requests are buffered at nginx before forwarding. The HTTP API requires
a complete JSON value, so disabling buffering does not remove JSON memory use.

A gateway reads and parses a request before it holds a managed-key seat, so the
native CLI concurrency limit cannot bound its memory. Bound it at nginx, **before
the body is read**, by how many requests of each size a Relay URI has in flight.

Use the fragments under `integrations/reclaude/nginx/`:

- `admission-http.conf` in the nginx `http` context defines the size classes
  and the zones.
- `admission-location.conf` in each exact Relay messages location sets the
  16 MiB limit and the budgets below. A location with its own `limit_conn`
  does not inherit the server's, so a Relay location is no longer counted in
  the per-address `vm2api_clients_direct` budget: every Relay request arrives
  from the one downstream address, and that budget was all Relays' together.
- `rate-location.conf` beside it gives each Relay URI its own request rate
  (5 a second, a burst of 50) in place of the per-address rate.
- `capacity-server.conf` in that server returns local capacity failures as JSON
  429 (`native_ingress_busy`) with `Retry-After: 1`.

| declared length | in flight per Relay URI |
| --- | --- |
| any | 24 |
| 1,000,000 bytes and more | 20 |
| 2,000,000 and more | 8 |
| 4,000,000 and more | 4 |
| 8,000,000 and more, or not declared | 2 |

A body is counted in its own class and in every smaller one, so the classes
bound the bytes in flight together: at worst two of 16 MiB, two of 8 MB, four
of 4 MB, twelve of 2 MB and four of 1 MB, 92 MB. Unknown and chunked lengths
and a GET with a body count as the largest. The normalized URI identifies the
Relay; query strings and client IP headers cannot obtain extra seats. Do not
attach these limits to Pro locations. `proxy_intercept_errors off` preserves an
upstream quota 429 and its reset headers. Capacity rejection occurs before
forwarding or model dispatch. Sub2API currently applies its default five-second
account backoff to such a 429; the header does not guarantee a one-second or
single-seat-only backoff.

Verify the ingress boundary before relying on this memory budget. Current
production uses Netcup's private Caddy listener 19878 → loopback SSH bridge
19877 → HappySrv nginx 18888 → the exact Relay messages locations.
The SSH account permits only 127.0.0.1:18888, and the host-network gateway
processes listen on 127.0.0.1 only. Other Relay paths return 404. Host-local
administrative access remains trusted and can bypass nginx; do not route
business traffic or load probes directly to the gateway ports.

Run `python3 integrations/reclaude/tests/nginx_admission_probe.py` on a host
with nginx installed. It starts a separate nginx on an ephemeral loopback port
and a local fixture upstream, then removes both. It covers admission before
body upload, each class's limit and where one class ends and the next begins,
that a larger body counts in the smaller classes, twenty-four from one address,
unknown lengths, method/query/encoded-URI boundaries, independent Relays,
other routes keeping their per-address budget, the per-Relay rate, JSON
capacity errors and unchanged upstream quota responses.

### What a gateway holds per request (measured 2026-12-15)

`integrations/reclaude/tests/gateway_memory_probe.py` starts a replica of a
seat gateway — its image, read-only overlays and settings — with no network,
fresh secrets and an empty state, and beside it a stand-in relay and a load
generator on the replica's loopback. Each wave arrives at once, is held while
every body is still being sent on and again while every answer streams, and
the replica's memory is read from outside its process. Bodies are synthetic,
in the shape of a coding client's request (tool definitions, system text,
tool results of 2–40 KB, a third of them with CJK text). No customer request
is replayed and no running container is touched.

With the 384 MiB Node heap, by container memory limit:

| in flight | 512 MiB | 1280–1792 MiB |
| --- | --- | --- |
| 10 × 1 MB | 167 MiB | |
| 10 × 2 MB | 266 MiB | |
| 20 × 2 MB | 446 MiB | 461 MiB |
| 10 × 4 MB | 511 MiB, at the limit | 589 MiB |
| 2 × 16 MB + 8 × 1 MB | killed by the kernel | 614 MiB |
| 4 × 16 MB | killed | 693 MiB |
| 20 × 4 MB | killed | 898 MiB |
| 10 × 8 MB | killed | 835 MiB |
| 50 × 2 MB | killed | 869 MiB |
| the classes above at worst, 92 MB | | 942 MiB |
| 6 × 16 MB | | heap exhausted |
| 1.4 × the classes at worst, 130 MB | | heap exhausted |

A gateway holds 9 to 13 MiB for each MB of body in flight, more per byte for
the largest bodies. The earlier two-large rule let in a mix (two of 16 MiB and
eight small) that a 512 MiB container does not survive, so a seat gateway's
container limit is 1536 MiB: the classes at worst leave a third of it free.
The heap is the next bound, and only for bodies of 8 MB and more — hence two
of those. With a 768 MiB heap the replica carried 6 × 16 MB (1254 MiB) and
50 × 2 MB (967 MiB); raise the heap before raising the two largest classes,
and measure again before raising anything else.

A change only to these nginx admission fragments can use `nginx -t` and a
graceful nginx reload; preserve the main gateway and native Relay lifecycles.
For gateway/native body-limit changes, drain each independent Relay in turn. Keep its native
daemon, device, guard, fixed IP, API keys and account/session state unchanged.
Preserve existing gateway image and source overlays. Do not clear failed
session checkpoints to make a request pass. A body-limit change does not
resolve an upstream quota rejection or authorize replaying a consumed turn.

## Queue pressure and upstream cooldown

A confirmed local `pool_overloaded` response before any dispatch is admission
pressure, not evidence that every account in an aggregate pool is overloaded.
Sub2API g90 distinguishes the structured 529 response and keeps the pool eligible
for later requests. It retains real upstream 529 cooldowns, unknown/dispatched
errors and explicit administrator policies. This does not override account
quotas, authentication or fixed-exit latches. Session-busy 429 handling is separate.

The size classes are a bounded memory policy, not a guarantee that no burst
will be rejected. A seat's requests in flight are also bounded downstream of
nginx — by the downstream account's concurrency and by the native CLI pool
(`--concurrency`, at most 64) — so the twenty-four at nginx is what a seat
carries only when both are at least that. Raise them together with the CLI
pool's memory, a quarter of a gigabyte for each CLI (NATIVE-CLI.md, "Bounded
residency", including the floor for relays that share a machine), and verify
them with the gateway budget above. Do not force a new account for an
existing conversation just to raise priority or obtain a free seat.
