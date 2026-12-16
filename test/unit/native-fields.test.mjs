import assert from 'node:assert/strict'
import http from 'node:http'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { nativeFieldRefusal, rememberNativeFields, runApiInference } from '../../src/lib/pool/api-protocol.mjs'
import { ApiScheduler } from '../../src/lib/pool/api-scheduler.mjs'
import { applyClaudeSSELineToMessage, createClaudeMessageAssembler } from '../../src/lib/protocol/convert.mjs'

const FIELDS = 'max_tokens,messages,metadata,model,stream,tools'
const said = (fields = FIELDS) => ({
  'x-native-relay-body-kept': '1800',
  'x-native-relay-fields': fields,
})
const body = { model: 'm', messages: [], stream: true }

test('a field the relay does not take is refused in its words, once it has said which it takes', () => {
  assert.equal(nativeFieldRefusal('a', { ...body, safeguards: [] }), null)
  rememberNativeFields('a', said())
  assert.equal(nativeFieldRefusal('a', { ...body, safeguards: [] }), 'safeguards: Extra inputs are not permitted')
  assert.equal(
    nativeFieldRefusal('a', { ...body, top_k: 1, safeguards: [] }),
    'safeguards: Extra inputs are not permitted; top_k: Extra inputs are not permitted',
  )
  assert.equal(nativeFieldRefusal('a', { ...body, tools: [] }), null)
  // A field without a value does not travel.
  assert.equal(nativeFieldRefusal('a', { ...body, safeguards: undefined }), null)
  // A name that is not one of an API field is left to the relay, which does not repeat it either.
  assert.equal(nativeFieldRefusal('a', { ...body, 'Not A Field': 1 }), null)
  // Another relay has not said anything.
  assert.equal(nativeFieldRefusal('b', { ...body, safeguards: [] }), null)
})

test('what a relay takes is what it said last', () => {
  rememberNativeFields('c', said())
  // An answer that did not come from a relay changes nothing.
  rememberNativeFields('c', {})
  rememberNativeFields('c', { 'x-native-relay-fields': 'model,messages' })
  assert.ok(nativeFieldRefusal('c', { ...body, safeguards: [] }))
  rememberNativeFields('c', said(`${FIELDS},safeguards`))
  assert.equal(nativeFieldRefusal('c', { ...body, safeguards: [] }), null)
  // Rolled back to a version that does not say, or says something else.
  for (const headers of [{ 'x-native-relay-body-kept': '1800' }, said(''), said('nonsense')]) {
    rememberNativeFields('c', said())
    rememberNativeFields('c', headers)
    assert.equal(nativeFieldRefusal('c', { ...body, safeguards: [] }), null)
  }
})

test('through the gateway: refused without crossing the link, the same request without the field goes on', async (t) => {
  const model = 'claude-fields-model'
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'native-fields-'))
  fs.mkdirSync(path.join(root, 'run'))
  const seen = []
  // The kernel between the gateway and the relay: what it is given, it would have sent over the link.
  const server = http.createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const got = JSON.parse(JSON.parse(raw).body)
    seen.push(Object.keys(got))
    if (got.safeguards) {
      res.writeHead(400, { 'content-type': 'application/json', ...said() })
      return res.end(
        JSON.stringify({
          type: 'error',
          error: {
            type: 'invalid_request_error',
            code: 'unsupported_request_parameter',
            message: 'safeguards: Extra inputs are not permitted',
          },
        }),
      )
    }
    res.writeHead(200, { 'content-type': 'text/event-stream', ...said() })
    res.end(
      [
        {
          type: 'message_start',
          message: {
            id: 'msg_1',
            type: 'message',
            role: 'assistant',
            model,
            content: [],
            usage: { input_tokens: 1, output_tokens: 1 },
          },
        },
        {
          type: 'content_block_start',
          index: 0,
          content_block: { type: 'text', text: '' },
        },
        {
          type: 'content_block_delta',
          index: 0,
          delta: { type: 'text_delta', text: 'ok' },
        },
        { type: 'content_block_stop', index: 0 },
        {
          type: 'message_delta',
          delta: { stop_reason: 'end_turn' },
          usage: { output_tokens: 1 },
        },
        { type: 'message_stop' },
      ]
        .map((event) => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`)
        .join(''),
    )
  })
  await new Promise((resolve) => server.listen(path.join(root, 'run/api-kernel.sock'), resolve))
  t.after(() => {
    server.closeAllConnections()
    server.close()
    fs.rmSync(root, { recursive: true, force: true })
  })
  const endpoint = {
    id: 'fields-endpoint',
    kind: 'custom',
    protocol: 'anthropic',
    base_url: 'https://fixture.invalid',
    models: [{ name: model, alias: model }],
    api_key_entries: [{ id: 'key', api_key: 'fixture' }],
  }
  const scheduler = new ApiScheduler()
  const cooled = []
  const store = {
    listRaw: () => [endpoint],
    setKeyCooldown: (id) => cooled.push(id),
  }
  scheduler.reload(store.listRaw())
  const turn = (extra = {}, options = {}) =>
    runApiInference({
      cfg: { paths: { data: root }, api_passthrough: true },
      scheduler,
      store,
      protocol: 'anthropic.messages',
      convertedBody: {
        model,
        max_tokens: 10,
        messages: [{ role: 'user', content: 'hi' }],
        ...extra,
      },
      clientStream: false,
      converters: { createClaudeMessageAssembler, applyClaudeSSELineToMessage },
      timeoutMs: 5000,
      ...options,
    })

  // Nothing is known yet: the relay itself refuses.
  const first = await turn({ safeguards: [{ type: 'x' }] })
  assert.deepEqual([first.status, first.attemptCount, seen.length], [400, 1, 1])
  const second = await turn({ safeguards: [{ type: 'x' }] })
  assert.equal(seen.length, 1)
  assert.deepEqual(second.body, first.body)
  assert.deepEqual(
    [second.ok, second.status, second.attemptCount, second.terminalState, second.accountId],
    [false, 400, 0, 'rejected', 'key'],
  )
  assert.equal((await turn()).status, 200)
  assert.equal(seen.length, 2)
  // An endpoint that is not a native relay gets the field: only a relay is answered for.
  await turn({ safeguards: [{ type: 'x' }] }, { cfg: { paths: { data: root }, api_passthrough: false } })
  assert.equal(seen.length, 3)
  assert.deepEqual(cooled, [])
})
