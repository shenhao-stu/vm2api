// @vitest-environment happy-dom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { toast } from 'sonner'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { relayPollMs, type NativeRelay } from './native-relay-state'
import { NativeRelays } from './native-relays'
import { seatActions } from './relay/seat-menu'
import { planFixture, planWindow, relayFixture } from './relay/test-fixtures'
import { onboardingKey, relayKey } from './use-relay-onboarding'

vi.mock('@/lib/api', () => ({ api: vi.fn(), isApiError: () => false }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)

const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
const endpoint = '/api/panel/native-relays'

let cleanup = async () => {}
afterEach(async () => {
  await cleanup()
  vi.clearAllMocks()
})

/** 读数相对真实时钟：组件里的「现在」来自 useNow。 */
function seat(patch: Partial<NativeRelay['runtime']> = {}) {
  const now = Date.now()
  return relayFixture({
    id: 'seat/a',
    runtime: {
      plan_usage: planFixture(
        [
          planWindow('five_hour', 42, now + 3_600_000, {
            observed_at_ms: now - 60_000,
          }),
        ],
        { sync: { last_attempt_at_ms: now - 60_000 } }
      ),
      ...patch,
    },
  })
}

async function mount(relay: NativeRelay, result: unknown = relay) {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { staleTime: Infinity, retry: false, gcTime: Infinity },
      mutations: { retry: false },
    },
  })
  qc.setQueryData(relayKey, { items: [relay] })
  qc.setQueryData(onboardingKey, { options: [], sessions: [], busy: false })
  vi.mocked(api).mockImplementation(async (path: string, init?: RequestInit) =>
    init?.method === 'POST'
      ? result
      : path.endsWith('/onboarding')
        ? { options: [], sessions: [], busy: false }
        : { items: [relay] }
  )
  const node = document.createElement('div')
  document.body.append(node)
  const root = createRoot(node)
  await act(async () =>
    root.render(
      <QueryClientProvider client={qc}>
        <NativeRelays enabled />
      </QueryClientProvider>
    )
  )
  cleanup = async () => {
    await act(async () => root.unmount())
    qc.clear()
    node.remove()
  }
  return node
}

const posts = () =>
  vi
    .mocked(api)
    .mock.calls.filter(([, init]) => init?.method === 'POST')
    .map(([path, init]) => ({
      path,
      init: init!,
      body: JSON.parse(String(init!.body)) as Record<string, unknown>,
    }))

const press = (node: ParentNode, selector: string) =>
  act(async () => node.querySelector<HTMLButtonElement>(selector)!.click())

/** 打开席位的「…」菜单，点其中一项。菜单内容渲染在 body 下。 */
async function choose(node: ParentNode, label: string) {
  const trigger = node.querySelector<HTMLButtonElement>(
    'button[aria-label^="更多操作"]'
  )!
  await act(async () => {
    trigger.dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 })
    )
  })
  const item = [...document.querySelectorAll('[role=menuitem]')].find(
    (row) => row.textContent === label
  ) as HTMLElement | undefined
  expect(item, `menu item ${label}`).toBeDefined()
  await act(async () => item!.click())
}

