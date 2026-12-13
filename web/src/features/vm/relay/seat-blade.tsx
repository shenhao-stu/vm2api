import { type KeyboardEvent, type ReactNode } from 'react'
import { Info, RefreshCw, Shuffle, TriangleAlert } from 'lucide-react'
import { tierSkin } from '@/lib/tier-visual'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { StatusMark } from '@/components/status-mark'
import {
  activeModelCooldowns,
  canResumeSchedule,
  canSyncUsage,
  relayAvailability,
  relayTone,
  scheduleLabel,
  scheduleResetAt,
  type NativeRelay,
} from '../native-relay-state'
import { QuotaWindowRow } from '../quota-window-row'
import { relayUsageModel } from '../relay-usage-model'
import { LedgerRows } from '../usage-windows'
import {
  BLADE_FOOTER,
  BLADE_STATE_CLASS,
  BLADE_SURFACE,
  CapacityBar,
  TierChip,
  tierVars,
} from '../vm-rack-blade'
import { planBadge } from './account-model'
import {
  fmtAgo,
  fmtClock,
  fmtDuration,
  fmtHourMinute,
  fmtLatency,
  fmtMoney,
  fmtRatio,
  fmtResetIn,
  fmtWindow,
} from './format'
import { failingChecks, seatNotice, type SeatNotice } from './health-model'
import {
  capacityView,
  FIRST_EVENT_HINT,
  perfView,
  successLevel,
  type PerfView,
} from './perf-model'
import {
  PLAN_SOURCE_LABEL,
  planUsageView,
  syncErrorText,
  type PlanUsageView,
  type PlanWindowView,
} from './plan-usage-model'
import {
  SeatMenu,
  seatActions,
  showsUsageSync,
  syncTitle,
  type SeatActionKey,
} from './seat-menu'

const MUTED = 'text-[color:var(--text-tertiary)]'

/** 名字下面的一行身份：Sub 账号 · 设备 · 锁定出口，等宽小字。 */
function Facts({ relay }: { relay: NativeRelay }) {
  return (
    <p
      className='truncate font-mono text-[11.5px] text-muted-foreground tabular-nums'
      title={`Sub 账号 ${relay.sub_account} · 设备 ${relay.binding} · 锁定出口 ${relay.guard.expected_ip}`}
    >
      Sub {relay.sub_account}
      <span className={MUTED}> · </span>设备 {relay.binding}
      <span className={MUTED}> · </span>
      {relay.guard.expected_ip}
    </p>
  )
}

/** 状态后面跟的补充：冷却到什么时候、哪个模型在冷却。 */
function scheduleNote(relay: NativeRelay, now: number): string | null {
  if (relay.management_unavailable || !relay.sub.schedulable) return null
  const resetAt = scheduleResetAt(relay, now)
  if (resetAt) return `${fmtDuration(resetAt - now)}后到期`
  const cooldowns = activeModelCooldowns(relay, now)
  if (!cooldowns.length) return null
  return cooldowns
    .map((row) => `${row.model} 至 ${fmtHourMinute(Date.parse(row.reset_at))}`)
    .join('，')
}

/**
 * 整张刀片上唯一带状态色的一行：形状 + 状态名。全部正常时只有「● 运行中」；
 * 有检查没过就在后面点名，不摆一排绿点。
 */
function StateLine({ relay, now }: { relay: NativeRelay; now: number }) {
  const failing = failingChecks(relay)
  const note = scheduleNote(relay, now)
  const detail = [...failing.map((check) => check.text), note].filter(Boolean)
  return (
    <p className='flex min-w-0 items-center gap-2 text-[11.5px] leading-5'>
      <StatusMark tone={relayTone(relay, now)} className='shrink-0 px-0' />
      {detail.length ? (
        <span
          className='min-w-0 truncate text-muted-foreground'
          title={[
            ...failing.map((check) =>
              check.detail ? `${check.text}：${check.detail}` : check.text
            ),
            note,
          ]
            .filter(Boolean)
            .join('\n')}
        >
          {detail.join(' · ')}
        </span>
      ) : null}
    </p>
  )
}

const NOTICE_ICON_COLOR: Record<SeatNotice['cls'], string> = {
  caution: 'text-[color:var(--status-caution)]',
  warn: 'text-[color:var(--status-warn)]',
  bad: 'text-[color:var(--status-bad)]',
  info: 'text-muted-foreground',
  none: 'text-muted-foreground',
}

