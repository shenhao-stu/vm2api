import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import {
  encodeNativeBody,
  forgetNativeBodies,
  nativeBodyKey,
  nativeBodyText,
  rememberNativeBody,
  runApiInference,
} from '../../src/lib/pool/api-protocol.mjs'
import { ApiScheduler } from '../../src/lib/pool/api-scheduler.mjs'
import { applyClaudeSSELineToMessage, createClaudeMessageAssembler } from '../../src/lib/protocol/convert.mjs'

const BLOCK = 16 * 1024
const sha = (value) => crypto.createHash('sha256').update(value).digest('hex')
const scope = 'c'.repeat(64)
const stored = (text) => ({ 'x-native-relay-body-stored': `${scope}/${sha(Buffer.from(text))}` })
// What the relay does with a shortened body: the first bytes of the body it kept, then the rest.
const rebuild = (kept, wire) => {
  const delta = JSON.parse(wire)
  const base = kept.get(delta.base)
  if (!base) return null
  const whole = Buffer.concat([base.subarray(0, delta.keep), Buffer.from(delta.tail, 'utf8')])
  return whole.length === delta.length && sha(whole) === delta.sha256 ? whole : null
}
const filler = (seed, bytes) => {
  let out = ''
  for (let i = 0; out.length < bytes; i++) out += `${seed}-${i}-${sha(`${seed}${i}`)} `
  return out.slice(0, bytes)
}

test('a body is sent whole until the relay has kept one, then as what differs', () => {
  forgetNativeBodies()
  const key = nativeBodyKey('endpoint', { metadata: { user_id: 'session-a' } })
  assert.equal(nativeBodyKey('endpoint', { metadata: {} }), null)
  const small = encodeNativeBody(key, filler('s', 1000))
  assert.deepEqual([small.headers, small.record], [{}, null])

  const history = filler('history', 20 * BLOCK + 123)
  const first = `{"messages":[${JSON.stringify(history)}],"turn":1}`
  const one = encodeNativeBody(key, first)
  assert.deepEqual(one.headers, { 'x-native-relay-body': 'full' })
  assert.equal(one.text, first)
  // A relay that does not know the header returns no handle: bodies stay whole.
  assert.equal(rememberNativeBody(key, one.record, {}), false)
  assert.equal(encodeNativeBody(key, first).base, undefined)
  // A handle for other bytes than were sent is not believed.
  assert.equal(
    rememberNativeBody(key, one.record, { 'x-native-relay-body-stored': `${scope}/${'0'.repeat(64)}` }),
    false,
  )
  assert.equal(rememberNativeBody(key, one.record, stored(first)), true)

  const second = `{"messages":[${JSON.stringify(history)},${JSON.stringify(filler('new', 3000))}],"turn":2}`
  const two = encodeNativeBody(key, second)
  assert.deepEqual(two.headers, { 'x-native-relay-body': 'delta' })
  const delta = JSON.parse(two.text)
  assert.equal(delta.keep, 20 * BLOCK)
  assert.equal(delta.length, Buffer.byteLength(second))
  assert.ok(two.text.length < 8000)
  const kept = new Map([[delta.base, Buffer.from(first)]])
  assert.equal(rebuild(kept, two.text).toString(), second)

  // The very same body again keeps all of it.
  rememberNativeBody(key, two.record, stored(second))
  const again = JSON.parse(encodeNativeBody(key, second).text)
  assert.deepEqual([again.keep, again.tail], [Buffer.byteLength(second), ''])
  // Another relay starts from nothing; another conversation with the same relay may lean on this one's newest body.
  assert.equal(encodeNativeBody(nativeBodyKey('other', { metadata: { user_id: 'session-a' } }), second).base, undefined)
  assert.equal(encodeNativeBody(nativeBodyKey('endpoint', { metadata: { user_id: 'session-b' } }), second).baseKey, key)
})

