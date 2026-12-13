import { describe, expect, it } from 'vitest'
import type { NativeRelay } from '../native-relay-state'
import {
  fleetSummary,
  rackGroupOf,
  seatShortNames,
  seatZones,
} from './fleet-model'
import {
  DAY,
  HOUR,
  MINUTE,
  NOW,
  perfFixture,
  planFixture,
  planWindow,
  relayFixture,
} from './test-fixtures'

const atlas = (patch: Partial<NativeRelay['runtime']> = {}) =>
  relayFixture({
    id: 'atlas',
    name: 'Atlas',
    runtime: {
      active_requests: 3,
      execution_slots: 10,
      pool: {
        capacity: 12,
        resident: 6,
        busy: 3,
        pending_tools_sessions: 1,
        prepared: 2,
      },
      plan_usage: planFixture([
        planWindow('five_hour', 42, NOW + 2 * HOUR + 14 * MINUTE),
        planWindow('seven_day', 61, NOW + 3 * DAY),
        planWindow('seven_day_fable', 18, NOW + 3 * DAY, { scope: 'Fable' }),
      ]),
      performance: perfFixture(),
      ...patch,
    },
  })

/** 5H 用到 103%，Sub2API 已经给账号记了冷却。 */
const borealis = relayFixture({
  id: 'borealis',
  name: 'Borealis',
  sub: {
    schedulable: true,
    rate_limit_reset_at: new Date(NOW + 47 * MINUTE).toISOString(),
  },
  runtime: {
    active_requests: 0,
    execution_slots: 10,
    pool: {
      capacity: 12,
      resident: 4,
      busy: 0,
      pending_tools_sessions: 0,
      prepared: 1,
    },
    plan_usage: planFixture([
      planWindow('five_hour', 103, NOW + 47 * MINUTE, { source: 'turn' }),
      planWindow('seven_day', 78, NOW + DAY, { source: 'turn' }),
    ]),
    performance: perfFixture({
      requests: 212,
      succeeded: 198,
      failed: 14,
      cache_read_ratio: 0.912,
      first_event_ms_p50: 980,
      first_event_ms_p90: 2150,
      input_tokens: 3_981_200,
    }),
  },
})

/** 较早的后端：只有浏览器读取的窗口，没有性能和会话池。 */
const team = relayFixture({
  id: 'team',
  name: 'Team',
  concurrency: 8,
  runtime: {
    active_requests: 2,
    official_windows: {
      five_hour: { used_percent: 23, resets_at_ms: NOW + 3 * HOUR },
      seven_day: {
        used_percent: 88,
        resets_at_ms: NOW + 2 * DAY + 6 * HOUR,
      },
      observed_at_ms: NOW - 4 * MINUTE,
      source_updated_ms: NOW - 5 * MINUTE,
      stale: false,
    },
  },
})

/** 管理端连不上时返回的占位。 */
const cirrus = {
  id: 'cirrus',
  name: 'Cirrus',
  node: 'isolated',
  binding: 5,
  sub_account: 54,
  concurrency: 10,
  models: ['claude-opus-5-5'],
  observed_at: 0,
  authorization_latched: false,
  guard: { ready: false, expected_ip: '203.0.113.26' },
  runtime: { failed_checks: ['management_unavailable'], http_ready: false },
  sub: { schedulable: null },
  management_unavailable: true,
} as unknown as NativeRelay

/** 换号保护中：上游在换底层号，管理端已停调。 */
const swapped = {
  ...atlas({ failed_checks: ['native_account_needs_review'] }),
  id: 'swapped',
  name: 'Swapped',
  upstream_swap: {
    active: true,
    since_ms: NOW - 12 * MINUTE,
    last_seen_ms: NOW - MINUTE,
    count: 2,
  },
  sub: { schedulable: false },
}

const paused = relayFixture({
  id: 'paused',
  name: 'Paused',
  sub: { schedulable: false },
})

