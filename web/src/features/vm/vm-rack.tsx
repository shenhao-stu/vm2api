import { useMemo } from 'react'
import type { UsageAccountRow } from '@/types/panel-usage'
import type { Vm } from '@/types/panel-vm'
import { Plus, Server } from 'lucide-react'
import { fmtNum, fmtUsd } from '@/lib/format'
import type { FleetGroup } from '@/lib/vm-status'
import { useNow } from '@/hooks/use-now'
import {
  RACK_FOOT_BUTTON,
  RACK_PANEL,
  RackFigure,
  RackHead,
  RackZone,
} from '@/features/vm/rack-chrome'
import { VmBlade, type RackSize } from '@/features/vm/vm-rack-blade'
import {
  buildRacks,
  rackTotals,
  type Rack,
  type VmZoneFilter,
} from '@/features/vm/vm-rack-model'
import { VmUnit } from '@/features/vm/vm-rack-unit'

/** 机架头的构成条按六档细分（吊销与无效分开着色），分区段落才合并。 */
const GROUP_SWATCH: { key: FleetGroup; label: string; color: string }[] = [
  { key: 'pool', label: '在池', color: 'var(--status-ok-solid)' },
  { key: 'restricted', label: '受限', color: 'var(--status-warn-solid)' },
  { key: 'off', label: '关闭调用', color: 'var(--status-none)' },
  {
    key: 'none',
    label: '未使用',
    color: 'color-mix(in oklch, var(--status-none) 55%, transparent)',
  },
  { key: 'bad', label: '无效凭证', color: 'var(--status-bad-solid)' },
  { key: 'revoke', label: '已吊销', color: 'var(--red-4)' },
]

const BLADE_MIN: Record<RackSize, string> = {
  s: '168px',
  m: '300px',
  l: '380px',
}

function RackHeader({
  rack,
  accounts,
}: {
  rack: Rack
  accounts?: UsageAccountRow[]
}) {
  const t = rackTotals(rack.vms, accounts)
  return (
    <RackHead
      icon={
        <Server className='size-4 text-muted-foreground' aria-hidden='true' />
      }
      title={rack.label}
      sub={rack.nodeId ? rack.nodeId : '控制面本机'}
      groups={GROUP_SWATCH.filter((g) => t.groups[g.key] > 0).map((g) => ({
        ...g,
        count: t.groups[g.key],
      }))}
    >
      {t.seatsMax > 0 ? (
        <RackFigure
          label='席位'
          value={`${t.seatsUsed}/${t.seatsMax}`}
          bar={t.seatsUsed / t.seatsMax}
        />
      ) : null}
      {t.ledger.map((r) => (
        <RackFigure
          key={r.key}
          label={r.label}
          value={fmtUsd(r.cost, r.cost >= 100 ? 0 : 2)}
          sub={`${fmtNum(r.tokens)} tok`}
        />
      ))}
    </RackHead>
  )
}

/**
 * 机架地图。服务器是一级结构，状态分区是二级结构；三档尺寸共用同一套分段。
 * 入参 `vms` 已经过搜索、平台筛选与排序；`filter` 是顶部分区条的选择，
 * 机架头只统计筛选后可见的槽位。
 */
export function VmRack({
  vms,
  accounts,
  filter,
  size,
  onCreate,
}: {
  vms: Vm[]
  accounts?: UsageAccountRow[]
  filter: VmZoneFilter
  size: RackSize
  onCreate?: () => void
}) {
  // 倒计时精度到分钟即可；整个机架共用一个时钟，不在每块刀片各起计时器。
  const now = useNow(60_000)
  const racks = useMemo(() => buildRacks(vms, filter), [vms, filter])
  return (
    <div className='grid gap-3.5'>
      {racks.map((rack) => (
        <section
          key={rack.nodeId ?? 'local'}
          aria-label={rack.label}
          className={RACK_PANEL}
        >
          <RackHeader rack={rack} accounts={accounts} />
          {rack.zones.map(({ zone, vms: zoneVms }) => (
            <RackZone
              key={zone.key}
              tone={zone.tone}
              label={zone.label}
              count={zoneVms.length}
              hint={zone.hint}
              color={zone.color}
              minBlade={BLADE_MIN[size]}
            >
              {zoneVms.map((vm) =>
                size === 's' ? (
                  <VmUnit key={vm.id} vm={vm} accounts={accounts} now={now} />
                ) : (
                  <VmBlade
                    key={vm.id}
                    vm={vm}
                    accounts={accounts}
                    size={size}
                    now={now}
                  />
                )
              )}
            </RackZone>
          ))}
          {onCreate ? (
            <div className='flex justify-end px-4 pb-3'>
              <button
                type='button'
                onClick={onCreate}
                className={RACK_FOOT_BUTTON}
              >
                <Plus className='size-3.5' aria-hidden='true' />
                创建槽位
              </button>
            </div>
          ) : null}
        </section>
      ))}
    </div>
  )
}
