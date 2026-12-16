import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { forgetNativeBodies, nativeLinkRefused, runApiInference } from '../../src/lib/pool/api-protocol.mjs'
import { ApiScheduler } from '../../src/lib/pool/api-scheduler.mjs'
import { applyClaudeSSELineToMessage, createClaudeMessageAssembler } from '../../src/lib/protocol/convert.mjs'

// The kernel's own words when nothing listens on the link, when the link drops a
// connection it had accepted, and when a proxy in front of an endpoint is down.
const REFUSED =
  'Post "http://127.0.0.1:33999/v1/messages?beta=true": dial tcp 127.0.0.1:33999: connect: connection refused'
const DROPPED = 'Post "http://127.0.0.1:33999/v1/messages?beta=true": EOF'
const PROXY_DOWN =
  'Post "https://fixture.invalid/v1/messages": proxyconnect tcp: dial tcp 127.0.0.1:7890: connect: connection refused'
const kernelError = (message) => ({ ok: false, error: { code: 'upstream_transport', message } })
const sha = (value) => crypto.createHash('sha256').update(value).digest('hex')

test('only a refused connection to the relay itself counts as a link that is down', () => {
  assert.equal(nativeLinkRefused(kernelError(REFUSED)), true)
  // Something was accepted and may have been read: not this case.
  assert.equal(nativeLinkRefused(kernelError(DROPPED)), false)
  assert.equal(nativeLinkRefused(kernelError(`${REFUSED} (retried)`)), false)
  assert.equal(nativeLinkRefused(kernelError('context deadline exceeded')), false)
  // A proxy that is down is not the link.
  assert.equal(nativeLinkRefused(kernelError(PROXY_DOWN)), false)
  // The same words from anything but the kernel.
  assert.equal(nativeLinkRefused({ error: { code: 'native_transport_error', message: REFUSED } }), false)
  assert.equal(nativeLinkRefused({ error: { type: 'api_error', message: REFUSED } }), false)
  for (const other of [null, undefined, {}, 'text', { error: null }, { error: { code: 'upstream_transport' } }])
    assert.equal(nativeLinkRefused(other), false)
})

// The kernel between the gateway and the relay. `behave` says what the link does with each request.
async function gateway(t, behave) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'native-link-'))
  fs.mkdirSync(path.join(root, 'run'))
  const seen = []
  const kernel = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (chunk) => chunks.push(chunk))
    req.on('end', () => {
      const envelope = JSON.parse(Buffer.concat(chunks).toString())
      seen.push({ at: Date.now(), mode: envelope.headers['x-native-relay-body'], body: envelope.body })
      const answer = behave({ count: seen.length, wire: envelope.body, mode: envelope.headers['x-native-relay-body'] })
      if (answer.kernel) {
        // http.Error in the kernel: plain text with the JSON in it.
        res.writeHead(502, { 'content-type': 'text/plain; charset=utf-8', 'x-content-type-options': 'nosniff' })
        return res.end(`${JSON.stringify(kernelError(answer.kernel))}\n`)
      }
      res.writeHead(answer.status, {
        'content-type': answer.status === 200 ? 'text/event-stream' : 'application/json',
        ...answer.headers,
      })
      res.end(
        answer.status === 200
          ? 'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"claude-test","usage":{"input_tokens":1,"output_tokens":0}}}\n\nevent: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\nevent: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\nevent: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\nevent: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n'
          : JSON.stringify({ type: 'error', error: { type: 'api_error', code: answer.code, message: answer.code } }),
      )
    })
  })
  await new Promise((resolve) => kernel.listen(path.join(root, 'run/api-kernel.sock'), resolve))
  t.after(async () => {
    kernel.closeAllConnections()
    await new Promise((resolve) => kernel.close(resolve))
    fs.rmSync(root, { recursive: true, force: true })
  })
  const model = 'claude-test'
  const endpoint = {
    id: `link-endpoint-${seen.length}-${Math.random()}`,
    kind: 'custom',
    protocol: 'anthropic',
    base_url: 'https://fixture.invalid',
    models: [{ name: model, alias: model }],
    api_key_entries: [{ id: 'key', api_key: 'fixture' }],
  }
  const scheduler = new ApiScheduler()
  const cooled = []
  const store = { listRaw: () => [endpoint], setKeyCooldown: (id) => cooled.push(id) }
  scheduler.reload(store.listRaw())
  const turn = (cfg = {}, options = {}) =>
    runApiInference({
      cfg: { paths: { data: root }, api_passthrough: true, native_link_wait_ms: 400, native_link_retry_ms: 25, ...cfg },
      scheduler,
      store,
      protocol: 'anthropic.messages',
      convertedBody: {
        model,
        max_tokens: 100,
        metadata: { user_id: 'session-link' },
        messages: [{ role: 'user', content: 'hi' }],
      },
      clientStream: false,
      converters: { createClaudeMessageAssembler, applyClaudeSSELineToMessage },
      timeoutMs: 5000,
      ...options,
    })
  return { seen, turn, cooled }
}

