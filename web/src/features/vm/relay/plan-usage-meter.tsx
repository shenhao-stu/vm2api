import { cn } from '@/lib/utils'
import { StatusMark } from '@/components/status-mark'
import { RISK_SOLID } from '../usage-meter'
import { fmtAgo, fmtClock, fmtPercent, fmtResetIn } from './format'
import {
  PLAN_CRITICAL_AT,
  PLAN_SOURCE_LABEL,
  PLAN_WARN_AT,
  type PlanWindowView,
} from './plan-usage-model'

const NUMBER = 'font-mono text-[13px] leading-5 font-semibold tabular-nums'

/** 行右侧的说明：重置倒计时，或者这个窗口为什么没有当前值。 */
function noteOf(
  window: PlanWindowView,
  now: number,
  allStale: boolean
): string | null {
  if (window.state === 'reset_passed') return '已过重置时间，等待新读数'
  // 整份读数都过期时标题上已经写了，逐行再写一遍只是噪声。
  if (window.state === 'stale') return allStale ? null : '读数已过期'
  if (window.state === 'missing') return '未提供读数'
  if (window.idle) return '窗口未开启'
  const reset = fmtResetIn(window.resetsAtMs, now)
  if (window.level === 'bad') return reset ? `已用满 · ${reset}` : '已用满'
  return reset
}

function hintOf(window: PlanWindowView, now: number): string {
  const parts: string[] = []
  if (window.resetsAtMs != null)
    parts.push(`重置于 ${fmtClock(window.resetsAtMs)}（北京）`)
  if (window.observedAtMs != null)
    parts.push(
      `${window.source ? PLAN_SOURCE_LABEL[window.source] : '读数'} · ${fmtAgo(window.observedAtMs, now)}（${fmtClock(window.observedAtMs)}）`
    )
  if (window.state !== 'fresh' && window.lastPercent != null)
    parts.push(`上次读数 ${fmtPercent(window.lastPercent)}`)
  return parts.join('\n')
}

function Track({ window }: { window: PlanWindowView }) {
  const name = `${window.label} 已用`
  if (window.usedPercent == null || window.level == null) {
    // 过期读数只留一道灰色的「上次读到这里」，不带档位颜色；没有读数就是空槽。
    const last = window.state === 'stale' ? window.lastPercent : null
    return (
      <div
        role={last == null ? undefined : 'img'}
        aria-label={
          last == null
            ? undefined
            : `${window.label} 上次读数 ${fmtPercent(last)}，已过期`
        }
        aria-hidden={last == null ? true : undefined}
        className='relative h-1.5 w-full overflow-hidden rounded-full track-recessed'
      >
        {last == null ? null : (
          <div
            className='absolute inset-y-0 left-0 rounded-full bg-foreground/25'
            style={{ width: `${Math.min(100, Math.max(1.5, last))}%` }}
          />
        )}
      </div>
    )
  }
  const used = window.usedPercent
  const solid = RISK_SOLID[window.level]
  // 非零的小值留一点底宽，否则 1% 画不出来，和真正的 0% 分不开。
  const width = used > 0 ? Math.min(100, Math.max(1.5, used)) : 0
  const over = used > 100
  return (
    <div
      role='meter'
      aria-label={name}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.min(100, Math.max(0, Math.round(used)))}
      aria-valuetext={
        over
          ? `${fmtPercent(used)}，已超出额度`
          : window.level === 'bad'
            ? `${fmtPercent(used)}，额度已用满`
            : fmtPercent(used)
      }
      className='relative h-1.5 w-full overflow-hidden rounded-full shadow-[inset_0_0.5px_1px_oklch(0_0_0/18%)]'
      // 槽取同一档颜色的浅色，整条都读得出档位，不只是填充的那一段。
      style={{
        backgroundColor: `color-mix(in oklab, ${solid} 22%, transparent)`,
      }}
    >
      <div
        className='absolute inset-y-0 left-0 rounded-full motion-safe:transition-[width] motion-safe:duration-500 motion-safe:ease-[cubic-bezier(0.16,1,0.3,1)]'
        style={{
          width: `${width}%`,
          backgroundImage: `linear-gradient(90deg, color-mix(in oklch, ${solid} 55%, transparent), ${solid})`,
        }}
      >
        {window.level === 'bad' ? (
          <span className='absolute inset-0 meter-capped' aria-hidden='true' />
        ) : null}
      </div>
      {[PLAN_WARN_AT, PLAN_CRITICAL_AT].map((at) => (
        <span
          key={at}
          className='absolute inset-y-0 w-px bg-foreground/20'
          style={{ left: `${at}%` }}
          aria-hidden='true'
        />
      ))}
    </div>
  )
}

function Figure({ window }: { window: PlanWindowView }) {
  if (window.usedPercent == null) {
    return window.state === 'stale' && window.lastPercent != null ? (
      <span className='text-xs leading-5 text-[color:var(--text-tertiary)] tabular-nums'>
        上次 {fmtPercent(window.lastPercent)}
      </span>
    ) : (
      <span
        className={cn(NUMBER, 'font-normal text-[color:var(--text-tertiary)]')}
      >
        —
      </span>
    )
  }
  const text = fmtPercent(window.usedPercent)
  // 正常档的数字不上色：一屏绿色数字是噪声。预警以上配形状，不只靠颜色。
  if (window.level === 'ok' || window.level == null)
    return <span className={NUMBER}>{text}</span>
  return (
    <StatusMark
      tone={{ key: window.level, text, cls: window.level }}
      className={cn(NUMBER, 'gap-1 px-0')}
    />
  )
}

/**
 * 套餐窗口的一行：名称、说明、已用百分比，下面一条对齐的用量条。
 * 卡片窄的时候条在名称下方通栏，各行的条始终等长，能上下比较。
 */
export function PlanUsageMeter({
  window,
  now,
  allStale = false,
}: {
  window: PlanWindowView
  now: number
  /** 所有窗口都在等新读数：过期由标题上的徽标统一说明。 */
  allStale?: boolean
}) {
  const note = noteOf(window, now, allStale)
  const waiting = window.state === 'reset_passed' || window.state === 'stale'
  return (
    <li className='grid gap-1' title={hintOf(window, now) || undefined}>
      {/* 带形状的数字是 inline-flex，按基线对齐会被图标顶高，所以整行按中线对齐。 */}
      <div className='flex items-center justify-between gap-2'>
        <span className='shrink-0 text-xs leading-5 font-medium'>
          {window.label}
        </span>
        <span className='flex min-w-0 items-center gap-2'>
          {note ? (
            <span
              className={cn(
                'truncate text-[11px] leading-5',
                waiting
                  ? 'text-[color:var(--status-warn)]'
                  : 'text-muted-foreground'
              )}
            >
              {note}
            </span>
          ) : null}
          {/* flex 容器里数字是块级盒，不会被外层行高的支柱顶偏。 */}
          <span className='flex h-5 shrink-0 items-center justify-end'>
            <Figure window={window} />
          </span>
        </span>
      </div>
      <Track window={window} />
    </li>
  )
}
