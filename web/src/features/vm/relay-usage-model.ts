import type { NativeRelay } from './native-relay-state'

const validAmount = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0

/**
 * 美元口径的用量：本 Relay 自己记的滚动计量、官方套餐美元额度、调度用的席位额度。
 * 套餐美元总额没有窗口语义，不能推算成 5H / 7D 或其他账号的额度；
 * 百分比窗口在 `relay/plan-usage-model`，两者互不换算。
 */
export function relayUsageModel(relay: NativeRelay, now: number) {
  const q = relay.official_quota
  const quota =
    q && validAmount(q.used_usd) && validAmount(q.quota_usd) && q.quota_usd > 0
      ? q
      : null
  const quotaStale = Boolean(
    quota &&
    (quota.stale ||
      now - quota.observed_at_ms > 900_000 ||
      (quota.resets_at_ms != null && quota.resets_at_ms <= now))
  )
  const s = relay.seat_quota
  const seat =
    s &&
    validAmount(s.used_usd) &&
    validAmount(s.quota_usd) &&
    s.quota_usd > 0 &&
    typeof s.remaining === 'number' &&
    Number.isFinite(s.remaining)
      ? s
      : null
  return {
    quota,
    quotaStale,
    /** 管理端做自动暂停 / 恢复时用的席位额度；`estimated` 是按本 Relay 计量外推的。 */
    seat,
    rows: (
      [
        ['近5H', relay.usage?.last_5h_usd],
        ['近7D', relay.usage?.last_7d_usd],
        ['总计', relay.usage?.total_usd],
      ] as const
    ).map(([label, value]) => ({
      label,
      value: validAmount(value) ? value : undefined,
    })),
  }
}
