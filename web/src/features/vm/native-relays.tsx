import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronDown } from 'lucide-react'
import { toast } from 'sonner'
import { api, isApiError } from '@/lib/api'
import { cn } from '@/lib/utils'
import { useNow } from '@/hooks/use-now'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ConfirmDialog } from '@/components/confirm-dialog'
import {
  OnboardingButton,
  OnboardingCard,
  OnboardingDialog,
} from './native-relay-onboarding'
import { isOpen } from './native-relay-onboarding-state'
import {
  relayPollMs,
  relayState,
  supportsUsageSync,
  type NativeRelay,
} from './native-relay-state'
import { FleetSummary } from './relay/fleet-summary'
import { RELAY_GRID } from './relay/layout'
import { syncErrorText } from './relay/plan-usage-model'
import { RelayLogsView, type RelayLogs } from './relay/relay-logs'
import { SeatCard } from './relay/seat-card'
import { relayKey as key, useRelayOnboarding } from './use-relay-onboarding'

const endpoint = '/api/panel/native-relays'
const successMessage = {
  start: 'Relay 已启动并恢复调度',
  stop: 'Relay 已停止，调度已暂停',
  pause_schedule: '共享池调度已暂停，在途请求继续完成',
  resume_schedule: '共享池调度已开启，额度与安全限制仍然有效',
}
type Verb = keyof typeof successMessage

const LS_SEATS = 'native-relay-seats'

function readSeatsOpen() {
  try {
    return localStorage.getItem(LS_SEATS) !== 'closed'
  } catch {
    return true
  }
}

/**
 * 同步请求的结果按返回的同步状态来说，不按「请求成功」来说：
 * 返回时读取可能还在进行，也可能已经失败，这两种都不能报「已同步」。
 */
function reportSync(data: unknown) {
  const sync = (data as Partial<NativeRelay> | null | undefined)?.runtime
    ?.plan_usage?.sync
  if (sync?.in_progress === true)
    toast.success('已开始同步额度，读取完成后更新读数')
  else if (sync?.last_error)
    toast.error(
      `额度同步未完成：${syncErrorText(sync.last_error)}。读数保持上一次的值。`
    )
  else if (typeof sync?.last_success_at_ms === 'number')
    toast.success('额度读数已同步')
  else toast.success('已请求同步额度，读数稍后更新')
}

