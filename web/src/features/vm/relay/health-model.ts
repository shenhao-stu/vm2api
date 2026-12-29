import {
  syncWarning,
  upstreamSwapRecord,
  type NativeRelay,
} from '../native-relay-state'
import { finite, fmtClock, fmtDuration } from './format'
import { launchBackoffText } from './perf-model'

/**
 * 席位的四项健康检查：出口、授权、原生环境、Relay worker。
 * 管理连接断开时返回的是配置里的占位数据，四项一律是「未知」，不当成故障。
 */
export type HealthCheck = {
  key: 'exit' | 'auth' | 'native' | 'worker'
  /** 正常时只显示这个短名。 */
  label: string
  cls: 'ok' | 'warn' | 'bad' | 'off' | 'none'
  /** 这一项现在的结论。 */
  text: string
  detail?: string
}

export function healthChecks(relay: NativeRelay): HealthCheck[] {
  const { guard, runtime } = relay
  if (relay.management_unavailable)
    return (
      [
        ['exit', '出口'],
        ['auth', '授权'],
        ['native', '环境'],
        ['worker', 'Worker'],
      ] as const
    ).map(([key, label]) => ({
      key,
      label,
      cls: 'none',
      text: `${label}未知`,
      detail: '管理连接不可用，读不到这一项',
    }))
  const observed =
    guard.observed_ip && guard.observed_ip !== guard.expected_ip
      ? `，实测 ${guard.observed_ip}`
      : ''
  const exit: HealthCheck = guard.latched
    ? {
        key: 'exit',
        label: '出口',
        cls: 'bad',
        text: '出口锁存',
        detail: `出口守卫已锁存，需人工排查。锁定出口 ${guard.expected_ip}${observed}`,
      }
    : !guard.ready
      ? {
          key: 'exit',
          label: '出口',
          cls: 'warn',
          text: '出口待核验',
          detail: `出口守卫还没有通过核验。锁定出口 ${guard.expected_ip}${observed}`,
        }
      : {
          key: 'exit',
          label: '出口',
          cls: 'ok',
          text: '出口已锁定',
          detail: `请求固定从 ${guard.expected_ip} 出站`,
        }
  const auth: HealthCheck = runtime.revoked
    ? {
        key: 'auth',
        label: '授权',
        cls: 'bad',
        text: '授权已吊销',
        detail: '原生设备授权被吊销，对应账号已暂停调度',
      }
    : relay.authorization_latched || runtime.auth_latched
      ? {
          key: 'auth',
          label: '授权',
          cls: 'bad',
          text: '授权锁存',
          detail: '授权锁存需人工排查，启动不会解锁',
        }
      : { key: 'auth', label: '授权', cls: 'ok', text: '授权正常' }
  const sync = syncWarning(runtime)
  const native: HealthCheck = !runtime.container_running
    ? {
        key: 'native',
        label: '环境',
        cls: 'warn',
        text: '容器未运行',
        detail: '原生容器没有在运行',
      }
    : sync
      ? {
          key: 'native',
          label: '环境',
          cls: 'warn',
          text: sync,
          detail:
            runtime.http_ready && runtime.account_sync === 'retrying'
              ? '上游未答复账号同步，当前 worker 仍可服务。'
              : '上游未答复账号同步，请检查出口连接和服务状态。',
        }
      : runtime.failed_checks.length
        ? {
            key: 'native',
            label: '环境',
            cls: 'warn',
            text: runtime.failed_checks.includes('native_account_unavailable')
              ? '底层号不可用'
              : runtime.failed_checks.includes('native_account_needs_review')
                ? '底层号待核对'
                : '环境检查未过',
            detail: runtime.failed_checks.join('、'),
          }
        : { key: 'native', label: '环境', cls: 'ok', text: '原生环境正常' }
  const worker: HealthCheck = !runtime.http_active
    ? runtime.http_active === false
      ? {
          key: 'worker',
          label: 'Worker',
          cls: 'off',
          text: 'Worker 已停止',
          detail: 'Relay 工作进程没有在运行',
        }
      : {
          key: 'worker',
          label: 'Worker',
          cls: 'none',
          text: 'Worker 状态未知',
          detail: '正在启动或停止，或管理端问不到 systemd',
        }
    : runtime.management_paused
      ? {
          key: 'worker',
          label: 'Worker',
          cls: 'off',
          text: 'Worker 管理暂停',
          detail: '管理端已关闭新请求准入',
        }
      : !runtime.http_ready
        ? {
            key: 'worker',
            label: 'Worker',
            cls: 'warn',
            ...(runtime.provider_refusal?.holding
              ? {
                  text: '上游拒绝后停接',
                  detail:
                    '至少停 3 分钟，并等官方 CLI 读到一次额度才恢复；可点「同步额度」立即读取',
                }
              : {
                  text: 'Worker 未就绪',
                  detail: '工作进程在运行，但健康检查没有通过',
                }),
          }
        : { key: 'worker', label: 'Worker', cls: 'ok', text: 'Worker 就绪' }
  return [exit, auth, native, worker]
}

export type SeatNotice = {
  key: string
  cls: 'caution' | 'warn' | 'bad' | 'info' | 'none'
  text: string
  /** 悬停提示里的补充：起止时间、次数。 */
  hint?: string
}

const instant = (value: unknown) => (finite(value) && value > 0 ? value : null)

