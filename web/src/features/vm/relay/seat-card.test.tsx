import { Window } from 'happy-dom'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { NativeRelay } from '../native-relay-state'
import { FleetSummary } from './fleet-summary'
import { SeatCard } from './seat-card'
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

const noop = () => {}

function card(relay: NativeRelay, busy = false, syncSupported = false) {
  const doc = new Window().document
  doc.body.innerHTML = renderToStaticMarkup(
    <SeatCard
      relay={relay}
      now={NOW}
      busy={busy}
      syncing={false}
      syncSupported={syncSupported}
      onSchedule={noop}
      onSync={noop}
      onLogs={noop}
      onStart={noop}
      onStop={noop}
    />
  )
  return doc
}

const button = (doc: ReturnType<typeof card>, label: string) =>
  doc.querySelector(
    `button[aria-label="${label}"]`
  ) as unknown as HTMLButtonElement | null

const panel = (doc: ReturnType<typeof card>) =>
  doc.querySelector('[aria-label="ReClaude 官方套餐窗口"]')!

const fullSeat = (patch: Partial<NativeRelay['runtime']> = {}) =>
  relayFixture({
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
        planWindow('seven_day', 61, NOW + 3 * DAY + 4 * HOUR),
        planWindow('seven_day_fable', 18, NOW + 3 * DAY + 4 * HOUR, {
          scope: 'Fable',
        }),
      ]),
      performance: perfFixture(),
      ...patch,
    },
  })

