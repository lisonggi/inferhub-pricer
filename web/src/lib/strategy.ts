/**
 * 策略词表与条件规则前端辅助（显示名称的唯一真源；取值和后端一致）。
 *
 * 方向一律按「价格」说，且始终标出它对应折扣往哪边：
 *   最贵档 = 对手价格最高（折扣最小）
 *   最便宜档 = 对手价格最低（折扣最大）
 *   抬价 = 更贵（折扣变小）；压价 = 更便宜（折扣变大）
 * 旧说法已淘汰；改词先改 docs/glossary.md。
 */
import type {
  RuleConflict,
  RuleMarket,
  RuleMetric,
  RuleOp,
  StrategyAction,
  StrategyCombo,
  StrategyRule,
  StrategyRuleWhen,
  StrategyTarget,
  StrategyUnit,
} from "@/types"

export const TARGET_LABEL: Record<StrategyTarget, string> = {
  high: "最贵档",
  ref: "主力档",
  low: "最便宜档",
}

export const ACTION_LABEL: Record<StrategyAction, string> = {
  raise: "抬价",
  match: "同价",
  cut: "压价",
}

export const UNIT_LABEL: Record<StrategyUnit, string> = {
  pct: "0.1pp",
  tier: "相邻档",
}

export const TARGET_OPTIONS: { value: StrategyTarget; label: string; hint: string }[] = [
  { value: "high", label: "最贵档", hint: "对手价格最高（折扣最小）" },
  { value: "ref", label: "主力档", hint: "对手里最有分量的档位" },
  { value: "low", label: "最便宜档", hint: "对手价格最低（折扣最大）" },
]

export const ACTION_OPTIONS: { value: StrategyAction; label: string; hint: string }[] = [
  { value: "raise", label: "抬价", hint: "比基准更贵（折扣变小）" },
  { value: "match", label: "同价", hint: "和基准同价" },
  { value: "cut", label: "压价", hint: "比基准更便宜（折扣变大）" },
]

export const UNIT_OPTIONS: { value: StrategyUnit; label: string; hint: string }[] = [
  { value: "pct", label: "0.1pp", hint: "固定挪 0.1 个百分点" },
  { value: "tier", label: "相邻档", hint: "市场相邻的真实档位" },
]

export const MARKET_LABEL: Record<RuleMarket, string> = {
  low: "最便宜档",
  ref: "主力档",
  high: "最贵档",
}

export const MARKET_OPTIONS: { value: RuleMarket; label: string }[] = [
  { value: "low", label: "最便宜档（价格最低，折扣最大）" },
  { value: "ref", label: "主力档（卖家最多）" },
  { value: "high", label: "最贵档（价格最高，折扣最小）" },
]

export const METRIC_LABEL: Record<RuleMetric, string> = {
  pct: "折扣",
  count: "对手数量",
}

export const METRIC_OPTIONS: { value: RuleMetric; label: string }[] = [
  { value: "pct", label: "折扣 %" },
  { value: "count", label: "对手数量（这个档位上了多少个号）" },
]

export function metricOf(when: StrategyRuleWhen): RuleMetric {
  return when.metric === "count" ? "count" : "pct"
}

/** 对手数量阈值的上限（与后端 MAX_COUNT 一致） */
export const RULE_COUNT_MAX = 10000000

export const OP_LABEL: Record<RuleOp, string> = {
  gt: "大于",
  gte: "大于等于",
  lt: "小于",
  lte: "小于等于",
  eq: "等于",
  between: "区间",
}

export const OP_OPTIONS: { value: RuleOp; label: string }[] = [
  { value: "gt", label: "大于" },
  { value: "gte", label: "大于等于" },
  { value: "lt", label: "小于" },
  { value: "lte", label: "小于等于" },
  { value: "eq", label: "等于" },
  { value: "between", label: "区间内（含两端）" },
]

export function comboLabel(combo: StrategyCombo): string {
  return `${TARGET_LABEL[combo.strategy_target] ?? combo.strategy_target}·${
    ACTION_LABEL[combo.strategy_action] ?? combo.strategy_action
  }·${UNIT_LABEL[combo.strategy_unit] ?? combo.strategy_unit}`
}

