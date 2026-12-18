import crypto from 'node:crypto'
import { setTimeout as sleep } from 'node:timers/promises'
import { officialMessagesBody } from '../protocol/anthropic-messages.mjs'
import { prepareClassifierBody } from '../protocol/request-purpose.mjs'
import { isUnbilledModelQuotaRefusal, safeNativeRelayError } from '../protocol/native-relay-error.mjs'
import { consumeClaudeSSEData } from '../protocol/convert.mjs'
import { isCompleteAssistantMessage, mapUpstreamError } from '../core/errors.mjs'
import { isContentPolicyErrorCode } from '../core/refusal-guard.mjs'
import { forwardApi, readApiJson } from '../transport/api-kernel-client.mjs'
import { messagesUrl, normalizeProtocol, resolvePreset, responsesUrl, upstreamAuthHeaders } from './api-presets.mjs'
import { claudeToOpenAIResponsesRequest } from './api-openai.mjs'
import {
  assembleCodexBodyFromSse,
  codexBodyToAnthropicMessage,
  createAnthropicSseState,
  createChatSseState,
  responsesSseToAnthropicEvents,
  isToolArgumentsError,
  responsesSseToChatChunk,
} from '../protocol/codex-convert.mjs'
import { usageFromSseLine } from '../protocol/handle-codex.mjs'

export function resolveInferenceBackend(req) {
  if (req?.apiKeyKind !== 'managed') return 'oauth'
  return String(req.apiKeyRecord?.category || '')
    .trim()
    .toLowerCase() === 'api'
    ? 'api'
    : 'oauth'
}

export { messagesUrl, responsesUrl } from './api-presets.mjs'

function joinHeaderMap(headers = {}) {
  const out = {}
  for (const [k, v] of Object.entries(headers)) {
    if (v == null || v === '') continue
    out[k] = String(v)
  }
  return out
}

/** Forward only actual client protocol headers; endpoint credentials always replace downstream auth. */
export function anthropicClientHeaders(headers) {
  const names = new Set([
    'anthropic-version',
    'anthropic-beta',
    'user-agent',
    'x-app',
    'x-client-request-id',
    'x-claude-code-session-id',
    'x-claude-code-prompt-id',
    'x-claude-code-wiggly-dove',
    'x-cc-atis',
  ])
  return Object.fromEntries(
    Object.entries(headers || {}).filter(
      ([name, value]) =>
        (names.has(name.toLowerCase()) || name.toLowerCase().startsWith('x-stainless-')) && typeof value === 'string',
    ),
  )
}

async function readLines(stream, onLine) {
  stream.setEncoding('utf8')
  let buf = ''
  for await (const chunk of stream) {
    buf += chunk
    let idx
    while ((idx = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, idx)
      buf = buf.slice(idx + 1)
      await onLine(line)
    }
  }
  if (buf) await onLine(buf)
}

const nativeAdmissionCodes = new Set(['session_busy', 'native_session_capacity', 'native_memory_pressure'])

function isNativeAdmissionError(payload) {
  const error = payload?.error
  return (
    payload?.type === 'error' &&
    Object.keys(payload).length === 2 &&
    error?.type === 'api_error' &&
    Object.keys(error).length === 3 &&
    error.message === error.code &&
    nativeAdmissionCodes.has(error.code)
  )
}

function coolApiKey(scheduler, store, key, header) {
  const now = Date.now()
  const value = String(header ?? '').trim()
  const reset = /^\d+$/.test(value) ? now + Number(value) * 1000 : Date.parse(value)
  const until = new Date(Number.isFinite(new Date(reset).getTime()) ? Math.max(now + 1000, reset) : now + 30000)
  try {
    store.setKeyCooldown(key.id, until.toISOString())
  } catch {}
  scheduler.reload(store.listRaw())
}

/**
 * A native relay keeps the bodies a gateway sends it for a short while, and
 * says under which handle (x-native-relay-body-stored). The next body of the
 * conversation begins with the same bytes, so it is sent as that handle, how
 * many of its first bytes to keep, and the rest. The relay rebuilds the body,
 * compares its SHA-256 with the one computed here over the whole body, and
 * answers 409 when it cannot; the body is then sent whole. A relay that does
 * not know this header never returns a handle, and always gets whole bodies.
 *
 * The link to a relay carries one to two megabytes a second: a 10 MB body took
 * 6 seconds at the median before the relay could start on the turn.
 *
 * A conversation that runs subagents is several threads at once, each sending
 * its own growing history under the conversation's name. The base worth having
 * is the newest body of each thread. A relay that says for how long it keeps a
 * body (x-native-relay-body-kept, seconds) keeps every body that long, so one
 * body per thread is remembered here. A relay that does not say keeps a
 * conversation's three newest by arrival, and three are remembered, as before.
 */