test('the part kept never ends inside a character', () => {
  forgetNativeBodies()
  const key = 'endpoint\0utf8'
  // Three-byte characters, placed so that a block boundary falls inside one.
  for (const lead of ['a', 'ab', 'abc']) {
    const history = lead + '汉'.repeat(4 * BLOCK)
    const first = `${history}|one`
    rememberNativeBody(key, encodeNativeBody(key, first).record, stored(first))
    const second = `${history}|two and more ${'😀'.repeat(10)}`
    const wire = encodeNativeBody(key, second)
    const delta = JSON.parse(wire.text)
    const bytes = Buffer.from(second)
    assert.notEqual(bytes[delta.keep] & 0xc0, 0x80)
    // At a block boundary, or the at most two bytes back that a character's start is.
    assert.ok(delta.keep >= 11 * BLOCK && (BLOCK - (delta.keep % BLOCK)) % BLOCK <= 2, String(delta.keep % BLOCK))
    assert.equal(rebuild(new Map([[delta.base, Buffer.from(first)]]), wire.text).toString(), second)
    forgetNativeBodies(key)
  }
})

test('the longest shared beginning among the bodies kept is used, and old ones are dropped', () => {
  forgetNativeBodies()
  const key = 'endpoint\0branches'
  const trunk = filler('trunk', 10 * BLOCK)
  const parent = `${trunk}${filler('parent', 6 * BLOCK)}`
  const child = `${trunk}${filler('child', 2 * BLOCK)}`
  const now = 1_000_000
  rememberNativeBody(key, encodeNativeBody(key, parent, now).record, stored(parent), now)
  rememberNativeBody(key, encodeNativeBody(key, child, now).record, stored(child), now)
  const next = JSON.parse(encodeNativeBody(key, `${parent}|next`, now).text)
  assert.equal(next.base, stored(parent)['x-native-relay-body-stored'])
  assert.equal(next.keep, 16 * BLOCK)
  const fork = JSON.parse(encodeNativeBody(key, `${child}|next`, now).text)
  assert.equal(fork.base, stored(child)['x-native-relay-body-stored'])
  // Only three are remembered for a conversation.
  for (const name of ['x', 'y', 'z']) {
    const other = filler(name, 6 * BLOCK)
    rememberNativeBody(key, encodeNativeBody(key, other, now).record, stored(other), now)
  }
  assert.equal(encodeNativeBody(key, `${parent}|next`, now).base, undefined)
  // The relay forgets a quiet conversation's bodies after half an hour; twenty minutes here.
  const late = filler('late', 6 * BLOCK)
  rememberNativeBody(key, encodeNativeBody(key, late, now).record, stored(late), now)
  assert.ok(encodeNativeBody(key, `${late}|next`, now + 19 * 60_000).base)
  assert.equal(encodeNativeBody(key, `${late}|next`, now + 21 * 60_000).base, undefined)
})

test('what stays the same goes in front: tools, system, the rest, and the messages last', () => {
  const body = {
    max_tokens: 100,
    messages: [{ role: 'user', content: 'q' }],
    metadata: { user_id: 'u' },
    model: 'm',
    stream: true,
    system: [{ type: 'text', text: 's' }],
    thinking: { type: 'adaptive' },
    tools: [{ name: 't', input_schema: { type: 'object' } }],
  }
  const text = nativeBodyText(body)
  assert.deepEqual(Object.keys(JSON.parse(text)), [
    'tools',
    'system',
    'max_tokens',
    'metadata',
    'model',
    'stream',
    'thinking',
    'messages',
  ])
  // Nothing but the order changes.
  assert.deepEqual(JSON.parse(text), body)
  assert.equal(nativeBodyText({ model: 'm', messages: [] }), '{"model":"m","messages":[]}')
  // The same conversation one turn later differs only at its end.
  const tools = [{ name: 'Bash', description: filler('tool', 12 * BLOCK) }]
  const turn = (messages) =>
    nativeBodyText({ max_tokens: 1, messages, metadata: { user_id: 'u' }, model: 'm', system: 's', tools })
  forgetNativeBodies()
  const key = 'endpoint\0order'
  const one = turn([{ role: 'user', content: filler('history', 30 * BLOCK) }])
  rememberNativeBody(key, encodeNativeBody(key, one).record, stored(one))
  const two = turn([
    { role: 'user', content: filler('history', 30 * BLOCK) },
    { role: 'assistant', content: 'a' },
    { role: 'user', content: 'b' },
  ])
  const wire = encodeNativeBody(key, two)
  assert.ok(wire.text.length < 2 * BLOCK, String(wire.text.length))
})

