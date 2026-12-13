/**
 * 原生 Relay 与 Airoam Relay 共用的卡片网格：卡片不窄于 21rem，放得下几列就排几列。
 * 两个区块用同一条规则，卡片左右边缘才对得齐。
 */
export const RELAY_GRID =
  'grid grid-cols-[repeat(auto-fill,minmax(min(100%,21rem),1fr))] gap-3'
