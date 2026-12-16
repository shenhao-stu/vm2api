// @vitest-environment happy-dom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { NativeRelay } from '../native-relay-state'
import { planUsageView } from './plan-usage-model'
import { SeatBlade, usageCaption, type SeatBladeProps } from './seat-blade'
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

vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)

let cleanup = async () => {}
afterEach(async () => {
  await cleanup()
})

async function mount(relay: NativeRelay, patch: Partial<SeatBladeProps> = {}) {
  const onSchedule = vi.fn()
  const onAction = vi.fn()
  const node = document.createElement('div')
  document.body.append(node)
  const root = createRoot(node)
  await act(async () =>
    root.render(
      <SeatBlade
        relay={relay}
        name={relay.name}
        now={NOW}
        busy={false}
        syncing={false}
        syncSupported
        onSchedule={onSchedule}
        onAction={onAction}
        {...patch}
      />
    )
  )
  cleanup = async () => {
    await act(async () => root.unmount())
    node.remove()
  }
  const blade = node.querySelector('article')!
  return { blade, onSchedule, onAction }
}

const windows = [
  planWindow('five_hour', 42, NOW + 2 * HOUR + 14 * MINUTE),
  planWindow('seven_day', 86, NOW + 3 * DAY),
  planWindow('seven_day_fable', 100, NOW + 3 * DAY, { scope: 'Fable' }),
]

const healthy = (patch: Partial<NativeRelay['runtime']> = {}) =>
  relayFixture({
    id: 'hao',
    name: 'ReClaude · AgentNAS · HAO',
    binding: 57027,
    sub_account: 34053,
    usage: {
      total_usd: 1284.55,
      last_5h_usd: 6.42,
      last_7d_usd: 148.3,
      unpriced_requests: 0,
      first_at: null,
    },
    runtime: {
      active_requests: 3,
      execution_slots: 10,
      account: {
        org: '9f3a1c0b7d2e4f68',
        subscription: 'team',
        tier: 'default_claude_max_5x',
      },
      plan_usage: planFixture(windows),
      performance: perfFixture(),
      ...patch,
    },
  })