/** 一条说明，正文色的字加一个带颜色的小图标；不铺底色。 */
function NoticeLine({
  notice,
  state,
}: {
  notice: SeatNotice
  /** 上一行的状态名；说明以它开头时不再重复一遍。 */
  state: string
}) {
  const prefix = `${state} · `
  const text = notice.text.startsWith(prefix)
    ? notice.text.slice(prefix.length)
    : notice.text
  const Icon =
    notice.key === 'upstream_swap'
      ? Shuffle
      : notice.cls === 'info' || notice.cls === 'none'
        ? Info
        : TriangleAlert
  return (
    <p
      role='status'
      title={notice.hint}
      className='flex min-w-0 items-start gap-1.5 text-[11.5px] leading-4 text-muted-foreground'
    >
      <Icon
        aria-hidden='true'
        className={cn('mt-0.5 size-3 shrink-0', NOTICE_ICON_COLOR[notice.cls])}
      />
      <span className='min-w-0'>{text}</span>
    </p>
  )
}

/** 额度条那一行右边的说明：还有多久重置，或者这一行为什么没有数。 */
function resetText(window: PlanWindowView, now: number): string | null {
  if (window.usedPercent == null) return '待新读数'
  if (window.idle) return '窗口未开启'
  return fmtResetIn(window.resetsAtMs, now)
}

/** 额度条下面唯一的一句说明：读数从哪来、多久以前，或者为什么没有读数。 */
export function usageCaption(view: PlanUsageView, now: number): string {
  if (view.sync?.in_progress) return '正在读取 /usage…'
  const age = fmtAgo(view.observedAtMs, now)
  const dated = (text: string) => (age ? `${text} · ${age}` : text)
  const failed = view.sync?.last_error ? ' · 上次同步未完成' : ''
  if (view.freshness === 'empty') return `尚无额度读数${failed}`
  if (view.freshness === 'stale') return `${dated('读数已过期')}${failed}`
  if (view.freshness === 'partial') return `${dated('部分待更新')}${failed}`
  return dated(view.source ? PLAN_SOURCE_LABEL[view.source] : '读数') + failed
}

function captionHint(view: PlanUsageView): string | undefined {
  const error = syncErrorText(view.sync?.last_error)
  return (
    [
      view.observedAtMs
        ? `最新读数 ${fmtClock(view.observedAtMs)}（北京）`
        : null,
      error && !view.sync?.in_progress ? `上次同步未完成：${error}` : null,
      view.extraUsage ? '额外用量已开启：超过 100% 后按量继续' : null,
      '官方套餐窗口，同一账号的所有成员和设备共用',
    ]
      .filter(Boolean)
      .join('\n') || undefined
  )
}

function Figure({
  label,
  value,
  title,
  className,
}: {
  label: string
  value: ReactNode
  title?: string
  className?: string
}) {
  return (
    <span className='inline-flex items-baseline gap-1' title={title}>
      <span className='text-muted-foreground'>{label}</span>
      <span
        className={cn('font-mono text-foreground/80 tabular-nums', className)}
      >
        {value}
      </span>
    </span>
  )
}

const ROW = 'flex min-h-5 flex-wrap items-baseline gap-x-2.5 gap-y-0.5 text-xs'
const PREFIX = `shrink-0 text-[11px] ${MUTED}`

/** 一行性能：统计窗口在前，后面四个数。细目（p90、token、失败原因）在详情里。 */
function PerfRow({ perf }: { perf: PerfView }) {
  if (!perf.requests)
    return (
      <p className={ROW}>
        <span className={PREFIX}>{fmtWindow(perf.windowSeconds)}</span>
        <span className='text-muted-foreground'>窗口内没有请求</span>
      </p>
    )
  const textOnly = perf.firstEventP50 == null && perf.firstTextP50 != null
  const level = successLevel(perf.successRatio)
  return (
    <p className={ROW}>
      <span className={PREFIX}>{fmtWindow(perf.windowSeconds)}</span>
      {textOnly ? (
        <Figure
          label='首段文本'
          value={fmtLatency(perf.firstTextP50)}
          title={`首段可见文本 p50，含模型思考。首包（${FIRST_EVENT_HINT}）在窗口内还没有记录`}
        />
      ) : (
        <Figure
          label='首包'
          value={fmtLatency(perf.firstEventP50)}
          title={[
            `首包 p50：${FIRST_EVENT_HINT}`,
            perf.firstEventP90 == null
              ? null
              : `p90 ${fmtLatency(perf.firstEventP90)}`,
            perf.firstTextP50 == null
              ? null
              : `首段可见文本 p50 ${fmtLatency(perf.firstTextP50)}，含模型思考`,
          ]
            .filter(Boolean)
            .join('\n')}
        />
      )}
      <Figure
        label='缓存'
        value={fmtRatio(perf.cacheReadRatio)}
        title='提示词 token 中由缓存读取的比例'
      />
      <Figure
        label='成功'
        value={fmtRatio(perf.successRatio, 1)}
        // 成功率掉到 80% 以下是要处理的事，其余档位不上色。
        className={
          level === 'bad' ? 'text-[color:var(--status-bad)]' : undefined
        }
        title={[
          `${perf.succeeded} 成功 / ${perf.failed} 失败，共 ${perf.requests} 次请求`,
          ...perf.errors.map((row) => `${row.code} ×${row.count}`),
        ].join('\n')}
      />
      <Figure
        label='冷启'
        value={fmtRatio(perf.coldStartRatio)}
        title={
          perf.coldStarts == null
            ? '需要新启动 CLI 的请求占比'
            : `需要新启动 CLI 的请求占比，共 ${perf.coldStarts} 次`
        }
      />
    </p>
  )
}