describe('relay fleet summary', () => {
  it('adds up seats, slots and groups for a mixed pool', () => {
    const summary = fleetSummary([atlas(), borealis, team, cirrus], NOW)
    expect(summary.total).toBe(4)
    expect(summary.counts).toEqual({
      serving: 2,
      partial: 0,
      cooling: 1,
      swap: 0,
      paused: 0,
      fault: 0,
      unknown: 1,
    })
    expect(summary.groups).toEqual({
      available: 2,
      cooling: 1,
      swap: 0,
      paused: 0,
      check: 1,
    })
    expect(summary.schedulable).toBe(2)
    // 连不上的席位不贡献槽位，也不被当成 0 个在途。
    expect(summary.inFlight).toBe(5)
    expect(summary.slots).toBe(28)
    // 空闲只算能接新请求的席位：冷却中的 10 个槽位不算。
    expect(summary.freeSlots).toBe(13)
    // 还有两席在接单：不报警，只说几席可调度。
    expect(summary.verdict).toEqual({ cls: 'ok', text: '2/4 席可调度' })
  })

  it('names the lowest remaining 5H and 7D among schedulable seats only', () => {
    const { headroom } = fleetSummary([atlas(), borealis, team, cirrus], NOW)
    // Borealis 剩 0%，但它在冷却、不接新请求，不是池的瓶颈。
    expect(headroom.five_hour).toMatchObject({
      id: 'atlas',
      name: 'Atlas',
      remaining: 58,
      resetsAtMs: NOW + 2 * HOUR + 14 * MINUTE,
      level: 'ok',
      overage: false,
    })
    expect(headroom.seven_day).toMatchObject({
      id: 'team',
      name: 'Team',
      remaining: 12,
      level: 'caution',
    })
  })

  it('weights the pooled cache hit by tokens and the first byte by requests', () => {
    const perf = fleetSummary([atlas(), borealis, team, cirrus], NOW).perf!
    expect(perf.reporting).toBe(2)
    expect(perf.windowSeconds).toBe(3600)
    expect(perf.requests).toBe(340)
    expect(perf.failed).toBe(15)
    expect(perf.successRatio).toBeCloseTo(324 / 339)
    expect(perf.cacheReadRatio).toBeCloseTo(
      (0.874 * 1_243_800 + 0.912 * 3_981_200) / (1_243_800 + 3_981_200)
    )
    expect(perf.firstEventP50).toBeCloseTo((1240 * 126 + 980 * 198) / 324)
    expect(perf.slowest).toEqual({ name: 'Atlas', firstEventP90: 2810 })
  })

  it('does not name a common window when seats report different ones', () => {
    const perf = fleetSummary(
      [
        atlas(),
        atlas({ performance: perfFixture({ window_seconds: 86_400 }) }),
      ],
      NOW
    ).perf!
    expect(perf.windowSeconds).toBeNull()
  })

  it('has no performance and no invented headroom on an old backend', () => {
    const plain = relayFixture({ id: 'plain', name: 'Plain' })
    const summary = fleetSummary([plain], NOW)
    expect(summary.perf).toBeNull()
    expect(summary.slots).toBe(10)
    expect(summary.freeSlots).toBe(10)
    expect(summary.headroom).toEqual({ five_hour: null, seven_day: null })
    expect(summary.verdict).toEqual({ cls: 'ok', text: '可承接新请求' })
  })

  it('says so when nothing is schedulable', () => {
    const summary = fleetSummary([borealis, cirrus, paused], NOW)
    expect(summary.schedulable).toBe(0)
    expect(summary.groups).toEqual({
      available: 0,
      cooling: 1,
      swap: 0,
      paused: 1,
      check: 1,
    })
    expect(summary.freeSlots).toBeNull()
    expect(summary.verdict).toEqual({ cls: 'bad', text: '无可用席位' })
    expect(summary.headroom.five_hour).toBeNull()
  })

  it('reports saturated slots before anything else', () => {
    const summary = fleetSummary([atlas({ active_requests: 10 })], NOW)
    expect(summary.freeSlots).toBe(0)
    expect(summary.verdict).toEqual({ cls: 'warn', text: '执行槽位已占满' })
  })

  it('warns when a single seat is left to carry the pool', () => {
    expect(fleetSummary([atlas(), borealis, paused], NOW).verdict).toEqual({
      cls: 'caution',
      text: '仅剩 1 席可调度',
    })
    // 池里本来就只有一个席位时，它在接单就是正常。
    expect(fleetSummary([atlas()], NOW).verdict.cls).toBe('ok')
  })

  it('counts a seat with only a model-scoped window full as still schedulable', () => {
    const fableFull = atlas({
      plan_usage: planFixture([
        planWindow('five_hour', 10, NOW + HOUR),
        planWindow('seven_day', 20, NOW + DAY),
        planWindow('seven_day_fable', 100, NOW + DAY, { scope: 'Fable' }),
      ]),
    })
    const summary = fleetSummary([fableFull], NOW)
    expect(summary.counts.partial).toBe(1)
    expect(summary.groups.available).toBe(1)
    expect(summary.schedulable).toBe(1)
    expect(summary.headroom.seven_day).toMatchObject({ remaining: 80 })
    expect(rackGroupOf(fableFull, NOW)).toBe('available')
  })

  it('puts a seat under upstream swap protection in its own group, not under schedulable', () => {
    const summary = fleetSummary([swapped, team], NOW)
    expect(summary.counts).toMatchObject({
      serving: 1,
      swap: 1,
      paused: 0,
      fault: 0,
    })
    expect(summary.groups.swap).toBe(1)
    expect(summary.schedulable).toBe(1)
    // 它的空闲槽位和额度余量都不算进池里。
    expect(summary.freeSlots).toBe(6)
    expect(summary.headroom.five_hour).toMatchObject({ id: 'team' })
    expect(fleetSummary([atlas(), team], NOW).groups.swap).toBe(0)
    expect(fleetSummary([swapped], NOW).verdict).toEqual({
      cls: 'bad',
      text: '无可用席位',
    })
  })

  it('flags the tightest seat that keeps serving on extra usage', () => {
    const over = atlas({
      plan_usage: planFixture(
        [
          planWindow('five_hour', 112, NOW + 31 * MINUTE),
          planWindow('seven_day', 60, NOW + DAY),
        ],
        { extra_usage: { is_enabled: true } }
      ),
    })
    const summary = fleetSummary([over], NOW)
    expect(summary.schedulable).toBe(1)
    expect(summary.headroom.five_hour).toMatchObject({
      remaining: 0,
      overage: true,
    })
  })

  it('falls back to first-text latency when no seat has first-event latency', () => {
    const perf = fleetSummary(
      [
        atlas({
          performance: perfFixture({
            first_event_ms_p50: null,
            first_event_ms_p90: null,
            first_text_ms_p50: 3000,
            succeeded: 100,
          }),
        }),
        atlas({
          performance: perfFixture({
            first_event_ms_p50: null,
            first_event_ms_p90: null,
            first_text_ms_p50: 5000,
            succeeded: 300,
          }),
        }),
      ],
      NOW
    ).perf!
    expect(perf.firstEventP50).toBeNull()
    expect(perf.slowest).toBeNull()
    expect(perf.firstTextP50).toBe(4500)
  })

  it('handles an empty pool', () => {
    const summary = fleetSummary([], NOW)
    expect(summary.total).toBe(0)
    expect(summary.inFlight).toBeNull()
    expect(summary.verdict).toEqual({ cls: 'none', text: '没有席位' })
  })
})

