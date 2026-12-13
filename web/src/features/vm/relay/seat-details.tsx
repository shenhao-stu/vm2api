import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { StatusGlyph, StatusMark } from '@/components/status-mark'
import {
  activeModelCooldowns,
  relayTone,
  scheduleLabel,
  scheduleResetAt,
  type NativeRelay,
} from '../native-relay-state'
import { relayUsageModel } from '../relay-usage-model'
import { accountFacts, planBadge } from './account-model'
import {
  fmtAgo,
  fmtClock,
  fmtCount,
  fmtDuration,
  fmtLatency,
  fmtMoney,
  fmtPercent,
  fmtRatio,
  fmtWindow,
} from './format'
import { healthChecks, seatNotices } from './health-model'
import { capacityView, FIRST_EVENT_HINT, perfView } from './perf-model'
import {
  PLAN_SOURCE_LABEL,
  planUsageView,
  syncErrorText,
  type PlanUsageView,
} from './plan-usage-model'

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className='grid content-start gap-1.5'>
      <h3 className='m-0 text-xs font-medium text-muted-foreground'>{title}</h3>
      {children}
    </section>
  )
}

type Row = [label: string, value: ReactNode, hint?: string]

function Facts({
  rows,
  mono = false,
}: {
  rows: Row[]
  /** 标识符（ID、IP）用等宽；带中文的读数用正文字体。 */
  mono?: boolean
}) {
  return (
    <dl className='m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-xs'>
      {rows.map(([label, value, hint]) => (
        <div key={label} className='contents' title={hint}>
          <dt className='text-muted-foreground'>{label}</dt>
          <dd
            className={cn(
              'm-0 min-w-0 text-right break-words tabular-nums',
              mono && 'font-mono'
            )}
          >
            {value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

const WINDOW_STATE = {
  fresh: '当前',
  stale: '已过期',
  reset_passed: '已过重置',
  missing: '无读数',
} as const

/** 额度条的表格版：每个窗口最后一次读到的值、重置时间、读取时间和来源。 */
function WindowTable({ view, now }: { view: PlanUsageView; now: number }) {
  return (
    <table className='w-full border-separate border-spacing-0 text-left text-xs'>
      <thead>
        <tr className='text-[11px] text-muted-foreground [&>th]:pb-1 [&>th]:font-normal'>
          <th scope='col'>窗口</th>
          <th scope='col' className='text-right'>
            读数
          </th>
          <th scope='col' className='text-right'>
            重置（北京）
          </th>
          <th scope='col' className='text-right'>
            读取
          </th>
        </tr>
      </thead>
      <tbody className='tabular-nums'>
        {view.windows.map((window) => (
          <tr key={window.key} className='[&>td]:py-0.5 [&>td]:align-top'>
            <th scope='row' className='py-0.5 font-normal'>
              {window.label}
            </th>
            <td className='text-right font-mono'>
              {fmtPercent(window.lastPercent)}
              {window.state === 'fresh' ? null : (
                <span className='font-sans text-muted-foreground'>
                  {' '}
                  {WINDOW_STATE[window.state]}
                </span>
              )}
            </td>
            <td className='text-right font-mono'>
              {fmtClock(window.resetsAtMs) ??
                (window.state === 'reset_passed' ? '已过' : '—')}
            </td>
            <td className='text-right'>
              {fmtAgo(window.observedAtMs, now) ?? '—'}
              {window.source ? (
                <span className='text-muted-foreground'>
                  {' '}
                  · {PLAN_SOURCE_LABEL[window.source]}
                </span>
              ) : null}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

/** 详情正文。刀片上放不下的东西都在这里：检查项、读数明细、同步记录、失败原因、模型。 */
export function SeatDetails({
  relay,
  org,
  now,
}: {
  relay: NativeRelay
  /** 组织号只在接入记录里有；接入超过一天的席位读不到。 */
  org?: number
  now: number
}) {
  const plan = planUsageView(relay, now)
  const perf = perfView(relay)
  const capacity = capacityView(relay)
  const { quota, quotaStale, seat, rows } = relayUsageModel(relay, now)
  const notices = seatNotices(relay, now)
  const sync = plan.sync
  const guard = relay.guard
  const resetAt = scheduleResetAt(relay, now)
  const cooldowns = activeModelCooldowns(relay, now)
  const unreachable = relay.management_unavailable === true
  return (
    <div className='grid gap-5'>
      {notices.length ? (
        <ul className='m-0 grid list-none gap-1 p-0 text-xs'>
          {notices.map((notice) => (
            <li key={notice.key} className='flex items-start gap-1.5'>
              <StatusGlyph
                cls={notice.cls === 'info' ? 'none' : notice.cls}
                className='mt-0.5'
              />
              <span>
                {notice.text}
                {notice.hint ? (
                  <span className='text-muted-foreground'>
                    {' '}
                    · {notice.hint}
                  </span>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
      ) : null}

      <div className='grid gap-x-8 gap-y-5 sm:grid-cols-2'>
        <Block title='身份'>
          <Facts
            mono
            rows={[
              ['节点', relay.node],
              ['设备', String(relay.binding)],
              ['Sub 账号', String(relay.sub_account)],
              ...(org == null ? [] : ([['组织', String(org)]] as Row[])),
              ...accountFacts(relay),
              ['Relay ID', relay.id],
              [
                '锁定出口',
                guard.observed_ip && guard.observed_ip !== guard.expected_ip
                  ? `${guard.expected_ip}（实测 ${guard.observed_ip}）`
                  : guard.expected_ip,
              ],
            ]}
          />
        </Block>

        <Block title='健康检查'>
          <ul className='m-0 grid list-none gap-1 p-0 text-xs'>
            {healthChecks(relay).map((check) => (
              <li key={check.key} className='flex items-start gap-1.5'>
                <StatusGlyph cls={check.cls} className='mt-0.5' />
                <span className='min-w-0'>
                  {check.text}
                  {check.detail ? (
                    <span className='break-words text-muted-foreground'>
                      {' '}
                      · {check.detail}
                    </span>
                  ) : null}
                </span>
              </li>
            ))}
          </ul>
        </Block>

        {unreachable ? null : (
          <Block title='调度与容量'>
            <Facts
              rows={[
                [
                  '共享池调度',
                  `${scheduleLabel(relay, now)}${relay.sub.schedulable && resetAt ? `，${fmtDuration(resetAt - now)}后到期` : ''}`,
                ],
                ...cooldowns.map<Row>((row) => [
                  row.model,
                  `冷却至 ${fmtClock(Date.parse(row.reset_at))}`,
                ]),
                [
                  '在途 / 执行槽位',
                  `${capacity.active ?? '—'} / ${capacity.slots}`,
                ],
                ...(capacity.pool
                  ? ([
                      [
                        '常驻会话',
                        `${capacity.pool.resident} / ${capacity.pool.capacity}`,
                      ],
                      ['忙碌', fmtCount(capacity.pool.busy)],
                      ['预热待用', fmtCount(capacity.pool.prepared)],
                      ['等待工具结果', fmtCount(capacity.pool.pendingTools)],
                    ] as Row[])
                  : []),
              ]}
            />
          </Block>
        )}

        {unreachable ? null : (
          <Block title='本 Relay 计量（滚动统计）'>
            <Facts
              rows={[
                ...rows.map<Row>(({ label, value }) => [
                  label,
                  <span className='font-mono'>{fmtMoney(value)}</span>,
                ]),
                ...(relay.usage?.unpriced_requests
                  ? ([
                      ['缺少计价', `${relay.usage.unpriced_requests} 条未计入`],
                    ] as Row[])
                  : []),
                ...(quota
                  ? ([
                      [
                        `套餐美元额度${quotaStale ? '（待更新）' : ''}`,
                        <span className='font-mono'>
                          {fmtMoney(quota.used_usd)} /{' '}
                          {fmtMoney(quota.quota_usd)}
                        </span>,
                        `${quota.resets_at_ms ? `重置 ${fmtClock(quota.resets_at_ms)}` : '重置待定'}；同步 ${fmtClock(quota.observed_at_ms)}（北京）`,
                      ],
                    ] as Row[])
                  : []),
                ...(seat
                  ? ([
                      [
                        `调度依据（${seat.source === 'estimated' ? '估算' : '官方'}）`,
                        <span className='font-mono'>
                          {fmtMoney(seat.used_usd)} / {fmtMoney(seat.quota_usd)}{' '}
                          · 余 {Math.max(0, Math.round(seat.remaining * 100))}%
                        </span>,
                        seat.source === 'estimated'
                          ? '官方读数已过期：在上次读数上叠加本 Relay 之后的计量，看不到同席位其他设备的消耗'
                          : '管理端按这个数自动暂停 / 恢复调度',
                      ],
                    ] as Row[])
                  : []),
              ]}
            />
          </Block>
        )}
      </div>

      {plan.windows.length ? (
        <Block title='套餐窗口读数（官方 · 全员）'>
          <WindowTable view={plan} now={now} />
          {plan.extraUsage ? (
            <p className='m-0 text-xs text-muted-foreground'>
              额外用量已开启：超过 100% 后按量继续，不会因窗口用满而停。
            </p>
          ) : null}
        </Block>
      ) : null}

      <div className='grid gap-x-8 gap-y-5 sm:grid-cols-2'>
        {sync ? (
          <Block title='额度同步'>
            <Facts
              rows={[
                [
                  '自动同步',
                  sync.interval_seconds > 0
                    ? `每 ${fmtDuration(sync.interval_seconds * 1000).replace(/^(\d+)分钟$/, '$1 分钟')}`
                    : '未开启',
                ],
                ['上次尝试', fmtClock(sync.last_attempt_at_ms) ?? '—'],
                ['上次成功', fmtClock(sync.last_success_at_ms) ?? '—'],
                ['上次耗时', fmtLatency(sync.last_duration_ms)],
                [
                  '上次结果',
                  sync.in_progress
                    ? '同步中'
                    : sync.last_error
                      ? `${syncErrorText(sync.last_error)}（${sync.last_error}）`
                      : sync.last_success_at_ms
                        ? '成功'
                        : '—',
                ],
              ]}
            />
          </Block>
        ) : null}

        {perf ? (
          <Block title={`性能 · ${fmtWindow(perf.windowSeconds)}`}>
            <Facts
              rows={[
                [
                  '请求',
                  `${fmtCount(perf.requests)}（成功 ${fmtCount(perf.succeeded)} · 失败 ${fmtCount(perf.failed)}）`,
                ],
                ['成功率', fmtRatio(perf.successRatio, 1)],
                [
                  '首包 p50 / p90',
                  `${fmtLatency(perf.firstEventP50)} / ${fmtLatency(perf.firstEventP90)}`,
                  FIRST_EVENT_HINT,
                ],
                [
                  '首段文本 p50',
                  fmtLatency(perf.firstTextP50),
                  '首段可见文本，含模型思考',
                ],
                ['缓存命中', fmtRatio(perf.cacheReadRatio)],
                [
                  '冷启动',
                  `${fmtRatio(perf.coldStartRatio)}${perf.coldStarts == null ? '' : `（${fmtCount(perf.coldStarts)} 次新起 CLI）`}`,
                ],
                [
                  '提示词 / 输出 token',
                  `${fmtCount(perf.inputTokens)} / ${fmtCount(perf.outputTokens)}`,
                ],
                ...perf.errors.map<Row>((row) => [
                  row.code,
                  <span className='font-mono'>×{row.count}</span>,
                ]),
              ]}
            />
          </Block>
        ) : null}
      </div>

      <Block title='模型'>
        <p className='m-0 font-mono text-xs break-words'>
          {relay.models.join(' · ')}
        </p>
      </Block>

      <p className='m-0 text-xs text-muted-foreground'>
        套餐窗口是官方读数，包含同账号其他成员及设备；近5H / 近7D 是本 Relay
        的滚动用量，两者边界不同，不能直接相减。同步额度只读取
        /usage，不发模型请求，不消耗额度。
      </p>
    </div>
  )
}

export function SeatDetailsDialog({
  relay,
  org,
  now,
  onClose,
}: {
  /** null 时对话框关闭。 */
  relay: NativeRelay | null
  org?: number
  now: number
  onClose: () => void
}) {
  const badge = relay ? planBadge(relay) : null
  return (
    <Dialog open={!!relay} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className='max-h-[88vh] overflow-y-auto sm:max-w-2xl'>
        <DialogHeader>
          <DialogTitle>{relay?.name}</DialogTitle>
          <DialogDescription asChild>
            <div className='flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground'>
              {relay ? <StatusMark tone={relayTone(relay, now)} /> : null}
              {badge ? <span>{badge.label}</span> : null}
              <span>席位详情</span>
            </div>
          </DialogDescription>
        </DialogHeader>
        {relay ? <SeatDetails relay={relay} org={org} now={now} /> : null}
      </DialogContent>
    </Dialog>
  )
}
