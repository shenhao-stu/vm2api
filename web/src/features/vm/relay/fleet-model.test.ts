import { describe, expect, it } from 'vitest'
import type { NativeRelay } from '../native-relay-state'
import { fleetSummary } from './fleet-model'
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

describe('relay fleet summary', () => {
  it('adds up seats, slots and headroom for a mixed pool', () => {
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
    expect(summary.online).toBe(3)
    expect(summary.schedulable).toBe(2)
    expect(summary.exhausted).toBe(1)
    // 连不上的席位不贡献槽位，也不被当成 0 个在途。
    expect(summary.inFlight).toBe(5)
    expect(summary.slots).toBe(28)
    // 空闲只算能接新请求的席位：冷却中的 10 个槽位不算。
    expect(summary.freeSlots).toBe(13)
    expect(summary.resident).toEqual({
      resident: 10,
      capacity: 24,
      prepared: 3,
    })
    expect(summary.verdict).toEqual({ cls: 'ok', text: '可承接新请求' })
  })

  it('names the lowest remaining 5H and 7D among schedulable seats only', () => {
    const { headroom, bottleneck } = fleetSummary(
      [atlas(), borealis, team, cirrus],
      NOW
    )
    expect(headroom.five_hour.seats.map((seat) => seat.remaining)).toEqual([
      58,
      0,
      77,
      null,
    ])
    expect(headroom.five_hour.seats.map((seat) => seat.schedulable)).toEqual([
      true,
      false,
      true,
      false,
    ])
    // Borealis 剩 0%，但它在冷却、不接新请求，不是池的瓶颈。
    expect(headroom.five_hour.lowest).toMatchObject({
      id: 'atlas',
      remaining: 58,
    })
    expect(headroom.five_hour.known).toBe(2)
    expect(headroom.seven_day.lowest).toMatchObject({
      id: 'team',
      remaining: 12,
      level: 'caution',
    })
    expect(bottleneck).toEqual({
      kind: 'headroom',
      text: '瓶颈：Team · 7D 余 12%，2天6小时后重置',
      seat: { id: 'team', name: 'Team' },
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
    expect(summary.resident).toBeNull()
    expect(summary.slots).toBe(10)
    expect(summary.freeSlots).toBe(10)
    expect(summary.headroom.five_hour.lowest).toBeNull()
    expect(summary.headroom.five_hour.seats[0].remaining).toBeNull()
    expect(summary.verdict.cls).toBe('ok')
    expect(summary.bottleneck).toEqual({
      kind: 'unknown',
      text: '可调度席位还没有可信的额度读数',
      seat: null,
    })
  })

  it('says why nothing is schedulable', () => {
    const paused = relayFixture({
      id: 'paused',
      name: 'Paused',
      sub: { schedulable: false },
    })
    const summary = fleetSummary([borealis, cirrus, paused], NOW)
    expect(summary.schedulable).toBe(0)
    expect(summary.freeSlots).toBeNull()
    expect(summary.verdict).toEqual({ cls: 'bad', text: '暂不可承接新请求' })
    expect(summary.bottleneck).toEqual({
      kind: 'none_schedulable',
      text: '没有可调度的席位：1 个额度冷却，1 个已暂停，1 个状态未知',
      seat: null,
    })
    expect(summary.headroom.five_hour.lowest).toBeNull()
  })

  it('reports saturated slots before quota headroom', () => {
    const summary = fleetSummary([atlas({ active_requests: 10 })], NOW)
    expect(summary.freeSlots).toBe(0)
    expect(summary.verdict).toEqual({ cls: 'warn', text: '执行槽位已占满' })
    expect(summary.bottleneck.kind).toBe('slots')
  })

  it('calls the pool tight only when every schedulable seat is nearly out', () => {
    const nearlyOut = atlas({
      plan_usage: planFixture([
        planWindow('five_hour', 96, NOW + HOUR),
        planWindow('seven_day', 40, NOW + DAY),
      ]),
    })
    expect(fleetSummary([nearlyOut], NOW).verdict).toEqual({
      cls: 'caution',
      text: '可承接，余量紧张',
    })
    expect(fleetSummary([nearlyOut], NOW).bottleneck.text).toBe(
      '瓶颈：Atlas · 5H 余 4%，1小时后重置'
    )
    // 另一个席位还有余量，池就不算紧张；最紧的席位照样点名。
    const mixed = fleetSummary([nearlyOut, team], NOW)
    expect(mixed.verdict.cls).toBe('ok')
    expect(mixed.bottleneck.seat).toEqual({ id: 'atlas', name: 'Atlas' })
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
    expect(summary.schedulable).toBe(1)
    expect(summary.exhausted).toBe(0)
    expect(summary.bottleneck.text).toBe('最紧：Atlas · 7D 余 80%，1天后重置')
  })

  it('puts a seat under upstream swap protection in its own bucket, not under schedulable', () => {
    const swapped = {
      ...atlas({ failed_checks: ['native_account_needs_review'] }),
      upstream_swap: {
        active: true,
        since_ms: NOW - 12 * MINUTE,
        last_seen_ms: NOW - MINUTE,
        count: 2,
      },
      sub: { schedulable: false },
    }
    const summary = fleetSummary([swapped, team], NOW)
    expect(summary.counts).toMatchObject({
      serving: 1,
      swap: 1,
      paused: 0,
      fault: 0,
    })
    expect(summary.schedulable).toBe(1)
    // 它的空闲槽位和额度余量都不算进池里。
    expect(summary.freeSlots).toBe(6)
    expect(summary.headroom.five_hour.lowest).toMatchObject({ id: 'team' })
    expect(summary.headroom.five_hour.seats[0].schedulable).toBe(false)
    expect(fleetSummary([atlas(), team], NOW).counts.swap).toBe(0)
    expect(fleetSummary([swapped], NOW).bottleneck.text).toBe(
      '没有可调度的席位：1 个换号保护'
    )
  })

  it('says so when the tightest seat keeps serving on extra usage', () => {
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
    expect(summary.headroom.five_hour.lowest).toMatchObject({
      remaining: 0,
      overage: true,
    })
    expect(summary.bottleneck.text).toBe(
      '瓶颈：Atlas · 5H 余 0%，31分钟后重置（额外用量已开启，用满后按量继续）'
    )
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
    expect(summary.verdict.cls).toBe('none')
  })
})
