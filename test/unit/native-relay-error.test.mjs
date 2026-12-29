import test from 'node:test'
import assert from 'node:assert/strict'
import { isUnbilledModelQuotaRefusal, safeNativeRelayError } from '../../src/lib/protocol/native-relay-error.mjs'

test('preserves 7-day account quota scope and sanitized Chinese guidance on consumed 400', () => {
  const msg =
    'native_request_consumed_no_replay：当前席位该模型触发上游额度限制，已阻断自动重放；系统已自动标记冷却，请直接发送下一条消息（如“继续”），将自动切换可用席位续接当前会话，无需 /clear。'
  const out = safeNativeRelayError(
    400,
    {
      code: 'native_request_consumed_no_replay',
      message: msg,
      details: {
        no_replay: true,
        upstream_type: 'rate_limit_error',
        model: 'claude-opus-5-5',
        rate_limit_type: 'seven_day',
        reset_at: 1796972400,
        api_error: 'usage_limit_reached',
        quota_scope: 'account',
        weekly_utilization: 1.0,
        secret_field: 'must_not_leak',
      },
    },
    'claude-opus-5-5',
  )
  assert.deepEqual(out, {
    type: 'api_error',
    code: 'native_request_consumed_no_replay',
    message: msg,
    details: {
      no_replay: true,
      upstream_type: 'rate_limit_error',
      model: 'claude-opus-5-5',
      rate_limit_type: 'seven_day',
      reset_at: 1796972400,
      api_error: 'usage_limit_reached',
      quota_scope: 'account',
      weekly_utilization: 1.0,
    },
  })
})

test('preserves fable model quota family on 429 native_rate_limit and drops arbitrary messages', () => {
  const out = safeNativeRelayError(
    429,
    {
      code: 'native_rate_limit',
      message: 'upstream raw text sk-ant-secret',
      details: {
        upstream_type: 'rate_limit_error',
        model: 'claude-fable-5-2',
        rate_limit_type: 'seven_day_overage_included',
        reset_at: 1796767200,
        api_error: 'usage_limit_reached',
        quota_scope: 'model',
        quota_family: 'fable',
      },
    },
    'claude-fable-5-2',
  )
  assert.deepEqual(out, {
    type: 'api_error',
    code: 'native_rate_limit',
    message: 'native_rate_limit',
    details: {
      upstream_type: 'rate_limit_error',
      model: 'claude-fable-5-2',
      rate_limit_type: 'seven_day_overage_included',
      reset_at: 1796767200,
      api_error: 'usage_limit_reached',
      quota_scope: 'model',
      quota_family: 'fable',
    },
  })
})

test('rejects unprefixed, oversized, or control-char consumed messages', () => {
  for (const bad of [
    'raw error without code prefix',
    'native_request_consumed_no_replay：' + 'x'.repeat(250),
    'native_request_consumed_no_replay：line1\nline2',
  ]) {
    const out = safeNativeRelayError(
      400,
      { code: 'native_request_consumed_no_replay', message: bad, details: { no_replay: true } },
      'claude-sonnet-5-5',
    )
    assert.equal(out.message, 'native_request_consumed_no_replay')
  }
})

test('an unbilled quota refusal becomes a model cooldown a pool can act on', () => {
  const model = 'claude-fable-5-2'
  const details = {
    upstream_type: 'rate_limit_error',
    model,
    rate_limit_type: 'five_hour',
    reset_at: 1796848200,
    api_error: 'usage_limit_reached',
    unbilled: true,
    reset_seconds: 5400,
    secret_field: 'must_not_leak',
  }
  const out = safeNativeRelayError(429, { code: 'native_rate_limit', message: 'raw sk-ant-secret', details }, model)
  assert.deepEqual(out, {
    type: 'rate_limit_error',
    code: 'model_cooldown',
    model,
    reset_seconds: 5400,
    message: 'This seat reached its usage limit for the requested model. Nothing was produced or counted.',
    details: {
      upstream_type: 'rate_limit_error',
      model,
      rate_limit_type: 'five_hour',
      reset_at: 1796848200,
      api_error: 'usage_limit_reached',
      unbilled: true,
    },
  })
  assert.ok(!JSON.stringify(out).includes('secret'))
  assert.equal(isUnbilledModelQuotaRefusal({ code: 'native_rate_limit', details }, model), true)
})

