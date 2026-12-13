import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import type { NativeRelay } from '../native-relay-state'
import { relayUsageModel } from '../relay-usage-model'
import { accountFacts } from './account-model'
import {
  fmtAgo,
  fmtClock,
  fmtCount,
  fmtDuration,
  fmtLatency,
  fmtMoney,
  fmtPercent,
} from './format'
import type { PerfView } from './perf-model'
import {
  PLAN_SOURCE_LABEL,
  syncErrorText,
  type PlanUsageView,
} from './plan-usage-model'

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className='grid gap-1'>
      <h5 className='text-[11px] font-medium tracking-wide text-muted-foreground'>
        {title}
      </h5>
      {children}
    </section>
  )
}

function Facts({
  rows,
  mono = false,
}: {
  rows: [string, ReactNode][]
  /** 标识符（ID、IP）用等宽；带中文的读数用正文字体。 */
  mono?: boolean
}) {
  return (
    <dl className='grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5'>
      {rows.map(([label, value]) => (
        <div key={label} className='contents'>
          <dt className='text-muted-foreground'>{label}</dt>
          <dd
            className={cn(
              'min-w-0 text-right break-words tabular-nums',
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

/** 用量条的表格版：每个窗口的原始读数、重置时间和读取时间。 */
function WindowTable({ view, now }: { view: PlanUsageView; now: number }) {
  return (
    <table className='w-full border-separate border-spacing-0 text-left'>
      <thead>
        <tr className='text-[11px] text-muted-foreground [&>th]:pb-0.5 [&>th]:font-normal'>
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
      <tbody className='font-mono tabular-nums'>
        {view.windows.map((window) => (
          <tr key={window.key} className='[&>td]:py-0.5 [&>td]:align-top'>
            <th scope='row' className='font-sans font-normal'>
              {window.label}
            </th>
            <td className='text-right'>
              {fmtPercent(window.lastPercent)}
              {window.state === 'fresh' ? null : (
                <span className='font-sans text-[color:var(--status-warn)]'>
                  {' '}
                  {WINDOW_STATE[window.state]}
                </span>
              )}
            </td>
            <td className='text-right'>
              {fmtClock(window.resetsAtMs) ??
                (window.state === 'reset_passed' ? '已过' : '—')}
            </td>
            <td
              className='text-right'
              title={
                window.source ? PLAN_SOURCE_LABEL[window.source] : undefined
              }
            >
              {fmtAgo(window.observedAtMs, now) ?? '—'}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export function SeatDetails({
  relay,
  org,
  plan,
  perf,
  now,
}: {
  relay: NativeRelay
  /** 组织号只在接入记录里有；接入超过一天的席位读不到。 */
  org?: number
  plan: PlanUsageView
  perf: PerfView | null
  now: number
}) {
  const { quota } = relayUsageModel(relay, now)
  const sync = plan.sync
  const guard = relay.guard
  return (
    <div className='mt-2.5 grid gap-3 text-xs'>
      <Block title='身份'>
        <Facts
          mono
          rows={[
            ['节点', relay.node],
            ['设备', String(relay.binding)],
            ['Sub 账号', String(relay.sub_account)],
            ...(org == null
              ? []
              : ([['组织', String(org)]] as [string, ReactNode][])),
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
      <Block title='模型'>
        <p className='font-mono break-words'>{relay.models.join(' · ')}</p>
      </Block>
      {plan.windows.length ? (
        <Block title='套餐窗口读数'>
          <WindowTable view={plan} now={now} />
        </Block>
      ) : null}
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
        <Block title='性能明细'>
          <Facts
            rows={[
              ['首段文本 p50', fmtLatency(perf.firstTextP50)],
              ['提示词 token', fmtCount(perf.inputTokens)],
              ['输出 token', fmtCount(perf.outputTokens)],
              [
                '请求',
                `${fmtCount(perf.requests)}（成功 ${fmtCount(perf.succeeded)} · 失败 ${fmtCount(perf.failed)}）`,
              ],
              ...perf.errors.map<[string, ReactNode]>((row) => [
                row.code,
                `×${row.count}`,
              ]),
            ]}
          />
        </Block>
      ) : null}
      <div className='grid gap-1 text-muted-foreground'>
        {quota ? (
          <p>
            套餐已用 {fmtMoney(quota.used_usd)} / {fmtMoney(quota.quota_usd)}，
            {quota.resets_at_ms
              ? `重置 ${fmtClock(quota.resets_at_ms)}`
              : '重置待定'}
            。同步 {fmtClock(quota.observed_at_ms)}（北京）
          </p>
        ) : null}
        <p>
          套餐窗口是官方读数，包含同账号其他成员及设备；本 Relay
          只统计经它完成的已记价请求。
        </p>
        <p>
          近5H / 近7D 是滚动用量，不能与官方重置窗口直接相减。同步额度只读取
          /usage，不发模型请求，不消耗额度。
        </p>
      </div>
    </div>
  )
}
