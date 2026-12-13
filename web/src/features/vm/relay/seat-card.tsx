import type { ReactNode } from 'react'
import {
  Info,
  Loader2,
  Play,
  RefreshCw,
  ScrollText,
  Shuffle,
  Square,
  type LucideIcon,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { StatusGlyph, StatusMark } from '@/components/status-mark'
import { RELAY_CARD } from '../native-relay-onboarding'
import {
  activeModelCooldowns,
  canResumeSchedule,
  canSyncUsage,
  relayRunning,
  relayTone,
  scheduleLabel,
  scheduleResetAt,
  supportsUsageSync,
  type NativeRelay,
} from '../native-relay-state'
import { planBadge } from './account-model'
import { fmtClock, fmtDuration, fmtHourMinute } from './format'
import { healthChecks, seatNotices } from './health-model'
import { capacityView, perfView } from './perf-model'
import { PerfPanel } from './perf-tiles'
import { planUsageView } from './plan-usage-model'
import { PlanUsagePanel } from './plan-usage-panel'
import { SeatDetails } from './seat-details'
import { SeatLedger } from './seat-ledger'

/** 需要留意的状态在卡片左沿加一道色标；正常运行的卡片保持安静。 */
const EDGE: Record<string, string | undefined> = {
  caution: 'var(--status-caution-solid)',
  warn: 'var(--status-warn-solid)',
  bad: 'var(--status-bad-solid)',
  off: 'color-mix(in oklch, var(--status-none) 55%, transparent)',
  none: 'color-mix(in oklch, var(--status-none) 55%, transparent)',
}

const NOTICE_COLOR: Record<string, string> = {
  caution: 'var(--status-caution)',
  warn: 'var(--status-warn)',
  bad: 'var(--status-bad)',
  info: 'var(--select-fg)',
  none: 'var(--status-none)',
}
const NOTICE_BG: Record<string, string> = {
  caution: 'var(--status-caution-bg)',
  warn: 'var(--status-warn-bg)',
  bad: 'var(--status-bad-bg)',
  info: 'var(--select-surface)',
  none: 'var(--status-none-bg)',
}

function Action({
  icon: Icon,
  label,
  children,
  spinning = false,
  ...props
}: {
  icon: LucideIcon
  /** 完整的动作名，读屏和悬停提示用；按钮上只写短词。 */
  label: string
  children: ReactNode
  spinning?: boolean
  disabled?: boolean
  title?: string
  onClick: () => void
}) {
  return (
    <Button
      size='sm'
      variant='outline'
      aria-label={label}
      className='h-7 gap-1 px-2 text-xs has-[>svg]:px-2 [&_svg]:size-3.5!'
      {...props}
    >
      {spinning ? (
        <Loader2 className='animate-spin' aria-hidden='true' />
      ) : (
        <Icon aria-hidden='true' />
      )}
      {children}
    </Button>
  )
}

function Identity({ relay, org }: { relay: NativeRelay; org?: number }) {
  const facts: [string, string | number][] = [
    ['设备', relay.binding],
    ['Sub', relay.sub_account],
    ...(org == null ? [] : ([['组织', org]] as [string, number][])),
  ]
  return (
    <p className='flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px] leading-4 text-muted-foreground'>
      <span>{relay.node} · 原生</span>
      {facts.map(([label, value]) => (
        <span key={label}>
          {label}{' '}
          <span className='font-mono text-foreground/80 tabular-nums'>
            {value}
          </span>
        </span>
      ))}
      <span className='font-mono tabular-nums' title='锁定的出口 IP'>
        {relay.guard.expected_ip}
      </span>
    </p>
  )
}

function Health({ relay }: { relay: NativeRelay }) {
  return (
    <ul
      aria-label='健康检查'
      className='flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] leading-4'
    >
      {healthChecks(relay).map((check) => (
        <li
          key={check.key}
          className='inline-flex items-center gap-1'
          title={check.detail ?? check.text}
        >
          <StatusGlyph cls={check.cls} />
          <span
            className={cn(
              check.cls === 'ok' || check.cls === 'none'
                ? 'text-muted-foreground'
                : 'font-medium'
            )}
            style={
              check.cls === 'warn' || check.cls === 'bad'
                ? { color: `var(--status-${check.cls})` }
                : undefined
            }
          >
            <span className='sr-only'>{check.text}</span>
            <span aria-hidden='true'>
              {check.cls === 'ok' ? check.label : check.text}
            </span>
          </span>
        </li>
      ))}
    </ul>
  )
}

export type SeatCardProps = {
  relay: NativeRelay
  now: number
  /** 组织号来自接入记录，读不到时不显示。 */
  org?: number
  /** 有管理操作在进行：所有会改状态的控件先停用，避免并发下发。 */
  busy: boolean
  /** 这个席位的「同步额度」正在请求中。 */
  syncing: boolean
  /**
   * 管理端支持「同步额度」。连不上的席位只有占位数据，自己看不出支不支持，
   * 靠它决定是否照样摆出（停用的）按钮。
   */
  syncSupported?: boolean
  onSchedule: (enabled: boolean) => void
  onSync: () => void
  onLogs: () => void
  onStart: () => void
  onStop: () => void
}

/**
 * 一个 ReClaude 席位。自上而下：身份与状态 → 套餐窗口 → 性能与容量 →
 * 美元计量 → 调度与操作。每一块只读自己的字段，后端没给的块自己收起或说明。
 */
export function SeatCard({
  relay,
  now,
  org,
  busy,
  syncing,
  syncSupported = false,
  onSchedule,
  onSync,
  onLogs,
  onStart,
  onStop,
}: SeatCardProps) {
  const tone = relayTone(relay, now)
  const plan = planUsageView(relay, now)
  const perf = perfView(relay)
  const capacity = capacityView(relay)
  const schedule = scheduleLabel(relay, now)
  const resetAt = scheduleResetAt(relay, now)
  const cooldowns = activeModelCooldowns(relay, now)
  const notices = seatNotices(relay, now)
  const edge = EDGE[tone.cls]
  const badge = planBadge(relay)
  const syncPending = syncing || !!plan.sync?.in_progress
  const showSync =
    supportsUsageSync(relay) ||
    (relay.management_unavailable === true && syncSupported)
  return (
    <article
      className={cn(RELAY_CARD, '@container gap-3 overflow-hidden')}
      aria-label={`${relay.name} · ${tone.text}`}
    >
      {edge ? (
        <span
          aria-hidden='true'
          className='absolute inset-y-0 left-0 w-[3px]'
          style={{ backgroundColor: edge }}
        />
      ) : null}
      <header className='grid gap-1.5'>
        <div className='flex items-center justify-between gap-2'>
          <div className='flex min-w-0 items-center gap-1.5'>
            <h3
              className='truncate text-[13px] leading-5 font-semibold'
              title={relay.name}
            >
              {relay.name}
            </h3>
            {badge ? (
              <span
                title='原生 CLI 报告的订阅与档位'
                className={cn(
                  'inline-flex h-[18px] shrink-0 items-center rounded-[5px] px-1.5 text-[10.5px] leading-none font-semibold whitespace-nowrap',
                  badge.tone === 'max'
                    ? 'bg-[color:var(--tier-max-badge-bg)] text-[color:var(--tier-max-fg)]'
                    : 'bg-foreground/[0.06] text-muted-foreground'
                )}
              >
                {badge.label}
              </span>
            ) : null}
          </div>
          <StatusMark tone={tone} variant='pill' />
        </div>
        <Identity relay={relay} org={org} />
        <Health relay={relay} />
      </header>

      {notices.length ? (
        <ul className='grid gap-1'>
          {notices.map((notice) => (
            <li
              key={notice.key}
              role='status'
              title={notice.hint}
              className='flex items-start gap-1.5 rounded-md px-2 py-1.5 text-[11.5px] leading-4 font-medium'
              style={{
                color: NOTICE_COLOR[notice.cls],
                backgroundColor: NOTICE_BG[notice.cls],
              }}
            >
              {notice.key === 'upstream_swap' ? (
                <Shuffle
                  aria-hidden='true'
                  className='mt-px size-3.5 shrink-0'
                />
              ) : notice.key === 'upstream_swap_cleared' ? (
                <Info aria-hidden='true' className='mt-px size-3.5 shrink-0' />
              ) : null}
              <span className='min-w-0'>{notice.text}</span>
            </li>
          ))}
        </ul>
      ) : null}

      {relay.management_unavailable ? (
        // 管理端连不上时只有配置里的几项是真的，不摆一排空的读数出来。
        <dl className='hairline-t grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 pt-2.5 text-xs'>
          <dt className='text-muted-foreground'>执行槽位上限</dt>
          <dd className='text-right font-mono tabular-nums'>
            {relay.concurrency}
          </dd>
          <dt className='text-muted-foreground'>模型</dt>
          <dd className='text-right font-mono break-words'>
            {relay.models.join(' · ')}
          </dd>
        </dl>
      ) : (
        <>
          <div className='hairline-t pt-2.5'>
            <PlanUsagePanel view={plan} now={now} />
          </div>
          <div className='hairline-t pt-2.5'>
            <PerfPanel
              perf={perf}
              capacity={capacity}
              reported={'performance' in relay.runtime}
            />
          </div>
          <div className='hairline-t pt-2.5'>
            <SeatLedger relay={relay} now={now} />
          </div>
        </>
      )}

      <div className='hairline-t mt-auto grid gap-2 pt-2.5'>
        <div className='flex min-h-6 items-center justify-between gap-2'>
          <p
            className='min-w-0 truncate text-xs'
            title={fmtClock(resetAt) ?? undefined}
          >
            <label
              htmlFor={`schedule-${relay.id}`}
              className='text-muted-foreground'
              title='共享池新请求调度；不会中断在途请求或解除额度冷却'
            >
              共享调度
            </label>{' '}
            <span className='font-medium'>{schedule}</span>
            <span className='text-muted-foreground'>
              {relay.sub.schedulable && resetAt
                ? ` · ${fmtDuration(resetAt - now)}后到期`
                : ' · 在途请求不受影响'}
            </span>
          </p>
          <Switch
            id={`schedule-${relay.id}`}
            aria-label={`${relay.name} · 共享池调度`}
            checked={relay.sub.schedulable === true}
            disabled={
              busy ||
              relay.management_unavailable ||
              relay.sub.schedulable == null ||
              (!relay.sub.schedulable && !canResumeSchedule(relay))
            }
            onCheckedChange={onSchedule}
          />
        </div>
        {cooldowns.length ? (
          <ul className='grid gap-0.5'>
            {cooldowns.map((row) => {
              const until = Date.parse(row.reset_at)
              return (
                <li
                  key={row.model}
                  className='flex items-center gap-1.5 text-[11px] leading-4'
                  title={`${fmtClock(until)}（北京）`}
                >
                  <StatusGlyph cls='caution' />
                  <span className='min-w-0 truncate'>
                    <span className='font-mono'>{row.model}</span>
                    <span className='text-muted-foreground'>
                      {' '}
                      额度冷却至 {fmtHourMinute(until)}（
                      {fmtDuration(until - now)}后）
                    </span>
                  </span>
                </li>
              )
            })}
          </ul>
        ) : null}
        <div className='flex flex-wrap items-center gap-1.5'>
          {showSync ? (
            <Action
              icon={RefreshCw}
              label='同步额度'
              spinning={syncPending}
              disabled={busy || syncing || !canSyncUsage(relay)}
              title={
                relay.management_unavailable
                  ? '管理连接不可用，暂时不能同步额度'
                  : relayRunning(relay)
                    ? '立即通过原生 CLI 读取 /usage，约 8–20 秒；不发模型请求，不消耗额度'
                    : 'Relay 没有在运行，暂时读不了 /usage'
              }
              onClick={onSync}
            >
              {syncPending ? '同步中' : '同步额度'}
            </Action>
          ) : null}
          <Action icon={ScrollText} label='查看日志' onClick={onLogs}>
            日志
          </Action>
          <span className='ms-auto flex items-center gap-1.5'>
            <Action
              icon={Play}
              label='启动 Relay'
              disabled={
                busy ||
                relay.sub.shared_policy_matches === false ||
                relay.authorization_latched ||
                !relay.guard.ready ||
                relay.runtime.revoked ||
                relay.runtime.auth_latched ||
                !!relay.runtime.failed_checks.length
              }
              onClick={onStart}
            >
              启动
            </Action>
            <Action
              icon={Square}
              label='停止 Relay'
              disabled={
                busy || (!relay.runtime.http_active && !relay.sub.schedulable)
              }
              onClick={onStop}
            >
              停止
            </Action>
          </span>
        </div>
      </div>

      <details className='group hairline-t pt-2 text-xs'>
        <summary className='cursor-pointer rounded-sm text-muted-foreground select-none hover:text-foreground'>
          详情
          <span className='group-open:hidden'>：模型、读数明细与同步记录</span>
        </summary>
        <SeatDetails
          relay={relay}
          org={org}
          plan={plan}
          perf={perf}
          now={now}
        />
      </details>
    </article>
  )
}