describe('relay seat card', () => {
  it('renders an old backend without the new sections or fake numbers', () => {
    const doc = card(relayFixture({ runtime: { active_requests: 2 } }))
    const text = doc.body.textContent
    expect(doc.querySelectorAll('[role=meter]')).toHaveLength(0)
    expect(button(doc, '同步额度')).toBeNull()
    expect(text).toContain('官方未提供 5H / 7D 百分比')
    expect(text).toContain('此 Relay 未上报性能')
    expect(text).not.toContain('首包')
    expect(text).not.toContain('常驻会话')
    // 在途 / 槽位仍然读得到，槽位取配置里的并发上限。
    expect(text).toContain('2/10')
    expect(text).toContain('空闲 8')
    for (const junk of ['NaN', 'undefined', 'null', '0%', '0ms'])
      expect(text).not.toContain(junk)
    expect(button(doc, '查看日志')?.disabled).toBe(false)
  })

  it('draws one meter per trusted window with its countdown and source', () => {
    const doc = card(fullSeat())
    const meters = [...panel(doc).querySelectorAll('[role=meter]')]
    expect(meters.map((m) => m.getAttribute('aria-label'))).toEqual([
      '5H 会话 已用',
      '7D 全模型 已用',
      '7D Fable 已用',
    ])
    expect(meters.map((m) => m.getAttribute('aria-valuenow'))).toEqual([
      '42',
      '61',
      '18',
    ])
    const text = panel(doc).textContent
    expect(text).toContain('2小时14分后重置')
    expect(text).toContain('3天4小时后重置')
    expect(text).toContain('CLI /usage · 3 分钟前')
    expect(doc.querySelectorAll('.meter-capped')).toHaveLength(0)
  })

  it('shows 103% as 103% on a clamped, hatched bar', () => {
    const doc = card(
      fullSeat({
        plan_usage: planFixture(
          [
            planWindow('five_hour', 103, NOW + 47 * MINUTE, {
              observed_at_ms: NOW - 20_000,
              source: 'turn',
            }),
            planWindow('seven_day', 96, NOW + DAY, {
              observed_at_ms: NOW - 20_000,
              source: 'turn',
            }),
          ],
          { extra_usage: { is_enabled: false } }
        ),
      })
    )
    const [five, seven] = [...panel(doc).querySelectorAll('[role=meter]')]
    expect(five.getAttribute('aria-valuenow')).toBe('100')
    expect(five.getAttribute('aria-valuetext')).toBe('103%，已超出额度')
    expect(five.querySelector('.meter-capped')).not.toBeNull()
    expect(seven.getAttribute('aria-valuenow')).toBe('96')
    expect(seven.querySelector('.meter-capped')).toBeNull()
    const text = panel(doc).textContent
    expect(text).toContain('103%')
    expect(text).toContain('已用满 · 47分钟后重置')
    expect(text).toContain('按轮次事件 · 刚刚')
    // 预警以上的数字带形状，不只靠颜色。
    expect(
      [...panel(doc).querySelectorAll('[role=img]')].map((mark) =>
        mark.getAttribute('aria-label')
      )
    ).toEqual(['103%', '96%'])
    expect(doc.querySelector('article')?.getAttribute('aria-label')).toBe(
      'ReClaude fixture · 5H额度已满'
    )
  })

  it('never fills in 0% for a window whose reset has passed', () => {
    const seen = NOW - 9 * MINUTE
    const doc = card(
      fullSeat({
        plan_usage: planFixture(
          [
            planWindow('five_hour', 97, NOW - 2 * MINUTE, {
              observed_at_ms: seen,
            }),
            planWindow('seven_day', 84, NOW + 2 * DAY, {
              observed_at_ms: seen,
            }),
          ],
          { stale: true }
        ),
      })
    )
    const text = panel(doc).textContent
    expect(text).toContain('已过重置时间，等待新读数')
    expect(text).toContain('部分待更新 · 9 分钟前')
    expect(text).not.toContain('0%')
    expect(text).not.toContain('97%')
    expect(text).toContain('84%')
    expect(panel(doc).querySelectorAll('[role=meter]')).toHaveLength(1)
    // 详情表里仍然查得到过点之前的读数。
    expect(doc.querySelector('table')?.textContent).toContain('97%')
  })

  it('marks a wholly stale reading once and keeps the last values muted', () => {
    const seen = NOW - 52 * MINUTE
    const doc = card(
      fullSeat({
        plan_usage: planFixture(
          [
            planWindow('five_hour', 42, NOW + HOUR, { observed_at_ms: seen }),
            planWindow('seven_day', 61, NOW + DAY, { observed_at_ms: seen }),
          ],
          {
            stale: true,
            sync: {
              last_attempt_at_ms: NOW - 2 * MINUTE,
              last_success_at_ms: seen,
              last_error: 'usage_probe_timeout',
            },
          }
        ),
      })
    )
    const text = panel(doc).textContent
    expect(text).toContain('已过期 · 52 分钟前')
    expect(text).toContain('上次 42%')
    expect(text).toContain('上次 61%')
    expect(text).toContain('上次同步未完成：读取超时 · 2 分钟前')
    expect(text.match(/读数已过期/g)).toBeNull()
    expect(panel(doc).querySelectorAll('[role=meter]')).toHaveLength(0)
    expect(panel(doc).querySelectorAll('[role=img]')).toHaveLength(2)
  })

  it('says a new backend has no reading yet and offers a sync', () => {
    const doc = card(
      fullSeat({
        plan_usage: planFixture([], {
          observed_at_ms: null,
          source: null,
          stale: true,
          extra_usage: null,
          sync: { last_attempt_at_ms: null, last_success_at_ms: null },
        }),
        performance: null,
      })
    )
    expect(panel(doc).textContent).toContain('尚未读取')
    expect(panel(doc).textContent).toContain('还没有读到套餐窗口')
    expect(panel(doc).textContent).not.toContain('0%')
    expect(doc.body.textContent).toContain('暂无性能数据')
    expect(button(doc, '同步额度')?.disabled).toBe(false)
  })

  it('lays out the performance and capacity figures', () => {
    const text = card(fullSeat()).body.textContent
    for (const figure of [
      '性能 · 近 1 小时',
      '128 次请求 · 86.4K tok 输出',
      '首包 p50',
      '1.24s',
      'p90 2.81s',
      '87%',
      '1.2M tok 输入',
      '99.2%',
      '1 次失败',
      '4%',
      '5 次新起 CLI',
      '3/10',
      '空闲 7',
      '6/12',
      '预热 2 · 等工具 1',
      'upstream_overloaded ×1',
    ])
      expect(text).toContain(figure)
  })

  it('leaves an idle performance window blank and flags a saturated seat', () => {
    const idle = card(
      fullSeat({
        performance: perfFixture({
          window_seconds: 86_400,
          requests: 0,
          succeeded: 0,
          failed: 0,
          errors: [],
          cache_read_ratio: null,
          first_event_ms_p50: null,
          first_event_ms_p90: null,
          first_text_ms_p50: null,
          cold_starts: 0,
          warm_reuse_ratio: null,
          input_tokens: 0,
          output_tokens: 0,
        }),
      })
    )
    const perf = idle.querySelector('[aria-label="性能与容量"]')!
    expect(perf.textContent).toContain('性能 · 近 24 小时')
    expect(perf.textContent).toContain('窗口内没有请求')
    expect(perf.textContent).not.toContain('0%')
    expect(perf.textContent).not.toContain('0ms')
    expect(perf.textContent).not.toContain('失败')

    const busy = card(
      fullSeat({
        active_requests: 10,
        performance: perfFixture({ succeeded: 80, failed: 30 }),
      })
    )
    const marks = [
      ...busy.querySelectorAll('[aria-label="性能与容量"] [role=img]'),
    ].map((mark) => mark.getAttribute('aria-label'))
    expect(marks).toEqual(['72.7%', '10/10'])
    expect(busy.body.textContent).toContain('槽位已占满')
  })

  it('enables the usage sync only for a running, reachable, idle seat', () => {
    expect(button(card(fullSeat()), '同步额度')?.disabled).toBe(false)
    // 正在同步
    const syncing = card(
      fullSeat({
        plan_usage: planFixture([planWindow('five_hour', 42, NOW + HOUR)], {
          sync: { in_progress: true },
        }),
      })
    )
    expect(button(syncing, '同步额度')?.disabled).toBe(true)
    expect(button(syncing, '同步额度')?.textContent).toBe('同步中')
    expect(panel(syncing).textContent).toContain('同步中…')
    // Relay 没有在运行
    expect(
      button(card(fullSeat({ http_active: false })), '同步额度')?.disabled
    ).toBe(true)
    expect(
      button(card(fullSeat({ container_running: false })), '同步额度')?.disabled
    ).toBe(true)
    // 管理连接不可用
    const unreachable = card({ ...fullSeat(), management_unavailable: true })
    expect(button(unreachable, '同步额度')?.disabled).toBe(true)
    // 其他管理操作进行中
    expect(button(card(fullSeat(), true), '同步额度')?.disabled).toBe(true)
  })

  it('shows only configuration for a seat the management server cannot reach', () => {
    const placeholder = {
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
    const doc = card(placeholder)
    const text = doc.body.textContent
    expect(text).toContain('管理连接待检查')
    expect(text).toContain('管理连接不可用')
    expect(text).toContain('执行槽位上限')
    expect(doc.querySelector('[aria-label="ReClaude 官方套餐窗口"]')).toBeNull()
    expect(doc.querySelector('[aria-label="性能与容量"]')).toBeNull()
    expect(text).not.toContain('出口待核验')
    expect(text).not.toContain('环境检查未过')
    // 占位数据看不出后端支不支持同步：整池都不支持时不显示，支持时显示但停用。
    expect(button(doc, '同步额度')).toBeNull()
    expect(button(doc, '启动 Relay')?.disabled).toBe(true)
    expect(button(doc, '停止 Relay')?.disabled).toBe(true)
    expect(
      doc.querySelector('button[role=switch]')?.hasAttribute('disabled')
    ).toBe(true)
    expect(button(doc, '查看日志')?.disabled).toBe(false)
    const withSync = card(placeholder, false, true)
    expect(button(withSync, '同步额度')?.disabled).toBe(true)
    expect(button(withSync, '同步额度')?.getAttribute('title')).toBe(
      '管理连接不可用，暂时不能同步额度'
    )
  })

  it('keeps the dollar figures apart from the percentage windows', () => {
    const doc = card({
      ...fullSeat(),
      usage: {
        total_usd: 5120.4,
        last_5h_usd: 12.75,
        last_7d_usd: 233.18,
        unpriced_requests: 0,
        first_at: null,
      },
      official_quota: {
        used_usd: 694.1,
        quota_usd: 700,
        resets_at_ms: NOW + 9 * DAY,
        observed_at_ms: NOW - 3 * HOUR,
        stale: true,
      },
      seat_quota: {
        used_usd: 698.6,
        quota_usd: 700,
        resets_at_ms: NOW + 9 * DAY,
        source: 'estimated',
        remaining: (700 - 698.6) / 700,
      },
      seat_quota_paused: true,
      sub: { schedulable: false },
    })
    const ledger = doc.querySelector('[aria-label="本 Relay 已记用量"]')!
    for (const figure of [
      '$12.75',
      '$233.18',
      '$5,120.40',
      '套餐待更新$694.10 / $700.00',
      '调度依据估算$698.60 / $700.00 · 余 0%',
    ])
      expect(ledger.textContent).toContain(figure)
    expect(panel(doc).textContent).not.toContain('$')
    expect(doc.body.textContent).toContain('席位美元额度用尽，已自动暂停调度')
    // 没有美元额度的席位不摆一行空的「套餐」。
    const plain = card(fullSeat()).querySelector(
      '[aria-label="本 Relay 已记用量"]'
    )!
    expect(plain.textContent).not.toContain('套餐')
    expect(plain.textContent).not.toContain('调度依据')
  })

  it('shows the upstream swap protection pill and row, and nothing when there is no swap', () => {
    const swap = {
      active: true,
      since_ms: NOW - 12 * MINUTE,
      last_seen_ms: NOW - 40_000,
      count: 3,
    }
    const doc = card({
      ...fullSeat({ failed_checks: ['native_account_needs_review'] }),
      upstream_swap: swap,
      sub: { schedulable: false },
    })
    const row = [...doc.querySelectorAll('[role=status]')].find((item) =>
      item.textContent.includes('上游换号保护')
    )!
    expect(row.textContent).toBe(
      '上游换号保护 · 会话已自动迁移到其他席位 · 已持续 12分钟'
    )
    expect(row.getAttribute('title')).toContain('累计 3 次')
    expect(doc.querySelector('article')?.getAttribute('aria-label')).toBe(
      'ReClaude fixture · 上游换号保护'
    )
    expect(doc.body.textContent).not.toContain('原生环境待检查')
    expect(doc.body.textContent).toContain('底层号待核对')
    // 调度已由后端暂停，检查项没恢复之前不能从这里恢复。
    const toggle = doc.querySelector('button[role=switch]')!
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(toggle.hasAttribute('disabled')).toBe(true)
    for (const quiet of [
      fullSeat(),
      { ...fullSeat(), upstream_swap: null },
      // 换过号、已恢复、调度也已恢复：不再提。
      {
        ...fullSeat(),
        upstream_swap: { ...swap, active: false, cleared_ms: NOW - HOUR },
      },
    ]) {
      const text = card(quiet).body.textContent
      expect(text).not.toContain('换号')
      expect(text).not.toContain('迁移')
      expect(text).not.toContain('底层号')
    }
  })

  it('tells the operator the account is back while scheduling stays paused', () => {
    const doc = card({
      ...fullSeat(),
      upstream_swap: {
        active: false,
        since_ms: NOW - 3 * HOUR,
        last_seen_ms: NOW - HOUR,
        count: 2,
        cleared_ms: NOW - 20 * MINUTE,
        replaced: true,
      },
      sub: { schedulable: false },
    })
    const row = [...doc.querySelectorAll('[role=status]')].find((item) =>
      item.textContent.includes('底层号已恢复')
    )!
    expect(row.textContent).toBe(
      '底层号已恢复 · 已更换新号 · 调度仍暂停，核对后可恢复调度'
    )
    expect(doc.querySelector('article')?.getAttribute('aria-label')).toBe(
      'ReClaude fixture · 已暂停'
    )
    // 管理员用现有的调度开关恢复。
    const toggle = doc.querySelector('button[role=switch]')!
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(toggle.hasAttribute('disabled')).toBe(false)
  })

  it('shows a plan badge from the account tier and keeps the org digest in details', () => {
    const badge = (account: unknown) =>
      card(
        fullSeat({
          account: account as NonNullable<NativeRelay['runtime']['account']>,
        })
      )
        .querySelector('header h3')
        ?.nextElementSibling?.textContent?.trim() ?? null
    const org = '9f3a1c0b7d2e4f68'
    expect(
      badge({ org, subscription: 'max', tier: 'default_claude_max_20x' })
    ).toBe('Max 20x')
    expect(
      badge({ org, subscription: 'max', tier: 'default_claude_max_5x' })
    ).toBe('Max 5x')
    expect(
      badge({ org, subscription: 'team', tier: 'default_claude_max_20x' })
    ).toBe('Team · Max 20x')
    expect(badge({ org, subscription: 'team', tier: null })).toBe('Team')
    expect(badge({ org, subscription: 'ultra', tier: null })).toBe('Ultra')
    // 没见过的：显示订阅类型，不把档位原样贴出来。
    expect(
      badge({ org, subscription: 'enterprise', tier: 'default_raven' })
    ).toBe('Enterprise')
    expect(badge({ org, subscription: null, tier: 'default_raven' })).toBeNull()
    expect(badge(null)).toBeNull()
    expect(
      card(fullSeat()).querySelector('header h3')?.nextElementSibling
    ).toBe(null)

    const doc = card(
      fullSeat({
        account: { org, subscription: 'max', tier: 'default_claude_max_20x' },
      })
    )
    const details = doc.querySelector('details')!
    expect(details.textContent).toContain(`组织指纹${org}`)
    expect(details.textContent).toContain('档位default_claude_max_20x')
    // 组织摘要只在详情里出现。
    details.remove()
    expect(doc.body.textContent).not.toContain(org)
  })

  it('explains what first-byte latency measures', () => {
    const tile = [
      ...card(fullSeat()).querySelectorAll(
        '[aria-label="性能与容量"] dl > div'
      ),
    ].find((item) => item.textContent.includes('首包 p50'))!
    expect(tile.getAttribute('title')).toBe(
      '从请求到达 Relay 到首个流事件；含 CLI 冷启动。首段可见文本 p50 3.42s，含模型思考'
    )
  })

  it('shows first-text latency while first-event latency is not recorded yet', () => {
    const doc = card(
      fullSeat({
        performance: perfFixture({
          window_seconds: 86_400,
          first_event_ms_p50: null,
          first_event_ms_p90: null,
          first_text_ms_p50: 3420,
        }),
      })
    )
    const perf = doc.querySelector('[aria-label="性能与容量"]')!
    expect(perf.textContent).toContain('性能 · 近 24 小时')
    expect(perf.textContent).toContain('首包 p50—首段文本 3.42s')
    expect(perf.textContent).not.toContain('p90')
    expect(perf.textContent).not.toContain('0ms')
  })

  it('lists a model cooldown with its end time', () => {
    const doc = card(
      relayFixture({
        sub: {
          schedulable: true,
          model_cooldowns: [
            {
              model: 'claude-fable-5-2',
              reset_at: new Date(NOW + 3 * HOUR + 5 * MINUTE).toISOString(),
            },
          ],
        },
      })
    )
    expect(doc.body.textContent).toContain('部分模型冷却')
    expect(doc.body.textContent).toContain(
      'claude-fable-5-2 额度冷却至 19:05（3小时5分后）'
    )
  })
})

describe('relay fleet header', () => {
  it('summarises the pool above the cards', () => {
    const cooling = relayFixture({
      id: 'cooling',
      name: 'Cooling',
      sub: {
        schedulable: true,
        rate_limit_reset_at: new Date(NOW + 47 * MINUTE).toISOString(),
      },
      runtime: {
        plan_usage: planFixture([
          planWindow('five_hour', 103, NOW + 47 * MINUTE),
          planWindow('seven_day', 78, NOW + DAY),
        ]),
      },
    })
    const doc = new Window().document
    doc.body.innerHTML = renderToStaticMarkup(
      <FleetSummary
        relays={[{ ...fullSeat(), id: 'atlas', name: 'Atlas' }, cooling]}
        now={NOW}
      />
    )
    const text = doc.body.textContent
    for (const figure of [
      '2 个席位 · 2 个在线',
      '可承接新请求',
      '1可调度',
      '1额度冷却',
      '最紧：Atlas · 7D 余 39%',
      '3 / 20',
      '空闲 7',
      '常驻会话 6/12 · 预热 2',
      '58%',
      '39%',
      '性能 · 近 1 小时',
      '1.24s',
      '87%',
      '99.2%',
    ])
      expect(text).toContain(figure)
    const slots = doc.querySelector('[role=meter]')!
    expect(slots.getAttribute('aria-valuenow')).toBe('3')
    expect(slots.getAttribute('aria-valuemax')).toBe('20')
    // 每个席位一柱，读屏能读到名字和余量。
    expect(
      [...doc.querySelectorAll('[aria-label="5H 余量，按席位"] button')].map(
        (bar) => bar.getAttribute('aria-label')
      )
    ).toEqual([
      'Atlas · 余 58% · 2小时14分后重置',
      'Cooling · 余 0% · 47分钟后重置 · 未参与调度',
    ])
  })

  it('renders an old-backend pool without performance or headroom figures', () => {
    const doc = new Window().document
    doc.body.innerHTML = renderToStaticMarkup(
      <FleetSummary relays={[relayFixture()]} now={NOW} />
    )
    const text = doc.body.textContent
    expect(text).toContain('可承接新请求')
    expect(text).toContain('可调度席位还没有可信的额度读数')
    expect(text).toContain('还没有席位上报性能')
    expect(text).toContain('0 / 10')
    for (const junk of ['NaN', 'undefined', '0%'])
      expect(text).not.toContain(junk)
  })
})
