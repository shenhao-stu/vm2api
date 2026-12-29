import type { StatusTone } from '@/types/status'
import { fullPlanWindow } from './relay/plan-usage-model'

export type PlanUsageSource = 'cli_usage' | 'turn'

export type PlanUsageWindow = {
  /** `five_hour` | `seven_day` | `seven_day_fable` 以及以后新增的窗口。 */
  key: string
  /** 模型专属窗口的名称，例如 `Fable`；全模型窗口为 null。 */
  scope: string | null
  /** 0–100 以上，超额时会超过 100。 */
  used_percent: number
  /** null 表示当前没有进行中的窗口。 */
  resets_at_ms: number | null
  observed_at_ms: number
  source: PlanUsageSource
}

export type PlanUsageSync = {
  interval_seconds: number
  last_attempt_at_ms: number | null
  last_success_at_ms: number | null
  /** 短错误码，例如 `usage_probe_timeout`。 */
  last_error: string | null
  last_duration_ms: number | null
  in_progress: boolean
}

/** 原生 CLI 的 `/usage` 与每轮限流事件同步来的套餐窗口。 */
export type PlanUsage = {
  /** 还没有任何读数时为 null。 */
  observed_at_ms: number | null
  stale: boolean
  source: PlanUsageSource | null
  windows: PlanUsageWindow[]
  extra_usage?: { is_enabled: boolean } | null
  sync: PlanUsageSync
}

/** Relay worker 自己统计的滚动性能。 */
export type RelayPerformance = {
  window_seconds: number
  requests: number
  succeeded: number
  failed: number
  errors: { code: string; count: number }[]
  cache_read_ratio: number | null
  first_event_ms_p50: number | null
  first_event_ms_p90: number | null
  first_text_ms_p50: number | null
  cold_starts: number
  warm_reuse_ratio: number | null
  input_tokens: number
  output_tokens: number
}

export type RelayPool = {
  capacity: number
  resident: number
  busy: number
  pending_tools_sessions: number
  prepared: number
}

export type LaunchBackoff = {
  failures: number
  retry_in_seconds: number
  probing: boolean
}

/**
 * 上游把席位背后的账号换掉了：管理端暂停这个席位的调度，会话自动迁到其他席位。
 * 底层号恢复后 `active` 变回 false、`cleared_ms` 记下时间，调度由管理员核对后手动恢复。
 */
export type UpstreamSwap = {
  active: boolean
  since_ms: number | null
  last_seen_ms: number | null
  count: number
  cleared_ms?: number | null
  /** 恢复时底层号是否已经换成了新号。 */
  replaced?: boolean | null
}

/** 原生 CLI 报告的账号身份。`org` 是不透明的摘要，只在详情里以「组织指纹」出现。 */
export type RelayAccount = {
  org: string
  subscription: string | null
  tier: string | null
}

/** 调度用的席位美元额度；官方读数过期时由本 Relay 计量外推。 */
export type SeatQuota = {
  used_usd: number
  quota_usd: number
  resets_at_ms: number | null
  source: 'official' | 'estimated'
  cycle_reset?: boolean
  /** 剩余比例，0–1，超额时为负。 */
  remaining: number
}

export type NativeRelay = {
  id: string
  name: string
  node: string
  binding: number
  sub_account: number
  concurrency: number
  models: string[]
  usage?: {
    total_usd: number
    last_5h_usd: number
    last_7d_usd?: number
    unpriced_requests: number
    first_at: string | null
  } | null
  official_quota?: {
    used_usd: number
    quota_usd: number
    resets_at_ms: number | null
    observed_at_ms: number
    stale: boolean
  } | null
  seat_quota?: SeatQuota | null
  /** 与 `seat_quota` 并列；较早的后端放在 `runtime` 里，读的时候两处都认。 */
  upstream_swap?: UpstreamSwap | null
  /** 席位额度用尽后由管理端自动暂停调度，额度恢复后自动恢复。 */
  seat_quota_paused?: boolean
  /** 席位连续多次读数都带故障后由管理端停调；`faults` 是停调时的故障名。 */
  seat_fault_pause?: { at: number | null; faults: string[] } | null
  /** 超过十分钟读不到才有；在那之前给的是最近一次读数。 */
  management_unavailable?: boolean
  /** 管理连接正中断、下面都是旧读数时才有：读数距今多少秒。 */
  reading_age_seconds?: number
  observed_at: number
  authorization_latched: boolean
  guard: {
    ready: boolean
    latched: boolean
    expected_ip: string
    observed_ip?: string
  }
  runtime: {
    /** 新后端的套餐窗口；有它时不再读 `official_windows`。 */
    plan_usage?: PlanUsage | null
    performance?: RelayPerformance | null
    pool?: RelayPool | null
    execution_slots?: number
    launch_backoff?: LaunchBackoff | null
    /** 上游拒绝过这个席位的请求：至少停 3 分钟，并等 CLI 读到一次 /usage 才恢复。 */
    provider_refusal?: { holding: boolean; seconds_left: number } | null
    upstream_swap?: UpstreamSwap | null
    account?: RelayAccount | null
    official_windows?: {
      five_hour: { used_percent: number; resets_at_ms: number | null }
      seven_day: { used_percent: number; resets_at_ms: number | null }
      observed_at_ms: number
      source_updated_ms: number
      stale: boolean
    } | null
    container_running: boolean
    /** null：管理端问不到，或正在启动、停止。既不算运行，也不算已停止。 */
    http_active: boolean | null
    http_ready: boolean
    management_paused?: boolean
    active_requests: number | null
    revoked: boolean
    auth_latched: boolean
    failed_checks: string[]
    account_sync?: 'retrying' | 'unanswered'
  }
  sub: {
    schedulable: boolean | null
    model_cooldowns?: { model: string; reset_at: string }[]
    shared_policy_matches?: boolean
    rate_limit_reset_at?: string | null
    temp_unschedulable_until?: string | null
  }
}

