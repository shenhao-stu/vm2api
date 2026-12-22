/**
 * Scope opaque thinking blocks to the account that returned them. The lookup
 * key covers the whole block payload, including the kind and visible summary.
 * Do not render reasoning as ordinary assistant text on another account.
 */
import crypto from 'node:crypto'
import { getDb } from '../db/database.mjs'
import { mapThinkingBlocks } from '../protocol/anthropic-policy.mjs'

const MIN_SIGNATURE = 24
const TTL_MS = 30 * 24 * 60 * 60 * 1000
const PURGE_EVERY_MS = 60 * 60 * 1000
const REFRESH_AFTER_MS = 24 * 60 * 60 * 1000

/** Stable key for one signed thinking block, or null when it carries no usable signature. */
export function thinkingSignatureKey(block) {
  const raw = block?.type === 'thinking' ? block.signature : block?.type === 'redacted_thinking' ? block.data : null
  if (typeof raw !== 'string' || raw.trim().length < MIN_SIGNATURE) return null
  const summary = block.type === 'thinking' ? (block.thinking ?? '') : ''
  if (typeof summary !== 'string') return null
  // A versioned key never upgrades an older partial record into full evidence.
  return (
    'v2:' +
    crypto
      .createHash('sha256')
      .update(JSON.stringify([block.type, raw, summary]))
      .digest('hex')
  )
}

export class ThinkingOwnerStore {
  /** `db` pins a connection (tests); otherwise the process database, re-read so a restore rebinds. */
  constructor({ db = null, ttlMs = TTL_MS } = {}) {
    this.pinned = db
    this.ttlMs = ttlMs
    this.boundDb = null
    this.lastPurge = 0
  }

  statements() {
    let db
    try {
      db = this.pinned || getDb()
    } catch {
      return null
    }
    if (this.boundDb === db) return this.sql
    db.exec(`CREATE TABLE IF NOT EXISTS thinking_signature_owners (
      key TEXT PRIMARY KEY,
      account_id TEXT NOT NULL,
      created_at INTEGER NOT NULL
    )`)
    db.exec('CREATE INDEX IF NOT EXISTS idx_thinking_owner_created ON thinking_signature_owners(created_at)')
    this.sql = {
      owners: db.prepare(
        'SELECT key, account_id FROM thinking_signature_owners WHERE key IN (SELECT value FROM json_each(?)) AND created_at >= ?',
      ),
      refresh: db.prepare(
        'UPDATE thinking_signature_owners SET created_at = ? WHERE key IN (SELECT value FROM json_each(?)) AND created_at < ?',
      ),
      insert: db.prepare(
        'INSERT INTO thinking_signature_owners (key, account_id, created_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET created_at=excluded.created_at, account_id=excluded.account_id WHERE thinking_signature_owners.created_at < ?',
      ),
      purge: db.prepare('DELETE FROM thinking_signature_owners WHERE created_at < ?'),
    }
    this.boundDb = db
    return this.sql
  }

  /**
   * key → account for the keys that have a record; null when no database is
   * reachable, so the caller never assumes ownership.
   */
  ownersOf(keys, now = Date.now()) {
    const sql = this.statements()
    if (!sql) return null
    const found = new Map()
    if (!keys.length) return found
    const list = JSON.stringify(keys)
    for (const row of sql.owners.all(list, now - this.ttlMs)) found.set(row.key, row.account_id)
    if (found.size) sql.refresh.run(now, JSON.stringify([...found.keys()]), now - REFRESH_AFTER_MS)
    return found
  }

  /** First writer wins: a signature belongs to the account that returned it. */
  record(keys, accountId, now = Date.now()) {
    const account = String(accountId || '')
    const sql = keys.length && account ? this.statements() : null
    if (!sql) return
    for (const key of keys) sql.insert.run(key, account, now, now - this.ttlMs)
    if (now - this.lastPurge >= PURGE_EVERY_MS) {
      this.lastPurge = now
      sql.purge.run(now - this.ttlMs)
    }
  }
}

export const thinkingOwners = new ThinkingOwnerStore()

/** Filter anew on every attempt. Unverified blocks are omitted, never converted.
 * Keep all other content (including the entire tool graph) on its original turn.
 */
export function filterThinkingForAccount(body, accountId, store = thinkingOwners) {
  const account = String(accountId || '').trim()
  const counts = { kept: 0, converted: 0, dropped: 0, unknown: 0 }
  const keys = new Map()
  for (const message of Array.isArray(body?.messages) ? body.messages : []) {
    if (message?.role !== 'assistant' || !Array.isArray(message.content)) continue
    for (const block of message.content) {
      if (block?.type === 'thinking' || block?.type === 'redacted_thinking')
        keys.set(block, thinkingSignatureKey(block))
    }
  }
  if (!keys.size) return { body, ...counts }
  let owners = null
  try {
    if (account) owners = store.ownersOf([...new Set(keys.values())].filter(Boolean))
  } catch {
    // Missing receipts do not grant permission to replay signed blocks.
  }
  const out = mapThinkingBlocks(body, (block, message) => {
    if (message?.role !== 'assistant') return block
    const key = keys.get(block)
    const owner = key && owners?.get(key)
    if (account && owner === account) {
      counts.kept++
      return block
    }
    if (owner == null) counts.unknown++
    counts.dropped++
    return null
  })
  return { body: out.body, ...counts }
}

/** Bind the thinking blocks of a served response to the account that produced them. */
export function recordThinkingOwners(message, accountId, store = thinkingOwners) {
  const keys = []
  for (const block of Array.isArray(message?.content) ? message.content : []) {
    const key = thinkingSignatureKey(block)
    if (key) keys.push(key)
  }
  try {
    store.record(keys, accountId)
  } catch {}
  return keys.length
}