export function thenLabel(rule: StrategyRule): string {
  const t = rule.then
  return `${TARGET_LABEL[t.target] ?? t.target}·${ACTION_LABEL[t.action] ?? t.action}·${
    UNIT_LABEL[t.unit] ?? t.unit
  }`
}

/** 条件在 0.1 折扣网格上覆盖的十分位区间（50.0 ~ 99.9），和后端冲突检测同一口径。 */
export function conditionRange10(when: StrategyRuleWhen): [number, number] | null {
  const clamp = (a: number, b: number): [number, number] | null => {
    const lo = Math.max(500, a)
    const hi = Math.min(999, b)
    return lo <= hi ? [lo, hi] : null
  }
  if (when.op === "between") {
    if (when.min === undefined || when.max === undefined) return null
    if (!Number.isFinite(when.min) || !Number.isFinite(when.max)) return null
    const lo = Math.round(when.min * 10)
    const hi = Math.round(when.max * 10)
    if (lo > hi) return null
    return clamp(lo, hi)
  }
  if (when.value === undefined || !Number.isFinite(when.value)) return null
  const v = Math.round(when.value * 10)
  switch (when.op) {
    case "gt":
      return clamp(v + 1, 999)
    case "gte":
      return clamp(v, 999)
    case "lt":
      return clamp(500, v - 1)
    case "lte":
      return clamp(500, v)
    case "eq":
      return clamp(v, v)
    default:
      return null
  }
}

export function conditionRangeCount(when: StrategyRuleWhen): [number, number] | null {
  const clamp = (a: number, b: number): [number, number] | null => {
    const lo = Math.max(0, a)
    const hi = Math.min(RULE_COUNT_MAX, b)
    return lo <= hi ? [lo, hi] : null
  }
  if (when.op === "between") {
    if (when.min === undefined || when.max === undefined) return null
    if (!Number.isFinite(when.min) || !Number.isFinite(when.max)) return null
    const lo = Math.round(when.min)
    const hi = Math.round(when.max)
    if (lo > hi) return null
    return clamp(lo, hi)
  }
  if (when.value === undefined || !Number.isFinite(when.value)) return null
  const v = Math.round(when.value)
  switch (when.op) {
    case "gt":
      return clamp(v + 1, RULE_COUNT_MAX)
    case "gte":
      return clamp(v, RULE_COUNT_MAX)
    case "lt":
      return clamp(0, v - 1)
    case "lte":
      return clamp(0, v)
    case "eq":
      return clamp(v, v)
    default:
      return null
  }
}

/** 同后端的冲突提示：同档位、同判断维度、条件区间有重叠的规则对（按顺序前面优先）。 */
export function findConflicts(rules: StrategyRule[]): RuleConflict[] {
  const out: RuleConflict[] = []
  const rangeOf = (when: StrategyRuleWhen): [number, number] | null =>
    metricOf(when) === "count" ? conditionRangeCount(when) : conditionRange10(when)
  for (let i = 0; i < rules.length; i++) {
    const ri = rangeOf(rules[i].when)
    if (!ri) continue
    for (let j = i + 1; j < rules.length; j++) {
      if (rules[j].when.market !== rules[i].when.market) continue
      if (metricOf(rules[j].when) !== metricOf(rules[i].when)) continue
      const rj = rangeOf(rules[j].when)
      if (!rj) continue
      if (Math.max(ri[0], rj[0]) <= Math.min(ri[1], rj[1])) {
        out.push({
          a: i + 1,
          b: j + 1,
          text: `第 ${i + 1} 条与第 ${j + 1} 条条件重叠；按顺序第 ${i + 1} 条优先`,
        })
      }
    }
  }
  return out
}

export function describeCondition(when: StrategyRuleWhen): string {
  const market = MARKET_LABEL[when.market] ?? when.market
  const count = metricOf(when) === "count"
  if (count) {
    if (when.op === "between") {
      return `${market} 对手数量在 ${when.min ?? "?"} ~ ${when.max ?? "?"} 个`
    }
    return `${market} 对手数量 ${OP_LABEL[when.op] ?? when.op} ${when.value ?? "?"} 个`
  }
  if (when.op === "between") {
    return `${market} 在 ${when.min ?? "?"}% ~ ${when.max ?? "?"}%`
  }
  return `${market} ${OP_LABEL[when.op] ?? when.op} ${when.value ?? "?"}%`
}
