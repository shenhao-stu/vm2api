import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Window } from 'happy-dom'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import {
  canResumeSchedule,
  scheduleLabel,
  relayState,
  scheduleResetAt,
  type NativeRelay,
} from './native-relay-state'
import { NativeRelays } from './native-relays'
import { relayUsageModel } from './relay-usage-model'
import { planUsageView } from './relay/plan-usage-model'
import { SeatDetails } from './relay/seat-details'
import { seatActions } from './relay/seat-menu'

const relay: NativeRelay = {
  id: 'native-fixture',
  name: 'ReClaude fixture',
  node: 'isolated',
  binding: 1,
  sub_account: 42,
  concurrency: 10,
  models: ['claude-fable-5-1'],
  observed_at: 1,
  authorization_latched: false,
  guard: { ready: true, latched: false, expected_ip: '203.0.113.1' },
  runtime: {
    container_running: true,
    http_active: true,
    http_ready: true,
    active_requests: 0,
    revoked: false,
    auth_latched: false,
    failed_checks: [],
  },
  sub: { schedulable: true },
}

describe('native Relay VM management', () => {
  it('shows model cooldown without freezing the whole account or fabricating usage', () => {
    const now = Date.now()
    const item = {
      ...relay,
      models: ['claude-opus-5-5', 'claude-fable-5-2'],
      sub: {
        ...relay.sub,
        model_cooldowns: [
          {
            model: 'claude-fable-5-2',
            reset_at: new Date(now + 60000).toISOString(),
          },
          {
            model: 'claude-opus-5-5',
            reset_at: new Date(now - 1).toISOString(),
          },
        ],
      },
    }
    expect(scheduleLabel(item, now)).toBe('部分模型冷却')
    expect(relayState(item, now)).toBe('部分模型冷却')
    expect(canResumeSchedule(item)).toBe(true)
    expect(scheduleLabel(item, now + 60000)).toBe('已开启')
    const doc = new Window().document
    doc.body.innerHTML = render(true, item)
    // 状态那一行点名在冷却的模型和到期时间；已到期的那个不提。
    const blade = doc.querySelector('article')!
    expect(blade.textContent).toContain('部分模型冷却')
    expect(blade.textContent).toMatch(/claude-fable-5-2 至 \d\d:\d\d/)
    expect(blade.textContent).not.toContain('claude-opus-5-5')
    expect(doc.body.textContent).not.toContain('100%')
    expect(details(item, now)).toContain('claude-fable-5-2')
  })
  it('never draws a stale official percentage as a live meter, and keeps it in the details', () => {
    const now = Date.now()
    const item = {
      ...relay,
      runtime: {
        ...relay.runtime,
        official_windows: {
          five_hour: { used_percent: 15, resets_at_ms: now - 1000 },
          seven_day: { used_percent: 46, resets_at_ms: now + 86400000 },
          observed_at_ms: now - 900001,
          source_updated_ms: now - 900001,
          stale: true,
        },
      },
    }
    const doc = new Window().document
    doc.body.innerHTML = render(true, item)
    const panel = doc.querySelector('[aria-label="ReClaude 官方套餐窗口"]')!
    expect(panel.querySelectorAll('[role=meter]')).toHaveLength(0)
    // 一个可信的数都没有：刀片上只有一句说明，不画条，也不摆旧的百分比。
    expect(panel.textContent).not.toContain('15%')
    expect(panel.textContent).not.toContain('46%')
    expect(panel.textContent).toContain('读数已过期 · 15 分钟前')
    // 最后一次读到的值在详情表里仍然查得到，并标明为什么不算数。
    doc.body.innerHTML = details(item, now)
    const table = doc.querySelector('table')!
    expect(table.textContent).toContain('15%')
    expect(table.textContent).toContain('已过重置')
    expect(table.textContent).toContain('46%')
    expect(table.textContent).toContain('已过期')
    expect(planUsageView(item, now).windows.map((w) => w.usedPercent)).toEqual([
      null,
      null,
    ])
    expect(planUsageView(item, now).windows.map((w) => w.lastPercent)).toEqual([
      15, 46,
    ])
  })

  it('keeps scheduling separate from lifecycle and native cooldown', () => {
    expect(canResumeSchedule(relay)).toBe(true)
    expect(canResumeSchedule({ ...relay, authorization_latched: true })).toBe(
      false
    )
    expect(
      canResumeSchedule({
        ...relay,
        runtime: { ...relay.runtime, management_paused: true },
      })
    ).toBe(false)
    expect(
      canResumeSchedule({
        ...relay,
        runtime: { ...relay.runtime, http_active: false },
      })
    ).toBe(false)
    const limited = {
      ...relay,
      sub: { schedulable: true, rate_limit_reset_at: '2099-01-01T00:00:00Z' },
    }
    expect(scheduleLabel(limited)).toBe('冷却中')
    expect(
      scheduleLabel({ ...limited, sub: { ...limited.sub, schedulable: false } })
    ).toBe('已暂停')
    expect(scheduleLabel({ ...relay, sub: { schedulable: null } })).toBe(
      '状态未知'
    )
  })
  it('renders one independent scheduling switch per account without hiding usage', () => {
    const second = {
      ...relay,
      id: 'second',
      name: 'Second',
      sub_account: 43,
      sub: { schedulable: false },
    }
    const doc = new Window().document
    doc.body.innerHTML = render(true, relay, [second])
    const switches = doc.querySelectorAll('button[role="switch"]')
    expect(switches).toHaveLength(2)
    expect(switches[0].getAttribute('aria-checked')).toBe('true')
    expect(switches[1].getAttribute('aria-checked')).toBe('false')
    expect(switches[0].getAttribute('aria-label')).toBe(
      'ReClaude fixture · 共享池调度'
    )
    expect(switches[1].getAttribute('aria-label')).toBe('Second · 共享池调度')
    const stopped = {
      ...relay,
      sub: { schedulable: false },
      runtime: { ...relay.runtime, http_active: false },
    }
    doc.body.innerHTML = render(true, stopped)
    expect(
      doc.querySelector('button[role="switch"]')?.hasAttribute('disabled')
    ).toBe(true)
  })
  it('distinguishes runtime, scheduling, exit and authorization state', () => {
    expect(relayState(relay)).toBe('运行中')
    expect(relayState({ ...relay, sub: { schedulable: false } })).toBe('已暂停')
    expect(
      relayState({ ...relay, guard: { ...relay.guard, ready: false } })
    ).toBe('出口待检查')
    expect(relayState({ ...relay, authorization_latched: true })).toBe(
      '授权锁存'
    )
  })
  function details(item: NativeRelay, now = Date.now()) {
    return renderToStaticMarkup(<SeatDetails relay={item} now={now} />)
  }
  const menu = (item: NativeRelay) =>
    seatActions(item, { busy: false, syncing: false, syncSupported: false })
  function render(enabled: boolean, item = relay, extra: NativeRelay[] = []) {
    const client = new QueryClient()
    client.setQueryData(['panel', 'native-relays'], { items: [item, ...extra] })
    return renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <NativeRelays enabled={enabled} />
      </QueryClientProvider>
    )
  }
  it('exposes the separate runtime with Fable, controls and logs to admins', () => {
    const html = render(true)
    for (const text of [
      'ReClaude fixture',
      'Sub 42',
      '设备 1',
      '203.0.113.1',
    ]) {
      expect(html).toContain(text)
    }
    // 操作收在「…」菜单里：同步、日志、启停、详情；没有重建或删除。
    expect(html).toContain('aria-label="更多操作 ReClaude fixture"')
    expect(menu(relay).map((action) => action.label)).toEqual([
      '查看日志',
      '启动 Relay',
      '停止 Relay',
      '详情',
    ])
    // 模型清单在详情里。
    expect(details(relay)).toContain('claude-fable-5-1')
    expect(html).not.toContain('重建')
    expect(html).not.toContain('删除')
  })
  it('separates Relay metering and the dated official quota', () => {
    const item = {
      ...relay,
      usage: {
        total_usd: 12.5,
        last_5h_usd: 1.25,
        last_7d_usd: 7.25,
        unpriced_requests: 1,
        first_at: null,
      },
      official_quota: {
        used_usd: 81,
        quota_usd: 80,
        observed_at_ms: 1000,
        resets_at_ms: 2000,
        stale: true,
      },
    }
    const doc = new Window().document
    doc.body.innerHTML = render(true, item)
    // 刀片上是本 Relay 的美元计量；没有套餐窗口读数就不画条，也不摆 0%。
    const blade = doc.querySelector('article')!
    for (const value of ['$1.25', '$7.25', '$12.50'])
      expect(blade.textContent).toContain(value)
    expect(blade.querySelectorAll('[role=meter]')).toHaveLength(0)
    expect(blade.textContent).toContain('尚无额度读数')
    expect(doc.body.textContent).not.toContain('0%')
    // 官方的美元额度和缺计价的条数在详情里，标明读数待更新。
    doc.body.innerHTML = details(item)
    expect(doc.body.textContent).toContain('$81.00 / $80.00')
    expect(doc.body.textContent).toContain('套餐美元额度（待更新）')
    expect(doc.body.textContent).toContain('缺少计价')
    expect(doc.body.textContent).toContain('1 条未计入')
  })
  it('keeps personal percentage windows separate from the other account', () => {
    const now = Date.now()
    const personal = {
      ...relay,
      id: 'second',
      name: 'Personal Max fixture',
      binding: 2,
      sub_account: 52,
      runtime: {
        ...relay.runtime,
        official_windows: {
          five_hour: { used_percent: 17, resets_at_ms: now + 2000 },
          seven_day: { used_percent: 98, resets_at_ms: now + 3000 },
          observed_at_ms: now,
          source_updated_ms: now,
          stale: false,
        },
      },
    }
    const doc = new Window().document
    doc.body.innerHTML = render(true, relay, [personal])
    const cards = doc.querySelectorAll('article')
    expect(cards).toHaveLength(2)
    expect(cards[0].textContent).not.toContain('98%')
    expect(cards[1].textContent).toContain('98%')
    expect(cards[1].querySelectorAll('[role=meter]')).toHaveLength(2)
    expect(cards[1].querySelectorAll('progress')).toHaveLength(0)
    const quota = (card: (typeof cards)[number]) =>
      card.querySelector('[aria-label="ReClaude 官方套餐窗口"]')!.textContent
    expect(quota(cards[0])).toBe('尚无额度读数')
    expect(quota(cards[1])).toContain('5H')
    expect(quota(cards[1])).toContain('7D')
    expect(quota(cards[1])).toContain('17%')
  })
  it('does not turn unknown scheduling or an exit latch into ready', () => {
    expect(relayState({ ...relay, sub: { schedulable: null } })).toBe(
      '调度状态未知'
    )
    expect(
      relayState({ ...relay, guard: { ...relay.guard, latched: true } })
    ).toBe('出口待检查')
    expect(
      relayState({
        ...relay,
        runtime: { ...relay.runtime, container_running: false },
      })
    ).toBe('原生环境待检查')
    const a = Date.parse('2026-11-04T02:00:00+08:00')
    const b = Date.parse('2026-11-04T11:00:00+08:00')
    const limited = {
      ...relay,
      sub: {
        schedulable: true,
        rate_limit_reset_at: new Date(a).toISOString(),
        temp_unschedulable_until: new Date(b).toISOString(),
      },
    }
    expect(scheduleResetAt(limited, a)).toBe(b)
    expect(relayState(limited, a)).toBe('额度冷却')
    expect(relayState(limited, b)).toBe('运行中')
    expect(scheduleResetAt(limited, b)).toBeNull()
  })
  it('preserves unknown versus zero and the last reading after reset', () => {
    const item = {
      ...relay,
      runtime: {
        ...relay.runtime,
        official_windows: {
          five_hour: { used_percent: 0, resets_at_ms: 1800000000000 },
          seven_day: { used_percent: 105, resets_at_ms: 1800000000001 },
          observed_at_ms: 1799999999000,
          source_updated_ms: 1799999999000,
          stale: false,
        },
      },
    }
    const before = planUsageView(item, 1799999999999)
    const after = planUsageView(item, 1800000000002)
    expect(before.freshness).toBe('fresh')
    expect(before.windows.map((w) => w.usedPercent)).toEqual([0, 105])
    expect(after.freshness).toBe('stale')
    expect(after.windows.map((w) => w.usedPercent)).toEqual([null, null])
    expect(after.windows.map((w) => w.state)).toEqual([
      'reset_passed',
      'reset_passed',
    ])
    // 没有任何读数的席位是「空」，不是两个 0%。
    expect(planUsageView(relay, 1800000000002).windows).toEqual([])
    expect(planUsageView(relay, 1800000000002).freshness).toBe('empty')
    const doc = new Window().document
    doc.body.innerHTML = render(true, item)
    const meters = [...doc.querySelectorAll('article [role=meter]')]
    expect(meters.map((m) => m.getAttribute('aria-valuenow'))).toEqual([
      '0',
      '100',
    ])
    expect(meters[1].getAttribute('aria-valuetext')).toBe('105%，已超出额度')
    expect(doc.querySelector('article')?.textContent).toContain('105%')
    expect(doc.querySelectorAll('article .meter-capped')).toHaveLength(1)
  })
  it('shows an official weekly limit even before Sub has a cooldown', () => {
    const now = 1793728000000
    const item = {
      ...relay,
      runtime: {
        ...relay.runtime,
        official_windows: {
          five_hour: { used_percent: 0, resets_at_ms: null },
          seven_day: { used_percent: 100, resets_at_ms: now + 86400000 },
          observed_at_ms: now,
          source_updated_ms: now,
          stale: false,
        },
      },
    }
    expect(relayState(item, now)).toBe('周额度已满')
    expect(scheduleLabel(item, now)).toBe('已开启')
    expect(planUsageView(item, now).windows[0].usedPercent).toBe(0)
    expect(planUsageView(item, now).windows[0].idle).toBe(true)
    expect(planUsageView(item, now).freshness).toBe('fresh')
    expect(
      relayState(
        {
          ...item,
          runtime: {
            ...item.runtime,
            official_windows: { ...item.runtime.official_windows, stale: true },
          },
        },
        now
      )
    ).toBe('运行中')
  })
  it('rejects invalid quota amounts without fabricating a valid reading', () => {
    const item = {
      ...relay,
      official_quota: {
        used_usd: 1,
        quota_usd: 0,
        observed_at_ms: 1,
        resets_at_ms: null,
        stale: false,
      },
      usage: {
        last_5h_usd: NaN,
        total_usd: -1,
        unpriced_requests: 0,
        first_at: null,
      },
    }
    const model = relayUsageModel(item, 100)
    expect(model.quota).toBeNull()
    expect(model.rows.every((r) => r.value === undefined)).toBe(true)
  })
  it('does not let an old dollar balance mark fresh percentage windows stale', () => {
    const now = 1800000000000
    const item = {
      ...relay,
      runtime: {
        ...relay.runtime,
        official_windows: {
          five_hour: { used_percent: 28, resets_at_ms: now + 5000 },
          seven_day: { used_percent: 5, resets_at_ms: now + 7000 },
          observed_at_ms: now,
          source_updated_ms: now,
          stale: false,
        },
      },
      official_quota: {
        used_usd: 100,
        quota_usd: 700,
        observed_at_ms: now - 10000000,
        resets_at_ms: null,
        stale: true,
      },
    }
    const model = relayUsageModel(item, now)
    expect(planUsageView(item, now).freshness).toBe('fresh')
    expect(model.quotaStale).toBe(true)
    expect(model.rows.map((r) => r.label)).toEqual(['近5H', '近7D', '总计'])
    const doc = new Window().document
    doc.body.innerHTML = render(true, item)
    const blade = doc.querySelector('article')!
    expect(blade.querySelectorAll('[role=meter]')).toHaveLength(2)
    expect(blade.textContent).toContain('28%')
    expect(blade.textContent).not.toContain('已过期')
    // 两种口径在详情里分开写明。
    const text = details(item, now)
    expect(text).toContain('套餐窗口读数（官方 · 全员）')
    expect(text).toContain('本 Relay 计量（滚动统计）')
    expect(text).toContain('套餐美元额度（待更新）')
  })
  it('does not show the administrative runtime to non-admins', () => {
    expect(render(false)).toBe('')
  })
  it('disables start while the authorization is latched', () => {
    const action = (item: NativeRelay, key: string) =>
      menu(item).find((row) => row.key === key)!
    expect(
      action({ ...relay, authorization_latched: true }, 'start').disabled
    ).toBe(true)
    expect(action(relay, 'start').disabled).toBe(false)
    // worker 已停、调度也关着的席位没有可停的东西。
    expect(
      action(
        {
          ...relay,
          sub: { schedulable: false },
          runtime: { ...relay.runtime, http_active: false },
        },
        'stop'
      ).disabled
    ).toBe(true)
  })
})