const BODY_BLOCK = 16 * 1024
// A smaller body crosses in a fraction of a second; it is neither kept nor shortened.
const BODY_MIN = 64 * 1024
const BODY_BASES = 3
// Threads of one conversation whose newest body is remembered, for a relay that keeps bodies by time.
const BODY_THREADS = 16
// A body that begins with this much of an older one continues its thread and takes its place.
const BODY_SAME_THREAD = 0.75
// A handle is learned with the first event of the answer and used a turn later: the relay
// must keep a body this much longer than it is remembered here.
const BODY_KEPT_MARGIN_MS = 5 * 60 * 1000
// The newest body of each of the last conversations with a relay: another
// conversation of the same client begins with the same tool definitions.
const BODY_SHARED = 6
const BODY_BASE_TTL_MS = 20 * 60 * 1000
const BODY_KEYS = 2000
const nativeBodies = new Map()
const nativeShared = new Map()

export function nativeBodyKey(endpointId, body) {
  const session = body?.metadata?.user_id
  return typeof session === 'string' && session ? `${endpointId}\0${session}` : null
}

/**
 * The request with what stays the same in front. A client's tool definitions
 * (200 KB for Claude Code) are the same in every turn and in every
 * conversation, its system text the same in every turn, and the messages only
 * grow at the end. In the order the fields arrive, the tools follow the
 * messages and were sent again with every turn. A relay reads the fields by
 * name, so their order is free.
 */
export function nativeBodyText(body) {
  const { tools, system, messages, ...rest } = body
  return JSON.stringify({
    ...(tools !== undefined && { tools }),
    ...(system !== undefined && { system }),
    ...rest,
    ...(messages !== undefined && { messages }),
  })
}

/** How many of their first bytes two bodies share, in whole blocks. */
function sharedBytes(a, b) {
  let same = 0
  while (same < a.blocks.length && same < b.blocks.length && a.blocks[same] === b.blocks[same]) same++
  // Equal hashes are equal bytes of equal length, so a shorter last block only matches a body that ends there too.
  return Math.min(same * BODY_BLOCK, a.length, b.length)
}

/** Whether the relay that answered keeps every body long enough to be leaned on, rather than three per conversation. */
function relayKeepsByTime(headers) {
  const seconds = Number(headers?.['x-native-relay-body-kept'])
  return Number.isInteger(seconds) && seconds * 1000 >= BODY_BASE_TTL_MS + BODY_KEPT_MARGIN_MS
}

// A tool change near the front can hide megabytes of identical attachments
// from a prefix match. Index only offsets and digests, never the data itself.
// JSON.stringify puts a quote at either end of a base64 value. Even a false
// boundary is a safe byte cut: it can only save an exact run of bytes.
function attachmentIndex(bytes) {
  if (bytes.length < 512 * 1024) return []
  const marker = '"data":"'
  const index = []
  let cursor = 0
  for (let n = 0; n < 1024 && index.length < 64; n++) {
    const found = bytes.indexOf(marker, cursor)
    if (found < 0) break
    const start = found + marker.length
    const end = bytes.indexOf(34, start)
    if (end < 0) break
    cursor = end + 1
    if (end - start >= 2 * BODY_BLOCK) {
      index.push({
        start,
        size: end - start,
        hash: crypto.createHash('sha256').update(bytes.subarray(start, end)).digest('hex'),
      })
    }
  }
  return index
}

// Inserting a tool can shift a long unchanged message history. Align the
// current bytes to the older body's block grid and compare its existing
// digests. The marker is just an offset hint, never a parsed trust boundary.
// Bound extra hashing across all candidate threads to one body per request.
function historyRange(bytes, record, item, best, budget) {
  if (item.messageStart == null || record.messageStart == null) return null
  const shift = record.messageStart - item.messageStart
  const source = Math.ceil(item.messageStart / BODY_BLOCK) * BODY_BLOCK
  const target = source + shift
  const limit = Math.min(item.length - source, bytes.length - target, budget.left)
  if (limit <= best) return null
  let size = 0
  while (size + BODY_BLOCK <= limit) {
    const at = target + size
    budget.left -= BODY_BLOCK
    const hash = crypto
      .createHash('sha256')
      .update(bytes.subarray(at, at + BODY_BLOCK))
      .digest('hex')
    if (hash !== item.blocks[(source + size) / BODY_BLOCK]) break
    size += BODY_BLOCK
  }
  // The adjacent literals must start and end at UTF-8 character boundaries.
  let skip = 0
  while (skip < size && (bytes[target + skip] & 0xc0) === 0x80) skip++
  while (size > skip && target + size < bytes.length && (bytes[target + size] & 0xc0) === 0x80) size--
  return size - skip > best ? [target + skip, source + skip, size - skip] : null
}