type Cost = { key: string; label: string; value: number | undefined }

/** 窄刀片上的一行美元计量；宽刀片上它排在额度条右边，和 VM 刀片的成本账同一个位置。 */
function CostRow({ rows }: { rows: Cost[] }) {
  return (
    <p className={cn(ROW, '@min-[24rem]:hidden')}>
      <span className={PREFIX}>本 Relay</span>
      {rows.map((row) => (
        <Figure
          key={row.key}
          label={row.label}
          value={
            // 四位数以上的总计不带分，一行才放得下。
            row.value != null && row.value >= 1000
              ? `$${Math.round(row.value).toLocaleString('en-US')}`
              : fmtMoney(row.value)
          }
          title={row.value == null ? undefined : `${row.value} USD`}
        />
      ))}
    </p>
  )
}

export type SeatBladeProps = {
  relay: NativeRelay
  /** 去掉公共前缀后的短名；完整名字在提示和详情里。 */
  name: string
  now: number
  /** 有管理操作在进行：所有会改状态的控件先停用，避免并发下发。 */
  busy: boolean
  /** 这个席位的「同步额度」正在请求中。 */
  syncing: boolean
  syncSupported?: boolean
  onSchedule: (enabled: boolean) => void
  onAction: (key: SeatActionKey) => void
}

/**
 * 一个 ReClaude 席位，和下面 VM 机架的刀片同一副骨架：
 * 名字 + 套餐徽标 → 一行身份 → 状态 → 额度条 → 两行数字 → 底栏（在途、调度开关、菜单）。
 * 整块可点，打开详情；后端没给的那一段不画，不摆空的读数出来。
 */
