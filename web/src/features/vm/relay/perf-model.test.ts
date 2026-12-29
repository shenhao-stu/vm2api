import { describe, expect, it } from 'vitest'
import {
  canResumeSchedule,
  canStopRelay,
  canSyncUsage,
  relayAvailability,
  relayState,
  relayTone,
} from '../native-relay-state'
import { healthChecks, seatNotices, upstreamSwap } from './health-model'
import {
  capacityView,
  launchBackoffText,
  perfView,
  successLevel,
} from './perf-model'
import { MINUTE, NOW, perfFixture, relayFixture } from './test-fixtures'

describe('relay performance and capacity', () => {
  it('has no performance view for a backend that does not report one', () => {
    expect(perfView(relayFixture())).toBeNull()
    expect(
      perfView(relayFixture({ runtime: { performance: null } }))
    ).toBeNull()
  })

  it('derives success and cold-start shares from the reported counts', () => {
    const perf = perfView(
      relayFixture({ runtime: { performance: perfFixture() } })
    )!
    // 128 次里 1 次是调用方自己断开的：不算成功，也不算失败。
    expect(perf.successRatio).toBeCloseTo(126 / 127)
    expect(perf.coldStartRatio).toBeCloseTo(0.04)
    expect(perf.firstEventP50).toBe(1240)
    expect(perf.firstEventP90).toBe(2810)
    expect(perf.cacheReadRatio).toBe(0.874)
    expect(perf.errors).toEqual([{ code: 'upstream_overloaded', count: 1 }])
  })

  it('falls back to cold starts over requests when reuse is not reported', () => {
    const perf = perfView(
      relayFixture({
        runtime: {
          performance: perfFixture({
            warm_reuse_ratio: null,
            cold_starts: 32,
          }),
        },
      })
    )!
    expect(perf.coldStartRatio).toBe(0.25)
  })

  it('keeps an idle window empty instead of reporting zeros', () => {
    const perf = perfView(
      relayFixture({
        runtime: {
          performance: perfFixture({
            requests: 0,
            succeeded: 0,
            failed: 0,
            errors: [],
            cache_read_ratio: null,
            first_event_ms_p50: null,
            first_event_ms_p90: null,
            first_text_ms_p50: null,
            cold_starts: 0,
            warm_reuse_ratio: null,
            input_tokens: 0,
            output_tokens: 0,
          }),
        },
      })
    )!
    expect(perf.successRatio).toBeNull()
    expect(perf.coldStartRatio).toBeNull()
    expect(perf.cacheReadRatio).toBeNull()
    expect(perf.firstEventP50).toBeNull()
  })

  it('rejects out-of-range ratios and malformed error rows', () => {
    const perf = perfView(
      relayFixture({
        runtime: {
          performance: perfFixture({
            cache_read_ratio: 1.4,
            first_event_ms_p50: -1,
            errors: [
              { code: 'usage_limit_reached', count: 2 },
              { code: 7, count: 1 } as unknown as {
                code: string
                count: number
              },
            ],
          }),
        },
      })
    )!
    expect(perf.cacheReadRatio).toBeNull()
    expect(perf.firstEventP50).toBeNull()
    expect(perf.errors).toEqual([{ code: 'usage_limit_reached', count: 2 }])
  })

  it('grades the success rate like the fleet pulse', () => {
    expect(successLevel(null)).toBeNull()
    expect(successLevel(0.992)).toBe('ok')
    expect(successLevel(0.95)).toBe('ok')
    expect(successLevel(0.934)).toBe('caution')
    expect(successLevel(0.79)).toBe('bad')
  })

  it('uses the worker slots when reported and the configured limit otherwise', () => {
    expect(
      capacityView(relayFixture({ runtime: { active_requests: 2 } }))
    ).toEqual({ active: 2, slots: 10, free: 8, saturated: false, pool: null })
    const full = capacityView(
      relayFixture({
        runtime: {
          active_requests: 6,
          execution_slots: 6,
          pool: {
            capacity: 8,
            resident: 8,
            busy: 6,
            pending_tools_sessions: 2,
            prepared: 0,
          },
        },
      })
    )
    expect(full).toMatchObject({ slots: 6, free: 0, saturated: true })
    expect(full.pool).toEqual({
      resident: 8,
      capacity: 8,
      busy: 6,
      prepared: 0,
      pendingTools: 2,
    })
    // 管理端读不到在途数时不当成 0。
    const unknown = capacityView(
      relayFixture({ runtime: { active_requests: null } })
    )
    expect(unknown).toMatchObject({
      active: null,
      free: null,
      saturated: false,
    })
  })

  it('mentions the launch backoff only after a failure', () => {
    const backoff = (failures: number, retry: number, probing = false) =>
      launchBackoffText(
        relayFixture({
          runtime: {
            launch_backoff: {
              failures,
              retry_in_seconds: retry,
              probing,
            },
          },
        })
      )
    expect(launchBackoffText(relayFixture())).toBeNull()
    expect(backoff(0, 0)).toBeNull()
    expect(backoff(3, 12)).toBe('CLI 连续启动失败 3 次，12 秒后重试')
    expect(backoff(3, 0)).toBe('CLI 连续启动失败 3 次，下一个请求会重新尝试')
    expect(backoff(2, 30, true)).toBe('CLI 连续启动失败 2 次，正在试探恢复')
  })
})