test('a link that comes back within the wait: the request goes through on this relay, sent as it was', async (t) => {
  forgetNativeBodies()
  const { seen, turn, cooled } = await gateway(t, ({ count }) =>
    count <= 4 ? { kernel: REFUSED } : { status: 200, headers: {} },
  )
  const started = Date.now()
  const result = await turn()
  assert.deepEqual([result.ok, result.status, result.attemptCount], [true, 200, 1])
  assert.equal(seen.length, 5)
  // The same request each time, a pause apart.
  assert.equal(new Set(seen.map((s) => s.body)).size, 1)
  assert.ok(Date.now() - started >= 4 * 25, `${Date.now() - started} ms`)
  for (let i = 1; i < seen.length; i++)
    assert.ok(seen[i].at - seen[i - 1].at >= 20, `${seen[i].at - seen[i - 1].at} ms`)
  assert.deepEqual(cooled, [])
})

test("a link that stays down: one answer after the wait, in the gateway's words", async (t) => {
  forgetNativeBodies()
  const { seen, turn, cooled } = await gateway(t, () => ({ kernel: REFUSED }))
  const started = Date.now()
  const result = await turn()
  const elapsed = Date.now() - started
  assert.deepEqual([result.ok, result.status, result.terminalState], [false, 502, 'rejected'])
  assert.equal(result.body.type, 'error')
  assert.equal(result.body.error.type, 'api_error')
  assert.match(result.body.error.message, /^native_link_down: /)
  // Nothing of the address the link listens on.
  assert.doesNotMatch(JSON.stringify(result.body), /127\.0\.0\.1|33999|dial tcp|Post /)
  // Not longer than the wait, and not answered before it was spent.
  assert.ok(elapsed >= 350 && elapsed < 2000, `${elapsed} ms`)
  assert.ok(seen.length >= 8 && seen.length <= 17, `${seen.length} requests`)
  // A link that is down says nothing about the key.
  assert.deepEqual(cooled, [])
})

test("no wait asked for: answered at once, still in the gateway's words", async (t) => {
  forgetNativeBodies()
  const { seen, turn } = await gateway(t, () => ({ kernel: REFUSED }))
  const result = await turn({ native_link_wait_ms: 0 })
  assert.equal(seen.length, 1)
  assert.equal(result.status, 502)
  assert.match(result.body.error.message, /^native_link_down: /)
})

test('any other failure is answered at once and as before', async (t) => {
  forgetNativeBodies()
  const answers = [
    { kernel: DROPPED },
    { kernel: 'context deadline exceeded' },
    { status: 502, code: 'native_transport_error', headers: {} },
    { status: 503, code: 'native_not_ready', headers: {} },
  ]
  const { seen, turn } = await gateway(t, ({ count }) => answers[count - 1])
  const dropped = await turn()
  assert.deepEqual([dropped.status, dropped.body.error.message], [502, DROPPED])
  const late = await turn()
  assert.deepEqual([late.status, late.body.error.message], [502, 'context deadline exceeded'])
  const relay = await turn()
  assert.deepEqual([relay.status, relay.body.error.message], [502, 'native_transport_error'])
  const notReady = await turn()
  assert.deepEqual([notReady.status, notReady.body.error.message], [503, 'native_not_ready'])
  assert.equal(seen.length, 4)
})

test('an endpoint that is not a native relay is not waited for', async (t) => {
  forgetNativeBodies()
  const { seen, turn } = await gateway(t, () => ({ kernel: REFUSED }))
  const result = await turn({ api_passthrough: false })
  assert.equal(seen.length, 1)
  assert.deepEqual([result.status, result.body.error.message], [502, REFUSED])
})

test('a caller that left is not waited for', async (t) => {
  forgetNativeBodies()
  const { seen, turn } = await gateway(t, () => ({ kernel: REFUSED }))
  const gone = new AbortController()
  setTimeout(() => gone.abort(), 60)
  const started = Date.now()
  const result = await turn({ native_link_wait_ms: 5000 }, { signal: gone.signal, drainOnCancel: true })
  assert.ok(Date.now() - started < 1000, `${Date.now() - started} ms`)
  assert.equal(result.ok, false)
  assert.ok(seen.length >= 1 && seen.length <= 6, `${seen.length} requests`)
})