test('a new conversation leans on the tool definitions another one already sent', () => {
  forgetNativeBodies()
  const tools = [{ name: 'Bash', description: filler('tool', 12 * BLOCK) }]
  const body = (session, text) =>
    nativeBodyText({
      max_tokens: 1,
      messages: [{ role: 'user', content: text }],
      metadata: { user_id: session },
      model: 'm',
      system: `system of ${session}`,
      tools,
    })
  const a = nativeBodyKey('endpoint', { metadata: { user_id: 'a' } })
  const b = nativeBodyKey('endpoint', { metadata: { user_id: 'b' } })
  const first = body('a', 'hello')
  rememberNativeBody(a, encodeNativeBody(a, first).record, stored(first))
  const other = encodeNativeBody(b, body('b', 'another question'))
  assert.deepEqual(other.headers, { 'x-native-relay-body': 'delta' })
  assert.equal(other.baseKey, a)
  const delta = JSON.parse(other.text)
  assert.ok(delta.keep >= 12 * BLOCK && other.text.length < 2 * BLOCK)
  assert.equal(
    rebuild(new Map([[delta.base, Buffer.from(first)]]), other.text).toString(),
    body('b', 'another question'),
  )
  // Another relay has none of it.
  assert.equal(
    encodeNativeBody(nativeBodyKey('elsewhere', { metadata: { user_id: 'b' } }), body('b', 'q')).base,
    undefined,
  )
  // Only the newest body of a conversation is offered to others, and of the last six conversations.
  const second = body('a', 'hello again, later')
  rememberNativeBody(a, encodeNativeBody(a, second).record, stored(second))
  assert.equal(JSON.parse(encodeNativeBody(b, body('b', 'q')).text).base, stored(second)['x-native-relay-body-stored'])
  for (let i = 0; i < 6; i++) {
    const key = nativeBodyKey('endpoint', { metadata: { user_id: `other-${i}` } })
    const unrelated = filler(`unrelated-${i}`, 8 * BLOCK)
    rememberNativeBody(key, encodeNativeBody(key, unrelated).record, stored(unrelated))
  }
  assert.equal(encodeNativeBody(b, body('b', 'q')).base, undefined)
  // Forgetting a conversation withdraws what it offered.
  rememberNativeBody(a, encodeNativeBody(a, second).record, stored(second))
  assert.ok(encodeNativeBody(b, body('b', 'q')).base)
  forgetNativeBodies(a)
  assert.equal(encodeNativeBody(b, body('b', 'q')).base, undefined)
})

