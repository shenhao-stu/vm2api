import type {
  NativeRelay,
  PlanUsage,
  PlanUsageSource,
  PlanUsageWindow,
  RelayPerformance,
} from '../native-relay-state'

/** 测试用的固定时刻，避免断言跟着墙上时钟变。 */
export const NOW = Date.parse('2026-12-13T08:00:00Z')
export const MINUTE = 60_000
export const HOUR = 60 * MINUTE
export const DAY = 24 * HOUR

type Patch = Omit<Partial<NativeRelay>, 'runtime' | 'sub' | 'guard'> & {
  runtime?: Partial<NativeRelay['runtime']>
  sub?: Partial<NativeRelay['sub']>
  guard?: Partial<NativeRelay['guard']>
}

/** 一个较早后端会返回的健康席位：没有任何新字段。 */
export function relayFixture(patch: Patch = {}): NativeRelay {
  return {
    id: 'native-fixture',
    name: 'ReClaude fixture',
    node: 'isolated',
    binding: 1,
    sub_account: 42,
    concurrency: 10,
    models: ['claude-fable-5-2', 'claude-opus-5-5'],
    observed_at: NOW / 1000,
    authorization_latched: false,
    ...patch,
    guard: {
      ready: true,
      latched: false,
      expected_ip: '203.0.113.1',
      ...patch.guard,
    },
    runtime: {
      container_running: true,
      http_active: true,
      http_ready: true,
      active_requests: 0,
      revoked: false,
      auth_latched: false,
      failed_checks: [],
      ...patch.runtime,
    },
    sub: { schedulable: true, ...patch.sub },
  }
}

export function planWindow(
  key: string,
  used: number,
  resetsAtMs: number | null,
  patch: Partial<PlanUsageWindow> = {}
): PlanUsageWindow {
  return {
    key,
    scope: null,
    used_percent: used,
    resets_at_ms: resetsAtMs,
    observed_at_ms: NOW - 3 * MINUTE,
    source: 'cli_usage',
    ...patch,
  }
}

export function planFixture(
  windows: PlanUsageWindow[],
  patch: Partial<Omit<PlanUsage, 'sync'>> & {
    sync?: Partial<PlanUsage['sync']>
  } = {}
): PlanUsage {
  const newest = windows.reduce<PlanUsageWindow | null>(
    (best, row) =>
      best == null || row.observed_at_ms > best.observed_at_ms ? row : best,
    null
  )
  return {
    observed_at_ms: newest?.observed_at_ms ?? null,
    stale: false,
    source: (newest?.source ?? null) as PlanUsageSource | null,
    windows,
    extra_usage: { is_enabled: false },
    ...patch,
    sync: {
      interval_seconds: 600,
      last_attempt_at_ms: NOW - 3 * MINUTE,
      last_success_at_ms: NOW - 3 * MINUTE,
      last_error: null,
      last_duration_ms: 11_840,
      in_progress: false,
      ...patch.sync,
    },
  }
}

export function perfFixture(
  patch: Partial<RelayPerformance> = {}
): RelayPerformance {
  return {
    window_seconds: 3600,
    requests: 128,
    succeeded: 126,
    failed: 1,
    errors: [{ code: 'upstream_overloaded', count: 1 }],
    cache_read_ratio: 0.874,
    first_event_ms_p50: 1240,
    first_event_ms_p90: 2810,
    first_text_ms_p50: 3420,
    cold_starts: 5,
    warm_reuse_ratio: 0.96,
    input_tokens: 1_243_800,
    output_tokens: 86_400,
    ...patch,
  }
}
