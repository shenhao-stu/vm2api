import {
  relayAvailability,
  relayRunning,
  type NativeRelay,
  type RelayAvailability,
} from '../native-relay-state'
import { capacityView, perfView } from './perf-model'
import {
  planLevel,
  planUsageView,
  type PlanLevel,
  type PlanUsageView,
} from './plan-usage-model'

/**
 * Relay 席位池的汇总，给机架头和分段用。回答三件事：现在能不能接新请求、
 * 席位分别处在什么状态、最先撑不住的是哪个席位。
 * 只统计有可信读数的席位；读不到的席位算「待检查」，不算空闲也不算用尽。
 */

/** 机架头构成条上的五个分组，健康的在前。 */
export type RackGroupKey = 'available' | 'cooling' | 'swap' | 'paused' | 'check'

export type RackGroupDef = {
  key: RackGroupKey
  label: string
  color: string
}

export const RACK_GROUPS: readonly RackGroupDef[] = [
  { key: 'available', label: '可调度', color: 'var(--status-ok-solid)' },
  { key: 'cooling', label: '额度冷却', color: 'var(--status-caution-solid)' },
  { key: 'swap', label: '换号保护', color: 'var(--status-warn-solid)' },
  { key: 'paused', label: '已停调', color: 'var(--status-none)' },
  { key: 'check', label: '待检查', color: 'var(--status-bad-solid)' },
]

const GROUP_OF: Record<RelayAvailability, RackGroupKey> = {
  serving: 'available',
  // 只有部分模型受限的席位照常接其余模型的请求。
  partial: 'available',
  cooling: 'cooling',
  swap: 'swap',
  paused: 'paused',
  fault: 'check',
  unknown: 'check',
}

export function rackGroupOf(relay: NativeRelay, now: number): RackGroupKey {
  return GROUP_OF[relayAvailability(relay, now)]
}

/**
 * 机架里的分段。已停调和待检查合成一段：两者都要人来处理，分开只会多扫一段；
 * 构成条上仍然分开计数。不接单的席位同时有好几种原因时再并成「暂不接单」一段，
 * 免得每种原因各占一行、每行只有一块刀片。
 */
export type RackZoneKey = 'available' | 'cooling' | 'swap' | 'held' | 'out'

export type SeatZone = {
  key: RackZoneKey
  label: string
  hint: string
  /** StatusMark 的形状档。 */
  tone: 'ok' | 'caution' | 'warn' | 'bad' | 'off'
  color: string
  relays: NativeRelay[]
}

const color = (key: RackGroupKey) =>
  RACK_GROUPS.find((group) => group.key === key)!.color

/** 并成一段时的先后：要人处理的在前，自己会恢复的在后，只是停着的最后。 */
const OUT_ORDER: readonly {
  key: RackGroupKey
  tone: SeatZone['tone']
}[] = [
  { key: 'check', tone: 'bad' },
  { key: 'swap', tone: 'warn' },
  { key: 'cooling', tone: 'caution' },
  { key: 'paused', tone: 'off' },
]

export function seatZones(relays: NativeRelay[], now: number): SeatZone[] {
  const by = (key: RackGroupKey) =>
    relays.filter((relay) => rackGroupOf(relay, now) === key)
  const paused = by('paused')
  const check = by('check')
  const available: SeatZone = {
    key: 'available',
    label: '可调度',
    hint: '正在接单',
    tone: 'ok',
    color: color('available'),
    relays: by('available'),
  }
  const out: SeatZone[] = [
    {
      key: 'cooling',
      label: '额度冷却',
      hint: '窗口用满或限流，到点自动恢复',
      tone: 'caution',
      color: color('cooling'),
      relays: by('cooling'),
    },
    {
      key: 'swap',
      label: '换号保护',
      hint: '会话已迁移到其他席位',
      tone: 'warn',
      color: color('swap'),
      relays: by('swap'),
    },
    {
      key: 'held',
      label:
        paused.length && check.length
          ? '已停调 / 待检查'
          : check.length
            ? '待检查'
            : '已停调',
      hint: check.length
        ? '核对并处理后才能恢复调度'
        : '人工停了调度，在途请求不受影响',
      tone: check.length ? 'bad' : 'off',
      color: color(check.length ? 'check' : 'paused'),
      // 要处理的排在只是停着的前面。
      relays: [...check, ...paused],
    },
  ]
  const zones = [available, ...out].filter((zone) => zone.relays.length)
  if (out.filter((zone) => zone.relays.length).length < 2) return zones
  const groups = OUT_ORDER.map((group) => ({
    ...group,
    label: RACK_GROUPS.find((row) => row.key === group.key)!.label,
    relays: by(group.key),
  })).filter((group) => group.relays.length)
  return [
    ...(available.relays.length ? [available] : []),
    {
      key: 'out',
      label: '暂不接单',
      hint: groups
        .map((group) => `${group.label} ${group.relays.length}`)
        .join(' · '),
      tone: groups[0].tone,
      color: color(groups[0].key),
      relays: groups.flatMap((group) => group.relays),
    },
  ]
}

export type HeadroomKey = 'five_hour' | 'seven_day'