export function canResumeSchedule(relay: NativeRelay) {
  const runtime = relay.runtime
  return (
    !relay.management_unavailable &&
    !relay.authorization_latched &&
    !runtime.revoked &&
    !runtime.auth_latched &&
    !runtime.management_paused &&
    !runtime.failed_checks.length &&
    runtime.container_running &&
    runtime.http_active === true &&
    runtime.http_ready &&
    relay.guard.ready &&
    !relay.guard.latched &&
    relay.sub.shared_policy_matches !== false
  )
}

export function activeModelCooldowns(relay: NativeRelay, now: number) {
  return (relay.sub.model_cooldowns ?? []).filter(
    (row) => relay.models.includes(row.model) && Date.parse(row.reset_at) > now
  )
}

export function scheduleLabel(relay: NativeRelay, now = Date.now()) {
  if (relay.sub.schedulable == null) return '状态未知'
  if (!relay.sub.schedulable) return '已暂停'
  const limits = [
    relay.sub.rate_limit_reset_at,
    relay.sub.temp_unschedulable_until,
  ]
  if (limits.some((value) => value && Date.parse(value) > now)) return '冷却中'
  const models = activeModelCooldowns(relay, now)
  if (models.length)
    return new Set(models.map((row) => row.model)).size ===
      new Set(relay.models).size
      ? '模型额度冷却'
      : '部分模型冷却'
  return '已开启'
}

/** 席位现在能不能接共享池的新请求；舰队汇总按它分组。 */
export type RelayAvailability =
  'serving' | 'partial' | 'cooling' | 'swap' | 'paused' | 'fault' | 'unknown'

/** 这两项原生检查不通过，说明上游把席位背后的账号换掉或停用了。 */
const UPSTREAM_SWAP_CHECKS = [
  'native_account_needs_review',
  'native_account_unavailable',
]

export function upstreamSwapRecord(relay: NativeRelay): UpstreamSwap | null {
  const swap = relay.upstream_swap ?? relay.runtime.upstream_swap
  return swap && typeof swap === 'object' ? swap : null
}

/** 较早的管理端不带换号记录，只能从失败的检查项认出来。 */
export function upstreamSwapActive(relay: NativeRelay) {
  return (
    upstreamSwapRecord(relay)?.active === true ||
    relay.runtime.failed_checks.some((check) =>
      UPSTREAM_SWAP_CHECKS.includes(check)
    )
  )
}

type Verdict = {
  text: string
  cls: 'ok' | 'caution' | 'warn' | 'bad' | 'off' | 'none'
  availability: RelayAvailability
}

// Only the running worker can keep serving during a missed sync. Preserve
// failed_checks for start/resume controls and for managers without this signal.
export function syncWarning(runtime: NativeRelay['runtime']) {
  const checks = runtime.failed_checks
  if (
    !runtime.container_running ||
    !runtime.http_active ||
    !checks.includes('native_identity_error') ||
    checks.some(
      (k) => k !== 'native_identity_error' && k !== 'native_unavailable'
    )
  )
    return null
  if (runtime.account_sync === 'retrying' && runtime.http_ready)
    return '账号同步重试中'
  return runtime.account_sync === 'unanswered' ? '账号同步超时' : null
}

