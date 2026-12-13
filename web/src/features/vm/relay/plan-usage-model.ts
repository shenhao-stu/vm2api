import type {
  NativeRelay,
  PlanUsage,
  PlanUsageSync,
} from '../native-relay-state'
import { finite } from './format'

/**
 * 官方套餐窗口的显示模型。
 *
 * 读数只有两种来源：新后端的 `plan_usage`（原生 CLI 的 `/usage` 与每轮限流事件），
 * 以及较早的浏览器读取端 `official_windows`。前者存在时不再看后者。
 * 这里不估算、不补零：过期的读数只保留为「上次读数」，过了重置时间的窗口没有当前值。
 */

/** 告警档位：≥80 预警，≥95 临界，≥100 已满。 */
export const PLAN_WARN_AT = 80
export const PLAN_CRITICAL_AT = 95
export const PLAN_FULL_AT = 100

export type PlanLevel = 'ok' | 'caution' | 'warn' | 'bad'

export function planLevel(usedPercent: number): PlanLevel {
  if (usedPercent >= PLAN_FULL_AT) return 'bad'
  if (usedPercent >= PLAN_CRITICAL_AT) return 'warn'
  if (usedPercent >= PLAN_WARN_AT) return 'caution'
  return 'ok'
}

/** `browser` 是较早的浏览器读取端。 */
export type PlanSource = 'cli_usage' | 'turn' | 'browser'

/**
 * - `fresh`：读数可信，画条。
 * - `stale`：读数太旧，只当「上次读数」。
 * - `reset_passed`：读数之后窗口已经重置，当前用量未知。
 * - `missing`：这个窗口没有可用的数值。
 */
export type PlanWindowState = 'fresh' | 'stale' | 'reset_passed' | 'missing'

export type PlanWindowView = {
  key: string
  label: string
  /** 刀片上那一行的短标签：`5H` / `7D` / 模型名。 */
  shortLabel: string
  scope: string | null
  state: PlanWindowState
  /** 当前可信的已用百分比；不是 `fresh` 时为 null。可以超过 100。 */
  usedPercent: number | null
  /** 最后一次读到的值，只用于「上次读数」。 */
  lastPercent: number | null
  level: PlanLevel | null
  /** 还没到的重置时间；已过或没有时为 null。 */
  resetsAtMs: number | null
  /** 0% 且没有重置时间：当前没有进行中的窗口。 */
  idle: boolean
  observedAtMs: number | null
  source: PlanSource | null
}

export type PlanUsageView = {
  /** 读数出自哪份数据；后端两者都不提供时为 null。 */
  origin: 'plan_usage' | 'official_windows' | null
  windows: PlanWindowView[]
  source: PlanSource | null
  /** 最新一次读数的时间。 */
  observedAtMs: number | null
  /** `partial`：有的窗口可信，有的在等新读数。`empty`：一个窗口也没有。 */
  freshness: 'fresh' | 'partial' | 'stale' | 'empty'
  /** 官方 `/usage` 报告的额外用量开关；未知为 null。 */
  extraUsage: boolean | null
  sync: PlanUsageSync | null
}

const MINUTE = 60_000
/** 与后端准入判断同一条线：读数超过它就不再当作当前值。 */
const PLAN_FRESH_FLOOR_MS = 20 * MINUTE
const LEGACY_READ_FRESH_MS = 15 * MINUTE
const LEGACY_SOURCE_FRESH_MS = 120 * MINUTE

const ORDER: Record<string, number> = { five_hour: 0, seven_day: 1 }

const percentOf = (value: unknown) =>
  finite(value) && value >= 0 ? value : null
const instantOf = (value: unknown) =>
  finite(value) && value > 0 ? value : null

/** 没见过的窗口按原名显示，不猜它的含义。 */
export function planWindowLabel(key: string, scope: string | null): string {
  if (key === 'five_hour') return '5H 会话'
  if (key === 'seven_day') return '7D 全模型'
  const span = key.startsWith('seven_day')
    ? '7D'
    : key.startsWith('five_hour')
      ? '5H'
      : null
  if (scope) return span ? `${span} ${scope}` : scope
  return key
}