function rangeDelta(bytes, record, candidates, key, keep, now) {
  if ((!record.attachments && record.messageStart == null) || bytes.length - keep < 8 * BODY_BLOCK) return null
  let best = keep + 4 * BODY_BLOCK
  let winner = null
  const budget = { left: bytes.length }
  for (const item of candidates) {
    if (item.key !== key || now - item.at >= BODY_BASE_TTL_MS) continue
    const history = historyRange(bytes, record, item, best, budget)
    if (history) {
      best = history[2]
      winner = { base: item.handle, matches: [history] }
    }
    if (!record.attachments || !item.attachments?.length) continue
    let offset = 0
    let saved = 0
    const matches = []
    for (const target of record.attachments) {
      const source = item.attachments.find((a) => a.start >= offset && a.size === target.size && a.hash === target.hash)
      if (!source) continue
      matches.push([target.start, source.start, source.size])
      offset = source.start + source.size
      saved += source.size
    }
    if (saved > best) {
      best = saved
      winner = { base: item.handle, matches }
    }
  }
  if (!winner) return null
  const parts = []
  let cursor = 0
  for (const [to, from, size] of winner.matches) {
    parts.push(bytes.toString('utf8', cursor, to), [from, size])
    cursor = to + size
  }
  parts.push(bytes.toString('utf8', cursor))
  const text = JSON.stringify({ base: winner.base, sha256: record.sha256, length: bytes.length, parts })
  // The old delta must at least carry the entire unescaped suffix.
  if (Buffer.byteLength(text) + 4 * BODY_BLOCK >= bytes.length - keep) return null
  return { text, headers: { 'x-native-relay-body': 'delta' }, record, base: winner.base, baseKey: key }
}

export function encodeNativeBody(key, text, now = Date.now()) {
  const bytes = Buffer.from(text, 'utf8')
  if (!key || bytes.length < BODY_MIN) return { text, headers: {}, record: null }
  const blocks = []
  for (let at = 0; at < bytes.length; at += BODY_BLOCK)
    blocks.push(
      crypto
        .createHash('sha256')
        .update(bytes.subarray(at, at + BODY_BLOCK))
        .digest('hex'),
    )
  const record = { sha256: crypto.createHash('sha256').update(bytes).digest('hex'), length: bytes.length, blocks }
  const endpoint = key.slice(0, key.indexOf('\0'))
  const candidates = [...(nativeBodies.get(key) || [])]
  const attachments = attachmentIndex(bytes)
  if (attachments.length) record.attachments = attachments
  for (const [owner, item] of nativeShared.get(endpoint) || []) if (owner !== key) candidates.push(item)
  let base = null
  let keep = 0
  for (const candidate of candidates) {
    if (now - candidate.at >= BODY_BASE_TTL_MS) continue
    const shared = sharedBytes(record, candidate)
    if (shared > keep) {
      keep = shared
      base = candidate
    }
  }
  if (bytes.length >= 512 * 1024) {
    const start = bytes.indexOf('"messages":[')
    if (start !== -1) record.messageStart = start
  }
  const shorter = rangeDelta(bytes, record, candidates, key, keep, now)
  if (shorter) return shorter
  // Never between the bytes of one character: the rest travels as text.
  while (keep > 0 && keep < bytes.length && (bytes[keep] & 0xc0) === 0x80) keep--
  if (!base || keep < 2 * BODY_BLOCK) return { text, headers: { 'x-native-relay-body': 'full' }, record }
  return {
    text: JSON.stringify({
      base: base.handle,
      keep,
      sha256: record.sha256,
      length: bytes.length,
      tail: bytes.subarray(keep).toString('utf8'),
    }),
    headers: { 'x-native-relay-body': 'delta' },
    record,
    base: base.handle,
    baseKey: base.key,
  }
}

/** The relay kept this body: it may be the base of the next one. */
export function rememberNativeBody(key, record, headers, now = Date.now()) {
  const handle = headers?.['x-native-relay-body-stored']
  if (!key || !record || typeof handle !== 'string') return false
  if (!/^[0-9a-f]{64}\/[0-9a-f]{64}$/.test(handle) || !handle.endsWith(`/${record.sha256}`)) return false
  const item = { ...record, handle, key, at: now }
  const byTime = relayKeepsByTime(headers)
  // An older worker knows only keep/tail. Its handles remain prefix-only.
  if (!byTime || headers['x-native-relay-body-parts'] !== '1') {
    delete item.attachments
    delete item.messageStart
  }
  const bases = (nativeBodies.get(key) || []).filter(
    (old) =>
      old.sha256 !== record.sha256 &&
      now - old.at < BODY_BASE_TTL_MS &&
      // The thread's next body will begin with this one, which begins with the older one.
      !(byTime && sharedBytes(old, record) >= BODY_SAME_THREAD * old.length),
  )
  bases.unshift(item)
  nativeBodies.delete(key)
  nativeBodies.set(key, bases.slice(0, byTime ? BODY_THREADS : BODY_BASES))
  while (nativeBodies.size > BODY_KEYS) nativeBodies.delete(nativeBodies.keys().next().value)
  // A conversation's newest body is the one another conversation may lean on: any relay still has it.
  const endpoint = key.slice(0, key.indexOf('\0'))
  const shared = nativeShared.get(endpoint) || new Map()
  shared.delete(key)
  shared.set(key, item)
  while (shared.size > BODY_SHARED) shared.delete(shared.keys().next().value)
  nativeShared.set(endpoint, shared)
  return true
}