/** 某个窗口里余量最低的可调度席位。 */
export type Headroom = {
  id: string
  name: string
  /** 可信的剩余百分比，0–100。 */
  remaining: number
  resetsAtMs: number | null
  level: PlanLevel
  /** 官方报告额外用量已开启：窗口用满后按量继续，不会停。 */
  overage: boolean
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

export type FleetSummary = {
  total: number
  counts: Record<RelayAvailability, number>
  groups: Record<RackGroupKey, number>
  /** 现在能接新请求的席位数：正常服务或只有部分模型受限。 */
  schedulable: number
  /** 在途请求合计；一个都读不到时为 null。 */
  inFlight: number | null
  /** 在运行席位的执行槽位合计。 */
  slots: number
  /** 可调度席位上的空闲槽位；在途都读不到时为 null。 */
  freeSlots: number | null
  /** 可调度席位里各窗口余量最低的那个；没有可信读数时为 null。 */
  headroom: Record<HeadroomKey, Headroom | null>
  perf: FleetPerf | null
  verdict: { cls: 'ok' | 'caution' | 'warn' | 'bad' | 'none'; text: string }
}

const SCHEDULABLE: ReadonlySet<RelayAvailability> = new Set([
  'serving',
  'partial',
])

type Seat = {
  relay: NativeRelay
  name: string
  schedulable: boolean
  plan: PlanUsageView
}

function headroomOf(seats: Seat[], key: HeadroomKey): Headroom | null {
  let lowest: Headroom | null = null
  for (const seat of seats) {
    if (!seat.schedulable) continue
    const window = seat.plan.windows.find((w) => w.key === key)
    const used = window?.usedPercent
    if (used == null) continue
    const remaining = Math.max(0, 100 - used)
    if (lowest == null || remaining < lowest.remaining)
      lowest = {
        id: seat.relay.id,
        name: seat.name,
        remaining,
        resetsAtMs: window?.resetsAtMs ?? null,
        level: planLevel(used),
        overage: seat.plan.extraUsage === true,
      }
  }
  return lowest
}

function perfOf(seats: Seat[]): FleetPerf | null {
  const rows = seats.flatMap((seat) => {
    const perf = perfView(seat.relay)
    return perf && perf.requests > 0 ? [{ name: seat.name, perf }] : []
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
  for (const { name, perf } of rows) {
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
      slowest = { name, firstEventP90: perf.firstEventP90 }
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

const SEPARATOR = ' · '

/**
 * 席位的短名：去掉所有席位名字里共有的前缀段（例如「ReClaude · AgentNAS · 」），
 * 刀片上只留能把它们区分开的那一段。只有一个席位时没有可比的对象，
 * 就去掉固定的「ReClaude」和节点名。完整名字留在提示和详情里。
 */
export function seatShortNames(relays: NativeRelay[]): Map<string, string> {
  const parts = relays.map((relay) => relay.name.split(SEPARATOR))
  let shared = 0
  if (relays.length > 1) {
    // 每个名字至少留下最后一段。
    const limit = Math.min(...parts.map((segments) => segments.length)) - 1
    while (
      shared < limit &&
      parts.every((segments) => segments[shared] === parts[0][shared])
    )
      shared += 1
  }
  return new Map(
    relays.map((relay, index) => {
      let segments = parts[index].slice(shared)
      if (relays.length === 1)
        while (
          segments.length > 1 &&
          (segments[0] === 'ReClaude' || segments[0] === relay.node)
        )
          segments = segments.slice(1)
      return [relay.id, segments.join(SEPARATOR) || relay.name]
    })
  )
}

export function fleetSummary(relays: NativeRelay[], now: number): FleetSummary {
  const names = seatShortNames(relays)
  const counts: Record<RelayAvailability, number> = {
    serving: 0,
    partial: 0,
    cooling: 0,
    swap: 0,
    paused: 0,
    fault: 0,
    unknown: 0,
  }
  const groups: Record<RackGroupKey, number> = {
    available: 0,
    cooling: 0,
    swap: 0,
    paused: 0,
    check: 0,
  }
  let slots = 0
  let inFlight: number | null = null
  let freeSlots: number | null = null
  const seats = relays.map<Seat>((relay) => {
    const availability = relayAvailability(relay, now)
    const schedulable = SCHEDULABLE.has(availability)
    counts[availability] += 1
    groups[GROUP_OF[availability]] += 1
    const capacity = capacityView(relay)
    if (capacity.active != null) inFlight = (inFlight ?? 0) + capacity.active
    if (relayRunning(relay)) {
      slots += capacity.slots
      if (schedulable && capacity.free != null)
        freeSlots = (freeSlots ?? 0) + capacity.free
    }
    return {
      relay,
      name: names.get(relay.id) ?? relay.name,
      schedulable,
      plan: planUsageView(relay, now),
    }
  })
  const schedulable = groups.available
  const verdict: FleetSummary['verdict'] = !relays.length
    ? { cls: 'none', text: '没有席位' }
    : !schedulable
      ? { cls: 'bad', text: '无可用席位' }
      : freeSlots === 0
        ? { cls: 'warn', text: '执行槽位已占满' }
        : schedulable === 1 && relays.length > 1
          ? // 只剩一个席位在接单：它再出状况就没有可切换的去处。
            { cls: 'caution', text: '仅剩 1 席可调度' }
          : schedulable < relays.length
            ? { cls: 'ok', text: `${schedulable}/${relays.length} 席可调度` }
            : { cls: 'ok', text: '可承接新请求' }
  return {
    total: relays.length,
    counts,
    groups,
    schedulable,
    inFlight,
    slots,
    freeSlots,
    headroom: {
      five_hour: headroomOf(seats, 'five_hour'),
      seven_day: headroomOf(seats, 'seven_day'),
    },
    perf: perfOf(seats),
    verdict,
  }
}
