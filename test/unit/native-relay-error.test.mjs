import test from 'node:test'
import assert from 'node:assert/strict'
import { isUnbilledModelQuotaRefusal, safeNativeRelayError } from '../../src/lib/protocol/native-relay-error.mjs'

test('preserves 7-day account quota scope and sanitized Chinese guidance on consumed 400', () => {
  const msg = 'native_request_consumed_no_replay：当前席位该模型触发上游额度限制，已阻断自动重放；系统已自动标记冷却，请直接发送下一条消息（如“继续”），将自动切换可用席位续接当前会话，无需 /clear。'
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
    ['another upstream type', { code: 'native_rate_limit', details: { ...good, upstream_type: 'gateway_error' } }, model],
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
