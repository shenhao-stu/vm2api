import {
  relayAvailability,
  relayRunning,
  type NativeRelay,
  type RelayAvailability,
} from '../native-relay-state'
import { fmtResetIn } from './format'
import { capacityView, perfView } from './perf-model'
import {
  planLevel,
  planUsageView,
  type PlanLevel,
  type PlanUsageView,
} from './plan-usage-model'

/**
 * Relay 池的汇总。回答两个问题：现在能不能接新请求，以及最先撑不住的是哪个席位。
 * 只统计有可信读数的席位；读不到的席位算「未知」，不算空闲也不算用尽。
 */

export const AVAILABILITY_ORDER: RelayAvailability[] = [
  'serving',
  'partial',
  'cooling',
  'swap',
  'paused',
  'fault',
  'unknown',
]

/** 余量低于它的席位算瓶颈，对应已用 ≥80% 的预警线。 */
const TIGHT_REMAINING = 20
/** 所有可调度席位的余量都低于它时，整池算紧张，对应已用 ≥95%。 */
const CRITICAL_REMAINING = 5

export type HeadroomKey = 'five_hour' | 'seven_day'

export type HeadroomSeat = {
  id: string
  name: string
  /** 可信的剩余百分比；没有可信读数时为 null。 */
  remaining: number | null
  resetsAtMs: number | null
  /** 能接新请求的席位才参与「最低余量」。 */
  schedulable: boolean
  level: PlanLevel | null
  /** 官方报告额外用量已开启：窗口用满后按量继续，不会停。 */
  overage: boolean
}

export type Headroom = {
  key: HeadroomKey
  /** 与卡片同序，一席一格。 */
  seats: HeadroomSeat[]
  lowest: HeadroomSeat | null
  /** 可调度且有可信读数的席位数。 */
  known: number
}

export type FleetPerf = {
  /** 各席位统计窗口一致时的秒数；不一致时为 null。 */
  windowSeconds: number | null
  reporting: number
  requests: number
  failed: number
  successRatio: number | null
  /** 按提示词 token 加权。 */
  cacheReadRatio: number | null
  /** 各席位首包中位数按成功请求数加权，不是全池的真实中位数。 */
  firstEventP50: number | null
  /** 首段可见文本，同样按成功请求数加权；首包还没有数据时用它。 */
  firstTextP50: number | null
  slowest: { name: string; firstEventP90: number } | null
}

export type FleetBottleneck = {
  kind: 'none_schedulable' | 'slots' | 'headroom' | 'unknown'
  text: string
  /** 最紧的席位；没有时为 null。 */
  seat: { id: string; name: string } | null
}

export type FleetSummary = {
  total: number
  counts: Record<RelayAvailability, number>
  /** worker 在运行的席位数。 */
  online: number
  /** 现在能接新请求的席位数：正常服务或只有部分模型受限。 */
  schedulable: number
  /** 额度冷却或窗口用满的席位数。 */
  exhausted: number
  /** 在途请求合计；一个都读不到时为 null。 */
  inFlight: number | null
  /** 在运行席位的执行槽位合计。 */
  slots: number
  /** 可调度席位上的空闲槽位；在途都读不到时为 null。 */
  freeSlots: number | null
  resident: { resident: number; capacity: number; prepared: number } | null
  headroom: Record<HeadroomKey, Headroom>
  perf: FleetPerf | null
  verdict: { cls: 'ok' | 'caution' | 'warn' | 'bad' | 'none'; text: string }
  bottleneck: FleetBottleneck
}

const SCHEDULABLE: ReadonlySet<RelayAvailability> = new Set([
  'serving',
  'partial',
])

type Seat = {
  relay: NativeRelay
  availability: RelayAvailability
  schedulable: boolean
  plan: PlanUsageView
}