test('a shortened body the link refused: the relay still has its base, and nothing is sent whole in its place', async (t) => {
  forgetNativeBodies()
  const scope = 'c'.repeat(64)
  let down = false
  const { seen, turn } = await gateway(t, ({ wire, mode }) => {
    if (down) return { kernel: REFUSED }
    // A relay that keeps bodies: it answers with the handle of the body it took in.
    const whole = mode === 'delta' ? Buffer.from(`rebuilt:${JSON.parse(wire).sha256}`) : Buffer.from(wire)
    const handle = mode === 'delta' ? `${scope}/${JSON.parse(wire).sha256}` : `${scope}/${sha(whole)}`
    return { status: 200, headers: { 'x-native-relay-body-stored': handle, 'x-native-relay-body-kept': '1800' } }
  })
  const filler = Array.from({ length: 12000 }, (_, i) => `line ${i} ${sha(String(i))}`).join('\n')
  const history = [{ role: 'user', content: filler }]
  const send = (cfg) => turn(cfg, { convertedBody: body(history) })
  const body = (messages) => ({
    model: 'claude-test',
    max_tokens: 100,
    metadata: { user_id: 'session-link' },
    messages,
  })
  assert.equal((await send()).status, 200)
  history.push({ role: 'assistant', content: 'answer' }, { role: 'user', content: 'next' })
  assert.equal((await send()).status, 200)
  assert.deepEqual(
    seen.map((s) => s.mode),
    ['full', 'delta'],
  )
  down = true
  history.push({ role: 'assistant', content: 'answer 2' }, { role: 'user', content: 'again' })
  const refused = await send({ native_link_wait_ms: 60 })
  assert.equal(refused.status, 502)
  const during = seen.slice(2)
  assert.ok(during.length >= 2, `${during.length} requests`)
  // Every one of them the shortened body: the whole one was never put on the link.
  assert.deepEqual([...new Set(during.map((s) => s.mode))], ['delta'])
  down = false
  // The link is back: the same turn still leans on the body the relay kept.
  assert.equal((await send()).status, 200)
  assert.equal(seen.at(-1).mode, 'delta')
  assert.ok(seen.at(-1).body.length < seen[0].body.length / 20, `${seen.at(-1).body.length} of ${seen[0].body.length}`)
})

test('cancelling in a reconnect sleep cannot start a paid turn when the link comes back', async (t) => {
  forgetNativeBodies()
  const gone = new AbortController()
  const { seen, turn } = await gateway(t, ({ count }) => {
    if (count !== 1) return { status: 200, headers: {} }
    setTimeout(() => gone.abort(), 30)
    return { kernel: REFUSED }
  })
  const result = await turn(
    { native_link_wait_ms: 3000, native_link_retry_ms: 400 },
    { signal: gone.signal, drainOnCancel: true },
  )
  assert.equal(seen.length, 1)
  assert.equal(result.status, 499)
  assert.equal(result.usageComplete, true)
})

test('a reconnect cannot renew the upstream timeout', async (t) => {
  const { seen, turn } = await gateway(t, ({ count }) => (count === 1 ? { kernel: REFUSED } : { status: 200 }))
  const result = await turn({ native_link_retry_ms: 300, native_link_wait_ms: 3000 }, { timeoutMs: 140 })
  assert.equal(seen.length, 1)
  assert.equal(result.status, 502)
  assert.match(result.body.error.message, /^native_link_down:/)
})

for (const [kind, failure] of [
  ['EOF', { kernel: DROPPED }],
  ['timeout', { kernel: 'context deadline exceeded' }],
  ['busy', { status: 429, code: 'relay_concurrency_limit' }],
  ['unready', { status: 503, code: 'native_not_ready' }],
  ['different conflict', { status: 409, code: 'session_busy' }],
  ['request refusal', { status: 400, code: 'tool_result_set_mismatch' }],
  ['upstream refusal', { status: 403, code: 'permission_error' }],
]) {
  test(`a delta met with ${kind} is never replayed whole or evicted`, async (t) => {
    forgetNativeBodies()
    const { seen, turn } = await gateway(t, ({ count, wire }) => {
      if (count === 2) return failure
      return { status: 200, headers: { 'x-native-relay-body-stored': `${'d'.repeat(64)}/${sha(wire)}` } }
    })
    const messages = [{ role: 'user', content: 'test fixture '.repeat(9000) }]
    const ask = () =>
      turn(
        {},
        { convertedBody: { model: 'claude-test', max_tokens: 32, metadata: { user_id: 'session-link' }, messages } },
      )
    assert.equal((await ask()).status, 200)
    messages.push({ role: 'assistant', content: 'A' }, { role: 'user', content: 'B' })
    const failureResult = await ask()
    assert.deepEqual(
      seen.map((s) => s.mode),
      ['full', 'delta'],
    )
    assert.equal(failureResult.status, failure.status ?? 502)
    assert.equal((await ask()).status, 200)
    assert.equal(seen.at(-1).mode, 'delta')
  })
}
