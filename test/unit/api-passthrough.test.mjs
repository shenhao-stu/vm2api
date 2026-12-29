import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { createHandleProtocol } from '../../src/lib/protocol/handle-protocol.mjs'
import { anthropicClientHeaders } from '../../src/lib/pool/api-protocol.mjs'
import { telemetryIngressResponse, isTelemetryPath } from '../../src/lib/identity/telemetry-rewrite.mjs'
import { safeNativeRelayError } from '../../src/lib/protocol/native-relay-error.mjs'

const events = [
  {
    type: 'message_start',
    message: {
      type: 'message',
      role: 'assistant',
      content: [],
      model: 'claude-sonnet-4-6',
      usage: {
        input_tokens: 2,
        output_tokens: 0,
        cache_creation_input_tokens: 8,
        cache_creation: { ephemeral_5m_input_tokens: 5, ephemeral_1h_input_tokens: 3 },
      },
    },
  },
  { type: 'content_block_start', index: 0, content_block: { type: 'text', text: 'ok' } },
  { type: 'content_block_stop', index: 0 },
  { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 1 } },
  { type: 'message_stop' },
]
  .map((data) => `data: ${JSON.stringify(data)}\n\n`)
  .join('')

async function fixture(t, enabled, reply = { status: 200, type: 'text/event-stream', body: events }) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'kin-raw-api-'))
  const routing = {
    compatibility: { persona_preset: 'official_full', min_max_tokens: { enabled: true, value: 128 } },
    failover: { eager_tool_streaming: true },
  }
  fs.mkdirSync(path.join(root, 'run'))
  const routingFile = path.join(root, 'routing.json')
  fs.writeFileSync(routingFile, JSON.stringify(routing))
  const received = []
  const charges = []
  const kernel = http.createServer(async (req, res) => {
    const chunks = []
    for await (const chunk of req) chunks.push(chunk)
    received.push(JSON.parse(Buffer.concat(chunks)))
    res.writeHead(reply.status, { 'content-type': reply.type })
    res.end(reply.body)
  })
  await new Promise((resolve) => kernel.listen(path.join(root, 'run/api-kernel.sock'), resolve))
  t.after(async () => {
    kernel.closeAllConnections()
    await new Promise((resolve) => kernel.close(resolve))
    fs.rmSync(root, { recursive: true, force: true })
  })
  async function invoke(body, { protocol = 'anthropic.messages', headers = {} } = {}) {
    const response = { headersSent: false, on() {}, once() {}, off() {}, write() {}, end() {} }
    const handler = createHandleProtocol({
      json: (_res, status, value) => Object.assign(response, { status, body: value }),
      writeSSEHeaders() {},
      readBody: async () => body,
      requireAuth: () => true,
      cfg: {
        api_passthrough: enabled,
        rewrite: { enabled: false },
        intercept: { rules: [] },
        distill: { enabled: false },
        limits: { max_body_bytes: 1048576, upstream_timeout_ms: 2000 },
        paths: { data: root, project: root },
      },
      requestLog: { start: () => ({ request_id: 'fixture' }), finish() {} },
      stickyRouter: {},
      accountQuota: {},
      apiKeyStore: { acquire: () => ({ ok: true }), release() {}, recordUsage: (_key, usage) => charges.push(usage) },
      apiEndpointStore: {},
      apiScheduler: {
        pick: () => ({
          ok: true,
          endpoint: {
            id: 'ep',
            kind: 'custom',
            protocol: 'anthropic',
            base_url: 'http://fixture.invalid',
            auth_scheme: 'authorization_bearer',
          },
          key: { id: 'key', api_key: 'upstream-fixture-key' },
          upstream_model: 'claude-sonnet-4-6',
        }),
      },
      stats: { errors: 0, requests: 0, by_route: {}, passthrough: 0, rewrite: 0, convert: 0 },
      routingConfigPath: routingFile,
      routingConfig: routing,
      groupsRepo: { rateMultiplier: () => 1 },
    })
    await handler.handleProtocol(
      {
        method: 'POST',
        url: '/v1/messages',
        headers: { authorization: 'Bearer downstream-fixture-key', 'user-agent': 'actual-api-client/1.0', ...headers },
        apiKeyKind: 'managed',
        apiKeyRecord: { id: 'fixture-key', category: 'api' },
        once() {},
        off() {},
      },
      response,
      protocol,
      '/v1/messages',
    )
    return response
  }
  return { invoke, received, charges }
}