describe('relay rack zones', () => {
  it('keeps the precise zone while seats are out for one reason only', () => {
    const zones = seatZones([swapped, atlas()], NOW)
    expect(zones.map((zone) => zone.key)).toEqual(['available', 'swap'])
    expect(zones[1]).toMatchObject({
      label: '换号保护',
      tone: 'warn',
      hint: '会话已迁移到其他席位',
    })
    expect(seatZones([atlas(), borealis], NOW)[1]).toMatchObject({
      key: 'cooling',
      label: '额度冷却',
      tone: 'caution',
    })
    expect(seatZones([atlas()], NOW).map((zone) => zone.key)).toEqual([
      'available',
    ])
    expect(seatZones([], NOW)).toEqual([])
  })

  it('names the held zone after what is in it', () => {
    const held = (relays: NativeRelay[]) =>
      seatZones(relays, NOW).find((zone) => zone.key === 'held')!
    expect(held([paused, cirrus])).toMatchObject({
      label: '已停调 / 待检查',
      tone: 'bad',
      hint: '核对并处理后才能恢复调度',
    })
    // 要处理的排在只是停着的前面。
    expect(held([paused, cirrus]).relays.map((relay) => relay.id)).toEqual([
      'cirrus',
      'paused',
    ])
    expect(held([cirrus])).toMatchObject({ label: '待检查', tone: 'bad' })
    expect(held([paused])).toMatchObject({
      label: '已停调',
      tone: 'off',
      hint: '人工停了调度，在途请求不受影响',
    })
  })

  it('folds seats that are out for different reasons into one zone', () => {
    const zones = seatZones([paused, borealis, swapped, atlas(), cirrus], NOW)
    expect(zones.map((zone) => zone.key)).toEqual(['available', 'out'])
    expect(zones[1]).toMatchObject({
      label: '暂不接单',
      // 段的颜色和形状跟着最要紧的那一种。
      tone: 'bad',
      hint: '待检查 1 · 换号保护 1 · 额度冷却 1 · 已停调 1',
    })
    // 要人处理的在前，自己会恢复的在后，只是停着的最后。
    expect(zones[1].relays.map((relay) => relay.id)).toEqual([
      'cirrus',
      'swapped',
      'borealis',
      'paused',
    ])
    const waiting = seatZones([borealis, swapped], NOW)
    expect(waiting.map((zone) => zone.key)).toEqual(['out'])
    expect(waiting[0]).toMatchObject({
      tone: 'warn',
      hint: '换号保护 1 · 额度冷却 1',
    })
  })
})

