/** Retain the native scheduling contract without exposing upstream debug data. */
export function safeNativeRelayError(status, error, model) {
  const code = error?.code
  // A history no Claude service wrote. Another account would refuse it too, and the
  // client tells the user what to do by this type; nothing was dispatched or counted.
  if (status === 400 && code === 'foreign_turn') {
    const stated =
      typeof error.message === 'string' &&
      /^foreign_turn: [\x20-\x7e]{1,220}$/.test(error.message) &&
      / \(request_id: [\w-]{1,80}\)$/.test(error.message)
    return {
      type: code,
      code,
      message: stated
        ? error.message
        : 'foreign_turn: incompatible assistant history. Start a new conversation (/clear in Claude Code).',
      details: { retryable: false },
    }
  }
  const consumed = status === 400 && code === 'native_request_consumed_no_replay'
  // The provider refused the conversation outright. The caller in front of the
  // pool reads `session_closed` and stops the conversation on every account.
  const closed = status === 400 && code === 'upstream_refused_session_closed'
  const refused = isUnbilledGatewayRefusal(status, error)
  if (!consumed && !closed && !refused && !(status === 429 && code === 'native_rate_limit')) return null

  const details = consumed ? { no_replay: true } : {}
  const quota = error?.details
  let message = code
  if (
    (consumed || closed || refused) &&
    typeof error?.message === 'string' &&
    error.message.startsWith(`${code}：`) &&
    error.message.length <= 240 &&
    !/[\u0000-\u001f\u007f]/.test(error.message)
  ) {
    message = error.message
  }
  if (refused) {
    // The pool reads the last two fields: it may run this request on one other account.
    const upstream = quota.upstream_status
    return {
      type: 'api_error',
      code,
      message,
      details: {
        upstream_type: 'gateway_error',
        ...(upstream === 502 || upstream === 503 ? { upstream_status: upstream } : {}),
        retry: 'same_request',
        unbilled: true,
      },
    }
  }
  if (closed) {
    const reason = quota?.upstream_type
    return {
      type: 'api_error',
      code,
      message,
      details: {
        session_closed: true,
        upstream_status: 403,
        upstream_type: typeof reason === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(reason) ? reason : 'forbidden',
      },
    }
  }
  if (
    quota?.upstream_type === 'rate_limit_error' &&
    quota.model === model &&
    typeof model === 'string' &&
    /^[a-z0-9._-]{1,128}$/i.test(model)
  ) {
    details.upstream_type = 'rate_limit_error'
    details.model = model
    if (typeof quota.rate_limit_type === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(quota.rate_limit_type)) {
      details.rate_limit_type = quota.rate_limit_type
    }
    if (Number.isSafeInteger(quota.reset_at) && quota.reset_at > 0 && quota.reset_at <= 253402300799) {
      details.reset_at = quota.reset_at
    }
    if (quota.api_error === 'usage_limit_reached' || quota.api_error === 'model_requires_usage_credits') {
      details.api_error = quota.api_error
    }
    if (quota.quota_scope === 'account' || quota.quota_scope === 'model') {
      details.quota_scope = quota.quota_scope
    }
    if (quota.quota_family === 'fable') {
      details.quota_family = 'fable'
    }
    if (
      typeof quota.weekly_utilization === 'number' &&
      Number.isFinite(quota.weekly_utilization) &&
      quota.weekly_utilization >= 1 &&
      quota.weekly_utilization <= 1000000
    ) {
      details.weekly_utilization = quota.weekly_utilization
    }
  } else if (
    consumed &&
    quota?.upstream_type === 'gateway_error' &&
    (quota.upstream_status === 502 || quota.upstream_status === 503 || quota.upstream_status === 504)
  ) {
    details.upstream_type = 'gateway_error'
    details.upstream_status = quota.upstream_status
    if (message === code) {
      message = `ReClaude gateway returned HTTP ${quota.upstream_status}. This request was dispatched once. To continue with new input and the same local history, use claude --resume <session-id> --fork-session.`
    }
  }
  if (!consumed && details.upstream_type === 'rate_limit_error' && isUnbilledModelQuotaRefusal(error, model)) {
    // The provider's usage window refused the turn: nothing ran, nothing was counted.
    // model_cooldown lets a pool cool this model on this account and use another one.
    return {
      type: 'rate_limit_error',
      code: 'model_cooldown',
      model,
      reset_seconds: quota.reset_seconds,
      message: 'This seat reached its usage limit for the requested model. Nothing was produced or counted.',
      details: { ...details, unbilled: true },
    }
  }
  return { type: 'api_error', code, message, ...(Object.keys(details).length ? { details } : {}) }
}

/**
 * A native relay proved that the provider refused this one turn at a usage window
 * for the requested model. It is not an account-wide failure of the relay key.
 */
export function isUnbilledModelQuotaRefusal(error, model) {
  const quota = error?.details
  return (
    error?.code === 'native_rate_limit' &&
    quota?.upstream_type === 'rate_limit_error' &&
    quota.unbilled === true &&
    typeof model === 'string' &&
    quota.model === model &&
    Number.isSafeInteger(quota.reset_seconds) &&
    quota.reset_seconds > 0 &&
    quota.reset_seconds <= 7 * 24 * 60 * 60
  )
}

/**
 * The provider's gateway turned the turn away, and the relay proved that nothing
 * was produced or counted. A relay says so only when its operator allows a pool to
 * run such a request on another account; without all three marks it stays an
 * ordinary error.
 */
function isUnbilledGatewayRefusal(status, error) {
  return (
    status === 503 &&
    error?.code === 'native_upstream_gateway_error' &&
    error.details?.unbilled === true &&
    error.details.retry === 'same_request'
  )
}
