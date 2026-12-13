import { describe, expect, it } from 'vitest'
import {
  fmtAgo,
  fmtCount,
  fmtDuration,
  fmtLatency,
  fmtMoney,
  fmtPercent,
  fmtRatio,
  fmtResetIn,
  fmtWindow,
} from './format'

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

describe('relay display formats', () => {
  it('reads a duration in Chinese at minute precision', () => {
    expect(fmtDuration(20_000)).toBe('不到1分钟')
    expect(fmtDuration(45 * MINUTE)).toBe('45分钟')
    expect(fmtDuration(2 * HOUR)).toBe('2小时')
    expect(fmtDuration(2 * HOUR + 14 * MINUTE + 59_000)).toBe('2小时14分')
    expect(fmtDuration(3 * DAY + 4 * HOUR + 30 * MINUTE)).toBe('3天4小时')
    expect(fmtDuration(3 * DAY + 20 * MINUTE)).toBe('3天')
    expect(fmtDuration(-5)).toBe('不到1分钟')
  })

  it('gives no countdown for a missing or passed reset', () => {
    const now = 1_000_000_000_000
    expect(fmtResetIn(now + 2 * HOUR + 14 * MINUTE, now)).toBe(
      '2小时14分后重置'
    )
    expect(fmtResetIn(null, now)).toBeNull()
    expect(fmtResetIn(now, now)).toBeNull()
    expect(fmtResetIn(now - 1, now)).toBeNull()
  })

  it('dates a reading relative to now', () => {
    const now = 1_000_000_000_000
    expect(fmtAgo(null, now)).toBeNull()
    expect(fmtAgo(now - 20_000, now)).toBe('刚刚')
    expect(fmtAgo(now - 3 * MINUTE, now)).toBe('3 分钟前')
    expect(fmtAgo(now - 2 * HOUR, now)).toBe('2 小时前')
    expect(fmtAgo(now - 3 * DAY, now)).toBe('3 天前')
    // A reading dated slightly ahead of this clock is not a negative age.
    expect(fmtAgo(now + 5_000, now)).toBe('刚刚')
  })

  it('keeps a percentage above 100 and never writes missing as zero', () => {
    expect(fmtPercent(103)).toBe('103%')
    expect(fmtPercent(112.4)).toBe('112%')
    expect(fmtPercent(0)).toBe('0%')
    expect(fmtPercent(0.4)).toBe('<1%')
    expect(fmtPercent(null)).toBe('—')
  })

  it('does not round a ratio just below one up to 100%', () => {
    expect(fmtRatio(0.874)).toBe('87%')
    expect(fmtRatio(0.996)).toBe('99%+')
    expect(fmtRatio(1)).toBe('100%')
    expect(fmtRatio(0.992, 1)).toBe('99.2%')
    expect(fmtRatio(0)).toBe('0%')
    expect(fmtRatio(null)).toBe('—')
  })

  it('formats latency, counts, money and the statistics window', () => {
    expect(fmtLatency(840)).toBe('840ms')
    expect(fmtLatency(1240)).toBe('1.24s')
    expect(fmtLatency(14_200)).toBe('14.2s')
    expect(fmtLatency(null)).toBe('—')
    expect(fmtCount(128)).toBe('128')
    expect(fmtCount(9_840)).toBe('9,840')
    expect(fmtCount(86_400)).toBe('86.4K')
    expect(fmtCount(1_243_800)).toBe('1.2M')
    expect(fmtCount(null)).toBe('—')
    expect(fmtMoney(12.5)).toBe('$12.50')
    expect(fmtMoney(0.004)).toBe('<$0.01')
    expect(fmtMoney(0)).toBe('$0.00')
    expect(fmtMoney(undefined)).toBe('—')
    expect(fmtWindow(3600)).toBe('近 1 小时')
    expect(fmtWindow(86_400)).toBe('近 24 小时')
    expect(fmtWindow(1800)).toBe('近 30 分钟')
    expect(fmtWindow(null)).toBe('滚动统计')
  })
})
