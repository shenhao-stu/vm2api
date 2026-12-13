import {
  expiresAtToMs,
  fmtResetClock,
  resetCountdown,
} from '@/lib/fable-status'
import { cn } from '@/lib/utils'
import { riskFg, RISK_FG, UsageMeter, type RiskLevel } from './usage-meter'

const METRIC_ROW = 'h-5'
const MUTED_NUM = 'text-[color:var(--text-tertiary)]'

const WINDOW_GRID =
  'grid grid-cols-[2.25rem_minmax(2.5rem,1fr)_2.25rem_3.25rem] items-center gap-x-1'
/** 重置列写成「1小时31分后重置」这样的整句时，最后一列按内容定宽。 */
const WINDOW_GRID_WIDE =
  'grid grid-cols-[2.25rem_minmax(2.5rem,1fr)_2.5rem_6.75rem] items-center gap-x-1.5'

export function QuotaWindowRow({
  w,
  now,
  hasToken,
  quiet,
  level,
  resetText,
  emptyTitle = '未探测',
}: {
  w: { label: string; pct: number | null; reset: unknown; note?: string | null }
  now: number
  hasToken: boolean
  quiet: boolean
  /** 自定档位：换档点不是 70 / 85 / 100 的读数用它给条和数字上色。 */
  level?: RiskLevel
  /** 已经写好的重置说明，替代默认的紧凑倒计时；传了就用加宽的最后一列。 */
  resetText?: string | null
  /** 没有读数时「—」上的提示，默认「未探测」。 */
  emptyTitle?: string
}) {
  // 无凭证槽没有窗口，倒计时无意义；有票才算。
  const wide = resetText !== undefined
  const reset = wide
    ? resetText
    : hasToken
      ? resetCountdown(w.reset, now)
      : null
  const clock =
    hasToken && expiresAtToMs(w.reset)
      ? `重置于 ${fmtResetClock(w.reset)}`
      : undefined
  const pct = w.pct
  return (
    <div className={cn(wide ? WINDOW_GRID_WIDE : WINDOW_GRID, METRIC_ROW)}>
      <span className='text-xs font-medium text-muted-foreground'>
        {w.label}
      </span>
      {w.note ? (
        <span
          className='col-span-2 truncate text-xs font-medium text-[color:var(--status-warn)]'
          title={w.note}
        >
          {w.note}
        </span>
      ) : (
        <>
          {pct == null ? (
            <div
              className='h-[5px] w-full rounded-full track-recessed'
              aria-hidden='true'
            />
          ) : (
            <UsageMeter
              value={pct}
              size='sm'
              ticks={false}
              level={level}
              label={`${w.label} 已用`}
            />
          )}
          <span
            className={cn(
              'text-right font-mono text-xs font-medium tabular-nums',
              pct == null
                ? MUTED_NUM
                : // 分诊面上绿色数字铺满一屏是噪声，颜色只留给越过 70% 的档。
                  level
                  ? (!quiet || level !== 'ok') && RISK_FG[level]
                  : (!quiet || pct >= 70) && riskFg(pct)
            )}
            title={pct == null ? emptyTitle : undefined}
          >
            {pct == null ? '—' : `${pct.toFixed(0)}%`}
          </span>
        </>
      )}
      <span
        className={cn(
          'truncate text-right text-[11px] text-muted-foreground tabular-nums',
          // 整句的重置说明带中文，用正文字体；紧凑倒计时保持等宽。
          !wide && 'font-mono'
        )}
        title={clock}
      >
        {reset ?? ''}
      </span>
    </div>
  )
}