function headroomOf(seats: Seat[], key: HeadroomKey): Headroom {
  const rows = seats.map<HeadroomSeat>((seat) => {
    const window = seat.plan.windows.find((w) => w.key === key)
    const used = window?.usedPercent ?? null
    return {
      id: seat.relay.id,
      name: seat.relay.name,
      remaining: used == null ? null : Math.max(0, 100 - used),
      resetsAtMs: window?.resetsAtMs ?? null,
      schedulable: seat.schedulable,
      level: used == null ? null : planLevel(used),
      overage: seat.plan.extraUsage === true,
    }
  })
  const known = rows.filter((row) => row.schedulable && row.remaining != null)
  const lowest = known.reduce<HeadroomSeat | null>(
    (best, row) =>
      best == null || row.remaining! < best.remaining! ? row : best,
    null
  )
  return { key, seats: rows, lowest, known: known.length }
}

function perfOf(relays: NativeRelay[]): FleetPerf | null {
  const rows = relays.flatMap((relay) => {
    const perf = perfView(relay)
    return perf && perf.requests > 0 ? [{ relay, perf }] : []
  })
  if (!rows.length) return null
  const windows = new Set(rows.map((row) => row.perf.windowSeconds))
  let requests = 0
  let succeeded = 0
  let failed = 0
  let cacheTokens = 0
  let promptTokens = 0
  let latencyWeight = 0
  let latencySum = 0
  let textWeight = 0
  let textSum = 0
  let slowest: FleetPerf['slowest'] = null
  for (const { relay, perf } of rows) {
    requests += perf.requests
    succeeded += perf.succeeded
    failed += perf.failed
    if (perf.cacheReadRatio != null && perf.inputTokens) {
      cacheTokens += perf.cacheReadRatio * perf.inputTokens
      promptTokens += perf.inputTokens
    }
    if (perf.firstEventP50 != null && perf.succeeded > 0) {
      latencySum += perf.firstEventP50 * perf.succeeded
      latencyWeight += perf.succeeded
    }
    if (perf.firstTextP50 != null && perf.succeeded > 0) {
      textSum += perf.firstTextP50 * perf.succeeded
      textWeight += perf.succeeded
    }
    if (
      perf.firstEventP90 != null &&
      perf.firstEventP90 > (slowest?.firstEventP90 ?? -1)
    )
      slowest = { name: relay.name, firstEventP90: perf.firstEventP90 }
  }
  const finished = succeeded + failed
  return {
    windowSeconds: windows.size === 1 ? [...windows][0] : null,
    reporting: rows.length,
    requests,
    failed,
    successRatio: finished > 0 ? succeeded / finished : null,
    cacheReadRatio: promptTokens > 0 ? cacheTokens / promptTokens : null,
    firstEventP50: latencyWeight > 0 ? latencySum / latencyWeight : null,
    firstTextP50: textWeight > 0 ? textSum / textWeight : null,
    slowest,
  }
}

const WINDOW_NAME: Record<HeadroomKey, string> = {
  five_hour: '5H',
  seven_day: '7D',
}

const AVAILABILITY_WORD: Record<RelayAvailability, string> = {
  serving: '可调度',
  partial: '部分可用',
  cooling: '额度冷却',
  swap: '换号保护',
  paused: '已暂停',
  fault: '待检查',
  unknown: '状态未知',
}

export function availabilityWord(availability: RelayAvailability) {
  return AVAILABILITY_WORD[availability]
}