function windowView(
  key: string,
  scope: string | null,
  row: {
    used_percent?: unknown
    resets_at_ms?: unknown
    observed_at_ms?: unknown
  },
  source: PlanSource | null,
  aged: boolean,
  now: number
): PlanWindowView {
  const percent = percentOf(row.used_percent)
  const reset = instantOf(row.resets_at_ms)
  const state: PlanWindowState =
    percent == null
      ? 'missing'
      : reset != null && reset <= now
        ? 'reset_passed'
        : aged
          ? 'stale'
          : 'fresh'
  const fresh = state === 'fresh'
  return {
    key,
    label: planWindowLabel(key, scope),
    shortLabel:
      key === 'five_hour' ? '5H' : key === 'seven_day' ? '7D' : (scope ?? key),
    scope,
    state,
    usedPercent: fresh ? percent : null,
    lastPercent: percent,
    level: fresh && percent != null ? planLevel(percent) : null,
    resetsAtMs: reset != null && reset > now ? reset : null,
    idle: fresh && percent === 0 && reset == null,
    observedAtMs: instantOf(row.observed_at_ms),
    source,
  }
}

function freshnessOf(windows: PlanWindowView[]): PlanUsageView['freshness'] {
  if (!windows.length) return 'empty'
  const fresh = windows.filter((w) => w.state === 'fresh').length
  if (fresh === windows.length) return 'fresh'
  return fresh ? 'partial' : 'stale'
}

const sourceOf = (value: unknown): PlanSource | null =>
  value === 'cli_usage' || value === 'turn' ? value : null

function syncOf(plan: PlanUsage | null | undefined): PlanUsageSync | null {
  const sync = plan?.sync
  return sync && typeof sync === 'object' ? sync : null
}

function fromPlan(plan: PlanUsage, now: number): PlanUsageView {
  const sync = syncOf(plan)
  const interval =
    finite(sync?.interval_seconds) && sync.interval_seconds > 0
      ? sync.interval_seconds * 1000
      : 0
  const limit = Math.max(2 * interval, PLAN_FRESH_FLOOR_MS)
  const seen = new Set<string>()
  const rows = (Array.isArray(plan.windows) ? plan.windows : []).filter(
    (row) => {
      if (!row || typeof row.key !== 'string' || seen.has(row.key)) return false
      seen.add(row.key)
      return true
    }
  )
  const passed = (row: (typeof rows)[number]) => {
    const reset = instantOf(row.resets_at_ms)
    return reset != null && reset <= now
  }
  // 后端的 stale 只有一位：窗口过了重置时间也会置位。只有没有窗口过点时，
  // 才说明是整份读数太旧。
  const wholeStale = plan.stale === true && !rows.some(passed)
  const windows = rows
    .map((row) => {
      const observed = instantOf(row.observed_at_ms)
      const aged = wholeStale || observed == null || now - observed > limit
      const scope =
        typeof row.scope === 'string' && row.scope ? row.scope : null
      return windowView(row.key, scope, row, sourceOf(row.source), aged, now)
    })
    .sort(
      (a, b) =>
        (ORDER[a.key] ?? 2) - (ORDER[b.key] ?? 2) || a.key.localeCompare(b.key)
    )
  const newest = windows.reduce<PlanWindowView | null>(
    (best, w) =>
      w.observedAtMs != null && w.observedAtMs > (best?.observedAtMs ?? 0)
        ? w
        : best,
    null
  )
  return {
    origin: 'plan_usage',
    windows,
    source: sourceOf(plan.source) ?? newest?.source ?? null,
    observedAtMs:
      instantOf(plan.observed_at_ms) ?? newest?.observedAtMs ?? null,
    freshness: freshnessOf(windows),
    extraUsage:
      typeof plan.extra_usage?.is_enabled === 'boolean'
        ? plan.extra_usage.is_enabled
        : null,
    sync,
  }
}

