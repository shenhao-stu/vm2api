import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { StatusMark } from '@/components/status-mark'
import { fmtCount, fmtLatency, fmtRatio, fmtWindow } from './format'
import {
  FIRST_EVENT_HINT,
  successLevel,
  type CapacityView,
  type PerfView,
} from './perf-model'

const VALUE = 'text-[15px] leading-6 font-[590] tracking-[-0.01em]'

function Tile({
  label,
  value,
  sub,
  title,
}: {
  label: string
  value: ReactNode
  sub?: ReactNode
  title?: string
}) {
  return (
    <div className='min-w-0' title={title}>
      <dt className='truncate text-[11px] leading-4 text-muted-foreground'>
        {label}
      </dt>
      <dd className={cn(VALUE, 'truncate')}>{value}</dd>
      {sub ? (
        <dd className='truncate text-[11px] leading-4 text-[color:var(--text-tertiary)] tabular-nums'>
          {sub}
        </dd>
      ) : null}
    </div>
  )
}

const MUTED = <span className='text-[color:var(--text-tertiary)]'>—</span>

/** 有值显示值，没有值显示「—」，不把缺数据写成 0。 */
function shown(text: string): ReactNode {
  return text === '—' ? MUTED : text
}

function PerfTiles({ perf }: { perf: PerfView }) {
  const level = successLevel(perf.successRatio)
  const success = fmtRatio(perf.successRatio, 1)
  return (
    <>
      <Tile
        label='首包 p50'
        value={shown(fmtLatency(perf.firstEventP50))}
        sub={
          perf.firstEventP90 != null
            ? `p90 ${fmtLatency(perf.firstEventP90)}`
            : // 首包要等新 worker 处理过流式请求才有；首段文本可能已经有数。
              perf.firstEventP50 == null && perf.firstTextP50 != null
              ? `首段文本 ${fmtLatency(perf.firstTextP50)}`
              : undefined
        }
        title={[
          FIRST_EVENT_HINT,
          perf.firstEventP50 == null ? '窗口内的请求还没有这项记录' : null,
          perf.firstTextP50 == null
            ? null
            : `首段可见文本 p50 ${fmtLatency(perf.firstTextP50)}，含模型思考`,
        ]
          .filter(Boolean)
          .join('。')}
      />
      <Tile
        label='缓存命中'
        value={shown(fmtRatio(perf.cacheReadRatio))}
        sub={
          perf.inputTokens
            ? `${fmtCount(perf.inputTokens)} tok 输入`
            : undefined
        }
        title='提示词 token 中由缓存读取的比例'
      />
      <Tile
        label='成功率'
        value={
          level === 'caution' || level === 'bad' ? (
            <StatusMark
              tone={{ key: level, text: success, cls: level }}
              className={cn(VALUE, 'gap-1 px-0')}
            />
          ) : (
            shown(success)
          )
        }
        sub={
          perf.requests
            ? perf.failed
              ? `${fmtCount(perf.failed)} 次失败`
              : '无失败'
            : undefined
        }
        title='成功 /（成功 + 失败）；调用方自己断开的请求不计入'
      />
      <Tile
        label='冷启动'
        value={shown(fmtRatio(perf.coldStartRatio))}
        sub={
          perf.coldStarts == null || !perf.requests
            ? undefined
            : `${fmtCount(perf.coldStarts)} 次新起 CLI`
        }
        title={
          perf.warmReuseRatio == null
            ? '需要新启动 CLI 的请求占比'
            : `需要新启动 CLI 的请求占比；常驻会话复用率 ${fmtRatio(perf.warmReuseRatio)}`
        }
      />
    </>
  )
}

function CapacityTiles({ capacity }: { capacity: CapacityView }) {
  const inFlight = `${capacity.active ?? '—'}/${capacity.slots}`
  const pool = capacity.pool
  return (
    <>
      <Tile
        label='在途 / 槽位'
        value={
          capacity.saturated ? (
            <StatusMark
              tone={{ key: 'full', text: inFlight, cls: 'caution' }}
              className={cn(VALUE, 'gap-1 px-0')}
            />
          ) : (
            inFlight
          )
        }
        sub={
          capacity.saturated
            ? '槽位已占满'
            : capacity.free == null
              ? '在途未知'
              : `空闲 ${capacity.free}`
        }
        title='正在执行的请求数 / 执行槽位数'
      />
      {pool ? (
        <Tile
          label='常驻会话'
          value={`${pool.resident}/${pool.capacity}`}
          sub={[
            pool.prepared ? `预热 ${pool.prepared}` : null,
            pool.pendingTools ? `等工具 ${pool.pendingTools}` : null,
            pool.busy != null && !pool.prepared && !pool.pendingTools
              ? `忙碌 ${pool.busy}`
              : null,
          ]
            .filter(Boolean)
            .join(' · ')}
          title={`CLI 常驻会话 ${pool.resident}/${pool.capacity}${pool.busy == null ? '' : `，忙碌 ${pool.busy}`}${pool.prepared == null ? '' : `，预热待用 ${pool.prepared}`}${pool.pendingTools == null ? '' : `，等待工具结果 ${pool.pendingTools}`}`}
        />
      ) : null}
    </>
  )
}

/**
 * 性能与容量。数值是独立的读数，不是能互相比较的一组量，所以用指标格而不是图。
 * 较早的后端不上报性能：只留容量，并说明性能没有数据。
 */
export function PerfPanel({
  perf,
  capacity,
  reported,
}: {
  perf: PerfView | null
  capacity: CapacityView
  /** 后端是否带性能字段；没有带说明是较早的 worker。 */
  reported: boolean
}) {
  const idle = perf != null && perf.requests === 0
  return (
    <section aria-label='性能与容量' className='grid gap-2'>
      <h4 className='flex min-h-5 items-baseline justify-between gap-2 text-[11.5px] tracking-wide text-muted-foreground'>
        <span className='font-medium'>
          性能{perf ? ` · ${fmtWindow(perf.windowSeconds)}` : '与容量'}
        </span>
        <span className='truncate text-[11px] tracking-normal text-[color:var(--text-tertiary)] tabular-nums'>
          {perf == null
            ? reported
              ? '暂无性能数据'
              : '此 Relay 未上报性能'
            : idle
              ? '窗口内没有请求'
              : `${fmtCount(perf.requests)} 次请求 · ${fmtCount(perf.outputTokens)} tok 输出`}
        </span>
      </h4>
      <dl className='grid grid-cols-3 gap-x-3 gap-y-2.5 @md:grid-cols-6'>
        {perf ? <PerfTiles perf={perf} /> : null}
        <CapacityTiles capacity={capacity} />
      </dl>
      {perf?.errors.length ? (
        <p
          className='truncate text-[11px] text-muted-foreground'
          title={perf.errors
            .map((row) => `${row.code} ×${row.count}`)
            .join('\n')}
        >
          失败原因{' '}
          <span className='font-mono text-foreground tabular-nums'>
            {perf.errors.map((row) => `${row.code} ×${row.count}`).join(' · ')}
          </span>
        </p>
      ) : null}
    </section>
  )
}
