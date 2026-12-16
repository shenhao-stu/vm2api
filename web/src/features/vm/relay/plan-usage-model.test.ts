import { describe, expect, it } from 'vitest'
import {
  relayAvailability,
  relayState,
  type PlanUsage,
} from '../native-relay-state'
import {
  fullPlanWindow,
  planLevel,
  planRemaining,
  planUsageView,
  planWindowLabel,
  syncErrorText,
} from './plan-usage-model'
import {
  DAY,
  HOUR,
  MINUTE,
  NOW,
  planFixture,
  planWindow,
  relayFixture,
} from './test-fixtures'

const legacy = {
  five_hour: { used_percent: 17, resets_at_ms: NOW + 2 * HOUR },
  seven_day: { used_percent: 98, resets_at_ms: NOW + 3 * DAY },
  observed_at_ms: NOW - MINUTE,
  source_updated_ms: NOW - 2 * MINUTE,
  stale: false,
}

const withPlan = (plan: PlanUsage | null, extra = {}) =>
  relayFixture({ runtime: { plan_usage: plan, ...extra } })

describe('plan usage windows', () => {
  it('steps the warning level at 80, 95 and 100', () => {
    expect(planLevel(0)).toBe('ok')
    expect(planLevel(79.9)).toBe('ok')
    expect(planLevel(80)).toBe('caution')
    expect(planLevel(94.9)).toBe('caution')
    expect(planLevel(95)).toBe('warn')
    expect(planLevel(99.9)).toBe('warn')
    expect(planLevel(100)).toBe('bad')
    expect(planLevel(103)).toBe('bad')
  })

  it('names known windows and leaves an unknown one as it came', () => {
    expect(planWindowLabel('five_hour', null)).toBe('5H 会话')
    expect(planWindowLabel('seven_day', null)).toBe('7D 全模型')
    expect(planWindowLabel('seven_day_fable', 'Fable')).toBe('7D Fable')
    expect(planWindowLabel('monthly_pool', 'Team')).toBe('Team')
    expect(planWindowLabel('monthly_pool', null)).toBe('monthly_pool')
  })

  it('keeps a reading above 100 and orders the windows', () => {
    const view = planUsageView(
      withPlan(
        planFixture([
          planWindow('seven_day_fable', 96, NOW + DAY, { scope: 'Fable' }),
          planWindow('seven_day', 78, NOW + DAY),
          planWindow('five_hour', 103, NOW + 47 * MINUTE),
        ])
      ),
      NOW
    )
    expect(view.origin).toBe('plan_usage')
    expect(view.freshness).toBe('fresh')
    expect(view.source).toBe('cli_usage')
    expect(view.observedAtMs).toBe(NOW - 3 * MINUTE)
    expect(view.windows.map((w) => w.label)).toEqual([
      '5H 会话',
      '7D 全模型',
      '7D Fable',
    ])
    expect(view.windows.map((w) => w.usedPercent)).toEqual([103, 78, 96])
    expect(view.windows.map((w) => w.level)).toEqual(['bad', 'ok', 'warn'])
    // 余量不会是负数。
    expect(planRemaining(view, 'five_hour')).toBe(0)
    expect(planRemaining(view, 'seven_day')).toBe(22)
    expect(planRemaining(view, 'seven_day_opus')).toBeNull()
  })

  it('uses a weekly-only report even with legacy 5H data', () => {
    const relay = withPlan(
      planFixture([
        planWindow('seven_day', 8, NOW + DAY),
        planWindow('seven_day_fable', 100, NOW + DAY, { scope: 'Fable' }),
      ]),
      { official_windows: legacy }
    )
    const view = planUsageView(relay, NOW)
    expect(view.freshness).toBe('fresh')
    expect(view.windows.map((w) => w.key)).toEqual([
      'seven_day',
      'seven_day_fable',
    ])
    expect(planRemaining(view, 'five_hour')).toBeNull()
    expect(planRemaining(view, 'seven_day')).toBe(92)
    expect(relayAvailability(relay, NOW)).toBe('partial')
  })

  it('shows a reading the backend calls stale only as the last reading', () => {
    const seen = NOW - 52 * MINUTE
    const view = planUsageView(
      withPlan(
        planFixture(
          [
            planWindow('five_hour', 42, NOW + HOUR, { observed_at_ms: seen }),
            planWindow('seven_day', 61, NOW + DAY, { observed_at_ms: seen }),
          ],
          { stale: true }
        )
      ),
      NOW
    )
    expect(view.freshness).toBe('stale')
    expect(view.windows.map((w) => w.state)).toEqual(['stale', 'stale'])
    expect(view.windows.map((w) => w.usedPercent)).toEqual([null, null])
    expect(view.windows.map((w) => w.level)).toEqual([null, null])
    expect(view.windows.map((w) => w.lastPercent)).toEqual([42, 61])
    expect(planRemaining(view, 'five_hour')).toBeNull()
  })

  it('gives a window past its reset no current value, without staling the others', () => {
    const seen = NOW - 9 * MINUTE
    const view = planUsageView(
      withPlan(
        planFixture(
          [
            planWindow('five_hour', 97, NOW - 2 * MINUTE, {
              observed_at_ms: seen,
            }),
            planWindow('seven_day', 84, NOW + 2 * DAY, {
              observed_at_ms: seen,
            }),
          ],
          // 后端的 stale 只有一位，窗口过点也会置位。
          { stale: true }
        )
      ),
      NOW
    )
    expect(view.freshness).toBe('partial')
    expect(view.windows.map((w) => w.state)).toEqual(['reset_passed', 'fresh'])
    expect(view.windows[0].usedPercent).toBeNull()
    expect(view.windows[0].lastPercent).toBe(97)
    expect(view.windows[0].resetsAtMs).toBeNull()
    expect(view.windows[1].usedPercent).toBe(84)
  })

  it('ages each window by its own observation, against twice the sync interval', () => {
    const plan = planFixture([
      planWindow('five_hour', 30, NOW + HOUR, {
        observed_at_ms: NOW - MINUTE,
        source: 'turn',
      }),
      planWindow('seven_day_fable', 55, NOW + DAY, {
        scope: 'Fable',
        observed_at_ms: NOW - 21 * MINUTE,
      }),
    ])
    const view = planUsageView(withPlan(plan), NOW)
    expect(view.windows.map((w) => w.state)).toEqual(['fresh', 'stale'])
    expect(view.source).toBe('turn')
    // 半小时同步一次的席位，一小时内的读数都还算数。
    const slow = planUsageView(
      withPlan({
        ...plan,
        sync: { ...plan.sync, interval_seconds: 1800 },
      }),
      NOW
    )
    expect(slow.windows.map((w) => w.state)).toEqual(['fresh', 'fresh'])
  })

  it('reads 0% with no reset as an idle window, not as missing data', () => {
    const view = planUsageView(
      withPlan(planFixture([planWindow('five_hour', 0, null)])),
      NOW
    )
    expect(view.windows[0]).toMatchObject({
      state: 'fresh',
      usedPercent: 0,
      idle: true,
      level: 'ok',
    })
  })

  it('drops malformed rows instead of inventing a number', () => {
    const view = planUsageView(
      withPlan(
        planFixture([
          planWindow('five_hour', Number.NaN, NOW + HOUR),
          planWindow('seven_day', -1, NOW + DAY),
          planWindow('seven_day', 50, NOW + DAY),
        ])
      ),
      NOW
    )
    expect(view.windows).toHaveLength(2)
    expect(view.windows.map((w) => w.state)).toEqual(['missing', 'missing'])
    expect(view.windows.map((w) => w.usedPercent)).toEqual([null, null])
    expect(
      planUsageView(
        withPlan({
          ...planFixture([]),
          windows: 'nope' as unknown as [],
        }),
        NOW
      ).freshness
    ).toBe('empty')
  })

  it('prefers plan_usage, and falls back to the browser reader only without it', () => {
    const both = planUsageView(
      withPlan(planFixture([planWindow('five_hour', 42, NOW + HOUR)]), {
        official_windows: legacy,
      }),
      NOW
    )
    expect(both.origin).toBe('plan_usage')
    expect(both.windows.map((w) => w.usedPercent)).toEqual([42])

    const old = planUsageView(
      relayFixture({ runtime: { official_windows: legacy } }),
      NOW
    )
    expect(old.origin).toBe('official_windows')
    expect(old.source).toBe('browser')
    expect(old.windows.map((w) => w.usedPercent)).toEqual([17, 98])
    expect(old.sync).toBeNull()

    // 新后端还没读到第一份报告：先显示旧读数，同步状态照常带上。
    const waiting = planUsageView(
      withPlan(planFixture([], { sync: { in_progress: true } }), {
        official_windows: legacy,
      }),
      NOW
    )
    expect(waiting.origin).toBe('official_windows')
    expect(waiting.sync?.in_progress).toBe(true)
  })

  it('tells "no data yet" from "this backend has no such data"', () => {
    const none = planUsageView(relayFixture(), NOW)
    expect(none).toMatchObject({
      origin: null,
      windows: [],
      freshness: 'empty',
      observedAtMs: null,
      sync: null,
    })
    expect(planUsageView(withPlan(null), NOW).origin).toBe('plan_usage')
    const empty = planUsageView(
      withPlan(
        planFixture([], {
          observed_at_ms: null,
          source: null,
          stale: true,
          extra_usage: null,
          sync: { last_error: 'usage_probe_timeout' },
        })
      ),
      NOW
    )
    expect(empty.origin).toBe('plan_usage')
    expect(empty.freshness).toBe('empty')
    expect(empty.extraUsage).toBeNull()
    expect(empty.sync?.last_error).toBe('usage_probe_timeout')
  })

  it('applies the old freshness rules to browser-read windows', () => {
    const stale = planUsageView(
      relayFixture({
        runtime: {
          official_windows: {
            ...legacy,
            five_hour: { used_percent: 15, resets_at_ms: NOW - 1000 },
            observed_at_ms: NOW - 16 * MINUTE,
          },
        },
      }),
      NOW
    )
    expect(stale.windows.map((w) => w.state)).toEqual(['reset_passed', 'stale'])
    expect(stale.windows.map((w) => w.lastPercent)).toEqual([15, 98])
  })

  it('finds a full window only from a trusted reading without extra usage', () => {
    const windows = [
      planWindow('five_hour', 103, NOW + 47 * MINUTE),
      planWindow('seven_day', 78, NOW + DAY),
    ]
    const full = withPlan(planFixture(windows))
    expect(fullPlanWindow(full, NOW)).toEqual({
      key: 'five_hour',
      text: '5H 额度已满',
      scoped: false,
    })
    expect(relayState(full, NOW)).toBe('5H 额度已满')
    expect(relayAvailability(full, NOW)).toBe('cooling')

    // 开了额外用量的账号过 100% 仍在服务。
    const extra = withPlan(
      planFixture(windows, { extra_usage: { is_enabled: true } })
    )
    expect(fullPlanWindow(extra, NOW)).toBeNull()
    expect(relayState(extra, NOW)).toBe('运行中')

    // 过期读数和已过重置的窗口都不能说明现在是满的。
    const stale = withPlan(planFixture(windows, { stale: true }))
    expect(relayState(stale, NOW)).toBe('运行中')
    expect(relayState(full, NOW + HOUR)).toBe('运行中')

    // 周窗口先于 5H。
    const weekly = withPlan(
      planFixture([
        planWindow('five_hour', 100, NOW + HOUR),
        planWindow('seven_day', 100, NOW + DAY),
      ])
    )
    expect(relayState(weekly, NOW)).toBe('周额度已满')
  })

  it('treats a full model-scoped window as a partial limit', () => {
    const relay = withPlan(
      planFixture([
        planWindow('five_hour', 40, NOW + HOUR),
        planWindow('seven_day', 60, NOW + DAY),
        planWindow('seven_day_fable', 100, NOW + DAY, { scope: 'Fable' }),
      ])
    )
    expect(relayState(relay, NOW)).toBe('Fable 周额度已满')
    expect(relayAvailability(relay, NOW)).toBe('partial')
  })

  it('explains known sync errors and passes unknown codes through', () => {
    expect(syncErrorText('usage_probe_timeout')).toBe('读取超时')
    expect(syncErrorText('usage_probe_KeyError')).toBe('usage_probe_KeyError')
    expect(syncErrorText(null)).toBeNull()
  })
})
