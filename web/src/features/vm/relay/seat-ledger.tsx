import type { NativeRelay } from '../native-relay-state'
import { relayUsageModel } from '../relay-usage-model'
import { fmtClock, fmtMoney } from './format'

const TAG =
  'rounded-[4px] px-1 py-px text-[10.5px] leading-4 font-medium whitespace-nowrap'

/**
 * 美元口径：本 Relay 自己记的滚动计量，加上官方套餐的美元额度。
 * 和上面的百分比窗口边界不同，不能相减。
 */
export function SeatLedger({
  relay,
  now,
}: {
  relay: NativeRelay
  now: number
}) {
  const { quota, quotaStale, seat, rows } = relayUsageModel(relay, now)
  const left = seat ? Math.round(seat.remaining * 100) : null
  return (
    <section aria-label='本 Relay 已记用量' className='grid gap-2'>
      <h4 className='flex min-h-5 items-baseline justify-between gap-2 text-[11.5px] tracking-wide text-muted-foreground'>
        <span className='font-medium'>本 Relay</span>
        <span
          className='text-[11px] tracking-normal text-[color:var(--text-tertiary)]'
          title='从现在向前统计，和官方套餐的固定重置窗口不同'
        >
          滚动统计
        </span>
      </h4>
      <dl className='grid grid-cols-3 gap-x-3'>
        {rows.map(({ label, value }) => (
          <div key={label} className='min-w-0'>
            <dt className='text-[11px] leading-4 text-muted-foreground'>
              {label}
            </dt>
            <dd
              title={value === undefined ? undefined : `${value} USD`}
              className={
                value === undefined
                  ? 'font-mono text-[13px] leading-5 text-[color:var(--text-tertiary)]'
                  : 'truncate font-mono text-[13px] leading-5 font-medium tabular-nums'
              }
            >
              {fmtMoney(value)}
            </dd>
          </div>
        ))}
      </dl>
      {relay.usage?.unpriced_requests ? (
        <p className='text-[11px] text-muted-foreground'>
          {relay.usage.unpriced_requests} 条缺少计价，未计入上面的金额
        </p>
      ) : null}
      {quota || seat ? (
        <dl className='grid gap-1 text-xs'>
          {quota ? (
            <div
              className='flex min-h-5 items-center justify-between gap-2'
              title='官方套餐美元额度；与 5H / 7D 百分比及本 Relay 用量独立'
            >
              <dt className='flex items-center gap-1.5 text-muted-foreground'>
                套餐
                {quotaStale ? (
                  <span
                    className={TAG}
                    style={{
                      color: 'var(--status-warn)',
                      backgroundColor: 'var(--status-warn-bg)',
                    }}
                  >
                    待更新
                  </span>
                ) : null}
              </dt>
              <dd className='font-mono tabular-nums'>
                {fmtMoney(quota.used_usd)} / {fmtMoney(quota.quota_usd)}
              </dd>
            </div>
          ) : null}
          {seat ? (
            <div
              className='flex min-h-5 items-center justify-between gap-2'
              title={`管理端按这个数自动暂停 / 恢复调度。${
                seat.source === 'estimated'
                  ? '官方读数已过期：在上次读数上叠加本 Relay 之后的计量，看不到同席位其他设备的消耗。'
                  : '来自官方读数。'
              }${seat.resets_at_ms ? ` 重置 ${fmtClock(seat.resets_at_ms)}（北京）` : ''}`}
            >
              <dt className='flex items-center gap-1.5 text-muted-foreground'>
                调度依据
                <span className={`${TAG} bg-foreground/[0.06]`}>
                  {seat.source === 'estimated' ? '估算' : '官方'}
                </span>
              </dt>
              <dd className='font-mono tabular-nums'>
                {fmtMoney(seat.used_usd)} / {fmtMoney(seat.quota_usd)}
                <span className='text-muted-foreground'>
                  {' '}
                  · 余 {Math.max(0, left ?? 0)}%
                </span>
              </dd>
            </div>
          ) : null}
        </dl>
      ) : null}
    </section>
  )
}