async function relay(t, behave) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'native-body-'))
  fs.mkdirSync(path.join(root, 'run'))
  const seen = []
  const kernel = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (chunk) => chunks.push(chunk))
    req.on('end', () => {
      const envelope = JSON.parse(Buffer.concat(chunks).toString())
      const mode = envelope.headers['x-native-relay-body']
      seen.push({ mode, bytes: Buffer.byteLength(envelope.body) })
      const answer = behave({ mode, wire: envelope.body, count: seen.length })
      res.writeHead(answer.status, {
        'content-type': answer.status === 200 ? 'text/event-stream' : 'application/json',
        ...answer.headers,
      })
      res.end(
        answer.status === 200
          ? 'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"claude-test","usage":{"input_tokens":1,"output_tokens":0}}}\n\nevent: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n'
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
  const key = { id: 'key', api_key: 'fixture' }
  const endpoint = {
    id: 'endpoint',
    kind: 'custom',
    protocol: 'anthropic',
    base_url: 'https://fixture.invalid',
    models: [{ name: model, alias: model }],
    api_key_entries: [key],
  }
  const scheduler = new ApiScheduler()
  const store = { listRaw: () => [endpoint], setKeyCooldown: () => {} }
  scheduler.reload(store.listRaw())
  const turn = (messages, passthrough = true) =>
    runApiInference({
      cfg: { paths: { data: root }, api_passthrough: passthrough },
      scheduler,
      store,
      protocol: 'anthropic.messages',
      convertedBody: { model, max_tokens: 100, metadata: { user_id: 'session-http' }, messages },
      clientStream: false,
      converters: { createClaudeMessageAssembler, applyClaudeSSELineToMessage },
      timeoutMs: 5000,
    })
  return { seen, turn }
}

const big = (name) => ({ role: 'user', content: filler(name, 9 * BLOCK) })

test('through the gateway: whole, then shortened, and whole again when the relay lost the base', async (t) => {
  forgetNativeBodies()
  const kept = new Map()
  let lose = false
  const { seen, turn } = await relay(t, ({ mode, wire }) => {
    let whole = Buffer.from(wire)
    if (mode === 'delta') {
      whole = lose ? null : rebuild(kept, wire)
      if (!whole) return { status: 409, code: 'native_body_base_unknown', headers: {} }
    }
    const handle = `${scope}/${sha(whole)}`
    kept.set(handle, whole)
    assert.equal(JSON.parse(whole.toString()).metadata.user_id, 'session-http')
    return { status: 200, headers: { 'x-native-relay-body-stored': handle } }
  })
  const history = [big('one')]
  await turn(history)
  history.push({ role: 'assistant', content: 'answer' }, { role: 'user', content: 'next' })
  await turn(history)
  assert.deepEqual(
    seen.map((s) => s.mode),
    ['full', 'delta'],
  )
  assert.ok(seen[1].bytes < seen[0].bytes / 20, `${seen[1].bytes} of ${seen[0].bytes}`)
  // The relay restarted, or dropped the conversation's bodies.
  lose = true
  history.push({ role: 'assistant', content: 'answer 2' }, { role: 'user', content: 'again' })
  await turn(history)
  assert.deepEqual(
    seen.map((s) => s.mode),
    ['full', 'delta', 'delta', 'full'],
  )
  assert.ok(seen[3].bytes > seen[0].bytes)
  lose = false
  history.push({ role: 'assistant', content: 'answer 3' }, { role: 'user', content: 'once more' })
  await turn(history)
  assert.equal(seen.at(-1).mode, 'delta')
})

test('through the gateway: a relay that does not keep bodies always gets them whole', async (t) => {
  forgetNativeBodies()
  const { seen, turn } = await relay(t, () => ({ status: 200, headers: {} }))
  const history = [big('old-relay')]
  await turn(history)
  history.push({ role: 'assistant', content: 'answer' }, { role: 'user', content: 'next' })
  await turn(history)
  assert.deepEqual(
    seen.map((s) => s.mode),
    ['full', 'full'],
  )
  // An endpoint that is not a native relay is not told anything.
  await turn(history, false)
  assert.equal(seen.at(-1).mode, undefined)
})

test('through the gateway: a relay rolled back to a version that reads the shortened body as a request gets the whole one', async (t) => {
  forgetNativeBodies()
  let rolledBack = false
  const { seen, turn } = await relay(t, ({ mode, wire }) => {
    if (!rolledBack)
      return { status: 200, headers: { 'x-native-relay-body-stored': `${scope}/${sha(Buffer.from(wire))}` } }
    // The old version: no handle on anything, and a shortened body has no model.
    return mode === 'delta' ? { status: 400, code: 'model_not_supported', headers: {} } : { status: 200, headers: {} }
  })
  const history = [big('rollback')]
  await turn(history)
  rolledBack = true
  history.push({ role: 'assistant', content: 'answer' }, { role: 'user', content: 'next' })
  const result = await turn(history)
  assert.equal(result.status, 200)
  assert.deepEqual(
    seen.map((s) => s.mode),
    ['full', 'delta', 'full'],
  )
  history.push({ role: 'assistant', content: 'answer 2' }, { role: 'user', content: 'again' })
  await turn(history)
  assert.equal(seen.at(-1).mode, 'full')
  assert.equal(seen.length, 4)
})