function bottleneckOf(
  summary: Pick<
    FleetSummary,
    'schedulable' | 'freeSlots' | 'counts' | 'headroom'
  >,
  now: number
): FleetBottleneck {
  if (!summary.schedulable) {
    const reasons = AVAILABILITY_ORDER.filter(
      (key) => !SCHEDULABLE.has(key) && summary.counts[key] > 0
    ).map((key) => `${summary.counts[key]} 个${AVAILABILITY_WORD[key]}`)
    return {
      kind: 'none_schedulable',
      text: `没有可调度的席位：${reasons.join('，')}`,
      seat: null,
    }
  }
  if (summary.freeSlots === 0)
    return {
      kind: 'slots',
      text: '可调度席位的执行槽位都在用，新请求要等在途请求结束',
      seat: null,
    }
  const tightest = (['five_hour', 'seven_day'] as const)
    .flatMap((key) => {
      const lowest = summary.headroom[key].lowest
      return lowest ? [{ key, lowest }] : []
    })
    .sort((a, b) => a.lowest.remaining! - b.lowest.remaining!)[0]
  if (!tightest)
    return {
      kind: 'unknown',
      text: '可调度席位还没有可信的额度读数',
      seat: null,
    }
  const { key, lowest } = tightest
  const remaining = Math.round(lowest.remaining!)
  const reset = fmtResetIn(lowest.resetsAtMs, now)
  return {
    kind: 'headroom',
    text: `${remaining <= TIGHT_REMAINING ? '瓶颈' : '最紧'}：${lowest.name} · ${WINDOW_NAME[key]} 余 ${remaining}%${reset ? `，${reset}` : ''}${lowest.overage ? '（额外用量已开启，用满后按量继续）' : ''}`,
    seat: { id: lowest.id, name: lowest.name },
  }
}

export function fleetSummary(relays: NativeRelay[], now: number): FleetSummary {
  const seats = relays.map<Seat>((relay) => {
    const availability = relayAvailability(relay, now)
    return {
      relay,
      availability,
      schedulable: SCHEDULABLE.has(availability),
      plan: planUsageView(relay, now),
    }
  })
  const counts: Record<RelayAvailability, number> = {
    serving: 0,
    partial: 0,
    cooling: 0,
    swap: 0,
    paused: 0,
    fault: 0,
    unknown: 0,
  }
  let online = 0
  let slots = 0
  let inFlight: number | null = null
  let freeSlots: number | null = null
  const pooled = { seats: 0, resident: 0, capacity: 0, prepared: 0 }
  for (const seat of seats) {
    counts[seat.availability] += 1
    const capacity = capacityView(seat.relay)
    if (capacity.active != null) inFlight = (inFlight ?? 0) + capacity.active
    if (!relayRunning(seat.relay)) continue
    online += 1
    slots += capacity.slots
    if (seat.schedulable && capacity.free != null)
      freeSlots = (freeSlots ?? 0) + capacity.free
    if (capacity.pool) {
      pooled.seats += 1
      pooled.resident += capacity.pool.resident
      pooled.capacity += capacity.pool.capacity
      pooled.prepared += capacity.pool.prepared ?? 0
    }
  }
  const schedulable = counts.serving + counts.partial
  const headroom = {
    five_hour: headroomOf(seats, 'five_hour'),
    seven_day: headroomOf(seats, 'seven_day'),
  }
  // 一个席位的余量取它两个窗口里更低的那个；任何一个没有可信读数就不下结论。
  const critical =
    schedulable > 0 &&
    seats
      .filter((seat) => seat.schedulable)
      .every((seat) => {
        const remaining = (['five_hour', 'seven_day'] as const).map(
          (key) =>
            headroom[key].seats.find((row) => row.id === seat.relay.id)
              ?.remaining ?? null
        )
        const known = remaining.filter((value) => value != null)
        return known.length > 0 && Math.min(...known) <= CRITICAL_REMAINING
      })
  const verdict: FleetSummary['verdict'] = !relays.length
    ? { cls: 'none', text: '没有席位' }
    : !schedulable
      ? { cls: 'bad', text: '暂不可承接新请求' }
      : freeSlots === 0
        ? { cls: 'warn', text: '执行槽位已占满' }
        : critical
          ? { cls: 'caution', text: '可承接，余量紧张' }
          : { cls: 'ok', text: '可承接新请求' }
  return {
    total: relays.length,
    counts,
    online,
    schedulable,
    exhausted: counts.cooling,
    inFlight,
    slots,
    freeSlots,
    resident: pooled.seats
      ? {
          resident: pooled.resident,
          capacity: pooled.capacity,
          prepared: pooled.prepared,
        }
      : null,
    headroom,
    perf: perfOf(relays),
    verdict,
    bottleneck: bottleneckOf({ schedulable, freeSlots, counts, headroom }, now),
  }
}