export function NativeRelays({ enabled }: { enabled: boolean }) {
  const qc = useQueryClient()
  const now = useNow()
  const [action, setAction] = useState<{
    relay: NativeRelay
    verb: 'start' | 'stop'
  } | null>(null)
  const [logTarget, setLogTarget] = useState<NativeRelay | null>(null)
  const [seatsOpen, setSeatsOpenState] = useState(readSeatsOpen)
  const setSeatsOpen = (open: boolean) => {
    setSeatsOpenState(open)
    try {
      localStorage.setItem(LS_SEATS, open ? 'open' : 'closed')
    } catch {
      // 隐私模式 / 配额满：本次会话内仍按内存状态生效。
    }
  }
  const query = useQuery({
    queryKey: key,
    queryFn: async () => {
      try {
        return await api<{ items: NativeRelay[] }>(endpoint)
      } catch (error) {
        if (isApiError(error) && error.status === 404) return { items: [] }
        throw error
      }
    },
    enabled,
    retry: false,
    meta: { quiet: true },
    refetchInterval: (state) => relayPollMs(state.state.data?.items),
    refetchIntervalInBackground: true,
  })
  const logs = useQuery({
    queryKey: [...key, logTarget?.id, 'logs'],
    queryFn: () =>
      api<RelayLogs>(`${endpoint}/${encodeURIComponent(logTarget!.id)}/logs`),
    enabled: enabled && !!logTarget,
    retry: false,
  })
  const change = useMutation({
    mutationFn: ({ relay, verb }: { relay: NativeRelay; verb: Verb }) =>
      api(`${endpoint}/${encodeURIComponent(relay.id)}/${verb}`, {
        method: 'POST',
        body: JSON.stringify({ operation_id: crypto.randomUUID() }),
      }),
    retry: false,
    onSuccess: (_data, { verb }) => {
      toast.success(successMessage[verb])
      setAction(null)
    },
    onError: (error: Error) =>
      toast.error(`操作未完成：${error.message}。请刷新状态后核对。`),
    onSettled: () => qc.invalidateQueries({ queryKey: key }),
  })
  // 读一次 /usage 要 8–20 秒，又不改变调度：单独一路，不占住其他席位的控件。
  const [syncing, setSyncing] = useState<ReadonlySet<string>>(new Set())
  const sync = useMutation({
    mutationFn: (relay: NativeRelay) =>
      api(`${endpoint}/${encodeURIComponent(relay.id)}/sync_usage`, {
        method: 'POST',
        body: JSON.stringify({ operation_id: crypto.randomUUID() }),
      }),
    retry: false,
    onMutate: (relay) =>
      setSyncing((current) => new Set(current).add(relay.id)),
    onSuccess: reportSync,
    onError: (error: Error) =>
      toast.error(`操作未完成：${error.message}。请刷新状态后核对。`),
    onSettled: (_data, _error, relay) => {
      setSyncing((current) => {
        const next = new Set(current)
        next.delete(relay.id)
        return next
      })
      return qc.invalidateQueries({ queryKey: key })
    },
  })
  const flow = useRelayOnboarding(enabled)
  if (!enabled) return null
  const items = query.data?.items ?? []
  const joining = flow.sessions.filter(isOpen)
  // 没有 Relay 也没有启用接入入口的控制器不显示这个区块。
  if (!query.error && !items.length && !flow.view) return null
  const serving = items.filter(
    (relay) => relayState(relay, now) === '运行中'
  ).length
  // 组织号只存在接入记录里；接入结束超过一天的席位读不到，卡片上就不显示。
  const orgs = new Map(
    flow.sessions.flatMap((session) =>
      session.result.relay_id
        ? [[session.result.relay_id, session.org] as const]
        : []
    )
  )
  const syncSupported = items.some(supportsUsageSync)
  const cards = joining.length + items.length
  return (
    <section className='mb-5 space-y-3' aria-label='原生 Relay'>
      <div className='flex flex-wrap items-center justify-between gap-2'>
        <div className='flex flex-wrap items-baseline gap-x-2 gap-y-0.5'>
          <h2 className='font-semibold'>原生 Relay</h2>
          <span className='text-xs text-muted-foreground'>ReClaude 席位池</span>
          {items.length ? (
            <span className='text-xs text-muted-foreground tabular-nums'>
              {serving}/{items.length} 运行中
              {joining.length ? ` · ${joining.length} 个接入中` : ''}
            </span>
          ) : null}
        </div>
        <div className='flex items-center gap-2'>
          {cards ? (
            <Button
              variant='ghost'
              size='sm'
              aria-expanded={seatsOpen}
              aria-controls='native-relay-seats'
              onClick={() => setSeatsOpen(!seatsOpen)}
            >
              <ChevronDown
                aria-hidden='true'
                className={cn(
                  'motion-safe:transition-transform',
                  !seatsOpen && '-rotate-90'
                )}
              />
              {seatsOpen ? '收起席位' : `展开 ${cards} 个席位`}
            </Button>
          ) : null}
          <Button
            variant='outline'
            size='sm'
            disabled={query.isFetching}
            onClick={() => {
              void query.refetch()
              void flow.refresh()
            }}
          >
            刷新状态
          </Button>
          <OnboardingButton flow={flow} />
        </div>
      </div>
      {query.error ? (
        <p
          role='status'
          className='flex flex-wrap items-center gap-2 rounded-[10px] px-3.5 py-2 text-xs shadow-[inset_0_0_0_1px_var(--hairline)]'
          style={{
            color: 'var(--status-warn)',
            backgroundColor: 'var(--status-warn-bg)',
          }}
        >
          <span>
            原生 Relay 状态暂不可用：{query.error.message}
            {items.length ? '。下面是上一次读到的状态。' : ''}
          </span>
          <button
            type='button'
            className='cursor-pointer underline underline-offset-2'
            onClick={() => void query.refetch()}
          >
            重新读取
          </button>
        </p>
      ) : null}
      {items.length ? <FleetSummary relays={items} now={now} /> : null}
      {!items.length && !joining.length && !query.error ? (
        <p className='rounded-[10px] px-6 py-8 text-center text-sm text-muted-foreground shadow-[inset_0_0_0_1px_var(--hairline)]'>
          还没有原生
          Relay。添加一个席位：选出口、完成一次设备授权，其余步骤自动完成。
        </p>
      ) : null}
      <div
        id='native-relay-seats'
        hidden={!seatsOpen}
        className={cn(RELAY_GRID, 'items-stretch empty:hidden')}
      >
        {joining.map((session) => (
          <OnboardingCard key={session.seat} session={session} flow={flow} />
        ))}
        {items.map((relay) => (
          <SeatCard
            key={relay.id}
            relay={relay}
            now={now}
            org={orgs.get(relay.id)}
            busy={change.isPending}
            syncing={syncing.has(relay.id)}
            syncSupported={syncSupported}
            onSchedule={(checked) =>
              change.mutate({
                relay,
                verb: checked ? 'resume_schedule' : 'pause_schedule',
              })
            }
            onSync={() => sync.mutate(relay)}
            onLogs={() => setLogTarget(relay)}
            onStart={() => setAction({ relay, verb: 'start' })}
            onStop={() => setAction({ relay, verb: 'stop' })}
          />
        ))}
      </div>
      <ConfirmDialog
        open={!!action}
        onOpenChange={(open) => {
          if (!open && !change.isPending) setAction(null)
        }}
        title={action?.verb === 'start' ? '启动此 Relay？' : '停止此 Relay？'}
        desc={
          action?.verb === 'start'
            ? '核验原授权及固定出口后启动，并恢复对应 Sub2API 账号调度。锁存需人工排查，此操作不会解锁。'
            : '先暂停对应 Sub2API 账号调度，等待在途请求结束，再停止 Relay 工作进程。原生授权和其他槽位保持运行。'
        }
        confirmText={action?.verb === 'start' ? '启动 Relay' : '停止 Relay'}
        cancelBtnText='取消'
        handleConfirm={() => {
          if (action) change.mutate(action)
        }}
        isLoading={change.isPending}
      />
      <Dialog
        open={!!logTarget}
        onOpenChange={(open) => {
          if (!open) setLogTarget(null)
        }}
      >
        <DialogContent className='max-h-[85vh] overflow-auto sm:max-w-4xl'>
          <DialogHeader>
            <DialogTitle>{logTarget?.name} · 诊断日志</DialogTitle>
            <DialogDescription>
              最近 50 条请求摘要与管理事件，不包含提示词或凭据。
            </DialogDescription>
          </DialogHeader>
          {logs.isLoading ? (
            <p className='text-sm text-muted-foreground'>读取中…</p>
          ) : logs.error ? (
            <p role='alert' className='text-sm text-[color:var(--status-bad)]'>
              {logs.error.message}
            </p>
          ) : logs.data ? (
            <RelayLogsView logs={logs.data} />
          ) : null}
        </DialogContent>
      </Dialog>
      <OnboardingDialog flow={flow} />
    </section>
  )
}