describe('seat blade', () => {
  it('lays out one healthy seat: name, plan, identity, windows, figures, footer', async () => {
    const { blade } = await mount(healthy(), { name: 'HAO' })
    expect(blade.querySelector('h3')?.textContent).toBe('HAO')
    // 完整名字留在提示里。
    expect(blade.querySelector('h3')?.getAttribute('title')).toBe(
      'ReClaude · AgentNAS · HAO'
    )
    expect(blade.textContent).toContain('TEAM 5x')
    expect(blade.textContent).toContain('Sub 34053 · 设备 57027 · 203.0.113.1')
    // 只有一个模型的周窗口用满：状态点名这个模型，席位照常接其余模型。
    expect(blade.textContent).toContain('Fable 周额度已满')

    const quota = blade.querySelector('[aria-label="ReClaude 官方套餐窗口"]')!
    const meters = [...quota.querySelectorAll('[role=meter]')]
    expect(meters.map((meter) => meter.getAttribute('aria-label'))).toEqual([
      '5H 已用',
      '7D 已用',
      'Fable 已用',
    ])
    expect(meters.map((meter) => meter.getAttribute('aria-valuenow'))).toEqual([
      '42',
      '86',
      '100',
    ])
    expect(quota.textContent).toContain('2小时14分后重置')
    // 读数来源和年龄只说一次，在条的下面。
    expect(blade.textContent).toContain('CLI /usage · 3 分钟前')

    expect(blade.textContent).toContain('近1小时')
    expect(blade.textContent).toContain('首包1.24s')
    expect(blade.textContent).toContain('缓存87%')
    expect(blade.textContent).toContain('成功99.2%')
    expect(blade.textContent).toContain('$6.42')
    expect(blade.textContent).toContain('$148.30')
    expect(blade.textContent).toContain('在途3/10')
    expect(
      blade.querySelector('button[role=switch]')?.getAttribute('aria-checked')
    ).toBe('true')
  })

  it('opens the details from the blade but not from its controls', async () => {
    const { blade, onAction, onSchedule } = await mount(healthy())
    await act(async () => blade.click())
    expect(onAction).toHaveBeenLastCalledWith('details')
    onAction.mockClear()

    await act(async () =>
      blade.querySelector<HTMLButtonElement>('button[role=switch]')!.click()
    )
    expect(onSchedule).toHaveBeenCalledWith(false)
    expect(onAction).not.toHaveBeenCalled()

    await act(async () =>
      blade
        .querySelector<HTMLButtonElement>('button[aria-label="同步额度"]')!
        .click()
    )
    expect(onAction.mock.calls).toEqual([['sync']])
  })

  it('names what fails after the state instead of a row of green marks', async () => {
    const { blade } = await mount(
      healthy({
        http_ready: false,
        failed_checks: ['native_unavailable'],
      })
    )
    const state = blade.querySelectorAll('p')[1]
    expect(state.textContent).toContain('原生环境待检查')
    expect(blade.querySelectorAll('[role=status]').length).toBeLessThanOrEqual(
      1
    )
  })

  it('shows a seat whose account the provider is replacing without repeating the state', async () => {
    const swapped = {
      ...healthy({
        http_ready: false,
        failed_checks: ['native_unavailable', 'native_account_needs_review'],
        plan_usage: undefined,
        performance: undefined,
      }),
      upstream_swap: {
        active: true,
        since_ms: NOW - 4 * MINUTE,
        last_seen_ms: NOW - 20_000,
        count: 1,
      },
      sub: { schedulable: false },
    }
    const { blade } = await mount(swapped)
    expect(blade.getAttribute('aria-label')).toContain('上游换号保护')
    const notice = blade.querySelector('[role=status]')!
    // 状态名已经在上一行，说明不再以它开头。
    expect(notice.textContent).toBe('会话已迁移 · 已持续 4分钟')
    // 没有读数：不画条，也没有性能行。
    expect(blade.querySelectorAll('[role=meter]')).toHaveLength(0)
    expect(blade.textContent).toContain('尚无额度读数')
    expect(blade.textContent).not.toContain('首包')
    // 开关关着，且换号期间不能手动打开。
    const toggle = blade.querySelector('button[role=switch]')!
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(toggle.hasAttribute('disabled')).toBe(true)
  })

  it('draws no readings for a seat the manager cannot reach', async () => {
    const unreachable = {
      ...relayFixture({ id: 'cirrus', name: 'Cirrus' }),
      runtime: { failed_checks: ['management_unavailable'], http_ready: false },
      sub: { schedulable: null },
      management_unavailable: true,
    } as unknown as NativeRelay
    const { blade } = await mount(unreachable)
    expect(blade.querySelectorAll('[role=meter]')).toHaveLength(0)
    expect(
      blade.querySelector('[aria-label="ReClaude 官方套餐窗口"]')
    ).toBeNull()
    expect(blade.querySelector('[role=status]')?.textContent).toBe(
      '管理连接不可用，运行状态与额度暂时读不到'
    )
    expect(
      blade.querySelector('button[role=switch]')?.hasAttribute('disabled')
    ).toBe(true)
    // 在途读不到时写「—」，不写 0。
    expect(blade.textContent).toContain('在途—/10')
  })

  it('keeps showing the last reading while the management link is down, and says how old it is', async () => {
    const { blade } = await mount({ ...healthy(), reading_age_seconds: 200 })
    expect(blade.querySelector('[role=status]')?.textContent).toBe(
      '管理连接暂时中断，显示的是 3 分钟前的读数，恢复后自动更新'
    )
    expect(blade.querySelectorAll('[role=meter]').length).toBeGreaterThan(0)
    await cleanup()
    const current = await mount(healthy())
    expect(current.blade.textContent).not.toContain('管理连接')
  })

  it('offers the sync button only where the backend can read /usage', async () => {
    const old = await mount(relayFixture(), { syncSupported: false })
    expect(old.blade.querySelector('button[aria-label="同步额度"]')).toBeNull()
    await cleanup()
    const reading = healthy()
    reading.runtime.plan_usage!.sync.in_progress = true
    const { blade } = await mount(reading)
    const button = blade.querySelector<HTMLButtonElement>(
      'button[aria-label="同步额度"]'
    )!
    expect(button.disabled).toBe(true)
    expect(button.textContent).toBe('同步中')
    expect(blade.textContent).toContain('正在读取 /usage…')
  })

  it('holds every state-changing control while another action is in flight', async () => {
    const { blade } = await mount(healthy(), { busy: true })
    expect(
      blade.querySelector('button[role=switch]')?.hasAttribute('disabled')
    ).toBe(true)
    expect(
      blade.querySelector<HTMLButtonElement>('button[aria-label="同步额度"]')
        ?.disabled
    ).toBe(true)
  })
})

describe('usage caption', () => {
  const caption = (relay: NativeRelay) =>
    usageCaption(planUsageView(relay, NOW), NOW)

  it('says where the reading came from and how old it is', () => {
    expect(caption(healthy())).toBe('CLI /usage · 3 分钟前')
    expect(
      caption(
        healthy({
          plan_usage: planFixture([
            planWindow('five_hour', 12, NOW + HOUR, {
              source: 'turn',
              observed_at_ms: NOW - 20_000,
            }),
          ]),
        })
      )
    ).toBe('按轮次事件 · 刚刚')
  })

  it('says why there is no reading, and that the last sync failed', () => {
    expect(caption(relayFixture())).toBe('尚无额度读数')
    expect(
      caption(
        healthy({
          plan_usage: planFixture([], {
            sync: { last_error: 'usage_probe_timeout' },
          }),
        })
      )
    ).toBe('尚无额度读数 · 上次同步未完成')
    const stale = healthy({
      plan_usage: planFixture(
        [
          planWindow('five_hour', 42, NOW + HOUR, {
            observed_at_ms: NOW - 9 * DAY,
          }),
        ],
        { stale: true }
      ),
    })
    expect(caption(stale)).toBe('读数已过期 · 9 天前')
  })

  it('puts a read in progress before anything else', () => {
    const reading = healthy()
    reading.runtime.plan_usage!.sync.in_progress = true
    expect(caption(reading)).toBe('正在读取 /usage…')
  })
})
