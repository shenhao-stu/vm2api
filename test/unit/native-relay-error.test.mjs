import test from 'node:test'
import assert from 'node:assert/strict'
import { safeNativeRelayError } from '../../src/lib/protocol/native-relay-error.mjs'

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
