import { useMemo, type CSSProperties, type ReactNode } from 'react'
import { Shuffle } from 'lucide-react'
import { cn } from '@/lib/utils'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { StatusGlyph, StatusMark } from '@/components/status-mark'
import type { NativeRelay, RelayAvailability } from '../native-relay-state'
import { RISK_SOLID } from '../usage-meter'
import {
  AVAILABILITY_ORDER,
  availabilityWord,
  fleetSummary,
  type FleetPerf,
  type FleetSummary as Summary,
  type Headroom,
  type HeadroomSeat,
} from './fleet-model'
import { fmtCount, fmtLatency, fmtRatio, fmtResetIn, fmtWindow } from './format'
import { FIRST_EVENT_HINT, successLevel } from './perf-model'

const BIG = 'text-[26px] leading-none font-[590] tracking-[-0.02em]'

/** 分组色与卡片状态徽标同一套：绿可调度、琥珀受限、橙待检查、灰停用或未知。 */
const AVAILABILITY_COLOR: Record<RelayAvailability, string> = {
  serving: 'var(--status-ok-solid)',
  partial: 'var(--status-caution-solid)',
  cooling: 'var(--status-caution-solid)',
  swap: 'var(--status-warn-solid)',
  paused: 'var(--status-none)',
  fault: 'var(--status-warn-solid)',
  unknown: 'var(--status-none)',
}
const AVAILABILITY_GLYPH: Record<RelayAvailability, string> = {
  serving: 'ok',
  partial: 'caution',
  cooling: 'caution',
  swap: 'warn',
  paused: 'off',
  fault: 'warn',
  unknown: 'none',
}

function Cell({
  title,
  meta,
  className,
  children,
}: {
  title: string
  meta?: ReactNode
  className?: string
  children: ReactNode
}) {
  return (
    <div
      className={cn('flex min-w-0 flex-col gap-2.5 bg-card p-3.5', className)}
    >
      <div className='flex items-baseline justify-between gap-2'>
        <h3 className='text-[11.5px] font-medium tracking-wide text-muted-foreground'>
          {title}
        </h3>
        {meta ? (
          <span className='truncate text-[11px] text-muted-foreground tabular-nums'>
            {meta}
          </span>
        ) : null}
      </div>
      {children}
    </div>
  )
}

function PoolCell({ summary }: { summary: Summary }) {
  const groups = AVAILABILITY_ORDER.filter((key) => summary.counts[key] > 0)
  return (
    <Cell
      title='Relay 池'
      className='col-span-2 @2xl:col-span-4'
      meta={`${summary.total} 个席位 · ${summary.online} 个在线`}
    >
      <p className='flex items-center gap-2'>
        <StatusGlyph cls={summary.verdict.cls} className='scale-125' />
        <span className='text-[17px] leading-6 font-[590] tracking-[-0.01em]'>
          {summary.verdict.text}
        </span>
      </p>
      <ul aria-label='席位分组' className='flex min-h-7 flex-wrap gap-[3px]'>
        {groups.map((key) => (
          <li
            key={key}
            title={
              key === 'swap'
                ? '上游换号保护：调度已暂停，会话已自动迁移到其他席位'
                : undefined
            }
            className='flex h-7 min-w-max items-center gap-1.5 rounded-[7px] bg-[color:color-mix(in_oklab,var(--zc)_14%,transparent)] px-2 text-xs font-semibold whitespace-nowrap shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--zc)_38%,transparent)]'
            // 自然宽度：分组一多就会折行，按数量拉伸会让折到下一行的那一格独占整行。
            style={{ '--zc': AVAILABILITY_COLOR[key] } as CSSProperties}
          >
            {key === 'swap' ? (
              // 换号保护和「待检查」同属橙色档，换一个图形把两者分开。
              <Shuffle
                aria-hidden='true'
                className='size-3 shrink-0 text-[color:var(--status-warn)]'
              />
            ) : (
              <StatusGlyph cls={AVAILABILITY_GLYPH[key]} />
            )}
            <span className='tabular-nums'>{summary.counts[key]}</span>
            <span className='font-medium text-muted-foreground'>
              {availabilityWord(key)}
            </span>
          </li>
        ))}
      </ul>
      <p className='text-[11.5px] leading-4 text-muted-foreground'>
        {summary.bottleneck.text}
      </p>
    </Cell>
  )
}