export type UpstreamSwapView =
  | {
      phase: 'active'
      sinceMs: number | null
      lastSeenMs: number | null
      count: number | null
      /** 「已持续 12分钟」；不知道从什么时候开始就不写。 */
      lasted: string | null
    }
  | {
      phase: 'cleared'
      clearedMs: number
      /** 恢复时底层号已经换成了新号。 */
      replaced: boolean
      count: number | null
    }

/**
 * 上游换号保护的两个阶段：
 * - `active`：上游把席位背后的账号换掉了，调度已暂停，会话自动迁到其他席位；
 * - `cleared`：底层号已恢复，但调度还停着，等管理员核对后手动恢复。
 * 字段缺失、未激活且没有待恢复的调度，都返回 null。
 */
export function upstreamSwap(
  relay: NativeRelay,
  now: number
): UpstreamSwapView | null {
  const swap = upstreamSwapRecord(relay)
  if (!swap) return null
  const count = finite(swap.count) && swap.count > 0 ? swap.count : null
  if (swap.active === true) {
    const since = instant(swap.since_ms)
    return {
      phase: 'active',
      sinceMs: since,
      lastSeenMs: instant(swap.last_seen_ms),
      count,
      lasted:
        since == null
          ? null
          : `已持续 ${fmtDuration(Math.max(0, now - since))}`,
    }
  }
  const cleared = instant(swap.cleared_ms)
  if (cleared == null || relay.sub.schedulable !== false) return null
  return {
    phase: 'cleared',
    clearedMs: cleared,
    replaced: swap.replaced === true,
    count,
  }
}

export const UPSTREAM_SWAP_TEXT = '上游换号保护 · 会话已迁移'

const SEAT_FAULTS: Record<string, string> = {
  http_stopped: 'HTTP 工作进程已停止',
  daemon_stale: '守护进程无心跳',
  upgrade_required: '客户端版本被上游拒绝',
  launch_failures: 'CLI 连续启动失败',
}

/** 需要管理员知道、但不属于四项健康检查的情况。 */
export function seatNotices(relay: NativeRelay, now: number): SeatNotice[] {
  const notices: SeatNotice[] = []
  if (relay.management_unavailable) {
    notices.push({
      key: 'management',
      cls: 'none',
      text: '管理连接不可用，运行状态与额度暂时读不到',
    })
    return notices
  }
  if (relay.reading_age_seconds)
    notices.push({
      key: 'management',
      cls: 'none',
      text: `管理连接暂时中断，显示的是 ${Math.max(1, Math.floor(relay.reading_age_seconds / 60))} 分钟前的读数，恢复后自动更新`,
    })
  const swap = upstreamSwap(relay, now)
  const times = (parts: (string | null)[]) =>
    parts.filter(Boolean).join('，') || undefined
  if (swap?.phase === 'active')
    notices.push({
      key: 'upstream_swap',
      cls: 'warn',
      text: swap.lasted
        ? `${UPSTREAM_SWAP_TEXT} · ${swap.lasted}`
        : UPSTREAM_SWAP_TEXT,
      hint: times([
        swap.sinceMs == null ? null : `开始 ${fmtClock(swap.sinceMs)}`,
        swap.lastSeenMs == null
          ? null
          : `最近一次 ${fmtClock(swap.lastSeenMs)}`,
        swap.count == null ? null : `累计 ${swap.count} 次`,
      ]),
    })
  if (swap?.phase === 'cleared')
    notices.push({
      key: 'upstream_swap_cleared',
      cls: 'info',
      text: `底层号已恢复${swap.replaced ? ' · 已更换新号' : ''} · 调度仍暂停`,
      hint: times([
        '核对后用调度开关恢复',
        `恢复于 ${fmtClock(swap.clearedMs)}`,
        swap.count == null ? null : `累计换号 ${swap.count} 次`,
      ]),
    })
  if (relay.sub.shared_policy_matches === false)
    notices.push({
      key: 'policy',
      cls: 'warn',
      text: '调度配置与共享池约定不一致，核对后可恢复调度',
    })
  if (relay.seat_quota_paused)
    notices.push({
      key: 'seat_quota',
      cls: 'caution',
      text: '席位美元额度用尽，已自动停调；额度恢复后自动恢复',
      hint: '在途请求不受影响',
    })
  if (relay.seat_fault_pause) {
    const faults = relay.seat_fault_pause.faults
    notices.push({
      key: 'seat_fault',
      cls: 'warn',
      text: `席位无法服务，已自动停调：${faults.map((name) => SEAT_FAULTS[name] ?? name).join('、') || '原因读不到'}`,
      hint: faults.includes('http_stopped')
        ? '启动后需人工恢复调度'
        : '有恢复证据才会恢复，不按时间放行；未开启自动恢复的席位需人工恢复',
    })
  }
  const backoff = launchBackoffText(relay)
  if (backoff) notices.push({ key: 'launch', cls: 'warn', text: backoff })
  return notices
}

/** 刀片上只放最要紧的一条；其余的在详情里。顺序就是 `seatNotices` 的顺序。 */
export function seatNotice(relay: NativeRelay, now: number): SeatNotice | null {
  return seatNotices(relay, now)[0] ?? null
}

/** 没通过的健康检查的名字，跟在状态后面；全部通过或读不到时为空。 */
export function failingChecks(relay: NativeRelay): HealthCheck[] {
  return healthChecks(relay).filter(
    (check) => check.cls !== 'ok' && check.cls !== 'none'
  )
}