describe('native Relay actions', () => {
  it('posts sync_usage with nothing but a fresh UUID operation id', async () => {
    const node = await mount(seat())
    await press(node, 'button[aria-label="同步额度"]')
    await press(node, 'button[aria-label="同步额度"]')
    const sent = posts()
    expect(sent).toHaveLength(2)
    for (const { path, init, body } of sent) {
      expect(path).toBe(`${endpoint}/seat%2Fa/sync_usage`)
      expect(Object.keys(init)).toEqual(['method', 'body'])
      expect(init.method).toBe('POST')
      expect(Object.keys(body)).toEqual(['operation_id'])
      expect(body.operation_id).toMatch(UUID)
    }
    expect(sent[0].body.operation_id).not.toBe(sent[1].body.operation_id)
    expect(toast.success).toHaveBeenLastCalledWith('额度读数已同步')
  })

  it('does not claim a finished sync while the read is still running', async () => {
    const relay = seat()
    const running = seat()
    running.runtime.plan_usage!.sync.in_progress = true
    const node = await mount(relay, running)
    await press(node, 'button[aria-label="同步额度"]')
    expect(toast.success).toHaveBeenLastCalledWith(
      '已开始同步额度，读取完成后更新读数'
    )
  })

  it('reports a failed read as a failure, and an unknown reply without claiming a reading', async () => {
    const failed = seat()
    failed.runtime.plan_usage!.sync.last_error = 'usage_probe_timeout'
    let node = await mount(seat(), failed)
    await press(node, 'button[aria-label="同步额度"]')
    expect(toast.success).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenLastCalledWith(
      '额度同步未完成：读取超时。读数保持上一次的值。'
    )
    await cleanup()
    vi.clearAllMocks()
    node = await mount(seat(), { accepted: true })
    await press(node, 'button[aria-label="同步额度"]')
    expect(toast.success).toHaveBeenLastCalledWith(
      '已请求同步额度，读数稍后更新'
    )
  })

  it('keeps the other controls usable while a usage read is in flight', async () => {
    const node = await mount(seat())
    let finish = (_value: unknown) => {}
    vi.mocked(api).mockImplementation(
      async (path: string, init?: RequestInit) =>
        init?.method === 'POST'
          ? new Promise((resolve) => (finish = resolve))
          : path.endsWith('/onboarding')
            ? { options: [], sessions: [], busy: false }
            : { items: [seat()] }
    )
    await press(node, 'button[aria-label="同步额度"]')
    const button = node.querySelector<HTMLButtonElement>(
      'button[aria-label="同步额度"]'
    )!
    expect(button.disabled).toBe(true)
    expect(button.textContent).toBe('同步中')
    // 读 /usage 要十几秒，这期间仍然可以暂停调度或停止 Relay。
    expect(
      node.querySelector('button[role=switch]')?.hasAttribute('disabled')
    ).toBe(false)
    const actions = seatActions(seat(), {
      busy: false,
      syncing: true,
      syncSupported: true,
    })
    expect(actions.find((row) => row.key === 'stop')?.disabled).toBe(false)
    expect(actions.find((row) => row.key === 'sync')).toMatchObject({
      label: '同步中',
      disabled: true,
    })
    expect(posts()).toHaveLength(1)
    await act(async () => finish(seat()))
    expect(
      node.querySelector<HTMLButtonElement>('button[aria-label="同步额度"]')
        ?.disabled
    ).toBe(false)
  })

  it('polls every 5 s while a seat is reading usage and every 30 s otherwise', () => {
    const idle = seat()
    const reading = seat()
    reading.runtime.plan_usage!.sync.in_progress = true
    expect(relayPollMs([idle])).toBe(30000)
    expect(relayPollMs([idle, reading])).toBe(5000)
    expect(relayPollMs([relayFixture()])).toBe(30000)
    expect(relayPollMs([])).toBe(30000)
    expect(relayPollMs(undefined)).toBe(30000)
  })

  it('offers no sync on a backend without CLI usage sync', async () => {
    const node = await mount(relayFixture())
    expect(node.querySelector('button[aria-label="同步额度"]')).toBeNull()
    await choose(node, '查看日志')
    expect(
      [...document.querySelectorAll('[role=menuitem]')].some(
        (row) => row.textContent === '同步额度'
      )
    ).toBe(false)
    expect(document.querySelector('[role=dialog]')?.textContent).toContain(
      '诊断日志'
    )
    expect(posts()).toHaveLength(0)
  })

  it('pauses scheduling straight from the switch', async () => {
    const node = await mount(seat())
    await press(node, 'button[role=switch]')
    const sent = posts()
    expect(sent).toHaveLength(1)
    expect(sent[0].path).toBe(`${endpoint}/seat%2Fa/pause_schedule`)
    expect(sent[0].body.operation_id).toMatch(UUID)
    expect(toast.success).toHaveBeenLastCalledWith(
      '共享池调度已暂停，在途请求继续完成'
    )
  })

  it('asks before stopping and sends nothing until confirmed', async () => {
    const node = await mount(seat())
    await choose(node, '停止 Relay')
    expect(posts()).toHaveLength(0)
    const dialog = document.querySelector('[role=alertdialog]')!
    expect(dialog.textContent).toContain('停止此 Relay？')
    const confirm = [...dialog.querySelectorAll('button')].find(
      (item) => item.textContent === '停止 Relay'
    )!
    await act(async () => confirm.click())
    const sent = posts()
    expect(sent).toHaveLength(1)
    expect(sent[0].path).toBe(`${endpoint}/seat%2Fa/stop`)
    expect(Object.keys(sent[0].body)).toEqual(['operation_id'])
  })

  it('folds the seat cards away and keeps the pool summary', async () => {
    const node = await mount(seat())
    const grid = node.querySelector('#native-relay-seats')!
    expect(grid.hasAttribute('hidden')).toBe(false)
    await press(node, 'button[aria-controls="native-relay-seats"]')
    expect(grid.hasAttribute('hidden')).toBe(true)
    expect(node.querySelector('[aria-label="Relay 池概览"]')).not.toBeNull()
    expect(
      node
        .querySelector('button[aria-controls="native-relay-seats"]')
        ?.getAttribute('aria-expanded')
    ).toBe('false')
    await press(node, 'button[aria-controls="native-relay-seats"]')
    expect(grid.hasAttribute('hidden')).toBe(false)
  })
})