test('a quota refusal without the full unbilled contract keeps its old shape', () => {
  const model = 'claude-opus-5-5'
  const good = {
    upstream_type: 'rate_limit_error',
    model,
    rate_limit_type: 'five_hour',
    reset_at: 1796848200,
    unbilled: true,
    reset_seconds: 600,
  }
  for (const [name, error, target] of [
    ['not marked unbilled', { code: 'native_rate_limit', details: { ...good, unbilled: 'true' } }, model],
    ['no reset', { code: 'native_rate_limit', details: { ...good, reset_seconds: undefined } }, model],
    ['zero reset', { code: 'native_rate_limit', details: { ...good, reset_seconds: 0 } }, model],
    ['fractional reset', { code: 'native_rate_limit', details: { ...good, reset_seconds: 1.5 } }, model],
    ['beyond a week', { code: 'native_rate_limit', details: { ...good, reset_seconds: 604801 } }, model],
    ['another model', { code: 'native_rate_limit', details: good }, 'claude-sonnet-5-5'],
    [
      'another upstream type',
      { code: 'native_rate_limit', details: { ...good, upstream_type: 'gateway_error' } },
      model,
    ],
  ]) {
    const out = safeNativeRelayError(429, error, target)
    assert.equal(out.code, 'native_rate_limit', name)
    assert.equal(out.type, 'api_error', name)
    assert.equal(out.reset_seconds, undefined, name)
    assert.equal(isUnbilledModelQuotaRefusal(error, target), false, name)
  }
  // A consumed request is never turned into a cooldown, whatever its details claim.
  const consumed = safeNativeRelayError(400, { code: 'native_request_consumed_no_replay', details: good }, model)
  assert.equal(consumed.code, 'native_request_consumed_no_replay')
  assert.equal(consumed.details.no_replay, true)
  assert.equal(consumed.details.unbilled, undefined)
})

test('a conversation the provider refused outright passes with fixed details only', () => {
  const msg =
    'upstream_refused_session_closed：官方明确拒绝了这个会话的请求，没有生成内容。该会话已停用，不会改由其他账号执行。请开启新会话（Claude Code 用 /new 或 /clear）。'
  const out = safeNativeRelayError(
    400,
    {
      code: 'upstream_refused_session_closed',
      message: msg,
      details: {
        session_closed: true,
        upstream_status: 403,
        upstream_type: 'verification_required',
        portal: 'https://example.invalid/verify?org=must-not-leak',
      },
    },
    'claude-opus-5-5',
  )
  assert.deepEqual(out, {
    type: 'api_error',
    code: 'upstream_refused_session_closed',
    message: msg,
    details: { session_closed: true, upstream_status: 403, upstream_type: 'verification_required' },
  })
})

test('a closed conversation keeps its marker when the worker sent no usable reason or message', () => {
  for (const details of [undefined, {}, { upstream_type: 'Not A Code' }, { upstream_type: 7, session_closed: false }]) {
    const out = safeNativeRelayError(
      400,
      { code: 'upstream_refused_session_closed', message: 'provider text that must not pass', details },
      'claude-opus-5-5',
    )
    assert.deepEqual(out, {
      type: 'api_error',
      code: 'upstream_refused_session_closed',
      message: 'upstream_refused_session_closed',
      details: { session_closed: true, upstream_status: 403, upstream_type: 'forbidden' },
    })
  }
})

test('the closed-conversation code is a 400 only', () => {
  for (const status of [403, 429, 500, 502, 503]) {
    assert.equal(safeNativeRelayError(status, { code: 'upstream_refused_session_closed' }, 'claude-opus-5-5'), null)
  }
})