function SlotsCell({ summary }: { summary: Summary }) {
  const used = summary.inFlight
  const share =
    used != null && summary.slots > 0
      ? Math.min(100, (used / summary.slots) * 100)
      : 0
  const full = summary.freeSlots === 0 && summary.schedulable > 0
  return (
    <Cell
      title='执行槽位'
      className='@5xl:col-span-2'
      meta={summary.freeSlots == null ? undefined : `空闲 ${summary.freeSlots}`}
    >
      <div className={BIG}>
        {used ?? <span className='text-muted-foreground'>—</span>}
        <span className='text-[15px] font-medium tracking-normal text-muted-foreground'>
          {' '}
          / {summary.slots}
        </span>
      </div>
      <div className='flex flex-col gap-1.5'>
        <div
          role='meter'
          aria-label='在途请求占用的执行槽位'
          aria-valuemin={0}
          aria-valuemax={summary.slots}
          aria-valuenow={Math.min(used ?? 0, summary.slots)}
          aria-valuetext={
            used == null ? '在途未知' : `在途 ${used} / ${summary.slots} 槽位`
          }
          className='relative h-1.5 w-full overflow-hidden rounded-full track-recessed'
        >
          <div
            className='absolute inset-y-0 left-0 rounded-full motion-safe:transition-[width] motion-safe:duration-500'
            style={{
              width: `${share > 0 ? Math.max(1.5, share) : 0}%`,
              backgroundColor: full
                ? 'var(--status-warn-solid)'
                : 'color-mix(in oklch, var(--foreground) 55%, transparent)',
            }}
          />
        </div>
        <div className='truncate font-mono text-[11px] text-muted-foreground tabular-nums'>
          {summary.resident
            ? `常驻会话 ${summary.resident.resident}/${summary.resident.capacity}${summary.resident.prepared ? ` · 预热 ${summary.resident.prepared}` : ''}`
            : '在途 / 在线席位的槽位'}
        </div>
      </div>
    </Cell>
  )
}

function seatTip(seat: HeadroomSeat, now: number) {
  if (seat.remaining == null) return `${seat.name} · 没有可信读数`
  const reset = fmtResetIn(seat.resetsAtMs, now)
  return `${seat.name} · 余 ${Math.round(seat.remaining)}%${reset ? ` · ${reset}` : ''}${seat.overage ? ' · 额外用量已开启' : ''}${seat.schedulable ? '' : ' · 未参与调度'}`
}

function HeadroomCell({
  title,
  headroom,
  schedulable,
  now,
}: {
  title: string
  headroom: Headroom
  schedulable: number
  now: number
}) {
  const lowest = headroom.lowest
  const value = lowest ? `${Math.round(lowest.remaining!)}%` : null
  const reset = lowest ? fmtResetIn(lowest.resetsAtMs, now) : null
  return (
    <Cell
      title={title}
      className='@5xl:col-span-2'
      meta={lowest ? '可调度席位最低' : undefined}
    >
      <div className='flex items-end justify-between gap-3'>
        {value == null ? (
          <div className={cn(BIG, 'text-muted-foreground')}>—</div>
        ) : lowest!.level === 'ok' || lowest!.level == null ? (
          <div className={BIG}>{value}</div>
        ) : (
          <StatusMark
            tone={{ key: lowest!.level, text: value, cls: lowest!.level }}
            className={cn(BIG, 'gap-1.5 px-0')}
          />
        )}
        {/* 一席一柱，顺序与下方卡片一致；柱高是剩余额度。 */}
        <div
          role='group'
          aria-label={`${title}，按席位`}
          className='flex h-[26px] max-w-[60%] flex-1 items-end justify-end gap-[3px]'
        >
          {headroom.seats.map((seat) => (
            <Tooltip key={seat.id}>
              <TooltipTrigger asChild>
                <button
                  type='button'
                  aria-label={seatTip(seat, now)}
                  className='flex h-full max-w-3 min-w-1.5 flex-1 cursor-default items-end rounded-[3px]'
                >
                  <span
                    className='w-full rounded-t-[3px] rounded-b-[1px] motion-safe:transition-[height] motion-safe:duration-500'
                    style={{
                      height:
                        seat.remaining == null
                          ? '2px'
                          : `${Math.max(8, seat.remaining)}%`,
                      backgroundColor:
                        seat.remaining == null
                          ? 'var(--track)'
                          : seat.schedulable && seat.level
                            ? RISK_SOLID[seat.level]
                            : 'color-mix(in oklch, var(--status-none) 45%, transparent)',
                    }}
                  />
                </button>
              </TooltipTrigger>
              <TooltipContent>{seatTip(seat, now)}</TooltipContent>
            </Tooltip>
          ))}
        </div>
      </div>
      <div className='line-clamp-2 text-[11px] leading-4 text-muted-foreground'>
        {lowest ? (
          <>
            <span className='text-foreground'>{lowest.name}</span>
            {reset ? ` · ${reset}` : ''}
          </>
        ) : schedulable ? (
          '可调度席位没有可信读数'
        ) : (
          '没有可调度的席位'
        )}
      </div>
    </Cell>
  )
}