export function forgetNativeBodies(key) {
  if (key == null) {
    nativeBodies.clear()
    nativeShared.clear()
    return
  }
  nativeBodies.delete(key)
  nativeShared.get(key.slice(0, key.indexOf('\0')))?.delete(key)
}

/**
 * The relay refused a shortened body: it no longer has the base. A relay that
 * keeps bodies by time lost it to room, oldest first, so that base and those
 * remembered before it are gone and the newer ones are not. Of any other relay
 * nothing is known: all of the conversation's bases are forgotten.
 */
export function forgetNativeBase(key, wire, headers) {
  const owner = wire.baseKey || key
  if (!relayKeepsByTime(headers)) {
    forgetNativeBodies(key)
    if (owner !== key) forgetNativeBodies(owner)
    return
  }
  const bases = nativeBodies.get(owner) || []
  const lost = bases.find((old) => old.handle === wire.base)
  const shared = nativeShared.get(owner.slice(0, owner.indexOf('\0')))
  const offered = shared?.get(owner)
  const at = lost ? lost.at : offered?.handle === wire.base ? offered.at : Infinity
  if (bases.length)
    nativeBodies.set(
      owner,
      bases.filter((old) => old.at > at),
    )
  if (offered && offered.at <= at) shared.delete(owner)
}

/**
 * The request fields each native relay takes, as it says with every answer
 * (x-native-relay-fields). A request with any other field is refused by the
 * relay, but only once the whole body has crossed the link to it. Claude Code's
 * auto mode starts every conversation with such a field (`safeguards`) and
 * leaves it out when it is refused: over a slow link the first answer took up
 * to 45 seconds, long enough for the refusal to reach the client inside a
 * started stream, where it is not understood and the request is sent again.
 */
const nativeFields = new Map()

export function rememberNativeFields(endpointId, headers) {
  if (headers?.['x-native-relay-body-kept'] === undefined) return
  const names = String(headers['x-native-relay-fields'] ?? '').split(',')
  // A version that does not say is not answered for.
  if (names.includes('model') && names.includes('messages')) nativeFields.set(endpointId, new Set(names))
  else nativeFields.delete(endpointId)
}

/** The relay's refusal of fields it does not take, in its own words, or null when the request should be sent. */
export function nativeFieldRefusal(endpointId, body) {
  const known = nativeFields.get(endpointId)
  if (!known) return null
  // Only a name with the shape of an API field name is repeated to the caller, as the relay does.
  const names = Object.keys(body).filter(
    (name) => body[name] !== undefined && !known.has(name) && /^[a-z][a-z0-9_]{0,39}$/.test(name),
  )
  return (
    names
      .sort()
      .slice(0, 8)
      .map((name) => `${name}: Extra inputs are not permitted`)
      .join('; ') || null
  )
}

/**
 * A native relay is reached over a link that is started again whenever the line
 * under it stalls. For the seconds in between nothing listens on the link, and
 * the other relays of the pool are behind that same line, so a caller sent to
 * another one gains nothing and loses the conversation's place on this one. A
 * refused connection has sent nothing: the request waits for the link here.
 */
const LINK_WAIT_MS = 20_000
const LINK_RETRY_MS = 1_000
const LINK_DOWN = Object.freeze({
  error: Object.freeze({
    code: 'native_link_down',
    message:
      'native_link_down: the link to this relay is reconnecting. Nothing was sent; the request can be repeated as it is.',
  }),
})

/** Whether the kernel's own 502 says that nothing accepted its connection to the relay. */
export function nativeLinkRefused(payload) {
  const message = payload?.error?.code === 'upstream_transport' ? payload.error.message : null
  return (
    typeof message === 'string' &&
    !message.includes('proxyconnect') &&
    /dial tcp \S+: connect: connection refused$/.test(message)
  )
}

function linkWait(cfg) {
  const number = (value, fallback) => (Number.isFinite(Number(value)) && Number(value) >= 0 ? Number(value) : fallback)
  return {
    total: number(cfg?.native_link_wait_ms ?? undefined, LINK_WAIT_MS),
    every: Math.max(1, number(cfg?.native_link_retry_ms ?? undefined, LINK_RETRY_MS)),
  }
}

