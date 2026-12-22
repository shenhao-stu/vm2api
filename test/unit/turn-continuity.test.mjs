import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHandleProtocol, incompatibleAssistantHistory } from '../../src/lib/protocol/handle-protocol.mjs'
import assert from 'node:assert/strict'
import { DatabaseSync } from 'node:sqlite'
import test from 'node:test'
import {
  filterThinkingForAccount,
  recordThinkingOwners,
  ThinkingOwnerStore,
} from '../../src/lib/pool/thinking-owner.mjs'

const protectedBlocks = [
  { type: 'thinking', thinking: '', signature: 'opaque signed block from fixture'.repeat(12) },
  { type: 'redacted_thinking', data: 'redacted opaque data fixture'.repeat(9) },
  { type: 'thinking', thinking: 'private summary', signature: 'second opaque signed fixture' },
]
const use = { type: 'tool_use', id: 't', name: 'Read', input: {} }
const answer = { role: 'assistant', content: [...protectedBlocks, use] }
const body = {
  thinking: { type: 'adaptive' },
  messages: [
    { role: 'user', content: 'hi' },
    answer,
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 't', content: 'ok' }] },
  ],
}

test('A to B to A preserves the original and never renders thinking as text for B', () => {
  const store = new ThinkingOwnerStore({ db: new DatabaseSync(':memory:') })
  const original = structuredClone(body)
  recordThinkingOwners(answer, 'a', store)
  for (const id of ['a', 'b', 'a']) {
    const next = filterThinkingForAccount(body, id, store)
    assert.deepEqual(next.body.messages[1].content, id === 'a' ? answer.content : [use])
    assert.deepEqual(next.body.messages[2], body.messages[2])
    assert.deepEqual(next.body.thinking, body.thinking)
    assert.deepEqual(body, original)
  }
})

test('no positive attribution from missing stores, absent owners, or expired records', () => {
  const db = new DatabaseSync(':memory:')
  const store = new ThinkingOwnerStore({ db, ttlMs: 100 })
  recordThinkingOwners(answer, 'a', store)
  db.exec('UPDATE thinking_signature_owners SET created_at = 0')
  for (const id of ['', 'a']) {
    assert.deepEqual(filterThinkingForAccount(body, id, store).body.messages[1].content, [use])
  }
  db.close()
  assert.deepEqual(filterThinkingForAccount(body, 'a', store).body.messages[1].content, [use])
})

test('incompatible assistant history is rejected locally before a pool or a lease', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'turn-guard-'))
  try {
    for (const api of [true, false]) {
      let finished
      const handler = createHandleProtocol({
        json: (_res, status, payload) => ({ status, payload }),
        readBody: async () => ({
          model: 'claude-sonnet-5-6',
          max_tokens: 512,
          messages: [
            { role: 'user', content: 'hello' },
            { role: 'assistant', content: [{ type: 'reasoning', encrypted_content: 'PRIVATE' }] },
            { role: 'user', content: 'next' },
            { role: 'assistant', content: 'ok' },
            { role: 'user', content: 'end' },
          ],
        }),
        requireAuth: () => true,
        cfg: {
          api_passthrough: api,
          intercept: { rules: [] },
          limits: { max_body_bytes: 1024 * 1024 },
          paths: { data: root, project: root },
        },
        requestLog: {
          start: () => ({ request_id: 'fixture-42', mode: 'normal' }),
          finish: (_ctx, bag) => {
            finished = bag
          },
        },
        stats: { errors: 0, requests: 0, by_route: {} },
        routingConfig: { compatibility: {}, failover: {} },
        routingConfigPath: path.join(root, 'routing.json'),
        groupsRepo: { rateMultiplier: () => 1 },
        apiKeyStore: { acquire: () => assert.fail('acquired') },
        failoverRunner: { run: () => assert.fail('dispatched') },
      })
      const req = {
        method: 'POST',
        url: '/v1/messages',
        headers: { 'user-agent': 'claude-cli/2.1.241 (external, cli)' },
        apiKeyKind: 'managed',
        apiKeyRecord: { id: 'key-1', category: api ? 'api' : 'oauth' },
        once() {},
        off() {},
      }
      const out = await handler.handleProtocol(
        req,
        { writableFinished: true, on() {}, once() {}, off() {} },
        'anthropic.messages',
        '/v1/messages',
      )
      assert.equal(out.status, 400)
      assert.equal(out.payload.error.type, 'foreign_turn')
      assert.match(out.payload.error.message, /fixture-42/)
      assert.doesNotMatch(JSON.stringify(out), /PRIVATE/)
      assert.equal(finished.attempt_count, 0)
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('only explicit foreign wire formats count, at any assistant position', () => {
  for (const reply of [
    { tool_calls: [{ type: 'function', function: { name: 'fixture' } }] },
    { reasoning_content: 'earlier' },
    { content: [{ type: 'function_call', call_id: 'id' }] },
    { content: [{ type: 'reasoning', encrypted_content: 'opaque' }] },
  ]) {
    assert.equal(incompatibleAssistantHistory([{ role: 'assistant', ...reply }, ...body.messages]), true)
    assert.equal(incompatibleAssistantHistory([{ role: 'user', ...reply }, ...body.messages]), false)
  }
  assert.equal(incompatibleAssistantHistory(body.messages), false)
  assert.equal(
    incompatibleAssistantHistory([
      { role: 'user', content: '/compact' },
      { role: 'assistant', content: 'reasoning_content' },
    ]),
    false,
  )
})
