import { describe, expect, it } from 'vitest'
import type { RelayAccount } from '../native-relay-state'
import { accountFacts, planBadge } from './account-model'
import { relayFixture } from './test-fixtures'

const org = '9f3a1c0b7d2e4f68'
const seat = (account: Partial<RelayAccount> | null | undefined) =>
  relayFixture({ runtime: { account: account as RelayAccount | null } })

describe('relay account plan badge', () => {
  it('names the known tiers', () => {
    expect(
      planBadge(
        seat({ org, subscription: 'max', tier: 'default_claude_max_20x' })
      )
    ).toEqual({ label: 'Max 20x', tone: 'max' })
    expect(
      planBadge(
        seat({ org, subscription: 'max', tier: 'default_claude_max_5x' })
      )
    ).toEqual({ label: 'Max 5x', tone: 'max' })
    // 订阅类型没给也认得出档位。
    expect(
      planBadge(
        seat({ org, subscription: null, tier: 'default_claude_max_5x' })
      )
    ).toEqual({ label: 'Max 5x', tone: 'max' })
  })

  it('prefixes a team subscription and names Ultra', () => {
    expect(
      planBadge(
        seat({ org, subscription: 'team', tier: 'default_claude_max_20x' })
      )
    ).toEqual({ label: 'Team · Max 20x', tone: 'max' })
    expect(planBadge(seat({ org, subscription: 'team', tier: null }))).toEqual({
      label: 'Team',
      tone: 'neutral',
    })
    expect(planBadge(seat({ org, subscription: 'ultra', tier: null }))).toEqual(
      { label: 'Ultra', tone: 'max' }
    )
  })

  it('falls back to the capitalised subscription and never prints a raw tier', () => {
    expect(
      planBadge(
        seat({ org, subscription: 'enterprise', tier: 'default_raven' })
      )
    ).toEqual({ label: 'Enterprise', tone: 'neutral' })
    expect(
      planBadge(seat({ org, subscription: null, tier: 'default_raven' }))
    ).toBeNull()
    expect(planBadge(seat({ org, subscription: '  ', tier: null }))).toBeNull()
  })

  it('shows nothing on a backend without the account field', () => {
    expect(planBadge(relayFixture())).toBeNull()
    expect(planBadge(seat(null))).toBeNull()
    expect(accountFacts(relayFixture())).toEqual([])
  })

  it('lists the raw identity for the details disclosure only', () => {
    expect(
      accountFacts(
        seat({ org, subscription: 'max', tier: 'default_claude_max_20x' })
      )
    ).toEqual([
      ['订阅', 'max'],
      ['档位', 'default_claude_max_20x'],
      ['组织指纹', org],
    ])
    expect(accountFacts(seat({ org, subscription: null, tier: null }))).toEqual(
      [['组织指纹', org]]
    )
  })
})