export async function runApiInference({
  req,
  res,
  cfg,
  scheduler,
  store,
  protocol,
  inbound,
  convertedBody,
  clientHeaders = null,
  clientStream,
  deliveryMode,
  signal,
  drainOnCancel = false,
  timeoutMs,
  personaHideTokens,
  cacheTtl,
  converters,
  requestContext = null,
} = {}) {
  const canonical = officialMessagesBody(convertedBody)
  const model = canonical.model
  const picked = scheduler.pick(model)
  if (!picked.ok) {
    return {
      ok: false,
      status: picked.code === 'model_not_found' ? 404 : 503,
      via: 'api-kernel',
      body: { type: 'error', error: { type: 'api_error', code: picked.code, message: picked.message } },
      terminalState: 'exhausted',
    }
  }

  const preset = resolvePreset(picked.endpoint.kind, picked.endpoint)
  const protocolKind = normalizeProtocol(picked.endpoint.protocol || preset.protocol, preset.kind)
  const extraHeaders = joinHeaderMap(picked.endpoint.headers)
  const isOpenAI = protocolKind === 'openai'
  drainOnCancel = drainOnCancel && !isOpenAI && protocol === 'anthropic.messages'
  const settle = (result) =>
    drainOnCancel && signal?.aborted
      ? {
          ...result,
          ok: false,
          status: 499,
          clientCancelled: true,
          usageComplete: result.attemptCount === 0 || (result.ok === true && result.terminalState === 'verified'),
          terminalState: 'cancelled',
        }
      : result
  if (signal?.aborted) return settle({ ok: false, status: 499, terminalState: 'cancelled', attemptCount: 0 })
  if (requestContext && (isOpenAI || picked.upstream_model !== canonical.model)) {
    return {
      ok: false,
      status: 400,
      terminalState: 'rejected',
      body: {
        type: 'error',
        error: {
          type: 'invalid_request_error',
          code: 'classifier_model_incompatible',
          message: 'Classifier requests require the selected Anthropic model without endpoint model substitution.',
        },
      },
    }
  }
  const body = isOpenAI
    ? { ...claudeToOpenAIResponsesRequest({ ...canonical, model: picked.upstream_model }), stream: true }
    : { ...canonical, model: picked.upstream_model, stream: true }
  if (requestContext) Object.assign(body, prepareClassifierBody(body))
  const headers = {
    ...(!isOpenAI ? anthropicClientHeaders(clientHeaders) : {}),
    'content-type': 'application/json',
    accept: 'text/event-stream',
    ...upstreamAuthHeaders(protocolKind, picked.key.api_key, {
      ...extraHeaders,
      auth_scheme: picked.endpoint.auth_scheme || extraHeaders.auth_scheme || extraHeaders.anthropic_apikey_auth_scheme,
    }),
  }

  const isNativeRelay = cfg.api_passthrough === true && !isOpenAI
  const refusal = isNativeRelay && !requestContext ? nativeFieldRefusal(picked.endpoint.id, body) : null
  if (refusal)
    return settle({
      ok: false,
      status: 400,
      via: 'api-kernel',
      accountId: picked.key.id,
      endpointId: picked.endpoint.id,
      model: picked.upstream_model,
      attemptCount: 0,
      body: { type: 'error', error: { type: 'api_error', message: refusal.slice(0, 300) } },
      terminalState: 'rejected',
    })

  // Only a native relay keeps bodies; any other endpoint gets the body as it is.
  const bodyKey = isNativeRelay ? nativeBodyKey(picked.endpoint.id, body) : null
  const bodyText = bodyKey ? nativeBodyText(body) : null
  // Shortening is a convenience: whatever goes wrong with it, the body goes whole.
  let wire = null
  try {
    wire = bodyKey ? encodeNativeBody(bodyKey, bodyText) : null
  } catch {
    wire = null
  }
  const wait = isNativeRelay ? linkWait(cfg) : null
  const start = performance.now()
  const deadline = start + (Number.isFinite(timeoutMs) ? timeoutMs : 300_000)
  const until = wait ? Math.min(start + wait.total, deadline) : start
  const sendOnce = () =>
    forwardApi({
      cfg,
      url: isOpenAI ? responsesUrl(preset.base_url) : messagesUrl(preset.base_url),
      headers: wire ? { ...headers, ...wire.headers } : headers,
      body: wire ? wire.text : body,
      proxyUrl: picked.key.proxy_url,
      // A native backend finishes its accepted turn after caller disconnect.
      // Keep that response until final usage or the existing upstream deadline.
      signal: drainOnCancel ? undefined : signal,
      timeoutMs: wait ? Math.max(1, Math.ceil(deadline - performance.now())) : timeoutMs,
    })
  // Both the initial body and any confirmed cache miss share the same budget.
  // Only a refused connection proves that no request reached the relay.
  const send = async () => {
    for (;;) {
      const answer = await sendOnce()
      if (!wait || Number(answer.statusCode) !== 502) return answer
      answer.payload = (await readApiJson(answer).catch(() => null)) ?? {}
      if (!nativeLinkRefused(answer.payload)) return answer
      if (!signal?.aborted && performance.now() + wait.every < until) {
        try {
          await sleep(wait.every, undefined, { signal: signal ?? undefined })
        } catch (error) {
          if (!signal?.aborted) throw error
        }
        if (!signal?.aborted && performance.now() < until) continue
      }
      answer.payload = LINK_DOWN
      return answer
    }
  }
  let upstream
  try {
    upstream = await send()
    if (wire?.base && !upstream.headers?.['x-native-relay-body-stored'] && [400, 409].includes(upstream.statusCode)) {
      // Missing headers alone do not prove a miss. A reset, refusal or lost
      // response can follow an accepted turn. Never replay it or evict its base.
      upstream.payload = (await readApiJson(upstream).catch(() => null)) ?? {}
      const code = upstream.payload?.error?.code
      const missing =
        upstream.statusCode === 409 && (code === 'native_body_base_unknown' || code === 'native_body_delta_mismatch')
      const legacy = upstream.statusCode === 400 && (code === 'model_not_supported' || code === 'invalid_body_delta')
      if (missing || legacy) {
        forgetNativeBase(bodyKey, wire, upstream.headers)
        if (signal?.aborted) return settle({ ok: false, status: 499, terminalState: 'cancelled', attemptCount: 0 })
        if (performance.now() < deadline) {
          wire = { text: bodyText, headers: { 'x-native-relay-body': 'full' }, record: wire.record }
          upstream = await send()
        }
      }
    }
    if (upstream.payload === LINK_DOWN && signal?.aborted) {
      return settle({ ok: false, status: 499, terminalState: 'cancelled', attemptCount: 0 })
    }
    if (isNativeRelay) rememberNativeFields(picked.endpoint.id, upstream.headers)
    try {
      if (wire) rememberNativeBody(bodyKey, wire.record, upstream.headers)
    } catch {
      forgetNativeBodies(bodyKey)
    }
  } catch (error) {
    return settle({
      ok: false,
      status: 502,
      via: 'api-kernel',
      body: {
        type: 'error',
        error: {
          type: 'api_error',
          code: error.code || 'api_kernel_transport',
          message: String(error.message || error).slice(0, 300),
        },
      },
      terminalState: 'transport_error',
      transportError: true,
    })
  }

  const status = Number(upstream.statusCode) || 502
  const shouldCool = status === 429 && !picked.endpoint.disable_cooling
  // A native relay reports local admission failures before model dispatch.
  // Explicit provider limit headers always retain their account-wide effect.
  const inspectAdmission =
    shouldCool &&
    cfg.api_passthrough === true &&
    !isOpenAI &&
    !Object.keys(upstream.headers).some((key) => key === 'retry-after' || /rate-?limit/i.test(key))
  if (shouldCool && !inspectAdmission) coolApiKey(scheduler, store, picked.key, upstream.headers['retry-after'])

  const resultBase = {
    ok: status >= 200 && status < 300,
    status,
    via: 'api-kernel',
    vmId: null,
    accountId: picked.key.id,
    endpointId: picked.endpoint.id,
    model: picked.upstream_model,
    headers: { ...upstream.headers },
    attemptCount: 1,
  }

  if (status >= 400) {
    const payload = upstream.payload ?? (await readApiJson(upstream).catch(() => ({})))
    // A proved, unbilled refusal for one model leaves the key usable for its other models.
    if (
      inspectAdmission &&
      !isNativeAdmissionError(payload) &&
      !isUnbilledModelQuotaRefusal(payload?.error, picked.upstream_model)
    )
      coolApiKey(scheduler, store, picked.key)
    const passthroughError =
      cfg.api_passthrough === true ? safeNativeRelayError(status, payload?.error, picked.upstream_model) : null
    const message = payload?.error?.message || payload?.message || `upstream ${status}`
    const upstreamCode = String(payload?.error?.code || payload?.code || '').trim()
    const contentCode = isContentPolicyErrorCode(upstreamCode) ? upstreamCode.toLowerCase() : ''
    return {
      ...resultBase,
      ok: false,
      passthroughError: !!passthroughError,
      body: passthroughError
        ? { type: 'error', error: passthroughError }
        : {
            type: 'error',
            error: {
              ...(requestContext ? payload?.error : {}),
              ...(requestContext && payload?.error?.code ? { upstream_code: payload.error.code } : {}),
              ...(!requestContext && contentCode ? { code: contentCode } : {}),
              type: requestContext ? payload?.error?.type || 'api_error' : 'api_error',
              message: String(message).slice(0, 300),
            },
          },
      terminalState: 'rejected',
    }
  }

  if (isOpenAI) {
    return await runOpenAIResponsesUpstream({
      upstream,
      resultBase,
      protocol,
      inbound,
      clientStream,
      deliveryMode,
      res,
      converters,
      body,
    })
  }

  const classifierSseState = { dataBuf: '' }
  let classifierError = null
  let classifierStopped = false
  let streamReadError = null
  const readUpstreamLines = async (onLine) => {
    try {
      await readLines(upstream, async (line) => {
        if (requestContext) {
          const event = consumeClaudeSSEData(line, classifierSseState)
          if (event?.type === 'error')
            classifierError = {
              ...event,
              error: { ...event.error, ...(event.error?.code ? { upstream_code: event.error.code } : {}) },
            }
          if (event?.type === 'message_stop') classifierStopped = true
        }
        await onLine(line)
      })
    } catch (error) {
      if (!requestContext && !drainOnCancel) throw error
      if (!requestContext) {
        streamReadError = {
          type: 'error',
          error: {
            type: 'api_error',
            code: 'upstream_stream_interrupted',
            status: 502,
            message: 'API stream ended before terminal usage',
          },
        }
        return
      }
      classifierError = {
        type: 'error',
        error: {
          type: 'api_error',
          code: 'upstream_stream_interrupted',
          status: 502,
          message: String(error.message || 'Classifier stream interrupted').slice(0, 300),
        },
      }
    }
  }
  const classifierFailure = () => {
    if (!requestContext || (!classifierError && classifierStopped)) return null
    const body = classifierError || {
      type: 'error',
      error: {
        type: 'api_error',
        code: 'upstream_stream_interrupted',
        status: 502,
        message: 'Classifier stream ended before message_stop',
      },
    }
    const declared = Number(body.error?.status)
    const status = declared >= 400 && declared < 600 ? declared : mapUpstreamError(200, body).status
    return {
      ...resultBase,
      ok: false,
      status,
      body,
      headers: {
        ...resultBase.headers,
        ...(body.error?.retry_after ? { 'retry-after': String(body.error.retry_after) } : {}),
      },
      terminalState: 'rejected',
    }
  }

  if (!clientStream) {
    const assembler = converters.createClaudeMessageAssembler()
    let committed = false
    let sawMessageStop = false
    let terminalError = null
    await readUpstreamLines(async (line) => {
      applyMaybeUsageHide(line, personaHideTokens, cacheTtl, converters)
      converters.applyClaudeSSELineToMessage(line, assembler)
      const raw = String(line || '')
      if (raw.startsWith('data:')) {
        if (!committed) committed = true
        const piece = raw.slice(5).trim()
        if (piece && piece !== '[DONE]') {
          try {
            const evt = JSON.parse(piece)
            if (evt?.type === 'message_stop') sawMessageStop = true
            if (evt?.type === 'error') terminalError = evt
          } catch {}
        }
      }
    })
    terminalError ||= streamReadError
    const failure = classifierFailure()
    if (failure) return { ...failure, committed: false }
    if (terminalError) {
      const declared = Number(terminalError.error?.status)
      const status = declared >= 400 && declared < 600 ? declared : mapUpstreamError(200, terminalError).status
      return settle({
        ...resultBase,
        ok: false,
        status,
        body: terminalError,
        usage: assembler.message?.usage || null,
        terminalState: 'rejected',
        committed,
        sawMessageStop,
      })
    }
    const assembled = assembler.message
    if (!sawMessageStop) {
      return settle({
        ...resultBase,
        ok: false,
        body: assembled || { type: 'error', error: { message: 'empty api upstream' } },
        usage: assembled?.usage || null,
        terminalState: assembled || committed ? 'incomplete' : 'rejected',
        committed,
        sawMessageStop: false,
      })
    }
    const hop = { body: assembled, stopReason: assembled?.stop_reason, sawMessageStop: true }
    const complete = resultBase.ok && isCompleteAssistantMessage(hop)
    return settle({
      ...resultBase,
      ok: complete,
      body: assembled || { type: 'error', error: { message: 'empty api upstream' } },
      usage: assembled?.usage || null,
      terminalState: complete ? 'verified' : 'incomplete',
      committed,
      sawMessageStop: true,
    })
  }

  let state
  if (protocol === 'openai.chat')
    state = converters.createOpenAIChatStreamState(inbound.model || body.model, picked.endpoint.id)
  else if (protocol === 'openai.completions')
    state = converters.createOpenAICompletionStreamState(inbound.model || body.model, picked.endpoint.id)
  else if (protocol === 'openai.responses')
    state = converters.createResponsesStreamState(inbound.model || body.model, picked.endpoint.id)

  let committed = false
  let sawStop = false
  let streamedUsage = null
  let streamError = null
  const streamState = { dataBuf: '' }
  const started = Date.now()
  let ttftMs = null
  await readUpstreamLines(async (line) => {
    const event = consumeClaudeSSEData(line, streamState)
    const usage =
      event?.type === 'message_start' ? event.message?.usage : event?.type === 'message_delta' ? event.usage : null
    if (usage && typeof usage === 'object' && !Array.isArray(usage)) streamedUsage = { ...streamedUsage, ...usage }
    if (event?.type === 'message_stop') sawStop = true
    if (event?.type === 'error') streamError = event
    if (drainOnCancel && (signal?.aborted || res.destroyed || res.writableEnded)) return
    if (personaHideTokens) line = converters.hidePersonaUsageInSseLine(line, personaHideTokens, cacheTtl) || line
    if (String(line).startsWith('data:') && ttftMs == null) ttftMs = Date.now() - started
    if (!committed && String(line).startsWith('data:')) {
      committed = true
      if (protocol === 'anthropic.messages' && !res.headersSent) converters.writeSSEHeaders(res)
    }
    if (protocol === 'anthropic.messages') {
      if (!res.headersSent) converters.writeSSEHeaders(res)
      res.write(String(line).endsWith('\n') ? String(line) : `${line}\n`)
      return
    }
    const writeChunks = (chunks) => {
      if (!chunks.length) return
      if (!res.headersSent) converters.writeSSEHeaders(res)
      for (const chunk of chunks) res.write(`data: ${JSON.stringify(chunk)}\n\n`)
    }
    if (protocol === 'openai.chat') writeChunks(converters.claudeSSELineToOpenAIChatChunks(line, state))
    else if (protocol === 'openai.completions')
      writeChunks(converters.claudeSSELineToOpenAICompletionChunks(line, state))
    else writeChunks(converters.claudeSSELineToResponsesEvents(line, state))
  })
  streamError ||= streamReadError

  const failure = classifierFailure()
  if (failure) return { ...failure, usage: streamedUsage, committed, ttftMs }
  if (streamError) {
    const declared = Number(streamError.error?.status)
    return settle({
      ...resultBase,
      ok: false,
      status: declared >= 400 && declared < 600 ? declared : mapUpstreamError(200, streamError).status,
      body: streamError,
      usage: streamedUsage,
      terminalState: 'rejected',
      committed,
      ttftMs,
    })
  }

  return settle({
    ...resultBase,
    ok: resultBase.ok && sawStop,
    usage: streamedUsage,
    terminalState: sawStop ? 'verified' : committed ? 'incomplete' : 'rejected',
    committed,
    ttftMs,
  })
}

