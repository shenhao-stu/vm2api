import { executionSlots, type NativeRelay } from '../native-relay-state'
import { finite } from './format'

/**
 * Relay worker 上报的滚动性能与容量。每一项单独判空：没有上报的指标是 null，
 * 不会变成 0——「没有请求」和「0 次失败」是两件事。
 */
export type PerfView = {
  /** 统计窗口的秒数；后端在请求太少时会从 1 小时放宽到 24 小时。 */
  windowSeconds: number | null
  requests: number
  succeeded: number
  failed: number
  /** 成功 /（成功 + 失败），0–1；没有结束的请求时为 null。 */
  successRatio: number | null
  /** 首个流式事件的耗时，即 Relay 的首包。 */
  firstEventP50: number | null
  firstEventP90: number | null
  /** 首段可见文本的耗时，含模型思考。 */
  firstTextP50: number | null
  cacheReadRatio: number | null
  coldStarts: number | null
  /** 冷启动 / 请求数，0–1。 */
  coldStartRatio: number | null
  warmReuseRatio: number | null
  inputTokens: number | null
  outputTokens: number | null
  errors: { code: string; count: number }[]
}

const count = (value: unknown) => (finite(value) && value >= 0 ? value : null)
const ratio = (value: unknown) =>
  finite(value) && value >= 0 && value <= 1 ? value : null

/** 后端没有上报，或上报为 null 时返回 null；调用方据此不画性能指标。 */
export function perfView(relay: NativeRelay): PerfView | null {
  const perf = relay.runtime.performance
  if (!perf || typeof perf !== 'object') return null
  const requests = count(perf.requests) ?? 0
  const succeeded = count(perf.succeeded) ?? 0
  const failed = count(perf.failed) ?? 0
  const finished = succeeded + failed
  const coldStarts = count(perf.cold_starts)
  const warmReuseRatio = ratio(perf.warm_reuse_ratio)
  return {
    windowSeconds: count(perf.window_seconds),
    requests,
    succeeded,
    failed,
    successRatio: finished > 0 ? succeeded / finished : null,
    firstEventP50: count(perf.first_event_ms_p50),
    firstEventP90: count(perf.first_event_ms_p90),
    firstTextP50: count(perf.first_text_ms_p50),
    cacheReadRatio: ratio(perf.cache_read_ratio),
    coldStarts,
    // 后端按「知道是否复用」的请求算复用率，冷启动占比取它的补数才对得上分母。
    coldStartRatio:
      warmReuseRatio != null
        ? 1 - warmReuseRatio
        : coldStarts != null && requests > 0
          ? Math.min(1, coldStarts / requests)
          : null,
    warmReuseRatio,
    inputTokens: count(perf.input_tokens),
    outputTokens: count(perf.output_tokens),
    errors: (Array.isArray(perf.errors) ? perf.errors : []).filter(
      (row) => row && typeof row.code === 'string' && finite(row.count)
    ),
  }
}

/** 「首包」量的是什么；卡片和池概览的提示用同一句。 */
export const FIRST_EVENT_HINT = '从请求到达 Relay 到首个流事件；含 CLI 冷启动'

/** 成功率的告警档位，和舰队脉搏的「7D 成败」同一条线。 */
export function successLevel(
  successRatio: number | null
): 'ok' | 'caution' | 'bad' | null {
  if (successRatio == null) return null
  if (successRatio >= 0.95) return 'ok'
  return successRatio >= 0.8 ? 'caution' : 'bad'
}

export type CapacityView = {
  /** 在途请求数；管理端读不到时为 null。 */
  active: number | null
  slots: number
  /** 空闲槽位；在途未知时为 null。 */
  free: number | null
  saturated: boolean
  /** CLI 常驻会话池；较早的后端不上报。 */
  pool: {
    resident: number
    capacity: number
    busy: number | null
    prepared: number | null
    pendingTools: number | null
  } | null
}

export function capacityView(relay: NativeRelay): CapacityView {
  const active = count(relay.runtime.active_requests)
  const slots = executionSlots(relay)
  const pool = relay.runtime.pool
  const resident = count(pool?.resident)
  const capacity = count(pool?.capacity)
  return {
    active,
    slots,
    free: active == null ? null : Math.max(0, slots - active),
    saturated: active != null && slots > 0 && active >= slots,
    pool:
      resident != null && capacity != null
        ? {
            resident,
            capacity,
            busy: count(pool?.busy),
            prepared: count(pool?.prepared),
            pendingTools: count(pool?.pending_tools_sessions),
          }
        : null,
  }
}

/** CLI 启动退避；没有连续失败时返回 null。 */
export function launchBackoffText(relay: NativeRelay): string | null {
  const backoff = relay.runtime.launch_backoff
  const failures = count(backoff?.failures)
  if (!backoff || !failures) return null
  if (backoff.probing) return `CLI 连续启动失败 ${failures} 次，正在试探恢复`
  const wait = count(backoff.retry_in_seconds)
  return wait
    ? `CLI 连续启动失败 ${failures} 次，${wait} 秒后重试`
    : `CLI 连续启动失败 ${failures} 次，下一个请求会重新尝试`
}
