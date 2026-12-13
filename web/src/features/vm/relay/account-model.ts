import type { NativeRelay } from '../native-relay-state'

/**
 * 席位刀片右上角的套餐徽标，和 VM 刀片的 MAX / PRO 徽标同一种样式。
 * 只认已知的档位名；认不出的档位不原样贴出来，退回显示订阅类型。
 * 组织摘要（`org`）不参与徽标。
 */
export type PlanBadge = {
  /** 例如 `MAX 20x` / `TEAM 5x` / `ULTRA`。 */
  label: string
  /** `max`：Claude Max / Ultra 档，走等级轴的紫色；其余走中性。 */
  tone: 'max' | 'neutral'
}

/** 档位名里的倍率。 */
const TIER_MULTIPLE: Record<string, string> = {
  default_claude_max_20x: '20x',
  default_claude_max_5x: '5x',
}

const text = (value: unknown) =>
  typeof value === 'string' && value.trim() ? value.trim() : null

export function planBadge(relay: NativeRelay): PlanBadge | null {
  const account = relay.runtime.account
  if (!account || typeof account !== 'object') return null
  const subscription = text(account.subscription)
  const tier = text(account.tier)
  const kind = subscription?.toLowerCase()
  const multiple = tier ? (TIER_MULTIPLE[tier.toLowerCase()] ?? null) : null
  if (kind === 'ultra' || tier?.toLowerCase() === 'ultra')
    return { label: 'ULTRA', tone: 'max' }
  if (kind === 'team')
    return multiple
      ? { label: `TEAM ${multiple}`, tone: 'max' }
      : { label: 'TEAM', tone: 'neutral' }
  if (multiple) return { label: `MAX ${multiple}`, tone: 'max' }
  // 没见过的组合：显示订阅类型，不猜档位。
  return subscription
    ? { label: subscription.toUpperCase(), tone: 'neutral' }
    : null
}

/** 详情里的账号身份；组织摘要只在这里出现，叫「组织指纹」。 */
export function accountFacts(relay: NativeRelay): [string, string][] {
  const account = relay.runtime.account
  if (!account || typeof account !== 'object') return []
  const rows: [string, string | null][] = [
    ['订阅', text(account.subscription)],
    ['档位', text(account.tier)],
    ['组织指纹', text(account.org)],
  ]
  return rows.filter((row): row is [string, string] => row[1] != null)
}
