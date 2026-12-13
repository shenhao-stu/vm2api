import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import { StatusMark } from '@/components/status-mark'
import { RackZone } from './rack-chrome'
import { SEAT_BLADE_MIN } from './relay/layout'
import {
  BLADE_FOOTER,
  BLADE_STATE_CLASS,
  BLADE_SURFACE,
  CapacityBar,
} from './vm-rack-blade'

type RelayStatus = {
  state: 'ready' | 'paused' | 'unavailable' | 'unknown'
  models: string[]
  active_requests?: number
  execution_slots?: number
  resident_sessions?: number
  resident_capacity?: number
}

const labels = {
  ready: '运行中',
  paused: '已暂停',
  unavailable: '不可用',
  unknown: '状态未知',
}
const tones = {
  ready: 'ok',
  paused: 'off',
  unavailable: 'bad',
  unknown: 'none',
}

/** Airoam Relay 只有只读状态，没有开关和菜单；其余和席位刀片同一副骨架。 */
export function AiroamRelayCard({ status }: { status?: RelayStatus }) {
  const state = status?.state ?? 'unknown'
  const slots = status?.execution_slots
  return (
    <article
      aria-label='Airoam · AgentNAS Native Relay'
      className={cn(
        BLADE_SURFACE,
        'cursor-default grid-rows-[1fr_auto] gap-2.5 px-3 ps-3.5 pt-3 pb-2 hover:bg-muted/50 hover:shadow-[inset_0_0_0_1px_var(--hairline)]',
        BLADE_STATE_CLASS.live
      )}
    >
      <div className='grid min-w-0 content-start gap-y-0.5'>
        <h3 className='m-0 truncate text-sm font-semibold tracking-[-0.012em]'>
          Airoam · AgentNAS Native Relay
        </h3>
        <p className='truncate font-mono text-[11.5px] text-muted-foreground'>
          {status?.models.length ? status.models.join(' · ') : '模型状态未知'}
        </p>
        <p className='flex min-w-0 items-center text-[11.5px] leading-5'>
          <StatusMark
            tone={{ key: state, cls: tones[state], text: labels[state] }}
            className='px-0'
          />
        </p>
      </div>
      <div className={BLADE_FOOTER}>
        {slots == null ? (
          <span>
            执行槽位{' '}
            <b className='font-semibold text-foreground tabular-nums'>
              {status?.active_requests ?? '—'}
            </b>
            /—
          </span>
        ) : (
          <CapacityBar
            label='执行槽位'
            used={status?.active_requests ?? null}
            max={slots}
          />
        )}
        <span className='ms-auto whitespace-nowrap'>
          常驻会话{' '}
          <span className='tabular-nums'>
            <b className='font-semibold text-foreground'>
              {status?.resident_sessions ?? '—'}
            </b>
            /{status?.resident_capacity ?? '—'}
          </span>
        </span>
      </div>
    </article>
  )
}

/**
 * Airoam Relay 在席位池面板里的那一段。它不是 ReClaude 席位，不计入上面的席位统计，
 * 但和席位排在同一张网格里。
 */
export function AiroamRelay({ enabled }: { enabled: boolean }) {
  const query = useQuery({
    queryKey: ['panel', 'airoam-relay'],
    queryFn: () => api<RelayStatus>('/api/panel/airoam-relay'),
    enabled,
    retry: false,
    refetchInterval: 30_000,
  })
  if (!enabled) return null
  return (
    <RackZone
      tone='none'
      label='其他 Relay'
      count={1}
      hint='不计入上面的席位统计'
      color='var(--status-none)'
      minBlade={SEAT_BLADE_MIN}
    >
      <AiroamRelayCard status={query.error ? undefined : query.data} />
    </RackZone>
  )
}
