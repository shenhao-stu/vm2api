import { Fragment } from 'react'
import {
  FileText,
  MoreHorizontal,
  Play,
  RefreshCw,
  ScrollText,
  Square,
  type LucideIcon,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import {
  canStartRelay,
  canStopRelay,
  canSyncUsage,
  relayRunning,
  supportsUsageSync,
  type NativeRelay,
} from '../native-relay-state'

export type SeatActionKey = 'sync' | 'logs' | 'start' | 'stop' | 'details'

export type SeatAction = {
  key: SeatActionKey
  label: string
  icon: LucideIcon
  disabled: boolean
  /** 为什么不可用，或者这个操作会做什么。 */
  title?: string
  /** 菜单里在它前面画一条分隔线。 */
  divided?: boolean
}

export type SeatActionContext = {
  /** 有管理操作在进行：会改状态的操作先停用，避免并发下发。 */
  busy: boolean
  /** 这个席位的「同步额度」正在请求中。 */
  syncing: boolean
  /**
   * 管理端支持「同步额度」。连不上的席位只有占位数据，自己看不出支不支持，
   * 靠它决定是否照样列出（停用的）这一项。
   */
  syncSupported: boolean
}

/** 「同步额度」只在后端带 CLI 原生额度同步时出现。 */
export function showsUsageSync(relay: NativeRelay, syncSupported: boolean) {
  return (
    supportsUsageSync(relay) ||
    (relay.management_unavailable === true && syncSupported)
  )
}

export function syncTitle(relay: NativeRelay) {
  return relay.management_unavailable
    ? '管理连接不可用，暂时不能同步额度'
    : relayRunning(relay)
      ? '立即通过原生 CLI 读取 /usage，约 8–20 秒；不发模型请求，不消耗额度'
      : 'Relay 没有在运行，暂时读不了 /usage'
}

/** 席位菜单里的操作与各自的可用条件。纯函数，菜单只负责画。 */
export function seatActions(
  relay: NativeRelay,
  { busy, syncing, syncSupported }: SeatActionContext
): SeatAction[] {
  const pending = syncing || !!relay.runtime.plan_usage?.sync?.in_progress
  const actions: SeatAction[] = []
  if (showsUsageSync(relay, syncSupported))
    actions.push({
      key: 'sync',
      label: pending ? '同步中' : '同步额度',
      icon: RefreshCw,
      disabled: busy || syncing || !canSyncUsage(relay),
      title: syncTitle(relay),
    })
  actions.push(
    { key: 'logs', label: '查看日志', icon: ScrollText, disabled: false },
    {
      key: 'start',
      label: '启动 Relay',
      icon: Play,
      disabled: busy || !canStartRelay(relay),
      divided: true,
    },
    {
      key: 'stop',
      label: '停止 Relay',
      icon: Square,
      disabled: busy || !canStopRelay(relay),
    },
    {
      key: 'details',
      label: '详情',
      icon: FileText,
      disabled: false,
      divided: true,
    }
  )
  return actions
}

/** 刀片底栏的扩展菜单，和 VM 刀片的「…」同一种触发器。 */
export function SeatMenu({
  relay,
  actions,
  onAction,
}: {
  relay: NativeRelay
  actions: SeatAction[]
  onAction: (key: SeatActionKey) => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          size='icon'
          variant='ghost'
          className='size-7 text-muted-foreground'
          aria-label={`更多操作 ${relay.name}`}
          onClick={(event) => event.stopPropagation()}
        >
          <MoreHorizontal className='size-4' />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align='end'
        className='w-40'
        onClick={(event) => event.stopPropagation()}
      >
        {actions.map((action) => (
          <Fragment key={action.key}>
            {action.divided ? <DropdownMenuSeparator /> : null}
            <DropdownMenuItem
              disabled={action.disabled}
              title={action.title}
              onSelect={() => onAction(action.key)}
            >
              <action.icon />
              {action.label}
            </DropdownMenuItem>
          </Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
