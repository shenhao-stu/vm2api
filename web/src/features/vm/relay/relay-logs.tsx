import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { finite, fmtClock, fmtCount, fmtLatency } from './format'

export type RelayLogs = { runtime: unknown[]; management: unknown[] }

type Row = Record<string, unknown>

const isRow = (value: unknown): value is Row =>
  !!value && typeof value === 'object' && !Array.isArray(value)

/** 审计记录的时间是 Unix 秒；也接受毫秒。 */
function atMs(value: unknown): number | null {
  if (!finite(value) || value <= 0) return null
  return value < 100_000_000_000 ? value * 1000 : value
}

function text(value: unknown): string {
  if (value == null || value === '') return '—'
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function tokens(usage: unknown): string {
  if (!isRow(usage)) return '—'
  const input = usage.input_tokens
  const output = usage.output_tokens
  if (!finite(input) && !finite(output)) return '—'
  return `${finite(input) ? fmtCount(input) : '—'} / ${finite(output) ? fmtCount(output) : '—'}`
}

const TH =
  'sticky top-0 bg-background px-2 py-1 text-left text-[11px] font-normal whitespace-nowrap text-muted-foreground'
const TD = 'px-2 py-1 align-top'

function Table({
  label,
  head,
  rows,
}: {
  label: string
  head: string[]
  rows: ReactNode[][]
}) {
  if (!rows.length)
    return <p className='text-xs text-muted-foreground'>没有记录。</p>
  return (
    <div className='max-h-[34vh] overflow-auto rounded-md shadow-[inset_0_0_0_1px_var(--hairline)]'>
      <table aria-label={label} className='w-full border-collapse text-xs'>
        <thead>
          <tr>
            {head.map((title) => (
              <th key={title} scope='col' className={TH}>
                {title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className='font-mono tabular-nums'>
          {rows.map((cells, index) => (
            <tr key={index} className='border-t border-[color:var(--hairline)]'>
              {cells.map((cell, column) => (
                <td
                  key={column}
                  className={cn(
                    TD,
                    column === cells.length - 1
                      ? 'break-all'
                      : 'whitespace-nowrap'
                  )}
                >
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function statusCell(row: Row): ReactNode {
  const status = row.status
  const failed = finite(status) && status >= 400
  return (
    <span
      style={failed ? { color: 'var(--status-bad)' } : undefined}
      className={failed ? 'font-medium' : undefined}
    >
      {text(status)}
      {row.complete === false ? ' · 未完成' : ''}
    </span>
  )
}

/**
 * 诊断日志。请求摘要与管理事件各一张表，最新的在上；原始 JSON 留在折叠里，
 * 表格没列出的字段在那里能看到。
 */
export function RelayLogsView({ logs }: { logs: RelayLogs }) {
  const runtime = (Array.isArray(logs.runtime) ? logs.runtime : [])
    .filter(isRow)
    .reverse()
  const management = (Array.isArray(logs.management) ? logs.management : [])
    .filter(isRow)
    .reverse()
  return (
    <div className='grid gap-4'>
      <section className='grid gap-1.5'>
        <h3 className='text-sm font-medium'>
          请求摘要{' '}
          <span className='text-xs font-normal text-muted-foreground tabular-nums'>
            {runtime.length} 条
          </span>
        </h3>
        <Table
          label='请求摘要'
          head={[
            '时间（北京）',
            '模型',
            '状态',
            '耗时',
            'Token 入 / 出',
            '错误',
          ]}
          rows={runtime.map((row) => [
            fmtClock(atMs(row.at)) ?? '—',
            text(row.model),
            statusCell(row),
            fmtLatency(finite(row.duration_ms) ? row.duration_ms : null),
            tokens(row.usage),
            [row.error, row.native_error]
              .filter((value) => value != null && value !== '')
              .map(text)
              .join(' · ') || '—',
          ])}
        />
      </section>
      <section className='grid gap-1.5'>
        <h3 className='text-sm font-medium'>
          管理事件{' '}
          <span className='text-xs font-normal text-muted-foreground tabular-nums'>
            {management.length} 条
          </span>
        </h3>
        <Table
          label='管理事件'
          head={['时间（北京）', '事件', '细节']}
          rows={management.map((row) => {
            const { at, event, ...rest } = row
            return [
              fmtClock(atMs(at)) ?? '—',
              text(event),
              Object.keys(rest).length ? JSON.stringify(rest) : '—',
            ]
          })}
        />
      </section>
      <details className='text-xs'>
        <summary className='cursor-pointer text-muted-foreground select-none hover:text-foreground'>
          原始 JSON
        </summary>
        <pre className='mt-2 overflow-auto break-all whitespace-pre-wrap'>
          {JSON.stringify(logs, null, 2)}
        </pre>
      </details>
    </div>
  )
}