test('a used-up Fable window names only the Fable model, for both ways the seat learns of it', () => {
  const reset = { reset_at: 1797512400, reset_seconds: 108000 }
  const refusals = {
    // The provider refused a dispatched turn at the Fable window, unbilled.
    dispatched: {
      rate_limit_type: 'seven_day_overage_included',
      api_error: 'model_requires_usage_credits',
      quota_scope: 'model',
      quota_family: 'fable',
    },
    // The seat already knew the window was closed and dispatched nothing.
    admission: { rate_limit_type: 'seven_day_fable', local_admission: true },
  }
  for (const [name, kind] of Object.entries(refusals)) {
    const error = {
      code: 'native_rate_limit',
      details: { upstream_type: 'rate_limit_error', model: 'claude-fable-5-2', unbilled: true, ...reset, ...kind },
    }
    const out = safeNativeRelayError(429, error, 'claude-fable-5-2')
    assert.deepEqual(
      [out.type, out.code, out.model, out.reset_seconds],
      ['rate_limit_error', 'model_cooldown', 'claude-fable-5-2', 108000],
      name,
    )
    assert.equal(out.details.unbilled, true, name)
    assert.equal(isUnbilledModelQuotaRefusal(error, 'claude-fable-5-2'), true, name)
    assert.equal(isUnbilledModelQuotaRefusal(error, 'claude-opus-5-5'), false, name)
  }
})

test('a history from another service keeps its type, and is not sent again', () => {
  const said = 'foreign_turn: incompatible assistant history. Start a new conversation (/clear in Claude Code).'
  const details = { retryable: false }
  const named = `${said} (request_id: req_01-ab)`
  assert.deepEqual(safeNativeRelayError(400, { type: 'foreign_turn', code: 'foreign_turn', message: named }, 'm'), {
    type: 'foreign_turn',
    code: 'foreign_turn',
    message: named,
    details,
  })
  // Anything but the relay's own sentence is replaced by it.
  for (const message of [
    undefined,
    7,
    'provider text',
    `foreign_turn: a\nb (request_id: r)`,
    `foreign_turn: ${'x'.repeat(400)}`,
  ]) {
    assert.deepEqual(safeNativeRelayError(400, { code: 'foreign_turn', message }, 'm'), {
      type: 'foreign_turn',
      code: 'foreign_turn',
      message: said,
      details,
    })
  }
  for (const status of [403, 429, 502]) assert.equal(safeNativeRelayError(status, { code: 'foreign_turn' }, 'm'), null)
})

// What a seat answers with --gateway-failover when the provider's gateway turned a turn
// away with 502 or 503 and the seat proved that nothing was produced or counted.
const gatewayRefusal = {
  type: 'api_error',
  code: 'native_upstream_gateway_error',
  message:
    'native_upstream_gateway_error：上游网关拒绝了这次调用，没有产生输出，也没有计入用量。可以原样重试；连续失败时请稍后再试。',
  details: { upstream_type: 'gateway_error', upstream_status: 502, retry: 'same_request', unbilled: true },
}

test('a proved gateway refusal keeps the mark that lets a pool move it once', () => {
  assert.deepEqual(safeNativeRelayError(503, gatewayRefusal, 'claude-opus-5-5'), gatewayRefusal)
  const secret = {
    ...gatewayRefusal,
    message: 'Bearer sk-secret',
    details: { ...gatewayRefusal.details, upstream_status: 429, url: 'sk-secret' },
  }
  assert.deepEqual(safeNativeRelayError(503, secret, 'claude-opus-5-5'), {
    type: 'api_error',
    code: 'native_upstream_gateway_error',
    message: 'native_upstream_gateway_error',
    details: { upstream_type: 'gateway_error', retry: 'same_request', unbilled: true },
  })
})

test('a gateway refusal without the full mark keeps its old shape', () => {
  const { unbilled: _u, ...unproved } = gatewayRefusal.details
  const { retry: _r, ...unadvised } = gatewayRefusal.details
  for (const details of [
    unproved,
    unadvised,
    undefined,
    null,
    { ...gatewayRefusal.details, unbilled: 'true' },
    { ...gatewayRefusal.details, unbilled: 1 },
    { ...gatewayRefusal.details, retry: true },
  ]) {
    assert.equal(safeNativeRelayError(503, { ...gatewayRefusal, details }, 'claude-opus-5-5'), null)
  }
  for (const status of [400, 429, 500, 502, 504]) {
    assert.equal(safeNativeRelayError(status, gatewayRefusal, 'claude-opus-5-5'), null)
  }
  for (const code of ['native_not_ready', 'native_account_unauthorized_not_ready', undefined]) {
    assert.equal(safeNativeRelayError(503, { ...gatewayRefusal, code }, 'claude-opus-5-5'), null)
  }
})