function PerfCell({ perf }: { perf: FleetPerf | null }) {
  const level = successLevel(perf?.successRatio ?? null)
  const rows: [string, ReactNode, string][] = perf
    ? [
        // 首包要等新 worker 处理过流式请求才有记录；在那之前先给首段文本。
        perf.firstEventP50 == null && perf.firstTextP50 != null
          ? [
              '首段文本 p50',
              fmtLatency(perf.firstTextP50),
              '窗口内的请求还没有首包记录（首包：从请求到达 Relay 到首个流事件）。首段可见文本含模型思考，各席位中位数按成功请求数加权',
            ]
          : [
              '首包 p50',
              fmtLatency(perf.firstEventP50),
              perf.slowest
                ? `${FIRST_EVENT_HINT}。各席位中位数按成功请求数加权。p90 最慢：${perf.slowest.name} ${fmtLatency(perf.slowest.firstEventP90)}`
                : `${FIRST_EVENT_HINT}。各席位中位数按成功请求数加权`,
            ],
        [
          '缓存命中',
          fmtRatio(perf.cacheReadRatio),
          '全池提示词 token 中由缓存读取的比例',
        ],
        [
          '成功率',
          level === 'caution' || level === 'bad' ? (
            <StatusMark
              tone={{
                key: level,
                text: fmtRatio(perf.successRatio, 1),
                cls: level,
              }}
              className='gap-1 px-0 font-mono'
            />
          ) : (
            fmtRatio(perf.successRatio, 1)
          ),
          `成功 /（成功 + 失败），失败 ${perf.failed} 次`,
        ],
      ]
    : []
  return (
    <Cell
      title={perf ? `性能 · ${fmtWindow(perf.windowSeconds)}` : '性能'}
      className='@5xl:col-span-2'
      meta={perf ? `${fmtCount(perf.requests)} 次请求` : undefined}
    >
      {perf ? (
        <dl className='grid gap-1.5'>
          {rows.map(([label, value, hint]) => (
            <div
              key={label}
              className='flex h-5 items-center justify-between gap-2 text-xs'
              title={hint}
            >
              <dt className='text-muted-foreground'>{label}</dt>
              <dd className='font-mono font-medium tabular-nums'>{value}</dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className='text-xs leading-5 text-muted-foreground'>
          还没有席位上报性能；升级 Relay worker
          后这里显示首包、缓存命中和成功率。
        </p>
      )}
    </Cell>
  )
}

/**
 * Relay 池概览。从左到右回答：现在能不能接请求、还有多少执行槽位、
 * 5H 和 7D 最紧的席位剩多少、最近跑得怎么样。
 */
export function FleetSummary({
  relays,
  now,
  className,
}: {
  relays: NativeRelay[]
  now: number
  className?: string
}) {
  const summary = useMemo(() => fleetSummary(relays, now), [relays, now])
  return (
    <div
      role='group'
      aria-label='Relay 池概览'
      className={cn(
        // 按区块自身的宽度换列数：侧栏收起或展开都不会把格子挤坏。
        '@container',
        className
      )}
    >
      <div className='grid grid-cols-2 gap-px overflow-hidden rounded-xl border bg-border/60 @2xl:grid-cols-4 @5xl:grid-cols-12'>
        <PoolCell summary={summary} />
        <SlotsCell summary={summary} />
        <HeadroomCell
          title='5H 余量'
          headroom={summary.headroom.five_hour}
          schedulable={summary.schedulable}
          now={now}
        />
        <HeadroomCell
          title='7D 余量'
          headroom={summary.headroom.seven_day}
          schedulable={summary.schedulable}
          now={now}
        />
        <PerfCell perf={summary.perf} />
      </div>
    </div>
  )
}