async function runOpenAIResponsesUpstream({
  upstream,
  resultBase,
  protocol,
  inbound,
  clientStream,
  deliveryMode,
  res,
  converters,
  body,
}) {
  const chunks = []
  const anthropicSse = protocol === 'anthropic.messages' ? createAnthropicSseState() : null
  const chatSse = createChatSseState()
  let conversionError = null
  let committed = false
  let completed = false
  let sawTerminal = false
  let ttftMs = null
  let streamedUsage = null
  const started = Date.now()

  await readLines(upstream, async (line) => {
    if (conversionError) return
    const raw = String(line || '')
    const seen = usageFromSseLine(raw)
    if (seen) streamedUsage = seen
    if (raw.startsWith('data:') && ttftMs == null) ttftMs = Date.now() - started
    if (!committed && raw.startsWith('data:')) committed = true
    if (!clientStream) {
      chunks.push(raw)
      if (/response\.(completed|done)/.test(raw) || raw.trim() === 'data: [DONE]') sawTerminal = true
      return
    }
    if (!res.headersSent) converters.writeSSEHeaders(res)
    if (protocol === 'openai.responses') {
      res.write(raw.endsWith('\n') ? raw : `${raw}\n`)
      if (/response\.(completed|done)/.test(raw)) completed = true
      return
    }
    try {
      const mapped =
        protocol === 'anthropic.messages'
          ? responsesSseToAnthropicEvents(raw, anthropicSse)
          : responsesSseToChatChunk(raw, 'codex', chatSse)
      if (mapped) {
        res.write(mapped)
        if (mapped.includes('[DONE]') || mapped.includes('event: message_stop\n')) completed = true
      }
    } catch (error) {
      if (error.code !== 'tool_arguments_mismatch') throw error
      conversionError = { type: 'upstream_protocol_error', code: error.code, message: error.message }
      res.write(
        protocol === 'anthropic.messages'
          ? `event: error\ndata: ${JSON.stringify({ type: 'error', error: conversionError })}\n\n`
          : `data: ${JSON.stringify({ error: conversionError })}\n\ndata: [DONE]\n\n`,
      )
    }
  })

  if (!clientStream) {
    let assembled
    let outBody
    try {
      assembled = assembleCodexBodyFromSse(chunks, {})
      outBody =
        protocol === 'anthropic.messages'
          ? codexBodyToAnthropicMessage(assembled, inbound?.model || body?.model)
          : assembled
    } catch (error) {
      if (!isToolArgumentsError(error)) throw error
      return {
        ...resultBase,
        ok: false,
        status: 502,
        body: { error: { type: 'upstream_protocol_error', code: error.code, message: error.message } },
        terminalState: 'incomplete',
        committed: true,
        usage: streamedUsage,
      }
    }
    const hasBody = !!(assembled && (assembled.output || assembled.id || outBody))
    const complete = resultBase.ok && sawTerminal && hasBody
    return {
      ...resultBase,
      ok: complete,
      body: outBody,
      usage: assembled?.usage || streamedUsage || outBody?.usage || null,
      terminalState: complete ? 'verified' : hasBody ? 'incomplete' : 'rejected',
      committed: true,
    }
  }
  if (conversionError)
    return {
      ...resultBase,
      ok: false,
      status: 502,
      body: { error: conversionError },
      terminalState: 'incomplete',
      committed,
      usage: streamedUsage,
      ttftMs,
    }

  return {
    ...resultBase,
    ok: resultBase.ok && (deliveryMode !== 'verified' || completed || committed),
    usage: streamedUsage,
    terminalState: completed ? 'verified' : committed ? 'incomplete' : 'rejected',
    committed,
    ttftMs,
  }
}

function applyMaybeUsageHide() {}
