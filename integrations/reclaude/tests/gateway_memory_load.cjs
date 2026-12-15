// Runs beside a gateway replica that has no network: a stand-in relay on loopback,
// the replica's own endpoint and key made through its admin API, then one wave of
// requests held in flight while the gateway's memory is read. Synthetic text only.
const http = require('node:http')
const fs = require('node:fs')
const crypto = require('node:crypto')

const scenario = JSON.parse(process.env.PROBE_SCENARIO)
const PORT = Number(process.env.PORT)
const ADMIN = process.env.VM2API_API_KEY
const FIXTURE = 39001
const MODEL = scenario.model || 'claude-opus-5-5'
const CLIENT = crypto.randomBytes(32).toString('base64url')
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const say = (name, value) => process.stdout.write(`${JSON.stringify({ [name]: value })}\n`)

// ---- the stand-in relay -------------------------------------------------
const seen = { arrived: 0, consumed: 0, started: 0, bodyBytes: 0, modes: {}, other: {} }
let holdUploads = true
let holdAnswers = true
const paused = []
const waiting = []
const event = (name, data) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`
function finish(res) {
  res.write(event('content_block_delta', { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'ok' } }))
  res.write(event('content_block_stop', { type: 'content_block_stop', index: 0 }))
  res.write(
    event('message_delta', {
      type: 'message_delta',
      delta: { stop_reason: 'end_turn', stop_sequence: null },
      usage: { output_tokens: 1 },
    }),
  )
  res.write(event('message_stop', { type: 'message_stop' }))
  res.end()
}
const fixture = http.createServer((req, res) => {
  const path = req.url.split('?')[0]
  if (req.method === 'POST' && path.endsWith('/v1/messages')) {
    seen.arrived++
    const mode = req.headers['x-native-relay-body'] || 'none'
    seen.modes[mode] = (seen.modes[mode] || 0) + 1
    const begin = () => {
      // The body is counted and dropped: nothing of it is kept here.
      req.on('data', (chunk) => {
        seen.bodyBytes += chunk.length
      })
      req.on('end', () => {
        seen.consumed++
        res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' })
        res.write(
          event('message_start', {
            type: 'message_start',
            message: {
              id: `msg_probe_${seen.consumed}`,
              type: 'message',
              role: 'assistant',
              model: MODEL,
              content: [],
              stop_reason: null,
              stop_sequence: null,
              usage: { input_tokens: 10, output_tokens: 1 },
            },
          }),
        )
        res.write(event('content_block_start', { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } }))
        seen.started++
        if (holdAnswers) waiting.push(() => finish(res))
        else finish(res)
      })
    }
    if (holdUploads) paused.push(begin)
    else begin()
    return
  }
  req.resume()
  seen.other[`${req.method} ${path}`] = (seen.other[`${req.method} ${path}`] || 0) + 1
  res.writeHead(200, { 'content-type': 'application/json' })
  if (path.endsWith('/v1/models')) res.end(JSON.stringify({ data: [{ id: MODEL, type: 'model' }] }))
  else res.end(JSON.stringify({ ok: true }))
})

// ---- the gateway's own admin and client calls --------------------------
function call(method, path, headers, body) {
  return new Promise((resolve) => {
    const data = body === undefined ? null : Buffer.from(JSON.stringify(body))
    const req = http.request(
      {
        host: '127.0.0.1',
        port: PORT,
        method,
        path,
        headers: { 'content-type': 'application/json', ...headers, ...(data && { 'content-length': data.length }) },
      },
      (res) => {
        const parts = []
        res.on('data', (chunk) => parts.push(chunk))
        res.on('end', () => {
          const text = Buffer.concat(parts).toString()
          let json = {}
          try {
            json = JSON.parse(text)
          } catch {}
          resolve({ status: res.statusCode, json, text: text.slice(0, 300) })
        })
      },
    )
    req.on('error', (error) => resolve({ status: 0, json: {}, text: error.code || error.message }))
    req.end(data)
  })
}
const admin = { authorization: `Bearer ${ADMIN}` }

// ---- synthetic bodies in the shape of a coding client's request --------
function generator(seed) {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}
const WORDS =
  'const function return import await error value config request response stream buffer index update select where class export default async result path file line test module status header token count write read parse'.split(
    ' ',
  )
const ZH = '请求体网关并发限制测试内存会话线程席位排查发布回滚验证日志'
function text(random, length, chinese) {
  const lines = []
  let size = 0
  while (size < length) {
    let line = '  '
    const n = 4 + Math.floor(random() * 10)
    for (let i = 0; i < n; i++) line += `${WORDS[Math.floor(random() * WORDS.length)]}${random() < 0.2 ? '("' : ' '}`
    if (chinese && random() < 0.5) {
      line += ' // '
      for (let i = 0; i < 12; i++) line += ZH[Math.floor(random() * ZH.length)]
    }
    lines.push(line)
    size += line.length + 1
  }
  return lines.join('\n')
}
const sharedParts = new Map()
function shared(bytes) {
  if (sharedParts.has(bytes)) return sharedParts.get(bytes)
  const random = generator(bytes)
  const tools = Array.from({ length: 90 }, (_, i) => ({
    name: `tool_${i}`,
    description: text(random, 1400, false),
    input_schema: {
      type: 'object',
      properties: { a: { type: 'string', description: text(random, 300, false) }, b: { type: 'number' } },
      required: ['a'],
    },
  }))
  const system = [{ type: 'text', text: text(random, 24000, false), cache_control: { type: 'ephemeral' } }]
  const parts = [`,"system":${JSON.stringify(system)},"tools":${JSON.stringify(tools)},"messages":[`]
  parts.push(JSON.stringify({ role: 'user', content: [{ type: 'text', text: text(random, 1500, true) }] }))
  let size = Buffer.byteLength(parts[0]) + Buffer.byteLength(parts[1])
  for (let turn = 0; size < bytes - 4000; turn++) {
    const id = `toolu_${turn.toString().padStart(8, '0')}`
    const room = bytes - 4000 - size
    const want = Math.max(300, Math.min(room, 2000 + Math.floor(random() * 38000)))
    const pair =
      `,${JSON.stringify({
        role: 'assistant',
        content: [
          { type: 'text', text: text(random, 200, random() < 0.3) },
          { type: 'tool_use', id, name: `tool_${turn % 90}`, input: { a: text(random, 120, false), b: turn } },
        ],
      })}` +
      `,${JSON.stringify({
        role: 'user',
        content: [{ type: 'tool_result', tool_use_id: id, content: [{ type: 'text', text: text(random, want, random() < 0.3) }] }],
      })}`
    parts.push(pair)
    size += Buffer.byteLength(pair)
  }
  parts.push(`,${JSON.stringify({ role: 'assistant', content: [{ type: 'text', text: 'done' }] })}`)
  const buffer = Buffer.from(parts.join(''))
  sharedParts.set(bytes, buffer)
  return buffer
}
function fire(bytes, index) {
  return new Promise((resolve) => {
    const body = shared(bytes)
    const session = `user_${crypto.randomBytes(32).toString('hex')}_account__session_${crypto.randomUUID()}`
    const head = Buffer.from(
      `{"model":${JSON.stringify(MODEL)},"max_tokens":1024,"stream":true,"metadata":{"user_id":${JSON.stringify(session)}}`,
    )
    const tail = Buffer.from(
      `,${JSON.stringify({ role: 'user', content: [{ type: 'text', text: `request ${index} ${crypto.randomUUID()}` }] })}]}`,
    )
    const started = Date.now()
    const req = http.request(
      {
        host: '127.0.0.1',
        port: PORT,
        method: 'POST',
        path: '/v1/messages',
        headers: {
          'content-type': 'application/json',
          'x-api-key': CLIENT,
          'anthropic-version': '2023-06-01',
          'user-agent': 'claude-cli/2.1.0 (external, cli)',
          'x-app': 'cli',
          'content-length': head.length + body.length + tail.length,
        },
      },
      (res) => {
        let first = ''
        let size = 0
        res.on('data', (chunk) => {
          if (size < 200) first += chunk.toString().slice(0, 200 - size)
          size += chunk.length
        })
        res.on('end', () => resolve({ status: res.statusCode, ms: Date.now() - started, first: res.statusCode === 200 ? '' : first }))
      },
    )
    req.on('error', (error) => resolve({ status: 0, ms: Date.now() - started, first: error.code || error.message }))
    req.write(head)
    req.write(body)
    req.end(tail)
  })
}

// ---- the gateway's memory, read from outside its process ---------------
function memory() {
  const out = { server_rss: 0, server_peak: 0, others_rss: 0 }
  for (const name of fs.readdirSync('/proc')) {
    if (!/^\d+$/.test(name) || Number(name) === process.pid) continue
    let status
    try {
      status = fs.readFileSync(`/proc/${name}/status`, 'utf8')
    } catch {
      continue
    }
    const kb = (key) => Number((status.match(new RegExp(`${key}:\\s+(\\d+)`)) || [0, 0])[1])
    if (name === '1') {
      out.server_rss = Math.round(kb('VmRSS') / 1024)
      out.server_peak = Math.round(kb('VmHWM') / 1024)
    } else out.others_rss += Math.round(kb('VmRSS') / 1024)
  }
  return out
}
async function until(test, ms, quiet = 4000) {
  const end = Date.now() + ms
  let last = -1
  let lastChange = Date.now()
  while (Date.now() < end) {
    const value = test()
    if (value === true) return true
    if (value !== last) {
      last = value
      lastChange = Date.now()
    } else if (Date.now() - lastChange > quiet) return false
    await sleep(100)
  }
  return false
}

async function main() {
  await new Promise((resolve) => fixture.listen(FIXTURE, '127.0.0.1', resolve))
  let up = false
  for (let i = 0; i < 120 && !up; i++) {
    up = (await call('GET', '/api/panel/api-endpoints', admin)).status === 200
    if (!up) await sleep(500)
  }
  if (!up) return say('failed', 'gateway did not start')
  say('idle', memory())
  const endpoint = await call('POST', '/api/panel/api-endpoints', admin, {
    name: 'probe relay',
    kind: 'custom',
    protocol: 'anthropic',
    base_url: `http://127.0.0.1:${FIXTURE}`,
    auth_scheme: 'authorization_bearer',
    models: [{ name: MODEL }],
    api_key_entries: [{ api_key: crypto.randomBytes(32).toString('base64url') }],
  })
  const key = await call('POST', '/api/panel/api-keys', admin, {
    name: 'probe client',
    custom_key: CLIENT,
    category: 'api',
    max_concurrency: scenario.key_concurrency || 64,
    quota_requests: 0,
  })
  const models = await call('GET', '/v1/models', { 'x-api-key': CLIENT })
  say('provisioned', {
    endpoint: endpoint.status,
    key: key.status,
    models: models.status,
    listed: (models.json.data || []).map((m) => m.id).slice(0, 4),
  })
  if (![200, 201].includes(endpoint.status) || ![200, 201].includes(key.status))
    return say('failed', { endpoint: endpoint.text, key: key.text })

  // One small request first: the path works before anything is measured.
  holdUploads = false
  holdAnswers = false
  const warm = await fire(200000, 0)
  say('warm', { ...warm, relay_saw: { ...seen.modes }, other: seen.other })
  if (warm.status !== 200) return say('failed', 'warm request refused')
  await sleep(1500)
  const before = memory()
  say('before', before)

  holdUploads = true
  holdAnswers = true
  const arrivedBefore = seen.arrived
  let total = 0
  let bytes = 0
  const results = []
  for (const [count, size] of scenario.bodies)
    for (let i = 0; i < count; i++) {
      total++
      bytes += shared(size).length
      results.push(fire(size, total))
    }
  const all = await until(() => (seen.arrived - arrivedBefore >= total ? true : seen.arrived), 60000)
  await sleep(1500)
  say('uploading', { requests: total, body_mb: Math.round(bytes / 1e5) / 10, reached_relay: seen.arrived - arrivedBefore, all, ...memory() })
  holdUploads = false
  for (const begin of paused.splice(0)) begin()
  const startedBefore = seen.started
  await until(() => (waiting.length >= seen.arrived - arrivedBefore && seen.arrived - arrivedBefore >= total ? true : waiting.length), 60000)
  await sleep(2500)
  say('streaming', { answering: waiting.length, reached_relay: seen.arrived - arrivedBefore, ...memory() })
  holdAnswers = false
  for (const done of waiting.splice(0)) done()
  const done = await Promise.all(results)
  const statuses = {}
  for (const r of done) statuses[r.status] = (statuses[r.status] || 0) + 1
  const refused = done.find((r) => r.status !== 200)
  await sleep(1500)
  say('after', { statuses, refused: refused ? refused.first.slice(0, 160) : null, relay_saw: seen.modes, ...memory() })
  fixture.close()
  process.exit(0)
}
main().catch((error) => {
  say('failed', String(error && error.stack ? error.stack.slice(0, 300) : error))
  process.exit(1)
})