const body = {
  model: 'claude-sonnet-4-6',
  max_tokens: 16,
  stream: false,
  system: [
    { type: 'text', text: 'Caller instructions and real /work/project path.', cache_control: { type: 'ephemeral' } },
  ],
  messages: [{ role: 'user', content: [{ type: 'text', text: 'A fresh unrelated request.' }] }],
  tools: [{ name: 'lookup', description: 'Client tool', input_schema: { type: 'object', properties: {} } }],
  metadata: {
    user_id: JSON.stringify({
      device_id: 'a'.repeat(64),
      account_uuid: '',
      session_id: '67bc77ed-2aff-499f-994e-a8aa89187649',
    }),
  },
}

test('a consumed native turn stays a non-retryable client error with no invented charge', async (t) => {
  const message = 'native_request_consumed_no_replay'
  const details = {
    no_replay: true,
    upstream_type: 'rate_limit_error',
    model: body.model,
    rate_limit_type: 'seven_day',
    reset_at: 1793815200,
  }
  const { invoke, received, charges } = await fixture(t, true, {
    status: 400,
    type: 'application/json',
    body: JSON.stringify({ type: 'error', error: { type: 'api_error', code: message, message, details } }),
  })
  const response = await invoke(body)
  assert.equal(response.status, 400)
  assert.equal(response.body.error.message, message)
  assert.equal(response.body.error.code, message)
  assert.deepEqual(response.body.error.details, details)
  assert.equal(received.length, 1)
  assert.equal(charges.length, 0)
})

test('default API mode retains normalized errors and hides relay-only details', async (t) => {
  const { invoke } = await fixture(t, false, {
    status: 400,
    type: 'application/json',
    body: JSON.stringify({
      error: {
        type: 'api_error',
        code: 'private-native-code',
        message: 'bad input',
        details: { reset_at: 1793815200 },
      },
    }),
  })
  const response = await invoke(body)
  assert.equal(response.status, 400)
  assert.equal(response.body.error.code, 'upstream_invalid_request')
  assert.equal(response.body.error.details.reset_at, undefined)
})

test('native relay errors expose only validated quota fields, never upstream debug data', async (t) => {
  const code = 'native_request_consumed_no_replay'
  const secret = 'sk-upstream-secret-fixture'
  const source = `https://origin.private.invalid/path?token=${secret}`
  const { invoke } = await fixture(t, true, {
    status: 400,
    type: 'application/json',
    body: JSON.stringify({
      error: {
        type: source,
        code,
        message: `Bearer ${secret} at ${source}`,
        status: 200,
        source_url: source,
        authorization: secret,
        details: {
          no_replay: true,
          upstream_type: 'rate_limit_error',
          model: body.model,
          rate_limit_type: 'seven_day',
          reset_at: 1793815200,
          debug: [{ source_url: source, authorization: secret }],
          token: secret,
        },
      },
    }),
  })
  const response = await invoke(body)
  assert.equal(response.status, 400)
  assert.deepEqual(response.body.error, {
    type: 'api_error',
    code,
    message: code,
    details: {
      no_replay: true,
      upstream_type: 'rate_limit_error',
      model: body.model,
      rate_limit_type: 'seven_day',
      reset_at: 1793815200,
    },
  })
  assert.ok(!JSON.stringify(response.body).includes(secret))
  assert.ok(!JSON.stringify(response.body).includes('origin.private.invalid'))
})

