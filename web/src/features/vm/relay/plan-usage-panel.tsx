import {
  Activity,
  CircleDashed,
  Globe,
  History,
  Loader2,
  SquareTerminal,
  type LucideIcon,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { fmtAgo, fmtClock } from './format'
import { PlanUsageMeter } from './plan-usage-meter'
import {
  PLAN_SOURCE_LABEL,
  planWindowLabel,
  syncErrorText,
  type PlanSource,
  type PlanUsageView,
} from './plan-usage-model'

const SOURCE_ICON: Record<PlanSource, LucideIcon> = {
  cli_usage: SquareTerminal,
  turn: Activity,
  browser: Globe,
}

const BADGE =
  'inline-flex h-5 shrink-0 items-center gap-1 rounded-[5px] px-1.5 text-[11px] leading-none whitespace-nowrap tabular-nums [&>svg]:size-3 [&>svg]:shrink-0'

/** 读数来源和新鲜度。过期用橙色加图标，不只靠颜色。 */
export function PlanFreshness({
  view,
  now,
}: {
  view: PlanUsageView
  now: number
}) {
  const age = fmtAgo(view.observedAtMs, now)
  const clock = fmtClock(view.observedAtMs)
  const title = clock ? `最新读数 ${clock}（北京）` : undefined
  if (view.sync?.in_progress)
    return (
      <span
        className={cn(BADGE, 'bg-select-surface text-select-fg')}
        title='正在通过原生 CLI 读取 /usage，约 8–20 秒'
      >
        <Loader2 className='animate-spin' aria-hidden='true' />
        同步中…
      </span>
    )
  if (view.freshness === 'empty')
    return (
      <span className={cn(BADGE, 'bg-foreground/[0.06] text-muted-foreground')}>
        <CircleDashed aria-hidden='true' />
        尚未读取
      </span>
    )
  if (view.freshness !== 'fresh')
    return (
      <span
        className={cn(BADGE, 'font-medium')}
        style={{
          color: 'var(--status-warn)',
          backgroundColor: 'var(--status-warn-bg)',
        }}
        title={title}
      >
        <History aria-hidden='true' />
        {view.freshness === 'stale' ? '已过期' : '部分待更新'}
        {age ? ` · ${age}` : ''}
      </span>
    )
  const Icon = view.source ? SOURCE_ICON[view.source] : CircleDashed
  return (
    <span
      className={cn(BADGE, 'bg-foreground/[0.06] text-muted-foreground')}
      title={title}
    >
      <Icon aria-hidden='true' />
      {view.source ? PLAN_SOURCE_LABEL[view.source] : '读数'}
      {age ? ` · ${age}` : ''}
    </span>
  )
}

/** 没有任何读数时仍然占位两行，「没有数据」和「0%」看起来不能一样。 */
function EmptyRows() {
  return (
    <>
      {(['five_hour', 'seven_day'] as const).map((key) => (
        <li key={key} className='grid gap-1'>
          <div className='flex items-baseline justify-between gap-2'>
            <span className='text-xs leading-5 font-medium text-muted-foreground'>
              {planWindowLabel(key, null)}
            </span>
            <span className='font-mono text-[13px] leading-5 text-[color:var(--text-tertiary)]'>
              —
            </span>
          </div>
          <div
            className='h-1.5 w-full rounded-full track-recessed'
            aria-hidden='true'
          />
        </li>
      ))}
    </>
  )
}

/**
 * 官方套餐窗口：同一账号所有成员、所有设备共用的 5H / 7D 百分比。
 * 与美元计量是两套口径，不放在一起比较。
 */
export function PlanUsagePanel({
  view,
  now,
}: {
  view: PlanUsageView
  now: number
}) {
  const sync = view.sync
  const error = syncErrorText(sync?.last_error)
  const failedAt = fmtAgo(sync?.last_attempt_at_ms ?? null, now)
  return (
    <section aria-label='ReClaude 官方套餐窗口' className='grid gap-2'>
      <h4 className='flex min-h-5 flex-wrap items-center justify-between gap-x-2 gap-y-1'>
        <span className='flex items-baseline gap-1.5'>
          <span className='text-[11.5px] font-medium tracking-wide text-muted-foreground'>
            套餐窗口
          </span>
          <span
            className='text-[11px] text-[color:var(--text-tertiary)]'
            title='同一账号在所有成员及设备上的消耗，不只来自 vm2api'
          >
            官方 · 全员
          </span>
        </span>
        <PlanFreshness view={view} now={now} />
      </h4>
      <ul className='grid gap-2'>
        {view.windows.length ? (
          view.windows.map((window) => (
            <PlanUsageMeter
              key={window.key}
              window={window}
              now={now}
              allStale={view.freshness === 'stale'}
            />
          ))
        ) : (
          <EmptyRows />
        )}
      </ul>
      {!view.windows.length ? (
        <p className='text-[11px] text-muted-foreground'>
          {view.origin === 'plan_usage'
            ? '还没有读到套餐窗口；可以点「同步额度」立即读取。'
            : '官方未提供 5H / 7D 百分比，显示为 —。'}
        </p>
      ) : null}
      {error && !sync?.in_progress ? (
        <p
          role='status'
          className='text-[11px] text-[color:var(--status-warn)]'
          title={sync?.last_error ?? undefined}
        >
          上次同步未完成：{error}
          {failedAt ? ` · ${failedAt}` : ''}
        </p>
      ) : null}
      {view.extraUsage ? (
        <p
          className='text-[11px] text-muted-foreground'
          title='官方 /usage 报告的额外用量（Extra usage）开关'
        >
          额外用量<span className='font-medium text-foreground'>已开启</span>
          ：超过 100% 后按量继续，不会因窗口用满而停。
        </p>
      ) : null}
    </section>
  )
}