function fromLegacy(
  legacy: NonNullable<NativeRelay['runtime']['official_windows']>,
  sync: PlanUsageSync | null,
  now: number
): PlanUsageView {
  const aged =
    legacy.stale ||
    now - legacy.observed_at_ms > LEGACY_READ_FRESH_MS ||
    now - legacy.source_updated_ms > LEGACY_SOURCE_FRESH_MS
  const windows = (['five_hour', 'seven_day'] as const).map((key) =>
    windowView(
      key,
      null,
      { ...legacy[key], observed_at_ms: legacy.source_updated_ms },
      'browser',
      aged,
      now
    )
  )
  return {
    origin: 'official_windows',
    windows,
    source: 'browser',
    observedAtMs: instantOf(legacy.source_updated_ms),
    freshness: freshnessOf(windows),
    extraUsage: null,
    sync,
  }
}

export function planUsageView(relay: NativeRelay, now: number): PlanUsageView {
  const plan = relay.runtime.plan_usage
  if (plan && Array.isArray(plan.windows) && plan.windows.length)
    return fromPlan(plan, now)
  const sync = syncOf(plan)
  const legacy = relay.runtime.official_windows
  if (legacy) return fromLegacy(legacy, sync, now)
  return {
    // 新后端在读到第一份报告之前也会带这个字段（可能是 null）：这时是「还没读到」。
    origin: plan !== undefined ? 'plan_usage' : null,
    windows: [],
    source: null,
    observedAtMs: null,
    freshness: 'empty',
    extraUsage:
      typeof plan?.extra_usage?.is_enabled === 'boolean'
        ? plan.extra_usage.is_enabled
        : null,
    sync,
  }
}

/** 某个窗口当前可信的剩余百分比；没有可信读数时为 null。 */
export function planRemaining(view: PlanUsageView, key: string): number | null {
  const used = view.windows.find((w) => w.key === key)?.usedPercent
  return used == null ? null : Math.max(0, 100 - used)
}

/**
 * 已经用满、还没到重置时间的窗口。只认可信读数；开了额外用量的账号过 100%
 * 仍在按量服务，不算已满。全模型窗口先于模型专属窗口，周窗口先于 5H。
 */
export function fullPlanWindow(
  relay: NativeRelay,
  now: number
): { key: string; text: string; scoped: boolean } | null {
  const view = planUsageView(relay, now)
  if (view.extraUsage === true) return null
  const full = view.windows.filter(
    (w) =>
      w.usedPercent != null &&
      w.usedPercent >= PLAN_FULL_AT &&
      w.resetsAtMs != null
  )
  const pick = (key: string) => full.find((w) => w.key === key)
  if (pick('seven_day'))
    return { key: 'seven_day', text: '周额度已满', scoped: false }
  if (pick('five_hour'))
    return { key: 'five_hour', text: '5H 额度已满', scoped: false }
  const scoped = full[0]
  if (!scoped) return null
  return {
    key: scoped.key,
    text: scoped.key.startsWith('seven_day')
      ? `${scoped.scope ?? scoped.label} 周额度已满`
      : `${scoped.label} 已满`,
    scoped: true,
  }
}

/** 同步错误码的中文说明；没见过的错误码原样显示。 */
const SYNC_ERRORS: Record<string, string> = {
  usage_probe_timeout: '读取超时',
  usage_probe_cli_exited: 'CLI 提前退出',
  usage_probe_no_report: 'CLI 没有返回用量报告',
  usage_probe_daemon_unknown: '找不到原生守护进程',
  usage_probe_proxy_not_ready: '隔离代理未就绪',
  usage_probe_proxy_unreadable: '隔离代理记录不可读',
  usage_probe_dispatch_seen: '读取被中止：出现了不该有的模型请求',
}

export function syncErrorText(code: string | null | undefined): string | null {
  if (!code) return null
  return SYNC_ERRORS[code] ?? code
}

export const PLAN_SOURCE_LABEL: Record<PlanSource, string> = {
  cli_usage: 'CLI /usage',
  turn: '按轮次事件',
  browser: '浏览器读取',
}
