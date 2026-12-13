/** Relay 区块的显示格式。全部是纯函数：缺数据返回 null 或「—」，不补零。 */

export const finite = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value)

/** 时长的中文读法，分钟精度：`3天4小时` / `2小时14分` / `45分钟` / `不到1分钟`。 */
export function fmtDuration(ms: number): string {
  const minutes = Math.floor(Math.max(0, ms) / 60_000)
  if (minutes < 1) return '不到1分钟'
  const days = Math.floor(minutes / 1440)
  const hours = Math.floor((minutes % 1440) / 60)
  const rest = minutes % 60
  if (days > 0) return hours ? `${days}天${hours}小时` : `${days}天`
  if (hours > 0) return rest ? `${hours}小时${rest}分` : `${hours}小时`
  return `${rest}分钟`
}

/** 「2小时14分后重置」；没有重置时间或已经过点时返回 null，由调用方另行说明。 */
export function fmtResetIn(resetsAtMs: number | null, now: number) {
  if (resetsAtMs == null || resetsAtMs <= now) return null
  return `${fmtDuration(resetsAtMs - now)}后重置`
}

/** 读数的新鲜度：`刚刚` / `3 分钟前` / `2 小时前` / `3 天前`。 */
export function fmtAgo(atMs: number | null, now: number): string | null {
  if (atMs == null) return null
  const minutes = Math.floor(Math.max(0, now - atMs) / 60_000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  return `${Math.floor(hours / 24)} 天前`
}

/** 北京时间的完整时刻，用在提示和详情里。 */
export function fmtClock(atMs: number | null): string | null {
  if (atMs == null) return null
  return new Date(atMs).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
  })
}

/** 北京时间的时分，用在同一天内的短提示里。 */
export function fmtHourMinute(atMs: number | null): string | null {
  if (atMs == null) return null
  return new Date(atMs).toLocaleTimeString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

/** 已用百分比。超过 100 照实显示，不截到 100。 */
export function fmtPercent(value: number | null): string {
  if (value == null) return '—'
  if (value > 0 && value < 1) return '<1%'
  return `${Math.round(value)}%`
}

/** 0–1 的比例转成百分数；接近但没到 100% 时保留一位小数，不四舍五入成满分。 */
export function fmtRatio(ratio: number | null, digits = 0): string {
  if (ratio == null) return '—'
  const percent = Math.min(1, Math.max(0, ratio)) * 100
  if (digits === 0 && percent > 99 && percent < 100) return '99%+'
  return `${percent.toFixed(digits)}%`
}

/** 延迟：`840ms` / `1.24s` / `12.4s`。 */
export function fmtLatency(ms: number | null): string {
  if (ms == null) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 10_000) return `${(ms / 1000).toFixed(2)}s`
  return `${(ms / 1000).toFixed(1)}s`
}

/** 计数的紧凑读法：`1,284` 以内照写，往上 `12.9K` / `4.2M`。 */
export function fmtCount(value: number | null): string {
  if (value == null) return '—'
  if (value >= 1e9) return `${(value / 1e9).toFixed(1)}B`
  if (value >= 1e6) return `${(value / 1e6).toFixed(1)}M`
  if (value >= 1e4) return `${(value / 1e3).toFixed(1)}K`
  return Math.round(value).toLocaleString('en-US')
}

const currency = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
})

export function fmtMoney(value: number | undefined | null): string {
  if (value == null) return '—'
  return value > 0 && value < 0.01 ? '<$0.01' : currency.format(value)
}

/** 统计窗口的名字：`近 1 小时` / `近 24 小时` / `近 30 分钟`。 */
export function fmtWindow(seconds: number | null): string {
  if (seconds == null || seconds <= 0) return '滚动统计'
  if (seconds % 86_400 === 0 && seconds > 86_400)
    return `近 ${seconds / 86_400} 天`
  if (seconds % 3600 === 0) return `近 ${seconds / 3600} 小时`
  return `近 ${Math.round(seconds / 60)} 分钟`
}