describe('seat health', () => {
  const states = (relay = relayFixture()) =>
    healthChecks(relay).map((check) => `${check.key}:${check.cls}`)

  it('reports four healthy checks and no notice for a running seat', () => {
    expect(states()).toEqual(['exit:ok', 'auth:ok', 'native:ok', 'worker:ok'])
    expect(seatNotices(relayFixture(), NOW)).toEqual([])
  })

  it('does not turn the placeholder of an unreachable seat into faults', () => {
    // 管理端连不上时返回的就是这样的占位：guard 未就绪、检查失败，都不是真读数。
    const relay = relayFixture({
      management_unavailable: true,
      observed_at: 0,
      guard: { ready: false },
      runtime: {
        failed_checks: ['management_unavailable'],
        http_ready: false,
        http_active: undefined as unknown as boolean,
        container_running: undefined as unknown as boolean,
      },
      sub: { schedulable: null },
    })
    expect(states(relay)).toEqual([
      'exit:none',
      'auth:none',
      'native:none',
      'worker:none',
    ])
    expect(seatNotices(relay, NOW).map((notice) => notice.key)).toEqual([
      'management',
    ])
  })

  it('separates an exit latch, a revoked device and a stopped worker', () => {
    expect(
      states(
        relayFixture({
          guard: { ready: false, observed_ip: '198.51.100.9' },
          runtime: { revoked: true, http_active: false },
        })
      )
    ).toEqual(['exit:warn', 'auth:bad', 'native:ok', 'worker:off'])
    expect(
      states(
        relayFixture({
          guard: { latched: true },
          authorization_latched: true,
          runtime: {
            container_running: false,
            http_ready: false,
          },
        })
      )
    ).toEqual(['exit:bad', 'auth:bad', 'native:warn', 'worker:warn'])
    const checks = healthChecks(
      relayFixture({
        guard: { ready: false, observed_ip: '198.51.100.9' },
        runtime: { failed_checks: ['native_account_needs_review'] },
      })
    )
    expect(checks[0].detail).toContain('实测 198.51.100.9')
    expect(checks[2].detail).toBe('native_account_needs_review')
  })

  it('raises notices for policy drift, a seat-quota pause and launch backoff', () => {
    const notices = seatNotices(
      relayFixture({
        seat_quota_paused: true,
        sub: { schedulable: false, shared_policy_matches: false },
        runtime: {
          launch_backoff: { failures: 2, retry_in_seconds: 8, probing: false },
        },
      }),
      NOW
    )
    expect(notices.map((notice) => `${notice.key}:${notice.cls}`)).toEqual([
      'policy:warn',
      'seat_quota:caution',
      'launch:warn',
    ])
  })

  it('does not call a worker stopped when its state is not known', () => {
    const relay = relayFixture({ runtime: { http_active: null } })
    expect(relayState(relay, NOW)).toBe('Worker 状态未知')
    expect(relayAvailability(relay, NOW)).toBe('unknown')
    expect(
      healthChecks(relay).find((check) => check.key === 'worker')
    ).toMatchObject({ cls: 'none', text: 'Worker 状态未知' })
    expect(canStopRelay(relay)).toBe(true)
    expect(canResumeSchedule(relay)).toBe(false)
    const stopped = relayFixture({ runtime: { http_active: false } })
    expect(relayState(stopped, NOW)).toBe('已暂停')
  })

  it('says that a refused seat waits for a reading, and lets one be asked for', () => {
    const worker = (holding: boolean) => {
      const relay = relayFixture({
        runtime: {
          http_ready: false,
          provider_refusal: { holding, seconds_left: 0 },
        },
      })
      expect(canSyncUsage(relay)).toBe(true)
      expect(canResumeSchedule(relay)).toBe(false)
      return healthChecks(relay).find((check) => check.key === 'worker')
    }
    expect(worker(true)).toMatchObject({ cls: 'warn', text: '上游拒绝后停接' })
    expect(worker(false)).toMatchObject({ cls: 'warn', text: 'Worker 未就绪' })
  })

  it('says why the manager stopped scheduling a seat that could not serve', () => {
    const notice = (faults: string[]) =>
      seatNotices(
        relayFixture({ seat_fault_pause: { at: NOW / 1000, faults } }),
        NOW
      ).find((item) => item.key === 'seat_fault')
    expect(notice(['daemon_stale', 'launch_failures'])?.text).toBe(
      '席位无法服务，已自动停调：守护进程无心跳、CLI 连续启动失败'
    )
    expect(notice(['http_stopped'])?.hint).toBe('启动后需人工恢复调度')
    expect(notice([])?.text).toContain('原因读不到')
    expect(
      seatNotices(relayFixture({ seat_fault_pause: null }), NOW).some(
        (item) => item.key === 'seat_fault'
      )
    ).toBe(false)
  })

  it('reads the upstream swap record from the relay item or, on older backends, from runtime', () => {
    const record = {
      active: true,
      since_ms: NOW - 12 * MINUTE,
      last_seen_ms: NOW - 40_000,
      count: 3,
    }
    const expected = {
      phase: 'active',
      sinceMs: NOW - 12 * MINUTE,
      lastSeenMs: NOW - 40_000,
      count: 3,
      lasted: '已持续 12分钟',
    }
    expect(upstreamSwap(relayFixture({ upstream_swap: record }), NOW)).toEqual(
      expected
    )
    expect(
      upstreamSwap(relayFixture({ runtime: { upstream_swap: record } }), NOW)
    ).toEqual(expected)
    // 两处都有时以席位上的为准。
    expect(
      upstreamSwap(
        relayFixture({
          upstream_swap: { ...record, active: false },
          runtime: { upstream_swap: record },
        }),
        NOW
      )
    ).toBeNull()
    expect(upstreamSwap(relayFixture(), NOW)).toBeNull()
    expect(upstreamSwap(relayFixture({ upstream_swap: null }), NOW)).toBeNull()
  })

  it('names the swap and marks the seat unschedulable while it is active', () => {
    const active = relayFixture({
      upstream_swap: {
        active: true,
        since_ms: NOW - 12 * MINUTE,
        last_seen_ms: NOW - 40_000,
        count: 3,
      },
      sub: { schedulable: false },
      runtime: { failed_checks: ['native_account_needs_review'] },
    })
    // 不笼统报「原生环境待检查」，也不落到「已暂停」。
    expect(relayState(active, NOW)).toBe('上游换号保护')
    expect(relayAvailability(active, NOW)).toBe('swap')
    expect(relayTone(active, NOW).cls).toBe('warn')
    const [notice] = seatNotices(active, NOW)
    expect(notice).toMatchObject({
      key: 'upstream_swap',
      cls: 'warn',
      text: '上游换号保护 · 会话已迁移 · 已持续 12分钟',
    })
    expect(notice.hint).toContain('累计 3 次')
    expect(healthChecks(active)[2]).toMatchObject({
      cls: 'warn',
      text: '底层号待核对',
    })

    // 不知道从什么时候开始：只说状态，不编一个时长。
    const undated = seatNotices(
      relayFixture({
        upstream_swap: {
          active: true,
          since_ms: null,
          last_seen_ms: null,
          count: 0,
        },
      }),
      NOW
    )
    expect(undated[0].text).toBe('上游换号保护 · 会话已迁移')
    expect(undated[0].hint).toBeUndefined()
  })

  it('shows unanswered syncs separately and preserves all safety interlocks', () => {
    const checks = ['native_unavailable', 'native_identity_error']
    const live = relayFixture({
      runtime: { failed_checks: checks, account_sync: 'retrying' },
    })
    expect(relayState(live, NOW)).toBe('账号同步重试中')
    expect(relayAvailability(live, NOW)).toBe('serving')
    expect(relayTone(live, NOW).cls).toBe('caution')
    expect(healthChecks(live)[2].text).toBe('账号同步重试中')
    expect(canResumeSchedule(live)).toBe(false)
    const failed = relayFixture({
      runtime: {
        failed_checks: checks,
        http_ready: false,
        account_sync: 'unanswered',
      },
    })
    expect(relayState(failed, NOW)).toBe('账号同步超时')
    expect(relayAvailability(failed, NOW)).toBe('fault')
    expect(healthChecks(failed)[2].text).toBe('账号同步超时')
    for (const patch of [
      { failed_checks: checks, account_sync: undefined },
      { failed_checks: [...checks, 'native_binding_mismatch'] },
      { http_ready: false, failed_checks: checks },
      { container_running: false, failed_checks: checks },
    ]) {
      const relay = relayFixture({ runtime: { ...live.runtime, ...patch } })
      expect(relayAvailability(relay, NOW)).toBe('fault')
    }
    expect(relayState({ ...live, authorization_latched: true }, NOW)).toBe(
      '授权锁存'
    )
    expect(relayState({ ...live, sub: { schedulable: false } }, NOW)).toBe(
      '已暂停'
    )
  })

  it('recognises the swap from the failed checks alone on an older manager', () => {
    for (const check of [
      'native_account_needs_review',
      'native_account_unavailable',
    ]) {
      const relay = relayFixture({ runtime: { failed_checks: [check] } })
      expect(relayState(relay, NOW)).toBe('上游换号保护')
      expect(relayAvailability(relay, NOW)).toBe('swap')
      // 没有换号记录就不知道会话去了哪里：只改状态，不加那一行说明。
      expect(seatNotices(relay, NOW)).toEqual([])
    }
    expect(
      healthChecks(
        relayFixture({
          runtime: { failed_checks: ['native_account_unavailable'] },
        })
      )[2].text
    ).toBe('底层号不可用')
    // 其他检查项仍然是笼统的环境问题；更严重的状态排在换号前面。
    expect(
      relayState(relayFixture({ runtime: { failed_checks: ['disk_full'] } }))
    ).toBe('原生环境待检查')
    expect(
      relayState(
        relayFixture({
          authorization_latched: true,
          runtime: { failed_checks: ['native_account_needs_review'] },
        })
      )
    ).toBe('授权锁存')
  })

  it('says the account is back only while scheduling is still paused', () => {
    const cleared = (patch: Parameters<typeof relayFixture>[0] = {}) =>
      relayFixture({
        upstream_swap: {
          active: false,
          since_ms: NOW - 3 * 3_600_000,
          last_seen_ms: NOW - 3_600_000,
          count: 2,
          cleared_ms: NOW - 20 * MINUTE,
          replaced: true,
        },
        sub: { schedulable: false },
        ...patch,
      })
    expect(upstreamSwap(cleared(), NOW)).toEqual({
      phase: 'cleared',
      clearedMs: NOW - 20 * MINUTE,
      replaced: true,
      count: 2,
    })
    const [notice] = seatNotices(cleared(), NOW)
    expect(notice).toMatchObject({
      key: 'upstream_swap_cleared',
      cls: 'info',
      text: '底层号已恢复 · 已更换新号 · 调度仍暂停',
    })
    // 检查项已经恢复：状态是普通的「已暂停」，恢复调度的开关可用。
    expect(relayState(cleared(), NOW)).toBe('已暂停')
    expect(canResumeSchedule(cleared())).toBe(true)

    const sameAccount = cleared()
    sameAccount.upstream_swap!.replaced = null
    expect(seatNotices(sameAccount, NOW)[0].text).toBe(
      '底层号已恢复 · 调度仍暂停'
    )
    // 怎么恢复写在提示里，刀片上那一行不换行。
    expect(seatNotices(sameAccount, NOW)[0].hint).toContain(
      '核对后用调度开关恢复'
    )
    // 调度已经恢复，或者不知道什么时候恢复的：什么都不显示。
    expect(seatNotices(cleared({ sub: { schedulable: true } }), NOW)).toEqual(
      []
    )
    const undated = cleared()
    undated.upstream_swap!.cleared_ms = null
    expect(seatNotices(undated, NOW)).toEqual([])
  })
})
