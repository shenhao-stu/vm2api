import { ChevronDown, Waypoints } from 'lucide-react'
import { cn } from '@/lib/utils'
import { StatusMark } from '@/components/status-mark'
import { RackFigure, RackHead } from '../rack-chrome'
import { RISK_FG } from '../usage-meter'
import {
  RACK_GROUPS,
  type FleetSummary,
  type Headroom,
  type HeadroomKey,
} from './fleet-model'
import { fmtLatency, fmtRatio, fmtResetIn, fmtWindow } from './format'
import { FIRST_EVENT_HINT } from './perf-model'

const WINDOW_NAME: Record<HeadroomKey, string> = {
  five_hour: '5H',
  seven_day: '7D',
}

/** 可调度席位里余量最低的那个：数字是余量，下面一行是它的名字。 */
function HeadroomFigure({
  window,
  lowest,
  schedulable,
  now,
}: {
  window: HeadroomKey
  lowest: Headroom | null
  schedulable: number
  now: number
}) {
  const label = `${WINDOW_NAME[window]} 余量`
  if (!lowest)
    return (
      <RackFigure
        label={label}
        value={<span className='text-muted-foreground'>—</span>}
        sub={schedulable ? '无可信读数' : '无可调度席位'}
        title='可调度席位里最低的剩余额度；没有可信读数时不显示数字'
      />
    )
  const reset = fmtResetIn(lowest.resetsAtMs, now)
  return (
    <RackFigure
      label={label}
      value={`${Math.round(lowest.remaining)}%`}
      // 余量见底才上色，和额度条换档的三条线一致。
      valueClassName={lowest.level === 'ok' ? undefined : RISK_FG[lowest.level]}
      sub={
        <span className='block max-w-[8.5rem] truncate font-sans'>
          {lowest.name}
        </span>
      }
      title={[
        `可调度席位里 ${WINDOW_NAME[window]} 余量最低的是 ${lowest.name}`,
        reset,
        lowest.overage ? '额外用量已开启，用满后按量继续' : null,
      ]
        .filter(Boolean)
        .join('\n')}
    />
  )
}

/**
 * 席位池的机架头，和 VM 机架同一副骨架：左边名字和一句结论，中间构成条，
 * 右边四个数——槽位、5H 与 7D 的最低余量、首包。
 */
export function RelayRackHead({
  summary,
  node,
  now,
  open,
  onToggle,
}: {
  summary: FleetSummary
  /** 所有席位在同一个节点上时的节点名。 */
  node: string | null
  now: number
  /** 席位刀片是否展开。 */
  open: boolean
  onToggle: () => void
}) {
  const perf = summary.perf
  const textOnly =
    perf != null && perf.firstEventP50 == null && perf.firstTextP50 != null
  return (
    <RackHead
      aria-label='Relay 池概览'
      icon={
        <Waypoints
          className='size-4 text-muted-foreground'
          aria-hidden='true'
        />
      }
      title={
        <>
          ReClaude 席位池
          {node ? (
            <span className='text-[11.5px] font-normal tracking-normal text-muted-foreground'>
              {node}
            </span>
          ) : null}
          <button
            type='button'
            aria-expanded={open}
            aria-controls='native-relay-seats'
            aria-label={open ? '收起席位' : '展开席位'}
            title={open ? '收起席位' : '展开席位'}
            onClick={onToggle}
            className='-ms-0.5 inline-flex size-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground'
          >
            <ChevronDown
              aria-hidden='true'
              className={cn(
                'size-4 motion-safe:transition-transform',
                !open && '-rotate-90'
              )}
            />
          </button>
        </>
      }
      sub={
        <StatusMark
          tone={{
            key: summary.verdict.cls,
            cls: summary.verdict.cls,
            text: summary.verdict.text,
          }}
          className='px-0 font-sans text-[11.5px]'
        />
      }
      groups={RACK_GROUPS.filter((group) => summary.groups[group.key] > 0).map(
        (group) => ({ ...group, count: summary.groups[group.key] })
      )}
    >
      <RackFigure
        label='槽位'
        value={`${summary.inFlight ?? '—'}/${summary.slots}`}
        bar={
          summary.inFlight != null && summary.slots > 0
            ? summary.inFlight / summary.slots
            : 0
        }
        title={`在途请求 / 在运行席位的执行槽位${summary.freeSlots == null ? '' : `；可调度席位上空闲 ${summary.freeSlots}`}`}
      />
      <HeadroomFigure
        window='five_hour'
        lowest={summary.headroom.five_hour}
        schedulable={summary.schedulable}
        now={now}
      />
      <HeadroomFigure
        window='seven_day'
        lowest={summary.headroom.seven_day}
        schedulable={summary.schedulable}
        now={now}
      />
      <RackFigure
        label={textOnly ? '首段文本 p50' : '首包 p50'}
        value={
          perf ? (
            fmtLatency(textOnly ? perf.firstTextP50 : perf.firstEventP50)
          ) : (
            <span className='text-muted-foreground'>—</span>
          )
        }
        sub={
          perf ? (
            <span className='font-sans'>
              缓存 {fmtRatio(perf.cacheReadRatio)}
            </span>
          ) : (
            '未上报'
          )
        }
        title={
          perf
            ? [
                textOnly
                  ? '窗口内的请求还没有首包记录；首段可见文本含模型思考'
                  : FIRST_EVENT_HINT,
                '各席位中位数按成功请求数加权',
                `${fmtWindow(perf.windowSeconds)} · ${perf.requests} 次请求 · 成功率 ${fmtRatio(perf.successRatio, 1)}`,
                perf.slowest
                  ? `p90 最慢：${perf.slowest.name} ${fmtLatency(perf.slowest.firstEventP90)}`
                  : null,
              ]
                .filter(Boolean)
                .join('\n')
            : '还没有席位上报性能'
        }
      />
    </RackHead>
  )
}