export function SeatBlade({
  relay,
  name,
  now,
  busy,
  syncing,
  syncSupported = false,
  onSchedule,
  onAction,
}: SeatBladeProps) {
  const tone = relayTone(relay, now)
  const badge = planBadge(relay)
  const notice = seatNotice(relay, now)
  const unreachable = relay.management_unavailable === true
  const plan = planUsageView(relay, now)
  const perf = perfView(relay)
  const capacity = capacityView(relay)
  const usage = relayUsageModel(relay, now)
  const costs: Cost[] = usage.rows.map((row) => ({
    key: row.label,
    label: row.label,
    value: row.value,
  }))
  const metered = costs.some((row) => row.value !== undefined)
  // 一个可信的数都没有，就不画条：只留下面那一句说明。
  const readable = plan.windows.some((window) => window.usedPercent != null)
  const syncPending = syncing || !!plan.sync?.in_progress
  const schedule = scheduleLabel(relay, now)
  const open = {
    onClick: () => onAction('details'),
    onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
      if (event.target !== event.currentTarget) return
      if (event.key !== 'Enter' && event.key !== ' ') return
      event.preventDefault()
      onAction('details')
    },
  }
  const stop = {
    onClick: (event: { stopPropagation: () => void }) =>
      event.stopPropagation(),
    onKeyDown: (event: { stopPropagation: () => void }) =>
      event.stopPropagation(),
  }
  // 读数从哪来、多久以前；后端支持时左边带一个「同步额度」。
  const caption = (
    <div className='-ms-1.5 flex min-h-6 min-w-0 items-center gap-1' {...stop}>
      {showsUsageSync(relay, syncSupported) ? (
        <Button
          size='sm'
          variant='ghost'
          aria-label='同步额度'
          disabled={busy || syncing || !canSyncUsage(relay)}
          title={syncTitle(relay)}
          className='h-6 shrink-0 gap-1 px-1.5 text-[11px] text-muted-foreground disabled:text-muted-foreground/50'
          onClick={() => onAction('sync')}
        >
          <RefreshCw className={cn('size-3', syncPending && 'animate-spin')} />
          {syncPending ? '同步中' : '同步额度'}
        </Button>
      ) : null}
      <span
        className='min-w-0 truncate ps-1.5 text-[11px] text-muted-foreground'
        title={captionHint(plan)}
      >
        {usageCaption(plan, now)}
      </span>
    </div>
  )
  return (
    <article
      role='button'
      tabIndex={0}
      aria-label={`${relay.name} · ${tone.text}，查看详情`}
      style={badge?.tone === 'max' ? tierVars('max') : undefined}
      className={cn(
        BLADE_SURFACE,
        'grid-rows-[auto_1fr_auto] gap-2.5 px-3 ps-3.5 pt-3 pb-2',
        BLADE_STATE_CLASS.live,
        relayAvailability(relay, now) === 'paused' && 'opacity-80'
      )}
      {...open}
    >
      <div className='grid min-w-0 gap-y-0.5'>
        <div className='flex min-w-0 items-center gap-2'>
          <h3
            className='m-0 min-w-0 truncate text-sm font-semibold tracking-[-0.012em]'
            title={relay.name}
          >
            {name}
          </h3>
          {badge ? (
            <TierChip
              plain
              className='ms-auto'
              badge={tierSkin(badge.tone === 'max' ? 'max' : 'none').badge}
            >
              {badge.label}
            </TierChip>
          ) : null}
        </div>
        <Facts relay={relay} />
        <StateLine relay={relay} now={now} />
        {notice ? <NoticeLine notice={notice} state={tone.text} /> : null}
      </div>

      {unreachable ? (
        <div />
      ) : (
        <div className='@container grid min-w-0 content-start gap-1.5'>
          <div className='grid min-w-0 gap-x-3 gap-y-2 @min-[24rem]:grid-cols-[minmax(0,1fr)_auto]'>
            <section
              aria-label='ReClaude 官方套餐窗口'
              className='grid min-w-0 content-start gap-1'
            >
              {readable
                ? plan.windows.map((window) => (
                    <QuotaWindowRow
                      key={window.key}
                      w={{
                        label: window.shortLabel,
                        pct: window.usedPercent,
                        reset: window.resetsAtMs,
                      }}
                      now={now}
                      hasToken
                      quiet
                      level={window.level ?? undefined}
                      resetText={resetText(window, now)}
                      emptyTitle={
                        window.state === 'reset_passed'
                          ? '已过重置时间，等待新读数'
                          : '读数已过期，等待新读数'
                      }
                    />
                  ))
                : // 没有可信读数：这里只有一句说明，不画空的额度条。
                  caption}
            </section>
            {metered ? (
              // 宽刀片上和 VM 刀片的成本账同一个位置，三行与额度条逐行对齐。
              <LedgerRows
                className='hidden content-start self-start border-s border-[color:var(--hairline)] ps-3 @min-[24rem]:grid'
                rows={costs.map((row) => ({
                  key: row.key,
                  label: row.label,
                  cost: row.value,
                  total: row.label === '总计',
                }))}
              />
            ) : null}
          </div>
          {readable ? caption : null}
          {perf ? <PerfRow perf={perf} /> : null}
          {metered ? <CostRow rows={costs} /> : null}
        </div>
      )}

      <div className={BLADE_FOOTER}>
        <CapacityBar
          label='在途'
          used={capacity.active}
          max={capacity.slots}
          title={
            capacity.active == null
              ? `在途请求读不到；执行槽位 ${capacity.slots}`
              : `在途请求 ${capacity.active} / 执行槽位 ${capacity.slots}`
          }
        />
        <div className='ms-auto flex items-center gap-0.5' {...stop}>
          <Switch
            aria-label={`${relay.name} · 共享池调度`}
            title={`共享池调度：${schedule}。只影响新请求，不中断在途请求，也不解除额度冷却`}
            checked={relay.sub.schedulable === true}
            disabled={
              busy ||
              unreachable ||
              relay.sub.schedulable == null ||
              (!relay.sub.schedulable && !canResumeSchedule(relay))
            }
            onCheckedChange={onSchedule}
          />
          <SeatMenu
            relay={relay}
            actions={seatActions(relay, { busy, syncing, syncSupported })}
            onAction={onAction}
          />
        </div>
      </div>
    </article>
  )
}