describe('seat short names', () => {
  const named = (id: string, name: string, node = 'AgentNAS') =>
    relayFixture({ id, name, node })

  it('drops the prefix every seat shares', () => {
    const names = seatShortNames([
      named('a', 'ReClaude · AgentNAS · SOCKS 09'),
      named('b', 'ReClaude · AgentNAS · HAO'),
      named('c', 'ReClaude · AgentNAS · Abu (Ultra)'),
    ])
    expect([...names.values()]).toEqual(['SOCKS 09', 'HAO', 'Abu (Ultra)'])
  })

  it('keeps what tells seats on different nodes apart', () => {
    const names = seatShortNames([
      named('a', 'ReClaude · AgentNAS · HAO'),
      named('b', 'ReClaude · Tokyo · HAO', 'Tokyo'),
    ])
    expect([...names.values()]).toEqual(['AgentNAS · HAO', 'Tokyo · HAO'])
  })

  it('always leaves the last segment, even for identical names', () => {
    const names = seatShortNames([
      named('a', 'Pool · A'),
      named('b', 'Pool · A'),
    ])
    expect([...names.values()]).toEqual(['A', 'A'])
    expect(seatShortNames([named('a', 'Solo')]).get('a')).toBe('Solo')
  })

  it('drops the fixed prefix and the node from a pool of one', () => {
    expect(
      seatShortNames([named('a', 'ReClaude · AgentNAS · HAO')]).get('a')
    ).toBe('HAO')
    expect(seatShortNames([named('a', 'ReClaude')]).get('a')).toBe('ReClaude')
  })
})