test('consumed gateway failure keeps its first status and safe recovery guidance', async (t) => {
  const code = 'native_request_consumed_no_replay'
  const details = { upstream_type: 'gateway_error', upstream_status: 502, no_replay: true }
  const { invoke } = await fixture(t, true, { status: 400, type: 'application/json',
    body: JSON.stringify({ error: { code, message: 'private-invalid', details: { ...details, url: 'private-invalid' } } }) })
  const res = await invoke(body)
  assert.equal(res.status, 400)
  assert.equal(res.body.error.code, code)
  assert.match(res.body.error.message, /HTTP 502/)
  assert.deepEqual(res.body.error.details, details)
  assert.ok(!JSON.stringify(res.body).includes('private-invalid'))
  for (const upstream_status of [429, '502', 200]) {
    assert.deepEqual(safeNativeRelayError(400, { code, details: { ...details, upstream_status } }, body.model).details, { no_replay: true })
  }
})

test('a proved gateway refusal reaches the pool with its mark, a refused login as before', async (t) => {
  const send = async (enabled, status, code, details) => {
    const { invoke, received, charges } = await fixture(t, enabled, {
      status,
      type: 'application/json',
      body: JSON.stringify({ type: 'error', error: { type: 'api_error', code, message: code, details } }),
    })
    const response = await invoke(body)
    assert.deepEqual([received.length, charges.length], [1, 0])
    return [response.status, response.body]
  }
  const mark = { upstream_type: 'gateway_error', upstream_status: 502, retry: 'same_request', unbilled: true }
  const code = 'native_upstream_gateway_error'
  assert.deepEqual(await send(true, 503, code, mark), [
    503,
    { type: 'error', error: { type: 'api_error', code, message: code, details: mark } },
  ])
  const general = (status, message) => [
    status,
    {
      error: {
        type: status === 400 ? 'invalid_request_error' : 'upstream_error',
        code: status === 400 ? 'upstream_invalid_request' : 'upstream_error',
        message,
        details: { upstream_type: 'api_error', upstream_status: status },
      },
    },
  ]
  // Without the option the seat answers 400, and nothing about it changes.
  assert.deepEqual(await send(true, 400, code, { ...mark, unbilled: undefined }), general(400, code))
  assert.deepEqual(await send(true, 503, code, { ...mark, unbilled: undefined }), general(503, code))
  // Only a seat behind the passthrough gateway is trusted to say so.
  assert.deepEqual(await send(false, 503, code, mark), general(503, code))
  // A refused login needs no mark: the pool already moves an ordinary 503.
  const login = 'native_account_unauthorized_not_ready'
  assert.deepEqual(
    await send(true, 503, login, { ...mark, upstream_type: 'authentication_error', upstream_status: 401 }),
    general(503, login),
  )
})

test('unrelated passthrough errors retain the existing bounded normalization', async (t) => {
  const { invoke } = await fixture(t, true, {
    status: 400,
    type: 'application/json',
    body: JSON.stringify({
      error: {
        type: 'api_error',
        code: 'unrelated_error',
        message: 'bad input',
        source_url: 'https://origin.private.invalid',
        details: { token: 'secret-fixture' },
      },
    }),
  })
  const response = await invoke(body)
  assert.equal(response.status, 400)
  assert.equal(response.body.error.code, 'upstream_invalid_request')
  assert.equal(response.body.error.message, 'bad input')
  assert.ok(!JSON.stringify(response.body).includes('secret-fixture'))
  assert.ok(!JSON.stringify(response.body).includes('origin.private.invalid'))
})

test('native quota metadata cannot redirect cooldown to another model or inject untyped values', () => {
  const code = 'native_request_consumed_no_replay'
  const details = {
    upstream_type: 'rate_limit_error',
    model: body.model,
    rate_limit_type: 'https://origin.private.invalid',
    reset_at: 'secret-fixture',
  }
  const result = safeNativeRelayError(400, { code, details }, body.model)
  assert.deepEqual(result.details, { no_replay: true, upstream_type: 'rate_limit_error', model: body.model })
  assert.deepEqual(safeNativeRelayError(400, { code, details }, 'other-model').details, { no_replay: true })
  for (const reset_at of [true, -1, 0, 1.5, NaN, Infinity, 253402300800]) {
    assert.equal(
      safeNativeRelayError(400, { code, details: { ...details, reset_at } }, body.model).details.reset_at,
      undefined,
    )
  }
  assert.equal(safeNativeRelayError(502, { code, details }, body.model), null)
  assert.equal(safeNativeRelayError(400, { code: 'native_rate_limit', details }, body.model), null)
  assert.equal(
    safeNativeRelayError(429, { code: 'native_rate_limit', details }, body.model).details.no_replay,
    undefined,
  )
})