function verdict(relay: NativeRelay, now: number): Verdict {
  const runtime = relay.runtime
  if (relay.management_unavailable)
    return { text: '管理连接待检查', cls: 'none', availability: 'unknown' }
  if (relay.authorization_latched || runtime.revoked || runtime.auth_latched)
    return { text: '授权锁存', cls: 'bad', availability: 'fault' }
  if (relay.sub.shared_policy_matches === false)
    return { text: '调度配置待核对', cls: 'warn', availability: 'fault' }
  if (!relay.guard.ready || relay.guard.latched)
    return { text: '出口待检查', cls: 'warn', availability: 'fault' }
  // 换号保护期间相关检查项也会失败：说清楚是换号，不笼统报「原生环境待检查」。
  if (upstreamSwapActive(relay))
    return { text: '上游换号保护', cls: 'warn', availability: 'swap' }
  const warning = syncWarning(runtime)
  if (warning === '账号同步超时')
    return { text: warning, cls: 'warn', availability: 'fault' }
  if ((runtime.failed_checks.length && !warning) || !runtime.container_running)
    return { text: '原生环境待检查', cls: 'warn', availability: 'fault' }
  if (relay.sub.schedulable == null)
    return { text: '调度状态未知', cls: 'none', availability: 'unknown' }
  if (
    runtime.http_active === false ||
    runtime.management_paused ||
    !relay.sub.schedulable
  )
    return { text: '已暂停', cls: 'off', availability: 'paused' }
  if (runtime.http_active !== true)
    return { text: 'Worker 状态未知', cls: 'none', availability: 'unknown' }
  const scheduled = scheduleLabel(relay, now)
  if (scheduled === '冷却中')
    return { text: '额度冷却', cls: 'caution', availability: 'cooling' }
  if (scheduled === '部分模型冷却')
    return { text: scheduled, cls: 'caution', availability: 'partial' }
  if (scheduled === '模型额度冷却')
    return { text: scheduled, cls: 'caution', availability: 'cooling' }
  if (!runtime.http_ready)
    return { text: 'Relay 待检查', cls: 'warn', availability: 'fault' }
  // 官方窗口已满而 Sub 还没记冷却时也要看得出来；过期读数不算。
  const full = fullPlanWindow(relay, now)
  if (full)
    return {
      text: full.text,
      cls: 'caution',
      // 模型专属窗口满了，其余模型照常接请求。
      availability: full.scoped ? 'partial' : 'cooling',
    }
  if (warning) return { text: warning, cls: 'caution', availability: 'serving' }
  return { text: '运行中', cls: 'ok', availability: 'serving' }
}

export function relayState(relay: NativeRelay, now = Date.now()) {
  return verdict(relay, now).text
}

export function relayAvailability(
  relay: NativeRelay,
  now = Date.now()
): RelayAvailability {
  return verdict(relay, now).availability
}

/** 状态文案配上控制台统一的形状与颜色；未知类状态走中性。 */
export function relayTone(relay: NativeRelay, now = Date.now()): StatusTone {
  const { text, cls } = verdict(relay, now)
  return { key: text, text, cls }
}

/** worker 实际的执行槽位数；较早的后端只有配置里的并发上限。 */
export function executionSlots(relay: NativeRelay): number {
  const slots = relay.runtime.execution_slots
  return typeof slots === 'number' && Number.isFinite(slots) && slots > 0
    ? slots
    : relay.concurrency
}

/** Relay worker 在运行：能读 `/usage`，也可能还有在途请求。 */
export function relayRunning(relay: NativeRelay) {
  return (
    !relay.management_unavailable &&
    relay.runtime.container_running === true &&
    relay.runtime.http_active === true
  )
}

/** 后端带 CLI 原生额度同步时才提供「同步额度」；较早的后端不返回这些字段。 */
export function supportsUsageSync(relay: NativeRelay) {
  return 'plan_usage' in relay.runtime || 'performance' in relay.runtime
}

/** 启动前提：授权、出口和原生环境都没有问题；锁存需要人工排查，启动不会解锁。 */
export function canStartRelay(relay: NativeRelay) {
  return !(
    relay.sub.shared_policy_matches === false ||
    relay.authorization_latched ||
    !relay.guard.ready ||
    relay.runtime.revoked ||
    relay.runtime.auth_latched ||
    relay.runtime.failed_checks.length > 0
  )
}

/** worker 已经停了、调度也关着的席位没有可停的东西。 */
export function canStopRelay(relay: NativeRelay) {
  return relay.runtime.http_active !== false || !!relay.sub.schedulable
}

export function canSyncUsage(relay: NativeRelay) {
  return relayRunning(relay) && !relay.runtime.plan_usage?.sync?.in_progress
}

/** 列表的读取间隔：平时 30 秒；有席位正在读 /usage 时 5 秒，读数出来就能看到。 */
export function relayPollMs(items: NativeRelay[] | undefined) {
  return items?.some((relay) => relay.runtime?.plan_usage?.sync?.in_progress)
    ? 5000
    : 30000
}

export function scheduleResetAt(
  relay: NativeRelay,
  now: number
): number | null {
  const times = [
    relay.sub.rate_limit_reset_at,
    relay.sub.temp_unschedulable_until,
  ]
    .map((value) => (value ? Date.parse(value) : NaN))
    .filter((value) => value > now)
  return times.length ? Math.max(...times) : null
}
