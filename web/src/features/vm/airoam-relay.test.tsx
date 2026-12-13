import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { AiroamRelayCard } from './airoam-relay'

it('shows live model and execution capacity separately from resident sessions', () => {
  const html = renderToStaticMarkup(
    <AiroamRelayCard
      status={{
        state: 'ready',
        models: ['claude-opus-5-5'],
        active_requests: 2,
        execution_slots: 4,
        resident_sessions: 7,
        resident_capacity: 8,
      }}
    />
  )
  // 数字和分母分属两个标签，按可见文本核对。
  const text = html.replace(/<[^>]+>/g, '')
  expect(text).toContain('claude-opus-5-5')
  expect(text).toContain('运行中')
  expect(text).toContain('执行槽位2/4')
  expect(text).toContain('常驻会话 7/8')
  expect(html).not.toContain('<button')
})

it('renders unavailable telemetry without implying zero capacity', () => {
  expect(renderToStaticMarkup(<AiroamRelayCard />)).toContain('状态未知')
})