test('isolated API passthrough preserves request/session/tool/cache fields and actual headers', async (t) => {
  const { invoke, received } = await fixture(t, true)
  const response = await invoke(body, {
    headers: {
      'anthropic-beta': 'caller-beta',
      'x-client-request-id': 'actual-caller-request',
      cookie: 'private-cookie',
    },
  })
  assert.equal(response.status, 200)
  assert.equal(received.length, 1)
  assert.deepEqual(JSON.parse(received[0].body), { ...body, stream: true })
  const headers = received[0].headers
  assert.equal(headers['user-agent'], 'actual-api-client/1.0')
  assert.equal(headers['x-client-request-id'], 'actual-caller-request')
  assert.equal(headers['anthropic-beta'], 'caller-beta')
  assert.equal(headers.authorization, 'Bearer upstream-fixture-key')
  assert.ok(!JSON.stringify(headers).includes('downstream-fixture-key'))
  assert.ok(!JSON.stringify(headers).includes('private-cookie'))
  const second = {
    ...body,
    messages: [{ role: 'user', content: [{ type: 'text', text: 'Other user; no supplied prior history.' }] }],
    metadata: { user_id: 'second-user-session' },
  }
  assert.equal((await invoke(second)).status, 200)
  assert.deepEqual(JSON.parse(received[1].body), { ...second, stream: true })
  assert.ok(!received[1].body.includes(body.metadata.user_id))
})

test('default API behavior retains existing persona and token floor', async (t) => {
  const { invoke, received } = await fixture(t, false)
  assert.equal((await invoke(body)).status, 200)
  const forwarded = JSON.parse(received[0].body)
  assert.equal(forwarded.max_tokens, 128)
  assert.notDeepEqual(forwarded.system, body.system)
  assert.equal(received[0].headers['user-agent'], undefined)
})

test('raw relay profile rejects another wire protocol before dispatch', async (t) => {
  const { invoke, received } = await fixture(t, true)
  assert.equal((await invoke(body, { protocol: 'openai.chat' })).status, 400)
  assert.equal(received.length, 0)
})

test('header passthrough is an allowlist and never synthesizes client identity', () => {
  assert.deepEqual(anthropicClientHeaders(null), {})
  assert.deepEqual(
    anthropicClientHeaders({
      'x-cc-atis': 'actual-signature',
      'x-stainless-runtime': 'node',
      authorization: 'secret',
      'x-api-key': 'secret',
      cookie: 'secret',
      'x-forwarded-for': 'private-ip',
      'x-internal-token': 'secret',
    }),
    { 'x-cc-atis': 'actual-signature', 'x-stainless-runtime': 'node' },
  )
})

test('independent telemetry ingress rejects unsupported delivery while default remains unchanged', () => {
  for (const pathname of [
    '/event_logging/batch',
    '/api/eval/feedback',
    '/api/claude_code/metrics',
    '/api/claude_code/organizations/metrics_enabled',
  ]) {
    assert.ok(isTelemetryPath(pathname))
    assert.equal(telemetryIngressResponse(pathname).status, 200)
    const rejected = telemetryIngressResponse(pathname, 'reject')
    assert.equal(rejected.status, 501)
    assert.equal(rejected.body.error.code, 'telemetry_passthrough_unsupported')
    assert.equal(rejected.body.metrics_logging_enabled, undefined)
  }
  assert.throws(() => telemetryIngressResponse('/event_logging/batch', 'typo'))
})

test('isolated API billing keeps actual cache TTL buckets rather than the panel default', async (t) => {
  const { invoke, charges } = await fixture(t, true)
  assert.equal((await invoke(body)).status, 200)
  assert.equal(charges.length, 1)
  assert.deepEqual(charges[0].cache_creation, { ephemeral_5m_input_tokens: 5, ephemeral_1h_input_tokens: 3 })
})
