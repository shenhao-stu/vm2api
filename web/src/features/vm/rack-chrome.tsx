import type { CSSProperties, ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { StatusMark } from '@/components/status-mark'

/**
 * 机架的外观骨架：面板、机架头（标题 · 构成条 · 指标）、分区段落与刀片网格。
 * VM 机架和 Relay 席位池共用这一套，两块才是同一个家族；这里只管长相，不认识数据。
 */

export const RACK_PANEL = 'rounded-xl border bg-card'

export type RackSegment = {
  key: string
  label: string
  color: string
  count: number
}

/** 机架头中间的构成条与图例。数量为 0 的分组由调用方先滤掉。 */
export function RackSegments({ groups }: { groups: RackSegment[] }) {
  return (
    <div className='grid min-w-0 gap-1.5'>
      <div className='flex h-2 gap-0.5 overflow-hidden rounded-[3px]'>
        {groups.map((g) => (
          <i
            key={g.key}
            title={`${g.label} ${g.count}`}
            className='min-w-1'
            style={{
              flexGrow: g.count,
              flexBasis: 0,
              backgroundColor: g.color,
            }}
          />
        ))}
      </div>
      <div className='flex flex-wrap gap-x-3 gap-y-0.5 text-[11.5px] text-muted-foreground'>
        {groups.map((g) => (
          <span key={g.key} className='inline-flex items-center gap-1.5'>
            <span
              aria-hidden='true'
              className='size-[7px] rounded-[2px]'
              style={{ backgroundColor: g.color }}
            />
            {g.label}
            <b className='font-semibold text-foreground tabular-nums'>
              {g.count}
            </b>
          </span>
        ))}
      </div>
    </div>
  )
}

/** 机架头右侧的一格指标：小标签、一行数字、可选的一行补充或一条细进度。 */
export function RackFigure({
  label,
  value,
  sub,
  bar,
  title,
  valueClassName,
}: {
  label: string
  value: ReactNode
  /** 等宽小字的补充行。 */
  sub?: ReactNode
  /** 0–1 的占用比例，画成数字下面的一条细条。 */
  bar?: number
  title?: string
  valueClassName?: string
}) {
  return (
    <div className='grid min-w-16 gap-0.5' title={title}>
      <dt className='text-[11.5px] text-muted-foreground'>{label}</dt>
      <dd
        className={cn(
          'm-0 text-[15px] font-[620] tracking-[-0.015em] tabular-nums',
          valueClassName
        )}
      >
        {value}
      </dd>
      {bar == null ? null : (
        <dd className='m-0 mt-0.5 h-1 overflow-hidden rounded-full bg-[color:var(--track)]'>
          <i
            className='block h-full rounded-full bg-[color:var(--status-ok-solid)]'
            style={{ width: `${Math.min(1, Math.max(0, bar)) * 100}%` }}
          />
        </dd>
      )}
      {sub == null ? null : (
        <dd className='m-0 font-mono text-[11px] text-[color:var(--text-tertiary)] tabular-nums'>
          {sub}
        </dd>
      )}
    </div>
  )
}

export function RackHead({
  icon,
  title,
  sub,
  groups,
  children,
  ...rest
}: {
  icon: ReactNode
  title: ReactNode
  sub: ReactNode
  groups: RackSegment[]
  /** 右侧的 `RackFigure`。 */
  children?: ReactNode
  'aria-label'?: string
}) {
  return (
    <header
      className='grid items-center gap-x-6 gap-y-2.5 border-b border-[color:var(--hairline)] px-4 py-3 md:grid-cols-[minmax(160px,auto)_minmax(200px,1fr)] xl:grid-cols-[minmax(180px,auto)_minmax(220px,1fr)_auto]'
      {...rest}
    >
      <div className='grid gap-0.5'>
        <h2 className='m-0 flex items-center gap-2 text-sm font-[620] tracking-[-0.01em]'>
          {icon}
          {title}
        </h2>
        <span className='ps-6 font-mono text-[11.5px] text-[color:var(--text-tertiary)]'>
          {sub}
        </span>
      </div>
      <RackSegments groups={groups} />
      <dl className='m-0 flex gap-5 md:col-span-2 xl:col-span-1'>{children}</dl>
    </header>
  )
}

/** 机架里的一段：状态名 · 数量 · 一句说明 · 渐隐的分隔线，下面是刀片网格。 */
export function RackZone({
  tone,
  label,
  count,
  hint,
  color,
  minBlade,
  children,
}: {
  /** StatusMark 的形状档。 */
  tone: string
  label: string
  count: number
  hint?: string
  color: string
  /** 一块刀片的最小宽度，例如 `380px`；放得下几列就排几列。 */
  minBlade: string
  children: ReactNode
}) {
  return (
    <div className='border-[color:var(--hairline)] [&+&]:border-t'>
      <div className='flex items-center gap-2 px-4 pt-2.5 text-[12.5px]'>
        <StatusMark
          tone={{ cls: tone, key: label, label, text: label }}
          className='font-semibold'
        />
        <span className='font-mono text-xs font-semibold text-muted-foreground tabular-nums'>
          {count}
        </span>
        {hint ? (
          <span className='hidden text-[11.5px] text-[color:var(--text-tertiary)] md:inline'>
            {hint}
          </span>
        ) : null}
        <span
          aria-hidden='true'
          className='ms-1 h-px flex-1'
          style={{
            background: `linear-gradient(to right, color-mix(in oklch, ${color} 45%, transparent), transparent 70%)`,
          }}
        />
      </div>
      <div
        className='grid gap-2 p-2 sm:px-3 sm:pt-2.5 sm:pb-3'
        style={
          {
            gridTemplateColumns: `repeat(auto-fill, minmax(min(100%, ${minBlade}), 1fr))`,
          } as CSSProperties
        }
      >
        {children}
      </div>
    </div>
  )
}

/** 机架底部靠右的虚线按钮：创建槽位、添加席位这类不抢戏的入口。 */
export const RACK_FOOT_BUTTON =
  'inline-flex h-7 items-center gap-1.5 rounded-lg border border-dashed px-2.5 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-50 [&_svg]:size-3.5'
